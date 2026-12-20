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
_FINAL_STATUSES = ("filled", "failed", "rejected_at_send", "blocked")

_TABLES = (
    """
    CREATE TABLE IF NOT EXISTS fx_demo_equity_start (
        day TEXT PRIMARY KEY,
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


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _field(obj: object, name: str):
    if isinstance(obj, Mapping):
        return obj.get(name)
    return getattr(obj, name, None)


def _table_exists(connection: sqlite3.Connection, name: str) -> bool:
    row = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (name,),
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
    if not _is_number(config["daily_loss_cap"]) or config["daily_loss_cap"] <= 0:
        raise ValueError("config key daily_loss_cap must be a positive finite number")
    if not _is_number(config["reconcile_after_seconds"]) or config["reconcile_after_seconds"] <= 0:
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
    equity = _field(account, "equity")
    if not _is_number(equity):
        raise DemoAccountError(f"MT5 account_info() has missing or invalid equity: {equity!r}")
    day = trading_day(now_dt)
    with connection:
        init_tables(connection)
        connection.execute(
            """
            INSERT OR IGNORE INTO fx_demo_equity_start (day, equity, recorded_at)
            VALUES (?, ?, ?)
            """,
            (day, float(equity), now_dt.isoformat()),
        )
    row = connection.execute(
        "SELECT equity FROM fx_demo_equity_start WHERE day = ?",
        (day,),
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
        init_tables(connection)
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
) -> None:
    connection.execute(
        """
        UPDATE fx_demo_orders
        SET status = ?, updated_at = ?, retcode = ?, note = ?
        WHERE intent_id = ? AND status = 'sending'
        """,
        (status, now_iso, retcode, note, intent_id),
    )


def _compute_slippage_bps(fill_price: float, reference_price: object) -> float | None:
    if not _is_number(reference_price) or float(reference_price) <= 0:
        return None
    ref = float(reference_price)
    return abs(float(fill_price) - ref) / ref * 10_000.0


def _insert_fill_row(
    connection: sqlite3.Connection,
    *,
    intent_id: int,
    order_ticket: int | None,
    deal_ticket: int | None,
    position_ticket: int | None,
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
    slippage_bps = _compute_slippage_bps(fill_price, reference_price)
    connection.execute(
        """
        INSERT OR IGNORE INTO fx_demo_fills (
            intent_id, order_ticket, deal_ticket, position_ticket,
            symbol, side, action, volume, requested_price, fill_price,
            slippage_bps, retcode, comment, filled_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            intent_id,
            order_ticket,
            deal_ticket,
            position_ticket,
            symbol,
            side,
            action,
            float(volume),
            requested_price,
            float(fill_price),
            slippage_bps,
            int(retcode),
            comment,
            filled_at,
        ),
    )


def _round_and_validate_volume(raw_lots: object, spec: object, max_lots: float) -> float:
    if not _is_number(raw_lots) or float(raw_lots) <= 0:
        raise RejectAtSendError(f"invalid lots: {raw_lots!r}")

    lots_d = Decimal(str(float(raw_lots)))
    max_d = Decimal(str(float(max_lots)))
    if lots_d > max_d:
        raise RejectAtSendError(f"lots {float(raw_lots):g} exceeds max_lots_per_order {max_lots:g}")

    vol_min = _field(spec, "volume_min")
    vol_max = _field(spec, "volume_max")
    vol_step = _field(spec, "volume_step")
    if (
        not _is_number(vol_min) or float(vol_min) <= 0
        or not _is_number(vol_max) or float(vol_max) < float(vol_min)
        or not _is_number(vol_step) or float(vol_step) <= 0
    ):
        raise RejectAtSendError("symbol spec has missing or invalid volume bounds")

    step_d = Decimal(str(float(vol_step)))
    min_d = Decimal(str(float(vol_min)))
    sym_max_d = Decimal(str(float(vol_max)))
    steps = (lots_d / step_d).to_integral_value(rounding=ROUND_DOWN)
    rounded_d = steps * step_d

    if rounded_d < min_d:
        raise RejectAtSendError(
            f"rounded volume {float(rounded_d):g} is below volume_min {float(vol_min):g}"
        )
    if rounded_d > sym_max_d:
        raise RejectAtSendError(
            f"rounded volume {float(rounded_d):g} exceeds volume_max {float(vol_max):g}"
        )
    if rounded_d > max_d:
        raise RejectAtSendError(
            f"rounded volume {float(rounded_d):g} exceeds max_lots_per_order {max_lots:g}"
        )
    return float(rounded_d)


def _select_filling_mode(mt5, spec: object) -> int:
    filling_mode = _field(spec, "filling_mode")
    if not _is_int(filling_mode) or filling_mode <= 0:
        raise RejectAtSendError(f"unsupported filling_mode: {filling_mode!r}")

    fok_flag = getattr(mt5, "SYMBOL_FILLING_FOK", 1)
    ioc_flag = getattr(mt5, "SYMBOL_FILLING_IOC", 2)
    return_flag = getattr(mt5, "SYMBOL_FILLING_RETURN", 4)
    if filling_mode & fok_flag:
        return mt5.ORDER_FILLING_FOK
    if filling_mode & ioc_flag:
        return mt5.ORDER_FILLING_IOC
    if filling_mode & return_flag:
        return mt5.ORDER_FILLING_RETURN
    raise RejectAtSendError(f"unsupported filling_mode: {filling_mode!r}")


def _lookup_open_refs(connection: sqlite3.Connection | None, intent: Mapping) -> list[tuple[int, int | None]]:
    if connection is None or not _table_exists(connection, "fx_order_intents"):
        return []
    if _table_exists(connection, "fx_demo_fills"):
        rows = connection.execute(
            """
            SELECT i.id, f.position_ticket
            FROM fx_order_intents AS i
            LEFT JOIN fx_demo_fills AS f ON f.intent_id = i.id
            WHERE i.book_id = ? AND i.slot = ? AND i.action = 'open'
            ORDER BY CASE WHEN f.id IS NULL THEN 1 ELSE 0 END ASC, i.id DESC
            """,
            (intent["book_id"], intent["slot"]),
        ).fetchall()
        return [(int(row[0]), None if row[1] is None else int(row[1])) for row in rows]

    rows = connection.execute(
        """
        SELECT id FROM fx_order_intents
        WHERE book_id = ? AND slot = ? AND action = 'open'
        ORDER BY id DESC
        """,
        (intent["book_id"], intent["slot"]),
    ).fetchall()
    return [(int(row[0]), None) for row in rows]


def _find_matching_position(
    mt5,
    symbol: str,
    magic: int,
    open_refs: Sequence[tuple[int, int | None]],
):
    if not open_refs:
        return None
    positions = mt5.positions_get(symbol=symbol) or ()
    candidates = [pos for pos in positions if _field(pos, "magic") == magic]
    if not candidates:
        return None

    for open_id, ticket in open_refs:
        tag = intent_comment(open_id)
        for pos in candidates:
            pos_ticket = _field(pos, "ticket")
            pos_comment = _field(pos, "comment")
            if ticket is not None and pos_ticket == ticket and pos_comment == tag:
                return pos
        for pos in candidates:
            pos_ticket = _field(pos, "ticket")
            pos_comment = _field(pos, "comment")
            if (ticket is not None and pos_ticket == ticket) or pos_comment == tag:
                return pos
    return None


def _tick_price(mt5, symbol: str, order_type: int) -> float:
    tick = mt5.symbol_info_tick(symbol)
    if tick is None:
        raise RejectAtSendError(f"missing tick for {symbol}")
    price = _field(tick, "ask") if order_type == mt5.ORDER_TYPE_BUY else _field(tick, "bid")
    if not _is_number(price) or float(price) <= 0:
        raise RejectAtSendError(f"invalid tick price for {symbol}: {price!r}")
    return float(price)


def build_request(
    mt5,
    intent: Mapping,
    symbol: str,
    spec: object,
    config: Mapping,
    *,
    connection: sqlite3.Connection | None = None,
) -> dict[str, object]:
    action = intent["action"]
    side = intent["side"]
    if action not in ("open", "close"):
        raise RejectAtSendError(f"invalid action: {action!r}")
    if side not in ("long", "short"):
        raise RejectAtSendError(f"invalid side: {side!r}")

    max_lots = float(config["max_lots_per_order"])
    magic = int(config["magic"])
    deviation = int(config["deviation_points"])
    type_filling = _select_filling_mode(mt5, spec)
    comment = intent_comment(int(intent["id"]))

    if action == "open":
        volume = _round_and_validate_volume(intent["lots"], spec, max_lots)
        order_type = mt5.ORDER_TYPE_BUY if side == "long" else mt5.ORDER_TYPE_SELL
        price = _tick_price(mt5, symbol, order_type)
        request: dict[str, object] = {
            "action": mt5.TRADE_ACTION_DEAL,
            "symbol": symbol,
            "volume": volume,
            "type": order_type,
            "price": price,
            "deviation": deviation,
            "magic": magic,
            "comment": comment,
            "type_time": mt5.ORDER_TIME_GTC,
            "type_filling": type_filling,
        }
        if intent.get("stop_price") is not None:
            request["sl"] = float(intent["stop_price"])
        if intent.get("target_price") is not None:
            request["tp"] = float(intent["target_price"])
        return request

    _round_and_validate_volume(intent["lots"], spec, max_lots)
    open_refs = _lookup_open_refs(connection, intent)
    position = _find_matching_position(mt5, symbol, magic, open_refs)
    if position is None:
        raise NoMatchingPositionError("no matching demo position")

    pos_volume = _round_and_validate_volume(_field(position, "volume"), spec, max_lots)
    order_type = mt5.ORDER_TYPE_SELL if side == "long" else mt5.ORDER_TYPE_BUY
    price = _tick_price(mt5, symbol, order_type)
    return {
        "action": mt5.TRADE_ACTION_DEAL,
        "symbol": symbol,
        "volume": pos_volume,
        "type": order_type,
        "position": int(_field(position, "ticket")),
        "price": price,
        "deviation": deviation,
        "magic": magic,
        "comment": comment,
        "type_time": mt5.ORDER_TIME_GTC,
        "type_filling": type_filling,
    }


def _intent_is_authorized(connection: sqlite3.Connection, intent: Mapping, now_dt: datetime) -> bool:
    intent_id = int(intent["id"])
    if _table_exists(connection, "fx_demo_orders"):
        existing = connection.execute(
            "SELECT 1 FROM fx_demo_orders WHERE intent_id = ?",
            (intent_id,),
        ).fetchone()
        if existing is not None:
            return False

    if not _table_exists(connection, "fx_order_decisions"):
        return False
    decision = connection.execute(
        "SELECT decision FROM fx_order_decisions WHERE intent_id = ?",
        (intent_id,),
    ).fetchone()
    if decision is None or decision[0] != "would_send":
        return False

    expires_raw = intent.get("expires_at")
    if not expires_raw:
        return False
    try:
        expires_dt = _as_utc(expires_raw)
    except (TypeError, ValueError):
        return False
    return now_dt <= expires_dt


def _order_exists(connection: sqlite3.Connection, intent_id: int) -> bool:
    if not _table_exists(connection, "fx_demo_orders"):
        return False
    row = connection.execute(
        "SELECT 1 FROM fx_demo_orders WHERE intent_id = ?",
        (intent_id,),
    ).fetchone()
    return row is not None


def _resolve_fill_details(mt5, request: Mapping, result: object, action: str) -> tuple[float, float, int | None, int | None, int | None]:
    order_ticket = _field(result, "order")
    deal_ticket = _field(result, "deal")
    position_ticket = _field(result, "position")

    order_id = int(order_ticket) if _is_int(order_ticket) and order_ticket > 0 else None
    deal_id = int(deal_ticket) if _is_int(deal_ticket) and deal_ticket > 0 else None
    pos_id = int(position_ticket) if _is_int(position_ticket) and position_ticket > 0 else None

    if action == "close":
        pos_id = int(request["position"])
    elif pos_id is None and order_id is not None:
        pos_id = order_id

    raw_price = _field(result, "price")
    fill_price = float(raw_price) if _is_number(raw_price) and float(raw_price) > 0 else None

    if (fill_price is None or pos_id is None) and deal_id is not None:
        deals = mt5.history_deals_get(ticket=deal_id) or ()
        if deals:
            deal = deals[0]
            if fill_price is None:
                deal_price = _field(deal, "price")
                if _is_number(deal_price) and float(deal_price) > 0:
                    fill_price = float(deal_price)
            if pos_id is None:
                deal_pos = _field(deal, "position_id") or _field(deal, "position")
                if _is_int(deal_pos) and deal_pos > 0:
                    pos_id = int(deal_pos)

    if fill_price is None:
        fill_price = float(request["price"])

    raw_volume = _field(result, "volume")
    volume = float(raw_volume) if _is_number(raw_volume) and float(raw_volume) > 0 else float(request["volume"])
    return fill_price, volume, order_id, deal_id, pos_id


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

    # Rule 1: demo account check immediately before every send.
    try:
        account = _require_demo_account(mt5)
    except DemoAccountError as exc:
        if not _order_exists(connection, intent_id):
            _insert_order_row(connection, intent_id, "blocked", now_iso, note=str(exc))
        raise

    # Rule 4 & 7: only dry-run approved, unexpired, unattempted intents may be sent.
    if not _intent_is_authorized(connection, intent, now_dt):
        return None

    # Rule 2: kill switch must not exist.
    kill_path = Path(config["kill_switch_path"])
    if kill_path.exists():
        _insert_order_row(
            connection, intent_id, "blocked", now_iso, note=f"kill switch active: {kill_path}",
        )
        return "blocked"

    # Rule 3: daily loss cap against start-of-day equity.
    equity_start = _ensure_equity_start(connection, account, now_dt)
    current_equity = float(_field(account, "equity"))
    loss = Decimal(str(equity_start)) - Decimal(str(current_equity))
    cap = Decimal(str(float(config["daily_loss_cap"])))
    if loss >= cap:
        reason = (
            f"{now_iso} daily loss cap tripped: loss {loss} >= cap {cap} "
            f"(equity_start={equity_start:g}, current_equity={current_equity:g})"
        )
        kill_path.parent.mkdir(parents=True, exist_ok=True)
        kill_path.write_text(f"{reason}\n", encoding="utf-8")
        _insert_order_row(connection, intent_id, "blocked", now_iso, note=reason)
        return "blocked"

    # Rule 6: symbol mapping and send-time caps.
    instrument = intent["instrument"]
    symbol_map = config["symbol_map"]
    if instrument not in symbol_map:
        _insert_order_row(
            connection,
            intent_id,
            "rejected_at_send",
            now_iso,
            note=f"instrument {instrument} not in symbol_map",
        )
        return "rejected_at_send"

    symbol = str(symbol_map[instrument])
    mt5.symbol_select(symbol, True)
    spec = mt5.symbol_info(symbol)
    if spec is None:
        _insert_order_row(
            connection,
            intent_id,
            "rejected_at_send",
            now_iso,
            symbol=symbol,
            note=f"symbol_info returned None for {symbol}",
        )
        return "rejected_at_send"

    try:
        request = build_request(mt5, intent, symbol, spec, config, connection=connection)
    except RejectAtSendError as exc:
        _insert_order_row(
            connection,
            intent_id,
            "rejected_at_send",
            now_iso,
            symbol=symbol,
            note=str(exc),
        )
        return "rejected_at_send"
    except NoMatchingPositionError as exc:
        _insert_order_row(
            connection,
            intent_id,
            "failed",
            now_iso,
            symbol=symbol,
            note=str(exc),
        )
        return "failed"

    volume = float(request["volume"])
    _insert_order_row(connection, intent_id, "sending", now_iso, symbol=symbol, volume=volume)

    try:
        check = mt5.order_check(request)
    except Exception as exc:
        with connection:
            _finalize_sending_row(
                connection, intent_id, "failed", now_iso, note=f"order_check exception: {exc}",
            )
        return "failed"

    check_retcode = _field(check, "retcode") if check is not None else None
    if check is None or check_retcode not in (0, mt5.TRADE_RETCODE_DONE):
        comment = _field(check, "comment") if check is not None else f"last_error={mt5.last_error()}"
        with connection:
            _finalize_sending_row(
                connection,
                intent_id,
                "rejected_at_send",
                now_iso,
                retcode=int(check_retcode) if _is_int(check_retcode) else None,
                note=f"order_check failed ({check_retcode}): {comment}",
            )
        return "rejected_at_send"

    try:
        result = mt5.order_send(request)
    except Exception as exc:
        with connection:
            _finalize_sending_row(
                connection, intent_id, "failed", now_iso, note=f"order_send exception: {exc}",
            )
        return "failed"

    if result is None:
        with connection:
            _finalize_sending_row(
                connection,
                intent_id,
                "failed",
                now_iso,
                note=f"order_send returned None: {mt5.last_error()}",
            )
        return "failed"

    retcode = _field(result, "retcode")
    comment = _field(result, "comment")
    if retcode in (mt5.TRADE_RETCODE_DONE, mt5.TRADE_RETCODE_DONE_PARTIAL):
        fill_price, filled_volume, order_id, deal_id, pos_id = _resolve_fill_details(
            mt5, request, result, intent["action"],
        )
        with connection:
            _insert_fill_row(
                connection,
                intent_id=intent_id,
                order_ticket=order_id,
                deal_ticket=deal_id,
                position_ticket=pos_id,
                symbol=symbol,
                side=intent["side"],
                action=intent["action"],
                volume=filled_volume,
                requested_price=float(request["price"]),
                fill_price=fill_price,
                reference_price=intent.get("reference_price"),
                retcode=int(retcode),
                comment=str(comment) if comment is not None else str(request["comment"]),
                filled_at=now_iso,
            )
            _finalize_sending_row(
                connection,
                intent_id,
                "filled",
                now_iso,
                retcode=int(retcode),
                note=str(comment) if comment is not None else "filled",
            )
        return "filled"

    with connection:
        _finalize_sending_row(
            connection,
            intent_id,
            "failed",
            now_iso,
            retcode=int(retcode) if _is_int(retcode) else None,
            note=f"order_send failed ({retcode}): {comment}",
        )
    return "failed"


def _load_intent(connection: sqlite3.Connection, intent_id: int) -> dict | None:
    if not _table_exists(connection, "fx_order_intents"):
        return None
    cursor = connection.execute(
        "SELECT * FROM fx_order_intents WHERE id = ?",
        (intent_id,),
    )
    row = cursor.fetchone()
    if row is None:
        return None
    columns = [col[0] for col in cursor.description]
    return dict(zip(columns, row))


def reconcile(
    connection: sqlite3.Connection,
    mt5,
    config: Mapping,
    now: datetime | str,
) -> dict[str, int]:
    now_dt = _as_utc(now)
    now_iso = now_dt.isoformat()
    threshold = float(config["reconcile_after_seconds"])
    counts = {"filled": 0, "failed": 0}

    init_tables(connection)
    rows = connection.execute(
        """
        SELECT intent_id, created_at, symbol, volume
        FROM fx_demo_orders
        WHERE status = 'sending'
        ORDER BY id ASC
        """
    ).fetchall()
    stale = [
        (int(intent_id), created_at, symbol, volume)
        for intent_id, created_at, symbol, volume in rows
        if (now_dt - _as_utc(created_at)).total_seconds() > threshold
    ]
    if not stale:
        return counts

    deals = mt5.history_deals_get(now_dt - timedelta(days=1), now_dt) or ()
    positions = mt5.positions_get() or ()

    for intent_id, _, row_symbol, row_volume in stale:
        tag = intent_comment(intent_id)
        intent = _load_intent(connection, intent_id)
        side = str(intent["side"]) if intent is not None else "unknown"
        action = str(intent["action"]) if intent is not None else "unknown"
        ref_price = intent.get("reference_price") if intent is not None else None

        matched_deal = next((d for d in deals if _field(d, "comment") == tag), None)
        if matched_deal is not None:
            fill_price = float(_field(matched_deal, "price"))
            deal_vol = _field(matched_deal, "volume")
            volume = float(deal_vol) if _is_number(deal_vol) else float(row_volume or 0.0)
            symbol = str(_field(matched_deal, "symbol") or row_symbol or "")
            order_id = _field(matched_deal, "order")
            deal_id = _field(matched_deal, "ticket")
            pos_id = _field(matched_deal, "position_id") or _field(matched_deal, "position")
            with connection:
                _insert_fill_row(
                    connection,
                    intent_id=intent_id,
                    order_ticket=int(order_id) if _is_int(order_id) else None,
                    deal_ticket=int(deal_id) if _is_int(deal_id) else None,
                    position_ticket=int(pos_id) if _is_int(pos_id) else None,
                    symbol=symbol,
                    side=side,
                    action=action,
                    volume=volume,
                    requested_price=None,
                    fill_price=fill_price,
                    reference_price=ref_price,
                    retcode=mt5.TRADE_RETCODE_DONE,
                    comment=tag,
                    filled_at=now_iso,
                )
                _finalize_sending_row(
                    connection,
                    intent_id,
                    "filled",
                    now_iso,
                    retcode=mt5.TRADE_RETCODE_DONE,
                    note="reconciled from MT5 deal history",
                )
            counts["filled"] += 1
            continue

        matched_pos = next((p for p in positions if _field(p, "comment") == tag), None)
        if matched_pos is not None:
            fill_price = float(_field(matched_pos, "price_open"))
            pos_vol = _field(matched_pos, "volume")
            volume = float(pos_vol) if _is_number(pos_vol) else float(row_volume or 0.0)
            symbol = str(_field(matched_pos, "symbol") or row_symbol or "")
            pos_id = _field(matched_pos, "ticket")
            order_id = _field(matched_pos, "identifier") or pos_id
            with connection:
                _insert_fill_row(
                    connection,
                    intent_id=intent_id,
                    order_ticket=int(order_id) if _is_int(order_id) else None,
                    deal_ticket=None,
                    position_ticket=int(pos_id) if _is_int(pos_id) else None,
                    symbol=symbol,
                    side=side,
                    action=action,
                    volume=volume,
                    requested_price=None,
                    fill_price=fill_price,
                    reference_price=ref_price,
                    retcode=mt5.TRADE_RETCODE_DONE,
                    comment=tag,
                    filled_at=now_iso,
                )
                _finalize_sending_row(
                    connection,
                    intent_id,
                    "filled",
                    now_iso,
                    retcode=mt5.TRADE_RETCODE_DONE,
                    note="reconciled from MT5 open position",
                )
            counts["filled"] += 1
            continue

        with connection:
            _finalize_sending_row(
                connection,
                intent_id,
                "failed",
                now_iso,
                note="no trace of the order after a crash; not retried",
            )
        counts["failed"] += 1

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
        expires_raw = intent.get("expires_at")
        if not expires_raw:
            continue
        try:
            if now_dt > _as_utc(expires_raw):
                continue
        except (TypeError, ValueError):
            continue
        intents.append(intent)
    intents.sort(
        key=lambda item: (
            0 if item["action"] == "close" else 1,
            _as_utc(item["created_at"]),
            int(item["id"]),
        )
    )
    return intents


def run_once(
    connection: sqlite3.Connection,
    config: Mapping,
    now: datetime | str,
) -> dict[str, int]:
    validate_config(config)
    now_dt = _as_utc(now)
    now_iso = now_dt.isoformat()
    with connection:
        init_tables(connection)

    mt5 = mt5_collector._mt5()
    if not mt5.initialize():
        raise RuntimeError(f"MT5 initialize failed: {mt5.last_error()}")

    counts = {status: 0 for status in _FINAL_STATUSES}
    try:
        try:
            account = _require_demo_account(mt5)
        except DemoAccountError as exc:
            for pending in _qualifying_intents(connection, now_dt):
                _insert_order_row(connection, int(pending["id"]), "blocked", now_iso, note=str(exc))
            raise

        reconciled = reconcile(connection, mt5, config, now_dt)
        counts["filled"] += reconciled["filled"]
        counts["failed"] += reconciled["failed"]

        _ensure_equity_start(connection, account, now_dt)

        for intent in _qualifying_intents(connection, now_dt):
            status = send_one(connection, mt5, intent, config, now_dt)
            if status in counts:
                counts[status] += 1
    finally:
        mt5.shutdown()

    return counts


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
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
            counts = run_once(connection, config, now)
        except (ImportError, RuntimeError) as exc:
            print(f"mt5_demo_sender failed: {exc}", file=sys.stderr)
            return 1

        fills = connection.execute(
            """
            SELECT symbol, side, volume, fill_price, slippage_bps
            FROM fx_demo_fills
            WHERE id > ?
            ORDER BY id ASC
            """,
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
