"""Automatic MT5 DEMO-only order sender for dry-run approved FX intents."""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
from contextlib import closing
from datetime import UTC, datetime, timedelta
from decimal import Decimal, ROUND_DOWN
import json
from math import isfinite
from pathlib import Path
import sqlite3
from statistics import median
import sys
from zoneinfo import ZoneInfo

from andy_trader import fx_orders, mt5_collector
from andy_trader.store import connect, default_database_path


_NEW_YORK = ZoneInfo("America/New_York")
_SENDER_KEYS = (
    "venue",
    "symbol_map",
    "magic",
    "deviation_points",
    "daily_loss_cap",
    "reconcile_after_seconds",
)
_FORBIDDEN_CONFIG_KEYS = ("login", "password", "server")
# The MetaTrader5 Python package does not export these symbol filling flags; the values are
# the MQL5 documented bit flags of symbol_info().filling_mode (FOK=1, IOC=2).
_SYMBOL_FILLING_FOK = 1
_SYMBOL_FILLING_IOC = 2
_FINAL_STATUSES = ("filled", "failed", "rejected_at_send", "blocked")
_MAX_SPREAD_MULTIPLE = 3.0

_TABLES = (
    """
    CREATE TABLE IF NOT EXISTS fx_demo_equity_start (
        day TEXT PRIMARY KEY,
        equity REAL NOT NULL,
        recorded_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS fx_demo_equity_last (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        equity REAL NOT NULL,
        recorded_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS fx_demo_orders (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        intent_id INTEGER NOT NULL UNIQUE,
        status TEXT NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        symbol TEXT,
        volume REAL,
        retcode INTEGER,
        note TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS fx_demo_fills (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        intent_id INTEGER NOT NULL UNIQUE,
        order_ticket INTEGER,
        deal_ticket INTEGER,
        position_ticket INTEGER,
        symbol TEXT NOT NULL,
        side TEXT NOT NULL,
        action TEXT NOT NULL,
        volume REAL NOT NULL,
        requested_price REAL,
        fill_price REAL NOT NULL,
        slippage_bps REAL,
        retcode INTEGER NOT NULL,
        comment TEXT,
        filled_at TEXT NOT NULL
    )
    """,
)


class DemoAccountError(RuntimeError):
    """Raised when the MT5 terminal is not on a verified DEMO account."""


class RejectAtSendError(ValueError):
    """Raised when send-time checks reject an intent before sending."""


class NoMatchingPositionError(RuntimeError):
    """Raised when a close intent has no matching open demo position."""


def init_tables(connection: sqlite3.Connection) -> None:
    for sql in _TABLES:
        connection.execute(sql)


def _as_utc(value: datetime | str) -> datetime:
    when = datetime.fromisoformat(value) if isinstance(value, str) else value
    if not isinstance(when, datetime):
        raise ValueError(f"expected datetime or ISO string, got {value!r}")
    return when.replace(tzinfo=UTC) if when.tzinfo is None else when.astimezone(UTC)


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and isfinite(value)


def _is_positive(value: object) -> bool:
    return _is_number(value) and float(value) > 0


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _opt_ticket(value: object) -> int | None:
    return int(value) if _is_int(value) and value > 0 else None


def _field(obj: object, name: str):
    return obj.get(name) if isinstance(obj, Mapping) else getattr(obj, name, None)


def _table_exists(connection: sqlite3.Connection, name: str) -> bool:
    row = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
    ).fetchone()
    return row is not None


def trading_day(now: datetime | str) -> str:
    """Return the New York FX trading day (17:00 America/New_York rollover)."""
    local = _as_utc(now).astimezone(_NEW_YORK)
    day = local.date() + timedelta(days=1) if local.hour >= 17 else local.date()
    return day.isoformat()


def intent_comment(intent_id: int) -> str:
    return f"fxi{int(intent_id)}"


def validate_config(config: object) -> None:
    if not isinstance(config, Mapping):
        raise ValueError("config must be a mapping")

    forbidden = [key for key in _FORBIDDEN_CONFIG_KEYS if key in config]
    if forbidden:
        raise ValueError(f"credentials are not allowed in config: {', '.join(forbidden)}")

    missing = [key for key in _SENDER_KEYS if key not in config or config[key] is None]
    if missing:
        try:
            fx_orders.validate_config(config)
        except ValueError as exc:
            raise ValueError(f"missing required config key(s): {', '.join(missing)}; {exc}") from exc
        raise ValueError(f"missing required config key(s): {', '.join(missing)}")

    fx_orders.validate_config(config)

    venue = config["venue"]
    if not isinstance(venue, str) or not venue.strip():
        raise ValueError("config key venue must be a non-empty string")

    symbol_map = config["symbol_map"]
    if not isinstance(symbol_map, Mapping) or not symbol_map:
        raise ValueError("config key symbol_map must be a non-empty mapping")
    for instrument, symbol in symbol_map.items():
        if not isinstance(instrument, str) or not instrument.strip():
            raise ValueError(f"invalid instrument in symbol_map: {instrument!r}")
        if not isinstance(symbol, str) or not symbol.strip():
            raise ValueError(f"broker symbol for {instrument!r} must be a non-empty string")

    if not _is_int(config["magic"]):
        raise ValueError("config key magic must be an integer")
    if not _is_int(config["deviation_points"]) or config["deviation_points"] <= 0:
        raise ValueError("config key deviation_points must be a positive integer")
    if not _is_positive(config["daily_loss_cap"]):
        raise ValueError("config key daily_loss_cap must be a positive finite number")
    if not _is_positive(config["reconcile_after_seconds"]):
        raise ValueError("config key reconcile_after_seconds must be a positive finite number")


def _require_demo_account(mt5):
    info = mt5.account_info()
    if info is None:
        raise DemoAccountError("MT5 account_info() returned None; only demo accounts are allowed")
    trade_mode = _field(info, "trade_mode")
    if trade_mode != mt5.ACCOUNT_TRADE_MODE_DEMO:
        raise DemoAccountError(f"only demo accounts are allowed (got trade_mode={trade_mode!r})")
    return info


def _ensure_equity_start(connection: sqlite3.Connection, account, now_dt: datetime) -> float:
    """Return the day's starting equity and save the current equity for the next run.

    A new day starts from the equity saved by the previous run, so a weekend or
    overnight gap loss counts against the new day's cap.
    """
    equity = _field(account, "equity")
    if not _is_number(equity):
        raise DemoAccountError(f"MT5 account_info() has missing or invalid equity: {equity!r}")
    day = trading_day(now_dt)
    now_iso = now_dt.isoformat()
    with connection:
        last = connection.execute("SELECT equity FROM fx_demo_equity_last WHERE id = 1").fetchone()
        start = float(last[0]) if last is not None else float(equity)
        connection.execute(
            "INSERT OR IGNORE INTO fx_demo_equity_start (day, equity, recorded_at) VALUES (?, ?, ?)",
            (day, start, now_iso),
        )
        connection.execute(
            "INSERT OR REPLACE INTO fx_demo_equity_last (id, equity, recorded_at) VALUES (1, ?, ?)",
            (float(equity), now_iso),
        )
    row = connection.execute(
        "SELECT equity FROM fx_demo_equity_start WHERE day = ?", (day,)
    ).fetchone()
    return float(row[0])


def _insert_order_row(
    connection: sqlite3.Connection,
    intent_id: int,
    status: str,
    now_iso: str,
    *,
    symbol: str | None = None,
    volume: float | None = None,
    retcode: int | None = None,
    note: str | None = None,
) -> None:
    with connection:
        connection.execute(
            """
            INSERT INTO fx_demo_orders (
                intent_id, status, created_at, updated_at, symbol, volume, retcode, note
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (intent_id, status, now_iso, now_iso, symbol, volume, retcode, note),
        )


def _finalize_sending_row(
    connection: sqlite3.Connection,
    intent_id: int,
    status: str,
    now_iso: str,
    *,
    retcode: int | None = None,
    note: str | None = None,
) -> str:
    connection.execute(
        """
        UPDATE fx_demo_orders
        SET status = ?, updated_at = ?, retcode = ?, note = ?
        WHERE intent_id = ? AND status = 'sending'
        """,
        (status, now_iso, retcode, note, intent_id),
    )
    return status


def _insert_fill_row(
    connection: sqlite3.Connection,
    intent_id: int,
    tickets: tuple[int | None, int | None, int | None],
    symbol: str,
    side: str,
    action: str,
    volume: float,
    requested_price: float | None,
    fill_price: float,
    reference_price: object,
    retcode: int,
    comment: str | None,
    filled_at: str,
) -> None:
    slippage_bps = None
    if _is_positive(reference_price):
        ref = float(reference_price)
        slippage_bps = abs(float(fill_price) - ref) / ref * 10_000.0
    order_ticket, deal_ticket, position_ticket = tickets
    connection.execute(
        """
        INSERT OR IGNORE INTO fx_demo_fills (
            intent_id, order_ticket, deal_ticket, position_ticket,
            symbol, side, action, volume, requested_price, fill_price,
            slippage_bps, retcode, comment, filled_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            intent_id, order_ticket, deal_ticket, position_ticket,
            symbol, side, action, float(volume), requested_price, float(fill_price),
            slippage_bps, int(retcode), comment, filled_at,
        ),
    )


def _round_and_validate_volume(raw_lots: object, spec: object, max_lots: float) -> float:
    if not _is_positive(raw_lots):
        raise RejectAtSendError(f"invalid lots: {raw_lots!r}")

    lots_d = Decimal(str(float(raw_lots)))
    max_d = Decimal(str(float(max_lots)))
    if lots_d > max_d:
        raise RejectAtSendError(f"lots {float(raw_lots):g} exceeds max_lots_per_order {max_lots:g}")

    vol_min, vol_max, vol_step = _field(spec, "volume_min"), _field(spec, "volume_max"), _field(spec, "volume_step")
    if not (_is_positive(vol_min) and _is_positive(vol_max) and _is_positive(vol_step)) or float(vol_max) < float(vol_min):
        raise RejectAtSendError("symbol spec has missing or invalid volume bounds")

    step_d = Decimal(str(float(vol_step)))
    rounded_d = (lots_d / step_d).to_integral_value(rounding=ROUND_DOWN) * step_d
    if rounded_d < Decimal(str(float(vol_min))):
        raise RejectAtSendError(f"rounded volume {float(rounded_d):g} is below volume_min {float(vol_min):g}")
    if rounded_d > Decimal(str(float(vol_max))):
        raise RejectAtSendError(f"rounded volume {float(rounded_d):g} exceeds volume_max {float(vol_max):g}")
    if rounded_d > max_d:
        raise RejectAtSendError(f"rounded volume {float(rounded_d):g} exceeds max_lots_per_order {max_lots:g}")
    return float(rounded_d)


def _select_filling_mode(mt5, spec: object) -> int:
    filling_mode = _field(spec, "filling_mode")
    if not _is_int(filling_mode) or filling_mode < 0:
        raise RejectAtSendError(f"unsupported filling_mode: {filling_mode!r}")

    if filling_mode & _SYMBOL_FILLING_FOK:
        return mt5.ORDER_FILLING_FOK
    if filling_mode & _SYMBOL_FILLING_IOC:
        return mt5.ORDER_FILLING_IOC

    # MetaTrader5 has no SYMBOL_FILLING_RETURN bit; RETURN applies on exchange execution.
    exchange_mode = getattr(mt5, "SYMBOL_TRADE_EXECUTION_EXCHANGE", None)
    if exchange_mode is not None and _field(spec, "trade_exemode") == exchange_mode:
        return mt5.ORDER_FILLING_RETURN

    raise RejectAtSendError(f"unsupported filling_mode: {filling_mode!r}")


def _lookup_open_refs(connection: sqlite3.Connection, intent: Mapping) -> list[tuple[int, int]]:
    if not _table_exists(connection, "fx_order_intents"):
        return []
    rows = connection.execute(
        """
        SELECT i.id, f.position_ticket
        FROM fx_order_intents AS i
        JOIN fx_demo_fills AS f ON f.intent_id = i.id
        WHERE i.book_id = ? AND i.slot = ? AND i.action = 'open'
          AND f.position_ticket IS NOT NULL
        ORDER BY i.id DESC
        """,
        (intent["book_id"], intent["slot"]),
    ).fetchall()
    return [(int(row[0]), int(row[1])) for row in rows]


def _find_matching_position(mt5, symbol: str, magic: int, open_refs: Sequence[tuple[int, int]]):
    if not open_refs:
        return None
    positions = mt5.positions_get(symbol=symbol) or ()
    for open_id, ticket in open_refs:
        tag = intent_comment(open_id)
        for pos in positions:
            if _field(pos, "magic") == magic and _field(pos, "ticket") == ticket and _field(pos, "comment") == tag:
                return pos
    return None


def _tick_price(mt5, symbol: str, order_type: int) -> float:
    tick = mt5.symbol_info_tick(symbol)
    if tick is None:
        raise RejectAtSendError(f"missing tick for {symbol}")
    price = _field(tick, "ask") if order_type == mt5.ORDER_TYPE_BUY else _field(tick, "bid")
    if not _is_positive(price):
        raise RejectAtSendError(f"invalid tick price for {symbol}: {price!r}")
    return float(price)


def _usual_spread_bps(connection: sqlite3.Connection, instrument: str, venue: str) -> float | None:
    """Median spread of the pair's stored hourly bars, or None when nothing is stored."""
    if not _table_exists(connection, "crypto_observations"):
        return None
    rows = connection.execute(
        """
        SELECT spread_bps FROM crypto_observations
        WHERE instrument = ? AND venue = ? AND interval = '1h' AND degraded = 0 AND spread_bps > 0
        """,
        (instrument, venue),
    ).fetchall()
    return median([row[0] for row in rows]) if rows else None


def _check_spread(mt5, connection: sqlite3.Connection, instrument: str, symbol: str, venue: str) -> None:
    usual = _usual_spread_bps(connection, instrument, venue)
    if usual is None:
        return
    tick = mt5.symbol_info_tick(symbol)
    bid, ask = _field(tick, "bid"), _field(tick, "ask")
    if not (_is_positive(bid) and _is_positive(ask)):
        raise RejectAtSendError(f"missing tick for {symbol}")
    live = (float(ask) - float(bid)) / ((float(ask) + float(bid)) / 2) * 10_000
    if live > _MAX_SPREAD_MULTIPLE * usual:
        raise RejectAtSendError(
            f"spread too wide: live {live:.2f} bps > {_MAX_SPREAD_MULTIPLE:g} x usual {usual:.2f} bps"
        )


def _check_drift(reference: object, price: float, max_drift_bps: object) -> None:
    """Refuse a new trade when the live price moved too far from the price the decision used."""
    if not _is_positive(reference):
        raise RejectAtSendError(f"invalid reference_price: {reference!r}")
    drift = abs(price - float(reference)) / float(reference) * 10_000.0
    if drift > float(max_drift_bps):
        raise RejectAtSendError(
            f"price drift {drift:.2f} bps exceeds max_price_drift_bps {float(max_drift_bps):g}"
        )


def build_request(
    mt5,
    intent: Mapping,
    symbol: str,
    spec: object,
    config: Mapping,
    connection: sqlite3.Connection,
) -> dict[str, object]:
    action, side = intent["action"], intent["side"]
    if action not in ("open", "close"):
        raise RejectAtSendError(f"invalid action: {action!r}")
    if side not in ("long", "short"):
        raise RejectAtSendError(f"invalid side: {side!r}")

    max_lots = float(config["max_lots_per_order"])
    magic = int(config["magic"])
    type_filling = _select_filling_mode(mt5, spec)
    base = {
        "action": mt5.TRADE_ACTION_DEAL,
        "symbol": symbol,
        "deviation": int(config["deviation_points"]),
        "magic": magic,
        "comment": intent_comment(int(intent["id"])),
        "type_time": mt5.ORDER_TIME_GTC,
        "type_filling": type_filling,
    }

    if action == "open":
        _check_spread(mt5, connection, intent["instrument"], symbol, str(config["venue"]))
        order_type = mt5.ORDER_TYPE_BUY if side == "long" else mt5.ORDER_TYPE_SELL
        price = _tick_price(mt5, symbol, order_type)
        _check_drift(intent["reference_price"], price, config["max_price_drift_bps"])
        request = {
            **base,
            "volume": _round_and_validate_volume(intent["lots"], spec, max_lots),
            "type": order_type,
            "price": price,
        }
        if intent.get("stop_price") is not None:
            request["sl"] = float(intent["stop_price"])
        if intent.get("target_price") is not None:
            request["tp"] = float(intent["target_price"])
        return request

    _round_and_validate_volume(intent["lots"], spec, max_lots)
    with connection:
        init_tables(connection)
    position = _find_matching_position(mt5, symbol, magic, _lookup_open_refs(connection, intent))
    if position is None:
        raise NoMatchingPositionError("no matching demo position")

    order_type = mt5.ORDER_TYPE_SELL if side == "long" else mt5.ORDER_TYPE_BUY
    return {
        **base,
        "volume": _round_and_validate_volume(_field(position, "volume"), spec, max_lots),
        "type": order_type,
        "position": int(_field(position, "ticket")),
        "price": _tick_price(mt5, symbol, order_type),
    }


def _same_utc(recorded: object, target_raw: str, target_dt: datetime | None) -> bool:
    if recorded == target_raw:
        return True
    if target_dt is None or not isinstance(recorded, str):
        return False
    try:
        return _as_utc(recorded) == target_dt
    except (TypeError, ValueError):
        return False


def _book_position_closed(connection: sqlite3.Connection, intent: Mapping) -> bool:
    if intent.get("source") != "fx_book" or intent.get("action") != "open":
        return False
    book_id, slot, created_at = intent.get("book_id"), intent.get("slot"), intent.get("created_at")
    if not (book_id and slot and created_at):
        return False
    try:
        created_dt = _as_utc(created_at)
    except (TypeError, ValueError):
        created_dt = None

    if _table_exists(connection, "fx_book_positions"):
        rows = connection.execute(
            "SELECT entry_time FROM fx_book_positions WHERE book_id = ? AND slot = ? AND closed = 1",
            (book_id, slot),
        ).fetchall()
        if any(_same_utc(row[0], created_at, created_dt) for row in rows):
            return True

    if _table_exists(connection, "fx_book_trades"):
        rows = connection.execute(
            "SELECT entry_time FROM fx_book_trades WHERE book_id = ? AND slot = ?",
            (book_id, slot),
        ).fetchall()
        if any(_same_utc(row[0], created_at, created_dt) for row in rows):
            return True

    return False


def _intent_is_authorized(connection: sqlite3.Connection, intent: Mapping, now_dt: datetime) -> bool:
    intent_id = int(intent["id"])
    if connection.execute("SELECT 1 FROM fx_demo_orders WHERE intent_id = ?", (intent_id,)).fetchone() is not None:
        return False
    if not _table_exists(connection, "fx_order_decisions"):
        return False
    decision = connection.execute(
        "SELECT decision FROM fx_order_decisions WHERE intent_id = ?", (intent_id,)
    ).fetchone()
    if decision is None or decision[0] != "would_send":
        return False
    expires_raw = intent.get("expires_at")
    if not expires_raw:
        return False
    try:
        if now_dt > _as_utc(expires_raw):
            return False
    except (TypeError, ValueError):
        return False
    return not _book_position_closed(connection, intent)


def _check_kill_switch_and_loss_cap(
    connection: sqlite3.Connection, account, config: Mapping, now_dt: datetime,
) -> str | None:
    """Return why new trades are blocked, tripping the kill switch when the daily loss cap is hit."""
    equity_start = _ensure_equity_start(connection, account, now_dt)
    kill_path = Path(config["kill_switch_path"])
    if kill_path.exists():
        return f"kill switch active: {kill_path}"

    current_equity = float(_field(account, "equity"))
    loss = Decimal(str(equity_start)) - Decimal(str(current_equity))
    cap = Decimal(str(float(config["daily_loss_cap"])))
    if loss >= cap:
        reason = (
            f"{now_dt.isoformat()} daily loss cap tripped: loss {loss} >= cap {cap} "
            f"(equity_start={equity_start:g}, current_equity={current_equity:g})"
        )
        kill_path.parent.mkdir(parents=True, exist_ok=True)
        kill_path.write_text(f"{reason}\n", encoding="utf-8")
        return reason
    return None


def _prepare_request(
    connection: sqlite3.Connection, mt5, intent: Mapping, config: Mapping,
) -> tuple[str | None, dict[str, object] | None, str, str]:
    instrument = intent["instrument"]
    symbol_map = config["symbol_map"]
    if instrument not in symbol_map:
        return None, None, "rejected_at_send", f"instrument {instrument} not in symbol_map"

    symbol = str(symbol_map[instrument])
    mt5.symbol_select(symbol, True)
    spec = mt5.symbol_info(symbol)
    if spec is None:
        return symbol, None, "rejected_at_send", f"symbol_info returned None for {symbol}"

    try:
        return symbol, build_request(mt5, intent, symbol, spec, config, connection), "", ""
    except RejectAtSendError as exc:
        return symbol, None, "rejected_at_send", str(exc)
    except NoMatchingPositionError as exc:
        return symbol, None, "failed", str(exc)


def _run_order_check(
    connection: sqlite3.Connection, mt5, intent_id: int, request: Mapping, now_iso: str,
) -> str | None:
    try:
        check = mt5.order_check(request)
    except Exception as exc:
        with connection:
            return _finalize_sending_row(connection, intent_id, "failed", now_iso, note=f"order_check exception: {exc}")

    check_retcode = _field(check, "retcode") if check is not None else None
    if check is None or check_retcode not in (0, mt5.TRADE_RETCODE_DONE):
        comment = _field(check, "comment") if check is not None else f"last_error={mt5.last_error()}"
        with connection:
            return _finalize_sending_row(
                connection,
                intent_id,
                "rejected_at_send",
                now_iso,
                retcode=int(check_retcode) if _is_int(check_retcode) else None,
                note=f"order_check failed ({check_retcode}): {comment}",
            )
    return None


def _resolve_fill_details(
    mt5, request: Mapping, result: object, action: str,
) -> tuple[float | None, float | None, tuple[int | None, int | None, int | None]]:
    order_id = _opt_ticket(_field(result, "order"))
    deal_id = _opt_ticket(_field(result, "deal"))
    pos_id = int(request["position"]) if action == "close" else (_opt_ticket(_field(result, "position")) or order_id)

    raw_price, raw_volume = _field(result, "price"), _field(result, "volume")
    fill_price = float(raw_price) if _is_positive(raw_price) else None
    volume = float(raw_volume) if _is_positive(raw_volume) else None

    if (fill_price is None or volume is None or pos_id is None) and deal_id is not None:
        deals = mt5.history_deals_get(ticket=deal_id) or ()
        if deals:
            deal = deals[0]
            if fill_price is None and _is_positive(_field(deal, "price")):
                fill_price = float(_field(deal, "price"))
            if volume is None and _is_positive(_field(deal, "volume")):
                volume = float(_field(deal, "volume"))
            if pos_id is None:
                pos_id = _opt_ticket(_field(deal, "position_id") or _field(deal, "position"))

    return fill_price, volume, (order_id, deal_id, pos_id)


def _keep_sending(connection: sqlite3.Connection, intent_id: int, now_iso: str, note: str) -> str:
    # The order may have filled even though no reply came back. Reconcile matches it later; never resend.
    with connection:
        connection.execute(
            "UPDATE fx_demo_orders SET updated_at = ?, note = ? WHERE intent_id = ? AND status = 'sending'",
            (now_iso, note, intent_id),
        )
    return "sending"


def _execute_order_send(
    connection: sqlite3.Connection, mt5, intent: Mapping, request: Mapping, symbol: str, now_iso: str,
) -> str:
    intent_id = int(intent["id"])
    try:
        result = mt5.order_send(request)
    except Exception as exc:
        return _keep_sending(connection, intent_id, now_iso, f"order_send exception, reply lost: {exc}")

    if result is None:
        return _keep_sending(connection, intent_id, now_iso, f"order_send returned None: {mt5.last_error()}")

    retcode, comment = _field(result, "retcode"), _field(result, "comment")
    if retcode in (mt5.TRADE_RETCODE_DONE, mt5.TRADE_RETCODE_DONE_PARTIAL):
        fill_price, filled_volume, tickets = _resolve_fill_details(mt5, request, result, intent["action"])
        if fill_price is None or filled_volume is None:
            missing = " and ".join(
                name for name, value in (("price", fill_price), ("volume", filled_volume)) if value is None
            )
            return _keep_sending(
                connection, intent_id, now_iso,
                f"order_send confirmed ({retcode}) but fill {missing} missing from MT5 result and deal history; "
                "left for reconcile, not resent",
            )
        with connection:
            _insert_fill_row(
                connection, intent_id, tickets, symbol, intent["side"], intent["action"],
                filled_volume, float(request["price"]), fill_price, intent.get("reference_price"),
                int(retcode), str(comment) if comment is not None else str(request["comment"]), now_iso,
            )
            return _finalize_sending_row(
                connection, intent_id, "filled", now_iso, retcode=int(retcode),
                note=str(comment) if comment is not None else "filled",
            )

    if retcode == mt5.TRADE_RETCODE_TIMEOUT:
        return _keep_sending(connection, intent_id, now_iso, f"order_send timed out, reply lost: {comment}")

    with connection:
        return _finalize_sending_row(
            connection, intent_id, "failed", now_iso,
            retcode=int(retcode) if _is_int(retcode) else None,
            note=f"order_send failed ({retcode}): {comment}",
        )


def send_one(
    connection: sqlite3.Connection,
    mt5,
    intent: Mapping,
    config: Mapping,
    now: datetime | str,
) -> str | None:
    now_dt = _as_utc(now)
    now_iso = now_dt.isoformat()
    intent_id = int(intent["id"])
    with connection:
        init_tables(connection)

    if not _intent_is_authorized(connection, intent, now_dt):
        return None

    try:
        account = _require_demo_account(mt5)
    except DemoAccountError as exc:
        _insert_order_row(connection, intent_id, "blocked", now_iso, note=str(exc))
        raise

    is_open = intent["action"] == "open"
    # Closes always go through: the kill switch and the loss cap only stop new trades.
    if is_open:
        block_reason = _check_kill_switch_and_loss_cap(connection, account, config, now_dt)
        if block_reason is not None:
            _insert_order_row(connection, intent_id, "blocked", now_iso, note=block_reason)
            return "blocked"

    symbol, request, prep_status, prep_note = _prepare_request(connection, mt5, intent, config)
    if request is None:
        _insert_order_row(connection, intent_id, prep_status, now_iso, symbol=symbol, note=prep_note)
        return prep_status

    _insert_order_row(connection, intent_id, "sending", now_iso, symbol=symbol, volume=float(request["volume"]))

    check_status = _run_order_check(connection, mt5, intent_id, request, now_iso)
    if check_status is not None:
        return check_status

    try:
        _require_demo_account(mt5)
    except DemoAccountError as exc:
        with connection:
            _finalize_sending_row(connection, intent_id, "blocked", now_iso, note=str(exc))
        raise

    kill_path = Path(config["kill_switch_path"])
    if is_open and kill_path.exists():
        with connection:
            return _finalize_sending_row(
                connection, intent_id, "blocked", now_iso, note=f"kill switch active: {kill_path}",
            )

    return _execute_order_send(connection, mt5, intent, request, symbol, now_iso)


def _load_intent(connection: sqlite3.Connection, intent_id: int) -> dict | None:
    if not _table_exists(connection, "fx_order_intents"):
        return None
    cursor = connection.execute("SELECT * FROM fx_order_intents WHERE id = ?", (intent_id,))
    row = cursor.fetchone()
    return None if row is None else dict(zip([col[0] for col in cursor.description], row))


def _match_order_trace(tag: str, row_symbol: object, deals, positions):
    matched_deal = next((d for d in deals if _field(d, "comment") == tag), None)
    if matched_deal is not None:
        return (
            _field(matched_deal, "symbol") or row_symbol,
            _field(matched_deal, "price"),
            _field(matched_deal, "volume"),
            (
                _opt_ticket(_field(matched_deal, "order")),
                _opt_ticket(_field(matched_deal, "ticket")),
                _opt_ticket(_field(matched_deal, "position_id") or _field(matched_deal, "position")),
            ),
            "reconciled from MT5 deal history",
        )
    matched_pos = next((p for p in positions if _field(p, "comment") == tag), None)
    if matched_pos is not None:
        pos_id = _opt_ticket(_field(matched_pos, "ticket"))
        return (
            _field(matched_pos, "symbol") or row_symbol,
            _field(matched_pos, "price_open"),
            _field(matched_pos, "volume"),
            (_opt_ticket(_field(matched_pos, "identifier")) or pos_id, None, pos_id),
            "reconciled from MT5 open position",
        )
    return None


def reconcile(
    connection: sqlite3.Connection,
    mt5,
    config: Mapping,
    now: datetime | str,
    server_utc_offset_hours: float,
) -> dict[str, int]:
    now_dt = _as_utc(now)
    now_iso = now_dt.isoformat()
    threshold = float(config["reconcile_after_seconds"])
    counts = {"filled": 0, "failed": 0}

    with connection:
        init_tables(connection)
    rows = connection.execute(
        "SELECT intent_id, created_at, symbol FROM fx_demo_orders WHERE status = 'sending' ORDER BY id ASC"
    ).fetchall()
    stale = [
        (int(intent_id), row_symbol)
        for intent_id, created_at, row_symbol in rows
        if (now_dt - _as_utc(created_at)).total_seconds() > threshold
    ]
    if not stale:
        return counts

    # Deal times are broker server time, so the search window is shifted by the server offset.
    server_now = now_dt + timedelta(hours=float(server_utc_offset_hours))
    deals = mt5.history_deals_get(server_now - timedelta(days=1), server_now) or ()
    positions = mt5.positions_get()
    if positions is None:
        # MT5 failed to list open positions; leave rows sending so the next run retries.
        return counts

    for intent_id, row_symbol in stale:
        tag = intent_comment(intent_id)
        trace = _match_order_trace(tag, row_symbol, deals, positions)
        if trace is None:
            with connection:
                _finalize_sending_row(
                    connection, intent_id, "failed", now_iso,
                    note="no trace of the order after a crash; not retried",
                )
            counts["failed"] += 1
            continue

        symbol, raw_price, raw_volume, tickets, note = trace
        if not (_is_positive(raw_price) and _is_positive(raw_volume) and isinstance(symbol, str) and symbol.strip()):
            with connection:
                _finalize_sending_row(
                    connection, intent_id, "failed", now_iso,
                    note="reconcile found order trace without valid fill price or volume; not retried",
                )
            counts["failed"] += 1
            continue

        intent = _load_intent(connection, intent_id)
        side = str(intent["side"]) if intent is not None else "unknown"
        action = str(intent["action"]) if intent is not None else "unknown"
        ref_price = intent.get("reference_price") if intent is not None else None
        with connection:
            _insert_fill_row(
                connection, intent_id, tickets, symbol.strip(), side, action,
                float(raw_volume), None, float(raw_price), ref_price,
                mt5.TRADE_RETCODE_DONE, tag, now_iso,
            )
            _finalize_sending_row(
                connection, intent_id, "filled", now_iso, retcode=mt5.TRADE_RETCODE_DONE, note=note,
            )
        counts["filled"] += 1

    return counts


def _qualifying_intents(connection: sqlite3.Connection, now_dt: datetime) -> list[dict]:
    if not _table_exists(connection, "fx_order_intents") or not _table_exists(connection, "fx_order_decisions"):
        return []
    cursor = connection.execute(
        """
        SELECT i.*
        FROM fx_order_intents AS i
        JOIN fx_order_decisions AS d ON d.intent_id = i.id
        LEFT JOIN fx_demo_orders AS o ON o.intent_id = i.id
        WHERE d.decision = 'would_send' AND o.intent_id IS NULL
        ORDER BY i.id ASC
        """
    )
    columns = [col[0] for col in cursor.description]
    intents = []
    for row in cursor.fetchall():
        intent = dict(zip(columns, row))
        if _intent_is_authorized(connection, intent, now_dt):
            intents.append(intent)
    intents.sort(key=lambda item: (0 if item["action"] == "close" else 1, _as_utc(item["created_at"]), int(item["id"])))
    return intents


def _run_once_validated(
    connection: sqlite3.Connection, config: Mapping, now: datetime | str, server_utc_offset_hours: float | None,
) -> dict[str, int]:
    now_dt = _as_utc(now)
    now_iso = now_dt.isoformat()
    with connection:
        init_tables(connection)

    mt5 = mt5_collector._mt5()
    counts = {status: 0 for status in _FINAL_STATUSES}
    with mt5_collector.ready_terminal(mt5):
        try:
            account = _require_demo_account(mt5)
        except DemoAccountError as exc:
            for pending in _qualifying_intents(connection, now_dt):
                _insert_order_row(connection, int(pending["id"]), "blocked", now_iso, note=str(exc))
            raise

        if server_utc_offset_hours is not None:
            reconciled = reconcile(connection, mt5, config, now_dt, server_utc_offset_hours)
            counts["filled"] += reconciled["filled"]
            counts["failed"] += reconciled["failed"]

        # Checked every run, so the cap trips even when there is nothing to send.
        _check_kill_switch_and_loss_cap(connection, account, config, now_dt)

        for intent in _qualifying_intents(connection, now_dt):
            if server_utc_offset_hours is None and intent["action"] == "open":
                continue
            status = send_one(connection, mt5, intent, config, now_dt)
            if status in counts:
                counts[status] += 1

    return counts


def run_once(
    connection: sqlite3.Connection, config: Mapping, now: datetime | str, server_utc_offset_hours: float | None,
) -> dict[str, int]:
    """Send approved demo intents; a mismatched clock (None) allows only closes."""
    validate_config(config)
    return _run_once_validated(connection, config, now, server_utc_offset_hours)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--mt5-config", type=Path, required=True)
    parser.add_argument("--db", type=Path)
    parser.add_argument("--now", metavar="ISO")
    args = parser.parse_args(argv)

    try:
        now = _as_utc(args.now) if args.now is not None else datetime.now(UTC)
    except ValueError as exc:
        print(f"Invalid --now: {exc}", file=sys.stderr)
        return 1

    try:
        config = json.loads(args.config.read_text(encoding="utf-8"))
        validate_config(config)
        mt5_config = mt5_collector.load_config(args.mt5_config)
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        print(f"Invalid config: {exc}", file=sys.stderr)
        return 1

    with closing(connect(args.db or default_database_path())) as connection:
        with connection:
            init_tables(connection)
        last_fill_id = int(
            connection.execute("SELECT COALESCE(MAX(id), 0) FROM fx_demo_fills").fetchone()[0]
        )
        try:
            offset = mt5_collector.server_offset_hours(mt5_config, now)
            counts = _run_once_validated(connection, config, now, offset)
        except (ImportError, RuntimeError) as exc:
            print(f"mt5_demo_sender failed: {exc}", file=sys.stderr)
            return 1

        fills = connection.execute(
            "SELECT symbol, side, volume, fill_price, slippage_bps FROM fx_demo_fills WHERE id > ? ORDER BY id ASC",
            (last_fill_id,),
        ).fetchall()

    for status in _FINAL_STATUSES:
        print(f"{status}: {counts[status]}")
    for symbol, side, volume, fill_price, slippage_bps in fills:
        slip = f"{float(slippage_bps):.2f} bps" if slippage_bps is not None else "n/a"
        print(f"fill {symbol} {side} volume={float(volume):g} fill_price={float(fill_price):g} slippage={slip}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
