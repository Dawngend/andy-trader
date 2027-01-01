"""Persistent paper-only FX margin book runner."""

import argparse
from collections import Counter
from collections.abc import Mapping
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
import json
from math import isfinite, sqrt
from pathlib import Path
import sys

from andy_trader import fx_backtest, fx_calendar, fx_gate, market_calendar
from andy_trader.fx_account import MarginAccount, Position
from andy_trader.fx_sizing import lots_for_flat_margin, lots_for_risk, spec_from_registry
from andy_trader.instruments import get_instrument, list_instruments
from andy_trader.store import connect, default_database_path


_VALID_IMPACTS = ("low", "medium", "high")
_MAX_STALE_DAYS = 5
_MT5_DEMO_VENUE = "mt5_demo"
# Standard FX triple-swap rollover falls on Wednesday (Python weekday 2) for the weekend.
_TRIPLE_SWAP_WEEKDAY = 2
_SPREAD_NOTE = (
    "Fills use an assumed half-spread built around daily mid prices "
    "because ECB daily closes have no bid or ask."
)

_TABLES = (
    """
    CREATE TABLE IF NOT EXISTS fx_book_state (
        book_id TEXT PRIMARY KEY,
        account_currency TEXT NOT NULL,
        balance REAL NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS fx_book_positions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        book_id TEXT NOT NULL,
        slot TEXT NOT NULL,
        instrument TEXT NOT NULL,
        label TEXT NOT NULL,
        side TEXT NOT NULL,
        lots REAL NOT NULL,
        entry_price REAL NOT NULL,
        entry_time TEXT NOT NULL,
        leverage REAL NOT NULL,
        margin REAL NOT NULL,
        stop_price REAL,
        target_price REAL,
        contract_size REAL NOT NULL,
        pip_size REAL NOT NULL,
        base_to_account_rate_at_entry REAL NOT NULL,
        accrued_swap REAL NOT NULL DEFAULT 0.0,
        swap_charged_through TEXT NOT NULL,
        closed INTEGER NOT NULL DEFAULT 0
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS fx_book_trades (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        book_id TEXT NOT NULL,
        slot TEXT NOT NULL,
        instrument TEXT NOT NULL,
        label TEXT NOT NULL,
        side TEXT NOT NULL,
        lots REAL NOT NULL,
        entry_price REAL NOT NULL,
        entry_time TEXT NOT NULL,
        exit_price REAL NOT NULL,
        exit_time TEXT NOT NULL,
        exit_reason TEXT NOT NULL,
        gross_pnl REAL NOT NULL,
        swap REAL NOT NULL,
        net_pnl REAL NOT NULL,
        assumed_half_spread_bps REAL NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS fx_book_equity (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        book_id TEXT NOT NULL,
        as_of TEXT NOT NULL,
        balance REAL NOT NULL,
        equity REAL NOT NULL,
        used_margin REAL NOT NULL,
        margin_level REAL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS fx_book_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        book_id TEXT NOT NULL,
        as_of TEXT NOT NULL,
        slot TEXT,
        action TEXT NOT NULL,
        reason TEXT NOT NULL
    )
    """,
)


def init_tables(connection) -> None:
    for sql in _TABLES:
        connection.execute(sql)


def _utc(when: datetime) -> datetime:
    return when.replace(tzinfo=UTC) if when.tzinfo is None else when.astimezone(UTC)


def _is_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and isfinite(value)


def _require_key(mapping, key, prefix=""):
    name = f"{prefix}{key}"
    if key not in mapping or mapping[key] is None:
        raise ValueError(f"missing required config key: {name}")
    return mapping[key]


def _require_number(mapping, key, *, positive=False, nonnegative=False, prefix=""):
    name = f"{prefix}{key}"
    value = _require_key(mapping, key, prefix)
    if not _is_number(value):
        raise ValueError(f"config key {name} must be a finite number")
    if positive and value <= 0:
        raise ValueError(f"config key {name} must be positive")
    if nonnegative and value < 0:
        raise ValueError(f"config key {name} must be nonnegative")
    return float(value)


def _validate_book(book, seen_ids):
    if not isinstance(book, Mapping):
        raise ValueError("each entry in books must be a mapping")
    book_id = _require_key(book, "id", "books[].")
    if not isinstance(book_id, str) or not book_id.strip():
        raise ValueError("books[].id must be a non-empty string")
    if book_id in seen_ids:
        raise ValueError(f"duplicate book id: {book_id}")
    seen_ids.add(book_id)
    prefix = f"books[{book_id}]."
    mode = _require_key(book, "mode", prefix)
    if mode not in ("flat", "shared"):
        raise ValueError(f"{prefix}mode must be 'flat' or 'shared'")
    _require_number(book, "leverage", positive=True, prefix=prefix)
    if mode == "flat":
        _require_number(book, "margin_budget_per_slot", positive=True, prefix=prefix)
    else:
        _require_number(book, "risk_fraction", positive=True, prefix=prefix)
        _require_number(book, "stop_vol_multiple", positive=True, prefix=prefix)
        _require_number(book, "target_vol_multiple", positive=True, prefix=prefix)


def validate_config(config, *, require_gate=False) -> None:
    if not isinstance(config, Mapping):
        raise ValueError("config must be a mapping")
    currency = _require_key(config, "account_currency")
    if not isinstance(currency, str) or not currency.strip():
        raise ValueError("account_currency must be a non-empty string")
    _require_number(config, "starting_equity", positive=True)
    _require_number(config, "stop_out_fraction", nonnegative=True)

    for map_key in ("assumed_half_spread_bps", "swap_bps_per_day", "quote_to_account_rate"):
        mapping = _require_key(config, map_key)
        if not isinstance(mapping, Mapping):
            raise ValueError(f"config key {map_key} must be a mapping")

    for inst, half in config["assumed_half_spread_bps"].items():
        if not _is_number(half) or half < 0:
            raise ValueError(f"assumed_half_spread_bps[{inst}] must be nonnegative and finite")

    for inst, rates in config["swap_bps_per_day"].items():
        if not isinstance(rates, Mapping):
            raise ValueError(f"swap_bps_per_day[{inst}] must be a mapping")
        for side in ("long", "short"):
            if side not in rates or not _is_number(rates[side]):
                raise ValueError(f"swap_bps_per_day[{inst}].{side} must be a finite number")

    for inst, rate in config["quote_to_account_rate"].items():
        if rate != "inverse_close" and not (_is_number(rate) and rate > 0):
            raise ValueError(f"quote_to_account_rate[{inst}] must be positive or 'inverse_close'")

    _require_number(config, "blackout_minutes_before", nonnegative=True)
    _require_number(config, "blackout_minutes_after", nonnegative=True)
    impact = _require_key(config, "blackout_min_impact")
    if not isinstance(impact, str) or impact.lower() not in _VALID_IMPACTS:
        raise ValueError(f"blackout_min_impact must be one of {_VALID_IMPACTS}")
    _require_number(config, "exposure_cap_units", nonnegative=True)

    books = _require_key(config, "books")
    if not isinstance(books, (list, tuple)) or not books:
        raise ValueError("config key books must be a non-empty list")
    seen_ids = set()
    for book in books:
        _validate_book(book, seen_ids)

    if require_gate:
        gate = _require_key(config, "gate")
        if not isinstance(gate, Mapping):
            raise ValueError("config key gate must be a mapping")
        _require_number(gate, "round_trip_cost_bps", nonnegative=True, prefix="gate.")
        _require_number(gate, "min_effective_days", positive=True, prefix="gate.")
        _require_number(gate, "recent_days", positive=True, prefix="gate.")
        null_labels = _require_key(gate, "null_labels", "gate.")
        if not isinstance(null_labels, (list, tuple)):
            raise ValueError("config key gate.null_labels must be a list")
        if "labels" in gate and gate["labels"] is not None and not isinstance(gate["labels"], (list, tuple)):
            raise ValueError("config key gate.labels must be a list")


def _table_exists(connection, name: str) -> bool:
    row = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (name,),
    ).fetchone()
    return row is not None


def _load_book(connection, book_id: str, config: Mapping):
    init_tables(connection)
    state = connection.execute(
        "SELECT account_currency, balance FROM fx_book_state WHERE book_id = ?",
        (book_id,),
    ).fetchone()
    if state is None:
        currency = config["account_currency"]
        balance = float(config["starting_equity"])
    else:
        currency, balance = str(state[0]), float(state[1])
        if currency != config["account_currency"]:
            raise ValueError(
                f"book {book_id} currency {currency} does not match config {config['account_currency']}"
            )
    account = MarginAccount(currency, balance, float(config["stop_out_fraction"]))
    rows = connection.execute(
        """
        SELECT id, slot, instrument, label, side, lots, entry_price, entry_time,
               leverage, margin, stop_price, target_price, contract_size, pip_size,
               base_to_account_rate_at_entry, accrued_swap, swap_charged_through
        FROM fx_book_positions
        WHERE book_id = ? AND closed = 0
        ORDER BY id
        """,
        (book_id,),
    ).fetchall()
    meta = {}
    for index, row in enumerate(rows, start=1):
        (
            db_id, slot, instrument, label, side, lots, entry_price, entry_time,
            leverage, margin, stop_price, target_price, contract_size, pip_size,
            b2a, accrued_swap, charged_through,
        ) = row
        charged_dt = _utc(datetime.fromisoformat(charged_through))
        position = Position(
            id=index,
            instrument=instrument,
            side=side,
            lots=float(lots),
            entry_price=float(entry_price),
            entry_time=_utc(datetime.fromisoformat(entry_time)),
            leverage=float(leverage),
            margin=float(margin),
            stop_price=None if stop_price is None else float(stop_price),
            target_price=None if target_price is None else float(target_price),
            contract_size=float(contract_size),
            pip_size=float(pip_size),
            base_to_account_rate_at_entry=float(b2a),
            charged_through=charged_dt,
            accrued_swap=float(accrued_swap),
        )
        account.positions.append(position)
        meta[index] = {
            "db_id": int(db_id),
            "slot": slot,
            "label": label,
            "saved_swap": float(accrued_swap),
            "saved_charged_through": charged_dt,
        }
    return account, meta


def load_account(connection, book_id: str, config: Mapping) -> MarginAccount:
    account, _ = _load_book(connection, book_id, config)
    return account


def _insert_position(connection, book_id: str, slot: str, label: str, pos: Position, closed: int) -> int:
    cursor = connection.execute(
        """
        INSERT INTO fx_book_positions (
            book_id, slot, instrument, label, side, lots, entry_price, entry_time,
            leverage, margin, stop_price, target_price, contract_size, pip_size,
            base_to_account_rate_at_entry, accrued_swap, swap_charged_through, closed
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            book_id, slot, pos.instrument, label, pos.side, pos.lots, pos.entry_price,
            pos.entry_time.isoformat(), pos.leverage, pos.margin, pos.stop_price,
            pos.target_price, pos.contract_size, pos.pip_size,
            pos.base_to_account_rate_at_entry, pos.accrued_swap,
            pos.charged_through.isoformat(), closed,
        ),
    )
    return int(cursor.lastrowid)


def save_account(connection, book_id: str, account: MarginAccount, now: datetime, *, meta, spreads) -> None:
    as_of = _utc(now).isoformat()
    connection.execute(
        """
        INSERT INTO fx_book_state (book_id, account_currency, balance, updated_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(book_id) DO UPDATE SET
            balance = excluded.balance,
            updated_at = excluded.updated_at
        """,
        (book_id, account.currency, account.balance, as_of),
    )
    for pos in account.positions:
        info = meta[pos.id]
        if info["db_id"] is None:
            info["db_id"] = _insert_position(connection, book_id, info["slot"], info["label"], pos, 0)
        elif pos.accrued_swap != info["saved_swap"] or pos.charged_through != info["saved_charged_through"]:
            connection.execute(
                """
                UPDATE fx_book_positions
                SET accrued_swap = ?, swap_charged_through = ?
                WHERE id = ?
                """,
                (pos.accrued_swap, pos.charged_through.isoformat(), info["db_id"]),
            )
    for trade in account.trades:
        pos = trade.position
        info = meta[pos.id]
        if info["db_id"] is None:
            info["db_id"] = _insert_position(connection, book_id, info["slot"], info["label"], pos, 1)
        else:
            connection.execute(
                """
                UPDATE fx_book_positions
                SET accrued_swap = ?, swap_charged_through = ?, closed = 1
                WHERE id = ?
                """,
                (pos.accrued_swap, pos.charged_through.isoformat(), info["db_id"]),
            )
        connection.execute(
            """
            INSERT INTO fx_book_trades (
                book_id, slot, instrument, label, side, lots, entry_price, entry_time,
                exit_price, exit_time, exit_reason, gross_pnl, swap, net_pnl,
                assumed_half_spread_bps
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                book_id, info["slot"], pos.instrument, info["label"], pos.side, pos.lots,
                pos.entry_price, pos.entry_time.isoformat(), trade.exit_price,
                trade.exit_time.isoformat(), trade.exit_reason, trade.gross_pnl,
                trade.swap, trade.net_pnl, float(spreads[pos.instrument]),
            ),
        )


def _latest_trading_day(now: datetime) -> date:
    day = _utc(now).date()
    while day.weekday() >= 5:
        day -= timedelta(days=1)
    return day


def default_calendar_check(instrument: str, now: datetime, latest_close_date: date) -> bool:
    info = get_instrument(instrument)
    if market_calendar.is_open(info.calendar_id, _utc(now)):
        return True
    return latest_close_date >= _latest_trading_day(now)


class _Refusal(Exception):
    def __init__(self, action: str, reason: str):
        super().__init__(reason)
        self.action = action
        self.reason = reason


def _conversion_rates(instrument: str, close: float, account_currency: str, config: Mapping) -> tuple[float, float]:
    try:
        info = get_instrument(instrument)
    except KeyError as exc:
        raise ValueError(str(exc)) from exc
    raw = config["quote_to_account_rate"].get(instrument)
    if raw is None:
        raise ValueError(f"missing quote_to_account_rate for {instrument}")
    if raw == "inverse_close":
        if info.base_currency != account_currency or info.quote_currency == account_currency:
            raise ValueError(f"cannot use inverse_close for {instrument} in {account_currency} account")
        return 1.0 / close, 1.0
    q2a = float(raw)
    b2a = 1.0 if info.base_currency == account_currency else close * q2a
    return q2a, b2a


def _build_quote(instrument: str, close: float, config: Mapping) -> tuple[tuple[float, float, float], float, float]:
    if instrument not in config["assumed_half_spread_bps"]:
        raise ValueError(f"missing assumed_half_spread_bps for {instrument}")
    q2a, b2a = _conversion_rates(instrument, close, config["account_currency"], config)
    half = float(config["assumed_half_spread_bps"][instrument])
    bid = close * (1.0 - half / 10_000)
    ask = close * (1.0 + half / 10_000)
    return (bid, ask, q2a), half, b2a


def _load_quotes(connection, instruments, config: Mapping):
    latest = {}
    skipped = {}
    for instrument in instruments:
        dates, closes = fx_backtest.load_daily_closes(connection, instrument)
        if not dates:
            skipped[instrument] = f"missing daily close for {instrument}"
        elif not isfinite(closes[-1]) or closes[-1] <= 0:
            skipped[instrument] = f"invalid daily close for {instrument}"
        else:
            latest[instrument] = (dates[-1], float(closes[-1]))

    newest_date = max((day for day, _ in latest.values()), default=None)
    quotes = {}
    market = {}
    last_quotes = {}
    for instrument, (close_date, close) in latest.items():
        is_stale = newest_date is not None and (newest_date - close_date).days > _MAX_STALE_DAYS
        try:
            quote, half, b2a = _build_quote(instrument, close, config)
        except ValueError as exc:
            skipped[instrument] = str(exc)
            continue
        if is_stale:
            skipped[instrument] = (
                f"stale daily close {close_date.isoformat()} is more than "
                f"{_MAX_STALE_DAYS} calendar days behind {newest_date.isoformat()}"
            )
            last_quotes[instrument] = quote
            continue
        quotes[instrument] = quote
        market[instrument] = (close_date, close, half, quote[2], b2a)
    return quotes, market, skipped, last_quotes


def _latest_signal(connection, label: str, instrument: str) -> int | None:
    if not _table_exists(connection, "fx_signals"):
        return None
    row = connection.execute(
        """
        SELECT position FROM fx_signals
        WHERE label = ? AND instrument = ?
        ORDER BY close_date DESC, id DESC
        LIMIT 1
        """,
        (label, instrument),
    ).fetchone()
    return None if row is None else int(row[0])


def _latest_ewma_variance(connection, instrument: str) -> float | None:
    if not _table_exists(connection, "continuous_predictions"):
        return None
    row = connection.execute(
        """
        SELECT predicted_value FROM continuous_predictions
        WHERE instrument = ? AND predictor = 'ewma(0.97)' AND target_type = 'volatility'
        ORDER BY COALESCE(json_extract(features_json, '$.last_close_date'), '') DESC,
                 created_at DESC, id DESC
        LIMIT 1
        """,
        (instrument,),
    ).fetchone()
    if row is None or row[0] is None:
        return None
    value = float(row[0])
    return value if isfinite(value) and value > 0 else None


def _swap_rates(config: Mapping, instrument: str) -> tuple[float, float] | None:
    rates = config["swap_bps_per_day"].get(instrument)
    if not isinstance(rates, Mapping):
        return None
    return float(rates["long"]), float(rates["short"])


def _exposure_breaches(account: MarginAccount, instrument: str, side: str, cap: float) -> list[str]:
    units: dict[str, int] = {}
    for pos in account.positions:
        units[pos.instrument] = units.get(pos.instrument, 0) + (1 if pos.side == "long" else -1)
    units[instrument] = units.get(instrument, 0) + (1 if side == "long" else -1)
    return fx_gate.check_exposure(fx_gate.net_currency_exposure(units), cap)


def _log(connection, book_id: str, as_of: str, slot: str | None, action: str, reason: str, counts: Counter) -> None:
    connection.execute(
        "INSERT INTO fx_book_log (book_id, as_of, slot, action, reason) VALUES (?, ?, ?, ?, ?)",
        (book_id, as_of, slot, action, reason),
    )
    counts[action] += 1


def _size_position(connection, book: Mapping, spec, side: str, close: float, fill: float,
                   equity: float, q2a: float, b2a: float) -> tuple[float, float | None, float | None]:
    leverage = float(book["leverage"])
    if book["mode"] == "flat":
        try:
            lots = lots_for_flat_margin(spec, float(book["margin_budget_per_slot"]), leverage, close, b2a)
        except ValueError as exc:
            raise _Refusal("refused", str(exc)) from exc
        if lots == 0.0:
            raise _Refusal("refused", "below minimum lot")
        return lots, None, None

    variance = _latest_ewma_variance(connection, spec.instrument)
    if variance is None:
        raise _Refusal("refused", f"no ewma(0.97) volatility forecast for {spec.instrument}")
    if equity <= 0:
        raise _Refusal("refused", "non-positive equity")
    daily_vol = sqrt(variance) * close
    stop_dist = float(book["stop_vol_multiple"]) * daily_vol
    target_dist = float(book["target_vol_multiple"]) * daily_vol
    stop_price = fill - stop_dist if side == "long" else fill + stop_dist
    target_price = fill + target_dist if side == "long" else fill - target_dist
    if stop_price <= 0 or target_price <= 0:
        raise _Refusal("refused", "non-positive stop or target price")
    try:
        lots = lots_for_risk(spec, equity, float(book["risk_fraction"]), stop_dist, q2a)
    except ValueError as exc:
        raise _Refusal("refused", str(exc)) from exc
    if lots == 0.0:
        raise _Refusal("refused", "below minimum lot")
    return lots, stop_price, target_price


def _open_slot(connection, book: Mapping, account: MarginAccount, meta: dict, config: Mapping,
               now: datetime, slot: str, label: str, instrument: str, side: str,
               market_row, quotes: Mapping, mark_quotes: Mapping, calendar_check) -> str:
    close_date, close, half, q2a, b2a = market_row
    if not calendar_check(instrument, now, close_date):
        raise _Refusal("blocked", "market calendar closed")
    if fx_calendar.instrument_blackout(
        connection, instrument, now,
        minutes_before=config["blackout_minutes_before"],
        minutes_after=config["blackout_minutes_after"],
        min_impact=config["blackout_min_impact"],
    ):
        raise _Refusal("blocked", "news blackout")
    breached = _exposure_breaches(account, instrument, side, float(config["exposure_cap_units"]))
    if breached:
        raise _Refusal("blocked", f"exposure cap exceeded for {', '.join(sorted(breached))}")
    if _swap_rates(config, instrument) is None:
        raise _Refusal("refused", f"missing swap rate for {instrument}")
    try:
        spec = spec_from_registry(instrument)
    except (KeyError, ValueError) as exc:
        raise _Refusal("refused", str(exc)) from exc

    bid, ask, _ = quotes[instrument]
    fill = ask if side == "long" else bid
    lots, stop_price, target_price = _size_position(
        connection, book, spec, side, close, fill, account.equity(mark_quotes), q2a, b2a,
    )
    try:
        pos = account.open_position(
            spec, side, lots, bid, ask, float(book["leverage"]), now,
            stop_price=stop_price, target_price=target_price,
            base_to_account_rate=b2a, quote_to_account_rate=q2a, prices=mark_quotes,
        )
    except ValueError as exc:
        raise _Refusal("refused", str(exc)) from exc
    meta[pos.id] = {
        "db_id": None,
        "slot": slot,
        "label": label,
        "saved_swap": 0.0,
        "saved_charged_through": pos.charged_through,
    }
    return f"opened {side} {lots:g} lots at {pos.entry_price:g} (assumed half spread {half:g} bps)"


def _charge_swaps(connection, book_id: str, as_of: str, account: MarginAccount,
                  meta: Mapping, config: Mapping, now: datetime, counts: Counter) -> None:
    for pos in list(account.positions):
        rates = _swap_rates(config, pos.instrument)
        if rates is None:
            _log(
                connection, book_id, as_of, meta[pos.id]["slot"], "refused",
                f"missing swap rate for {pos.instrument}; swap not charged", counts,
            )
            continue
        account.charge_swap(
            pos.id, rates[0], rates[1], now, triple_swap_weekday=_TRIPLE_SWAP_WEEKDAY,
        )


def _build_mark_quotes(connection, book_id: str, as_of: str, account: MarginAccount,
                       meta: Mapping, quotes: Mapping, skipped: Mapping,
                       last_quotes: Mapping, counts: Counter) -> tuple[dict, set[str]]:
    mark_quotes = dict(quotes)
    unquoted_slots = set()
    for pos in account.positions:
        if pos.instrument in quotes:
            continue
        slot = meta[pos.id]["slot"]
        unquoted_slots.add(slot)
        reason = skipped.get(pos.instrument, f"missing quote for {pos.instrument}")
        if pos.instrument in last_quotes:
            mark_quotes[pos.instrument] = last_quotes[pos.instrument]
            _log(connection, book_id, as_of, slot, "refused", f"{reason}; marked at last stored quote", counts)
        else:
            mark_quotes.setdefault(pos.instrument, (pos.entry_price, pos.entry_price, 1.0))
            _log(connection, book_id, as_of, slot, "refused", reason, counts)
            _log(
                connection, book_id, as_of, slot, "blocked",
                f"no usable quote for {pos.instrument}; equity marked at entry price", counts,
            )
    return mark_quotes, unquoted_slots


def _bracket_reason(pos: Position, mark: float) -> str | None:
    is_long = pos.side == "long"
    if pos.stop_price is not None and (mark <= pos.stop_price if is_long else mark >= pos.stop_price):
        return "stop"
    if pos.target_price is not None and (mark >= pos.target_price if is_long else mark <= pos.target_price):
        return "target"
    return None


def _position_unrealized(pos: Position, quote: tuple[float, float, float]) -> float:
    bid, ask, q2a = quote
    mark = bid if pos.side == "long" else ask
    pnl = (mark - pos.entry_price) * pos.lots * pos.contract_size * q2a
    return pnl if pos.side == "long" else -pnl


def _run_exits(connection, book_id: str, as_of: str, account: MarginAccount, meta: Mapping,
               quotes: Mapping, mark_quotes: Mapping, now: datetime, counts: Counter) -> set[str]:
    exited_slots = set()
    if all(pos.instrument in quotes for pos in account.positions):
        for trade in account.check_exits(quotes, now):
            slot = meta[trade.position.id]["slot"]
            exited_slots.add(slot)
            _log(connection, book_id, as_of, slot, "close", trade.exit_reason, counts)
        return exited_slots

    for pos in list(account.positions):
        if pos.instrument not in quotes:
            continue
        bid, ask, q2a = quotes[pos.instrument]
        mark = bid if pos.side == "long" else ask
        reason = _bracket_reason(pos, mark)
        if reason is not None:
            trade = account.close_position(pos.id, bid, ask, now, q2a, reason=reason)
            slot = meta[trade.position.id]["slot"]
            exited_slots.add(slot)
            _log(connection, book_id, as_of, slot, "close", trade.exit_reason, counts)

    while (level := account.margin_level(mark_quotes)) is not None and level <= account.stop_out_fraction:
        quoted = [pos for pos in account.positions if pos.instrument in quotes]
        if not quoted:
            _log(
                connection, book_id, as_of, "", "blocked",
                "stop-out triggered but remaining open positions have no usable quote", counts,
            )
            break
        worst = min(quoted, key=lambda pos: _position_unrealized(pos, quotes[pos.instrument]))
        bid, ask, q2a = quotes[worst.instrument]
        trade = account.close_position(worst.id, bid, ask, now, q2a, reason="stop_out")
        slot = meta[trade.position.id]["slot"]
        exited_slots.add(slot)
        _log(connection, book_id, as_of, slot, "close", trade.exit_reason, counts)
    return exited_slots


def _demo_market_closed(config: Mapping, instrument: str, now: datetime) -> bool:
    if config.get("venue") != _MT5_DEMO_VENUE:
        return False
    return not market_calendar.is_open(get_instrument(instrument).calendar_id, _utc(now))


def _process_slot(connection, book: Mapping, account: MarginAccount, meta: dict, config: Mapping,
                  now: datetime, as_of: str, slot: str, label: str, instrument: str,
                  quotes: Mapping, mark_quotes: Mapping, market: Mapping, skipped: Mapping,
                  calendar_check, counts: Counter, allow_opens: bool) -> None:
    book_id = book["id"]
    if instrument in skipped:
        _log(connection, book_id, as_of, slot, "refused", skipped[instrument], counts)
        return
    signal = _latest_signal(connection, label, instrument)
    open_pos = next((pos for pos in account.positions if meta[pos.id]["slot"] == slot), None)
    if signal is None:
        action = "hold" if open_pos is not None else "refused"
        _log(connection, book_id, as_of, slot, action, "no signal logged", counts)
        return
    desired = "long" if signal > 0 else "short" if signal < 0 else "flat"
    if open_pos is not None:
        if desired == open_pos.side:
            _log(connection, book_id, as_of, slot, "hold", f"already {open_pos.side}", counts)
            return
        # Keep the demo position open until trading resumes; a close intent created while closed
        # would be rejected by fx_orders and never reconsidered on reopen.
        if _demo_market_closed(config, instrument, now):
            _log(connection, book_id, as_of, slot, "hold", "market calendar closed", counts)
            return
        bid, ask, q2a = quotes[instrument]
        account.close_position(open_pos.id, bid, ask, now, q2a, reason="manual")
        reason = "signal flat" if desired == "flat" else "signal reversed"
        _log(connection, book_id, as_of, slot, "close", reason, counts)
        if desired == "flat":
            return
    elif desired == "flat":
        _log(connection, book_id, as_of, slot, "hold", "signal flat", counts)
        return

    if not allow_opens:
        _log(connection, book_id, as_of, slot, "blocked", "broker clock mismatch", counts)
        return

    try:
        detail = _open_slot(
            connection, book, account, meta, config, now, slot, label, instrument,
            desired, market[instrument], quotes, mark_quotes, calendar_check,
        )
    except _Refusal as refusal:
        _log(connection, book_id, as_of, slot, refusal.action, refusal.reason, counts)
        return
    _log(connection, book_id, as_of, slot, "open", detail, counts)


def _log_unmanaged_holds(connection, book_id: str, as_of: str, account: MarginAccount,
                         meta: Mapping, eligible, handled_slots: set[str], counts: Counter) -> None:
    eligible_set = set(eligible)
    for pos in account.positions:
        info = meta[pos.id]
        if info["slot"] in handled_slots:
            continue
        reason = "label not eligible" if info["label"] not in eligible_set else "instrument not in cycle list"
        _log(connection, book_id, as_of, info["slot"], "hold", reason, counts)


def _record_equity(connection, book_id: str, as_of: str, account: MarginAccount,
                   mark_quotes: Mapping, counts: Counter) -> dict:
    equity = account.equity(mark_quotes)
    used_margin = account.used_margin()
    margin_level = account.margin_level(mark_quotes)
    connection.execute(
        """
        INSERT INTO fx_book_equity (book_id, as_of, balance, equity, used_margin, margin_level)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (book_id, as_of, account.balance, equity, used_margin, margin_level),
    )
    return {
        "book_id": book_id,
        "balance": account.balance,
        "equity": equity,
        "used_margin": used_margin,
        "margin_level": margin_level,
        "open_positions": len(account.positions),
        "log_counts": dict(counts),
    }


def _run_book_cycle(connection, book: Mapping, config: Mapping, now: datetime, eligible,
                    instruments, quotes: Mapping, market: Mapping, skipped: Mapping,
                    last_quotes: Mapping, calendar_check, allow_opens: bool):
    book_id = book["id"]
    as_of = now.isoformat()
    counts: Counter = Counter()
    account, meta = _load_book(connection, book_id, config)

    _charge_swaps(connection, book_id, as_of, account, meta, config, now, counts)
    mark_quotes, unquoted_slots = _build_mark_quotes(
        connection, book_id, as_of, account, meta, quotes, skipped, last_quotes, counts,
    )
    exited_slots = _run_exits(
        connection, book_id, as_of, account, meta, quotes, mark_quotes, now, counts,
    )
    handled_slots = exited_slots | unquoted_slots

    if not eligible:
        _log(connection, book_id, as_of, "", "blocked", "no eligible label", counts)
    else:
        for label in eligible:
            for instrument in instruments:
                slot = f"{label}|{instrument}"
                if slot in handled_slots:
                    continue
                handled_slots.add(slot)
                _process_slot(
                    connection, book, account, meta, config, now, as_of, slot, label,
                    instrument, quotes, mark_quotes, market, skipped, calendar_check, counts, allow_opens,
                )

    _log_unmanaged_holds(connection, book_id, as_of, account, meta, eligible, handled_slots, counts)
    save_account(connection, book_id, account, now, meta=meta, spreads=config["assumed_half_spread_bps"])
    return _record_equity(connection, book_id, as_of, account, mark_quotes, counts)


def run_cycle(connection, config: Mapping, now: datetime, eligible, *,
              instruments, calendar_check=default_calendar_check, allow_opens: bool = True) -> dict[str, dict]:
    validate_config(config)
    now = _utc(now)
    eligible_labels = list(eligible)
    requested = list(instruments)
    with connection:
        init_tables(connection)
        open_instruments = [
            row[0] for row in connection.execute(
                "SELECT DISTINCT instrument FROM fx_book_positions WHERE closed = 0"
            )
        ]
        all_instruments = list(dict.fromkeys([*requested, *open_instruments]))
        quotes, market, skipped, last_quotes = _load_quotes(connection, all_instruments, config)
        summaries = {}
        for book in config["books"]:
            summaries[book["id"]] = _run_book_cycle(
                connection, book, config, now, eligible_labels, requested,
                quotes, market, skipped, last_quotes, calendar_check, allow_opens,
            )
    return summaries


def report(connection, book_id: str) -> str:
    init_tables(connection)
    state = connection.execute(
        "SELECT account_currency, balance, updated_at FROM fx_book_state WHERE book_id = ?",
        (book_id,),
    ).fetchone()
    equity_row = connection.execute(
        """
        SELECT as_of, equity, used_margin, margin_level
        FROM fx_book_equity WHERE book_id = ? ORDER BY id DESC LIMIT 1
        """,
        (book_id,),
    ).fetchone()
    positions = connection.execute(
        """
        SELECT slot, side, lots, entry_price, margin, stop_price, target_price, accrued_swap
        FROM fx_book_positions WHERE book_id = ? AND closed = 0 ORDER BY id
        """,
        (book_id,),
    ).fetchall()
    trades_count, total_net_pnl = connection.execute(
        "SELECT COUNT(*), COALESCE(SUM(net_pnl), 0.0) FROM fx_book_trades WHERE book_id = ?",
        (book_id,),
    ).fetchone()
    log_counts = dict(connection.execute(
        "SELECT action, COUNT(*) FROM fx_book_log WHERE book_id = ? GROUP BY action ORDER BY action",
        (book_id,),
    ).fetchall())

    lines = [f"Book: {book_id}"]
    if state is None:
        lines.append("State: uninitialized")
    else:
        currency, balance, updated_at = state
        lines.append(f"Balance: {balance:.2f} {currency} (updated {updated_at})")
    if equity_row is None:
        lines.append("Equity: n/a | Margin level: n/a")
    else:
        as_of, equity, used_margin, margin_level = equity_row
        level_text = "n/a" if margin_level is None else f"{margin_level:.2%}"
        lines.append(
            f"Equity: {equity:.2f} (as of {as_of}) | Used margin: {used_margin:.2f} | Margin level: {level_text}"
        )
    lines.append(f"Open positions: {len(positions)}")
    for slot, side, lots, entry_price, margin, stop_price, target_price, swap in positions:
        stop_text = "--" if stop_price is None else f"{stop_price:g}"
        target_text = "--" if target_price is None else f"{target_price:g}"
        lines.append(
            f"  {slot} {side} {lots:g} lots @ {entry_price:g} "
            f"(margin {margin:.2f}, stop {stop_text}, target {target_text}, swap {swap:.2f})"
        )
    lines.append(f"Closed trades: {trades_count} | Total net PnL: {float(total_net_pnl):.2f}")
    counts_text = ", ".join(f"{action}={count}" for action, count in sorted(log_counts.items())) or "none"
    lines.append(f"Log counts: {counts_text}")
    lines.append(_SPREAD_NOTE)
    return "\n".join(lines)


def _cli_eligible(connection, config: Mapping, instruments) -> list[str]:
    if not _table_exists(connection, "fx_signals"):
        return []
    gate = config["gate"]
    if gate.get("labels") is not None:
        labels = list(gate["labels"])
    else:
        labels = [row[0] for row in connection.execute("SELECT DISTINCT label FROM fx_signals ORDER BY label")]
    if not labels:
        return []
    verdicts = fx_gate.evaluate_all(
        connection,
        labels,
        instruments,
        round_trip_cost_bps=gate["round_trip_cost_bps"],
        min_effective_days=gate["min_effective_days"],
        recent_days=gate["recent_days"],
        null_labels=gate["null_labels"],
    )
    return [verdict.label for verdict in verdicts if verdict.eligible]


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--db", type=Path)
    parser.add_argument("--report", action="store_true")
    args = parser.parse_args(argv)

    try:
        config = json.loads(args.config.read_text(encoding="utf-8"))
        validate_config(config, require_gate=True)
    except (OSError, ValueError) as exc:
        print(f"Invalid config: {exc}", file=sys.stderr)
        return 1

    instruments = (
        list(config["instruments"])
        if config.get("instruments") is not None
        else [item.instrument for item in list_instruments("forex")]
    )
    now = datetime.now(UTC)
    with closing(connect(args.db or default_database_path())) as connection:
        eligible = _cli_eligible(connection, config, instruments)
        summaries = run_cycle(connection, config, now, eligible, instruments=instruments)
        for book in config["books"]:
            summary = summaries[book["id"]]
            equity_text = "n/a" if summary["equity"] is None else f"{summary['equity']:.2f}"
            counts_text = ", ".join(
                f"{action}={count}" for action, count in sorted(summary["log_counts"].items())
            ) or "none"
            print(
                f"{book['id']}: equity={equity_text} positions={summary['open_positions']} "
                f"logs=({counts_text}) [assumed spread on daily mid prices]"
            )
            if args.report:
                print(report(connection, book["id"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
