"""Paper-only FX order intents and dry-run executor. Never sends live orders."""

import argparse
from collections.abc import Mapping
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from fractions import Fraction
import json
from math import isclose, isfinite
from pathlib import Path
import sys

from andy_trader import fx_backtest, fx_calendar, fx_gate, market_calendar
from andy_trader.instruments import get_instrument, list_instruments
from andy_trader.store import connect, default_database_path


_SOURCE = "fx_book"
_VALID_IMPACTS = ("low", "medium", "high")
_REQUIRED_KEYS = (
    "kill_switch_path",
    "blackout_minutes_before",
    "blackout_minutes_after",
    "blackout_min_impact",
    "max_lots_per_order",
    "max_leverage",
    "max_orders_per_hour",
    "exposure_cap_units",
    "max_price_drift_bps",
    "expiry_seconds",
    "gate",
)
_REQUIRED_GATE_KEYS = (
    "round_trip_cost_bps",
    "min_effective_days",
    "recent_days",
    "null_labels",
)

_TABLES = (
    """
    CREATE TABLE IF NOT EXISTS fx_order_intents (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        source TEXT NOT NULL,
        book_id TEXT NOT NULL,
        slot TEXT NOT NULL,
        action TEXT NOT NULL,
        instrument TEXT NOT NULL,
        label TEXT NOT NULL,
        side TEXT NOT NULL,
        lots REAL NOT NULL,
        leverage REAL NOT NULL,
        stop_price REAL,
        target_price REAL,
        reference_price REAL NOT NULL,
        created_at TEXT NOT NULL,
        expires_at TEXT NOT NULL,
        UNIQUE (source, book_id, slot, action, created_at)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS fx_order_decisions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        intent_id INTEGER NOT NULL UNIQUE,
        checked_at TEXT NOT NULL,
        decision TEXT NOT NULL,
        reasons TEXT NOT NULL,
        price_checked REAL
    )
    """,
)


class SendNotImplemented(NotImplementedError):
    """Raised when live sending is attempted on this dry-run-only module."""


def send_order(intent) -> None:
    raise SendNotImplemented("fx_orders is dry run only; sending orders is not implemented")


@dataclass(frozen=True)
class Decision:
    intent_id: int
    decision: str
    reasons: tuple[str, ...]
    price_checked: float | None


def init_tables(connection) -> None:
    for sql in _TABLES:
        connection.execute(sql)


def _as_utc(value: datetime | str) -> datetime:
    when = datetime.fromisoformat(value) if isinstance(value, str) else value
    return when.replace(tzinfo=UTC) if when.tzinfo is None else when.astimezone(UTC)


def _is_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and isfinite(value)


def _table_exists(connection, name: str) -> bool:
    row = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (name,),
    ).fetchone()
    return row is not None


def _check_number(mapping: Mapping, key: str, *, positive: bool = False, prefix: str = "") -> None:
    name = f"{prefix}{key}"
    value = mapping[key]
    if not _is_number(value):
        raise ValueError(f"config key {name} must be a finite number")
    if positive and value <= 0:
        raise ValueError(f"config key {name} must be positive")
    if not positive and value < 0:
        raise ValueError(f"config key {name} must be nonnegative")


def validate_config(config) -> None:
    if not isinstance(config, Mapping):
        raise ValueError("config must be a mapping")
    missing = [key for key in _REQUIRED_KEYS if key not in config or config[key] is None]
    gate = config.get("gate")
    if isinstance(gate, Mapping):
        for key in _REQUIRED_GATE_KEYS:
            if key not in gate or gate[key] is None:
                missing.append(f"gate.{key}")
    if missing:
        raise ValueError(f"missing required config key(s): {', '.join(missing)}")

    kill_switch = config["kill_switch_path"]
    if not isinstance(kill_switch, (str, Path)) or not str(kill_switch).strip():
        raise ValueError("config key kill_switch_path must be a non-empty path")

    _check_number(config, "blackout_minutes_before")
    _check_number(config, "blackout_minutes_after")
    impact = config["blackout_min_impact"]
    if not isinstance(impact, str) or impact.lower() not in _VALID_IMPACTS:
        raise ValueError(f"config key blackout_min_impact must be one of {_VALID_IMPACTS}")

    _check_number(config, "max_lots_per_order", positive=True)
    _check_number(config, "max_leverage", positive=True)
    _check_number(config, "max_orders_per_hour")
    _check_number(config, "exposure_cap_units")
    _check_number(config, "max_price_drift_bps")
    _check_number(config, "expiry_seconds", positive=True)

    if not isinstance(gate, Mapping):
        raise ValueError("config key gate must be a mapping")
    _check_number(gate, "round_trip_cost_bps", prefix="gate.")
    _check_number(gate, "min_effective_days", positive=True, prefix="gate.")
    _check_number(gate, "recent_days", positive=True, prefix="gate.")
    if not isinstance(gate["null_labels"], (list, tuple)):
        raise ValueError("config key gate.null_labels must be a list")


def _position_leverage(connection, book_id: str, slot: str, entry_time: str) -> float:
    if not _table_exists(connection, "fx_book_positions"):
        return 0.0
    row = connection.execute(
        """
        SELECT leverage FROM fx_book_positions
        WHERE book_id = ? AND slot = ? AND entry_time = ?
        ORDER BY id DESC LIMIT 1
        """,
        (book_id, slot, entry_time),
    ).fetchone()
    return float(row[0]) if row is not None else 0.0


def create_intents(connection, book_id: str, now, *, expiry_seconds) -> int:
    if not _is_number(expiry_seconds) or expiry_seconds <= 0:
        raise ValueError("expiry_seconds must be a positive finite number")
    _as_utc(now)
    delta = timedelta(seconds=float(expiry_seconds))
    created = 0
    with connection:
        init_tables(connection)
        if _table_exists(connection, "fx_book_positions"):
            positions = connection.execute(
                """
                SELECT slot, instrument, label, side, lots, leverage,
                       stop_price, target_price, entry_price, entry_time
                FROM fx_book_positions
                WHERE book_id = ? AND closed = 0
                ORDER BY id
                """,
                (book_id,),
            ).fetchall()
            for row in positions:
                (
                    slot, instrument, label, side, lots, leverage,
                    stop_price, target_price, entry_price, entry_time,
                ) = row
                expires_at = (_as_utc(entry_time) + delta).isoformat()
                cursor = connection.execute(
                    """
                    INSERT OR IGNORE INTO fx_order_intents (
                        source, book_id, slot, action, instrument, label, side,
                        lots, leverage, stop_price, target_price,
                        reference_price, created_at, expires_at
                    ) VALUES (?, ?, ?, 'open', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        _SOURCE, book_id, slot, instrument, label, side,
                        float(lots), float(leverage), stop_price, target_price,
                        float(entry_price), entry_time, expires_at,
                    ),
                )
                created += cursor.rowcount

        if _table_exists(connection, "fx_book_trades"):
            trades = connection.execute(
                """
                SELECT slot, instrument, label, side, lots, entry_time, exit_price, exit_time
                FROM fx_book_trades
                WHERE book_id = ?
                ORDER BY id
                """,
                (book_id,),
            ).fetchall()
            for slot, instrument, label, side, lots, entry_time, exit_price, exit_time in trades:
                leverage = _position_leverage(connection, book_id, slot, entry_time)
                expires_at = (_as_utc(exit_time) + delta).isoformat()
                cursor = connection.execute(
                    """
                    INSERT OR IGNORE INTO fx_order_intents (
                        source, book_id, slot, action, instrument, label, side,
                        lots, leverage, stop_price, target_price,
                        reference_price, created_at, expires_at
                    ) VALUES (?, ?, ?, 'close', ?, ?, ?, ?, ?, NULL, NULL, ?, ?, ?)
                    """,
                    (
                        _SOURCE, book_id, slot, instrument, label, side,
                        float(lots), leverage, float(exit_price), exit_time, expires_at,
                    ),
                )
                created += cursor.rowcount
    return created


def gate_verdict(connection, label: str, config: Mapping) -> fx_gate.GateVerdict:
    gate = config["gate"]
    instruments = (
        list(config["instruments"])
        if config.get("instruments") is not None
        else [item.instrument for item in list_instruments("forex")]
    )
    if not _table_exists(connection, "fx_signals"):
        return fx_gate.GateVerdict(
            label, False, ["fx_signals table is missing"], 0.0, 0, None, None, None, None,
        )
    return fx_gate.evaluate_label(
        connection,
        label,
        instruments,
        round_trip_cost_bps=gate["round_trip_cost_bps"],
        min_effective_days=gate["min_effective_days"],
        recent_days=gate["recent_days"],
        null_labels=gate["null_labels"],
    )


def _check_expiry(intent: Mapping, now_dt: datetime, reasons: list[str]) -> None:
    raw = intent["expires_at"]
    if not raw:
        reasons.append("missing expires_at")
        return
    try:
        expires_dt = _as_utc(raw)
    except (TypeError, ValueError):
        reasons.append(f"invalid expires_at: {raw!r}")
        return
    if now_dt > expires_dt:
        reasons.append(f"intent expired at {raw} (now {now_dt.isoformat()})")


def _check_kill_switch(config: Mapping, reasons: list[str]) -> None:
    path = config.get("kill_switch_path")
    if not isinstance(path, (str, Path)) or not str(path).strip():
        reasons.append("missing kill_switch_path")
        return
    if Path(path).exists():
        reasons.append(f"kill switch engaged: {path}")


def _check_market_and_blackout(connection, instrument: str, config: Mapping,
                               now_dt: datetime, reasons: list[str]) -> bool:
    try:
        info = get_instrument(instrument)
    except KeyError:
        reasons.append(f"unknown instrument: {instrument}")
        return False

    if not market_calendar.is_open(info.calendar_id, now_dt):
        reasons.append(f"market {info.calendar_id} is closed for {instrument}")

    before = config.get("blackout_minutes_before")
    after = config.get("blackout_minutes_after")
    impact = config.get("blackout_min_impact")
    if (
        not _is_number(before) or before < 0
        or not _is_number(after) or after < 0
        or not isinstance(impact, str) or impact.lower() not in _VALID_IMPACTS
    ):
        reasons.append("missing or invalid blackout config")
    elif fx_calendar.instrument_blackout(
        connection, instrument, now_dt,
        minutes_before=before, minutes_after=after, min_impact=impact,
    ):
        reasons.append(f"news blackout active for {instrument}")
    return True


def _check_size_and_leverage(intent: Mapping, config: Mapping, reasons: list[str]) -> None:
    lots = intent["lots"]
    max_lots = config.get("max_lots_per_order")
    if not _is_number(lots) or lots <= 0:
        reasons.append(f"invalid lots: {lots!r}")
    elif not _is_number(max_lots) or max_lots <= 0:
        reasons.append("missing or invalid max_lots_per_order")
    elif float(lots) > float(max_lots):
        reasons.append(f"lots {float(lots):g} exceeds max_lots_per_order {float(max_lots):g}")

    leverage = intent["leverage"]
    max_leverage = config.get("max_leverage")
    min_ok = leverage > 0 if intent["action"] == "open" else leverage >= 0
    if not _is_number(leverage) or not min_ok:
        reasons.append(f"invalid leverage: {leverage!r}")
    elif not _is_number(max_leverage) or max_leverage <= 0:
        reasons.append("missing or invalid max_leverage")
    elif float(leverage) > float(max_leverage):
        reasons.append(f"leverage {float(leverage):g} exceeds max_leverage {float(max_leverage):g}")


def _order_statuses(connection) -> dict[int, str]:
    if not _table_exists(connection, "fx_demo_orders"):
        return {}
    return dict(connection.execute("SELECT intent_id, status FROM fx_demo_orders").fetchall())


def _recent_new_trade_count(connection, now_dt: datetime) -> int:
    """Count opens approved in the last hour, over all pairs, that were sent or can still be sent."""
    if not _table_exists(connection, "fx_order_decisions") or not _table_exists(connection, "fx_order_intents"):
        return 0
    cutoff = now_dt - timedelta(seconds=3600)
    rows = connection.execute(
        """
        SELECT i.id, d.checked_at, i.expires_at
        FROM fx_order_decisions AS d
        JOIN fx_order_intents AS i ON i.id = d.intent_id
        WHERE i.action = 'open' AND d.decision = 'would_send'
        """
    ).fetchall()
    statuses = _order_statuses(connection)
    count = 0
    for intent_id, checked_at, expires_at in rows:
        if not cutoff < _as_utc(checked_at) <= now_dt:
            continue
        status = statuses.get(intent_id)
        # An approval that expired unsent or was refused at send never became a trade.
        if status in ("sending", "filled") or (status is None and now_dt <= _as_utc(expires_at)):
            count += 1
    return count


def _check_rate_limit(connection, config: Mapping, now_dt: datetime, reasons: list[str]) -> None:
    max_per_hour = config.get("max_orders_per_hour")
    if not _is_number(max_per_hour) or max_per_hour < 0:
        reasons.append("missing or invalid max_orders_per_hour")
        return
    recent = _recent_new_trade_count(connection, now_dt)
    if recent >= max_per_hour:
        reasons.append(f"{recent} new trades in the last hour >= max_orders_per_hour {float(max_per_hour):g}")


def _check_failed_download(instrument: str, failed_pairs, reasons: list[str]) -> None:
    if instrument in failed_pairs:
        reasons.append(f"price download failed for {instrument}")


def _check_open_gate_and_exposure(connection, intent: Mapping, config: Mapping,
                                  known_instrument: bool, reasons: list[str]) -> None:
    gate = config.get("gate")
    if not isinstance(gate, Mapping) or any(key not in gate or gate[key] is None for key in _REQUIRED_GATE_KEYS):
        reasons.append("missing or invalid gate config")
    elif intent.get("source") != "fx_learner":
        verdict = gate_verdict(connection, intent["label"], config)
        if not verdict.eligible:
            detail = ", ".join(getattr(verdict, "reasons", ()))
            suffix = f": {detail}" if detail else ""
            reasons.append(f"gate rejected {intent['label']}{suffix}")

    cap = config.get("exposure_cap_units")
    if not _is_number(cap) or cap < 0:
        reasons.append("missing or invalid exposure_cap_units")
        return
    if not known_instrument:
        return
    side = intent["side"]
    if side not in ("long", "short"):
        reasons.append(f"invalid side: {side!r}")
        return

    units: dict[str, int] = {}
    if _table_exists(connection, "fx_book_positions"):
        # Exclude the open position that produced this intent so it is not double-counted.
        rows = connection.execute(
            """
            SELECT instrument, side FROM fx_book_positions
            WHERE book_id = ? AND closed = 0 AND NOT (slot = ? AND entry_time = ?)
            """,
            (intent["book_id"], intent["slot"], intent["created_at"]),
        ).fetchall()
        for inst, pos_side in rows:
            units[inst] = units.get(inst, 0) + (1 if pos_side == "long" else -1)
    instrument = intent["instrument"]
    units[instrument] = units.get(instrument, 0) + (1 if side == "long" else -1)
    breached = fx_gate.check_exposure(fx_gate.net_currency_exposure(units), float(cap))
    if breached:
        reasons.append(f"exposure cap {float(cap):g} exceeded for {', '.join(sorted(breached))}")


def _check_price_drift(connection, intent: Mapping, config: Mapping, reasons: list[str]) -> float | None:
    instrument = intent["instrument"]
    if not _table_exists(connection, "crypto_observations"):
        reasons.append(f"missing daily close for {instrument}")
        return None
    _, closes = fx_backtest.load_daily_closes(connection, instrument)
    if not closes or not _is_number(closes[-1]) or closes[-1] <= 0:
        reasons.append(f"missing daily close for {instrument}")
        return None
    price = float(closes[-1])

    reference = intent["reference_price"]
    max_drift = config.get("max_price_drift_bps")
    if not _is_number(reference) or reference <= 0:
        reasons.append(f"invalid reference_price: {reference!r}")
        return price
    if not _is_number(max_drift) or max_drift < 0:
        reasons.append("missing or invalid max_price_drift_bps")
        return price

    ref_exact = Fraction(str(float(reference)))
    price_exact = Fraction(str(price))
    limit_exact = Fraction(str(float(max_drift)))
    drift_exact = abs(price_exact - ref_exact) * 10_000 / ref_exact
    if drift_exact > limit_exact and not isclose(float(drift_exact), float(limit_exact), rel_tol=1e-12, abs_tol=1e-12):
        reasons.append(
            f"price drift {float(drift_exact):.2f} bps exceeds max_price_drift_bps {float(max_drift):g}"
        )
    return price


def evaluate_intent(connection, intent: Mapping, config: Mapping, now, failed_pairs=()) -> Decision:
    now_dt = _as_utc(now)
    reasons: list[str] = []
    action = intent["action"]
    if action not in ("open", "close"):
        reasons.append(f"invalid action: {action!r}")

    _check_expiry(intent, now_dt, reasons)
    known = _check_market_and_blackout(connection, intent["instrument"], config, now_dt, reasons)
    _check_size_and_leverage(intent, config, reasons)
    # The kill switch, the hourly limit and a failed download stop new trades only, never a close.
    if action == "open":
        _check_kill_switch(config, reasons)
        _check_rate_limit(connection, config, now_dt, reasons)
        _check_failed_download(intent["instrument"], failed_pairs, reasons)
        _check_open_gate_and_exposure(connection, intent, config, known, reasons)
    price_checked = _check_price_drift(connection, intent, config, reasons)

    outcome = "would_send" if not reasons else "rejected"
    return Decision(int(intent["id"]), outcome, tuple(reasons), price_checked)


def _undecided_intents(connection) -> list[dict]:
    cursor = connection.execute(
        """
        SELECT i.*
        FROM fx_order_intents AS i
        LEFT JOIN fx_order_decisions AS d ON d.intent_id = i.id
        WHERE d.intent_id IS NULL
        ORDER BY i.id ASC
        """
    )
    columns = [col[0] for col in cursor.description]
    return [dict(zip(columns, row)) for row in cursor.fetchall()]


def run_dry_run(connection, config: Mapping, now, failed_pairs=()) -> dict[str, int]:
    validate_config(config)
    now_dt = _as_utc(now)
    checked_at = now_dt.isoformat()
    would_send = rejected = 0
    with connection:
        init_tables(connection)
        for intent in _undecided_intents(connection):
            decision = evaluate_intent(connection, intent, config, now_dt, failed_pairs)
            connection.execute(
                """
                INSERT INTO fx_order_decisions (intent_id, checked_at, decision, reasons, price_checked)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    decision.intent_id,
                    checked_at,
                    decision.decision,
                    "; ".join(decision.reasons),
                    decision.price_checked,
                ),
            )
            if decision.decision == "would_send":
                would_send += 1
            else:
                rejected += 1
    return {"would_send": would_send, "rejected": rejected}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--db", type=Path)
    parser.add_argument("--now", help="UTC ISO timestamp (tests and drills only)")
    args = parser.parse_args(argv)

    try:
        config = json.loads(args.config.read_text(encoding="utf-8"))
        validate_config(config)
    except (OSError, ValueError) as exc:
        print(f"Invalid config: {exc}", file=sys.stderr)
        return 1

    now = _as_utc(args.now) if args.now is not None else datetime.now(UTC)
    with closing(connect(args.db or default_database_path())) as connection:
        init_tables(connection)
        book_ids = (
            [row[0] for row in connection.execute("SELECT book_id FROM fx_book_state ORDER BY book_id")]
            if _table_exists(connection, "fx_book_state")
            else []
        )
        created = sum(
            create_intents(connection, book_id, now, expiry_seconds=config["expiry_seconds"])
            for book_id in book_ids
        )
        last_decision_id = connection.execute(
            "SELECT COALESCE(MAX(id), 0) FROM fx_order_decisions"
        ).fetchone()[0]
        counts = run_dry_run(connection, config, now)
        rejected_rows = connection.execute(
            """
            SELECT d.intent_id, i.book_id, i.slot, i.action, d.reasons
            FROM fx_order_decisions AS d
            JOIN fx_order_intents AS i ON i.id = d.intent_id
            WHERE d.id > ? AND d.decision = 'rejected'
            ORDER BY d.id ASC
            """,
            (last_decision_id,),
        ).fetchall()

    print(
        f"fx_orders: created={created} would_send={counts['would_send']} "
        f"rejected={counts['rejected']}"
    )
    for intent_id, book_id, slot, action, reasons in rejected_rows:
        print(f"  rejected intent={intent_id} {book_id} {slot} {action}: {reasons}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
