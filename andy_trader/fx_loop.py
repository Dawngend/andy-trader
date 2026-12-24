"""Hourly runner for the paper and demo FX chain."""

from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
import json
from math import isfinite
import os
from pathlib import Path
import sqlite3
import sys
import uuid

from andy_trader import (
    fx_book,
    fx_calendar,
    fx_forward,
    fx_gate,
    fx_learner,
    fx_lifecycle,
    fx_orders,
    fx_volatility,
    market_calendar,
    mt5_collector,
    mt5_demo_sender,
    registry,
)
from andy_trader.env import REPO_ROOT
from andy_trader.instruments import get_instrument
from andy_trader.store import connect


ERROR_LOG = REPO_ROOT / ".fx-loop-errors.jsonl"
STEP_ORDER = ("collect", "signals", "volatility", "gate", "book", "learner", "intents", "sender")
_SENDER_REQUIRED_STEPS = ("collect", "signals", "gate", "book", "intents")
_COLLECT_DEPENDENT_STEPS = ("book", "learner", "intents", "sender")
_LIFECYCLE_HORIZONS = ("5d", "20d")

_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS fx_loop_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    started_at TEXT NOT NULL,
    step TEXT NOT NULL,
    ok INTEGER NOT NULL,
    detail TEXT NOT NULL,
    finished_at TEXT NOT NULL
)
"""


@dataclass(frozen=True)
class StepResult:
    run_id: str
    step: str
    ok: bool
    detail: str
    started_at: str
    finished_at: str
    fatal: bool = False


def init_tables(connection: sqlite3.Connection) -> None:
    connection.execute(_TABLE_SQL)


def _init_all_tables(connection: sqlite3.Connection) -> None:
    init_tables(connection)
    registry.initialize_registry(connection)
    registry.initialize_demotions(connection)
    mt5_collector.initialize_spec_table(connection)
    fx_book.init_tables(connection)
    fx_orders.init_tables(connection)
    fx_learner.init_tables(connection)
    mt5_demo_sender.init_tables(connection)


def _as_utc(value: datetime | str) -> datetime:
    when = datetime.fromisoformat(value) if isinstance(value, str) else value
    if not isinstance(when, datetime):
        raise ValueError(f"expected datetime or ISO string, got {value!r}")
    return when.replace(tzinfo=UTC) if when.tzinfo is None else when.astimezone(UTC)


def _table_exists(connection: sqlite3.Connection, name: str) -> bool:
    row = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (name,),
    ).fetchone()
    return row is not None


def _is_finite_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and isfinite(value)


def validate_config(config: object) -> None:
    fx_book.validate_config(config, require_gate=True)
    fx_orders.validate_config(config)
    fx_learner.validate_config(config)
    mt5_demo_sender.validate_config(config)
    assert isinstance(config, Mapping)

    if "instruments" not in config or config["instruments"] is None:
        raise ValueError("missing required config key: instruments")
    instruments = config["instruments"]
    if (
        isinstance(instruments, (str, bytes))
        or not isinstance(instruments, Sequence)
        or not instruments
        or any(not isinstance(item, str) or not item.strip() for item in instruments)
    ):
        raise ValueError("config key instruments must be a non-empty list of strings")

    if "lifecycle" not in config or config["lifecycle"] is None:
        raise ValueError("missing required config key: lifecycle")
    lifecycle = config["lifecycle"]
    if not isinstance(lifecycle, Mapping):
        raise ValueError("config key lifecycle must be a mapping")
    for key in ("min_settled", "recent_n"):
        if key not in lifecycle or lifecycle[key] is None:
            raise ValueError(f"missing required config key: lifecycle.{key}")
        value = lifecycle[key]
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise ValueError(f"config key lifecycle.{key} must be an integer >= 1")
    if "alpha" not in lifecycle or lifecycle["alpha"] is None:
        raise ValueError("missing required config key: lifecycle.alpha")
    alpha = lifecycle["alpha"]
    if not _is_finite_number(alpha) or not (0 < float(alpha) <= 1):
        raise ValueError("config key lifecycle.alpha must be a finite number in (0, 1]")


def _write_lock_exclusive(lock_path: Path, now_dt: datetime) -> bool:
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
    try:
        fd = os.open(lock_path, flags)
    except FileExistsError:
        return False
    payload = json.dumps({"pid": os.getpid(), "acquired_at": now_dt.isoformat()}) + "\n"
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(payload)
    return True


def _lock_acquired_at(lock_path: Path) -> datetime | None:
    try:
        raw = lock_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    try:
        data = json.loads(raw)
        if isinstance(data, Mapping) and data.get("acquired_at"):
            return _as_utc(str(data["acquired_at"]))
    except (ValueError, TypeError):
        pass
    try:
        return datetime.fromtimestamp(lock_path.stat().st_mtime, UTC)
    except FileNotFoundError:
        return None


def acquire_lock(
    path: Path | str,
    now: datetime | str,
    *,
    stale_after_seconds: float,
) -> bool:
    if not _is_finite_number(stale_after_seconds) or float(stale_after_seconds) <= 0:
        raise ValueError("stale_after_seconds must be a positive finite number")
    now_dt = _as_utc(now)
    lock_path = Path(path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)

    if _write_lock_exclusive(lock_path, now_dt):
        return True

    acquired_at = _lock_acquired_at(lock_path)
    if acquired_at is None:
        return _write_lock_exclusive(lock_path, now_dt)

    age = (now_dt - acquired_at).total_seconds()
    if age < float(stale_after_seconds):
        return False

    lock_path.unlink(missing_ok=True)
    return _write_lock_exclusive(lock_path, now_dt)


def release_lock(path: Path | str) -> None:
    Path(path).unlink(missing_ok=True)


def _step_collect(context: dict[str, object]) -> str | tuple[bool, str]:
    connection = context["connection"]
    config = context["config"]
    mt5_config = context["mt5_config"]
    now = context["now"]
    assert isinstance(connection, sqlite3.Connection)
    assert isinstance(config, Mapping)
    assert isinstance(mt5_config, Mapping)
    assert isinstance(now, datetime)

    mt5 = mt5_collector._mt5()
    with mt5_collector.ready_terminal(mt5):
        try:
            mt5_collector.check_demo(mt5)
        except mt5_demo_sender.DemoAccountError:
            raise
        except RuntimeError as exc:
            raise mt5_demo_sender.DemoAccountError(str(exc)) from exc
        symbols = mt5_config["symbol_map"]
        assert isinstance(symbols, Mapping)
        instrument = next(
            (name for name in symbols if market_calendar.is_open(get_instrument(name).calendar_id, now)),
            next(iter(symbols)),
        )
        symbol = symbols[instrument]
        mt5.symbol_select(symbol, True)
        try:
            mt5_collector.check_server_offset(
                mt5, symbol, mt5_config["server_utc_offset_hours"], now,
                get_instrument(instrument).calendar_id,
            )
        except mt5_collector.ServerOffsetMismatch as exc:
            context["clock_mismatch"] = True
            return False, f"{exc}; bar writes and new trades paused"
        summary = mt5_collector.collect(connection, mt5, mt5_config, now)

    recorded = sum(int(row["recorded"]) for row in summary)
    skipped_closed = sum(int(row["skipped_closed"]) for row in summary)
    failed = sum(int(row["failed"]) for row in summary)
    # Only traded pairs count. A failed pair later blocks its own new trades, never the whole run.
    failed_pairs = sorted({
        str(row["instrument"])
        for row in summary
        if int(row["failed"]) > 0
        and row["instrument"] in config["instruments"]
        and market_calendar.is_open(get_instrument(str(row["instrument"])).calendar_id, now)
    })
    context["failed_pairs"] = failed_pairs
    detail = f"recorded={recorded} skipped_closed={skipped_closed} failed={failed}"
    if failed_pairs:
        detail += f" new_trades_blocked={', '.join(failed_pairs)}"
    return detail


def _step_signals(context: dict[str, object]) -> str:
    connection = context["connection"]
    config = context["config"]
    now = context["now"]
    assert isinstance(config, Mapping)
    settled = fx_forward.settle_signals(connection, now)
    logged, skipped = fx_forward.log_signals(connection, config["instruments"], now)
    return f"settled={settled} logged={logged} skipped={skipped}"


def _step_volatility(context: dict[str, object]) -> str:
    connection = context["connection"]
    config = context["config"]
    now = context["now"]
    assert isinstance(config, Mapping)
    instruments = config["instruments"]
    settled = fx_volatility.settle_forecasts(connection, now)
    logged = fx_volatility.log_forecasts(connection, instruments, now, fx_volatility.MODELS)
    challengers = [model for model in fx_volatility.MODELS if model != fx_volatility.BASELINE]
    lifecycle = config["lifecycle"]
    assert isinstance(lifecycle, Mapping)
    events = fx_lifecycle.evaluate_all(
        connection,
        instruments,
        _LIFECYCLE_HORIZONS,
        baseline=fx_volatility.BASELINE,
        challengers=challengers,
        min_settled=lifecycle["min_settled"],
        alpha=lifecycle["alpha"],
        recent_n=lifecycle["recent_n"],
        now=now,
    )
    return f"settled={settled} logged={logged} evaluated={len(events)}"


def _step_gate(context: dict[str, object]) -> str:
    connection = context["connection"]
    config = context["config"]
    assert isinstance(connection, sqlite3.Connection)
    assert isinstance(config, Mapping)
    if _table_exists(connection, "fx_signals"):
        labels = [
            row[0]
            for row in connection.execute("SELECT DISTINCT label FROM fx_signals ORDER BY label")
        ]
    else:
        labels = []
    gate = config["gate"]
    assert isinstance(gate, Mapping)
    verdicts = fx_gate.evaluate_all(
        connection,
        labels,
        config["instruments"],
        round_trip_cost_bps=gate["round_trip_cost_bps"],
        min_effective_days=gate["min_effective_days"],
        recent_days=gate["recent_days"],
        null_labels=gate["null_labels"],
    )
    eligible = [verdict.label for verdict in verdicts if verdict.eligible]
    context["eligible"] = eligible
    return f"eligible={len(eligible)}/{len(verdicts)}"


def _step_book(context: dict[str, object]) -> str:
    connection = context["connection"]
    config = context["config"]
    now = context["now"]
    eligible = context["eligible"]
    assert isinstance(config, Mapping)
    assert isinstance(now, datetime)
    summaries = fx_book.run_cycle(
        connection, config, now, eligible, instruments=config["instruments"],
        allow_opens=not context["clock_mismatch"],
    )
    positions = sum(int(summary["open_positions"]) for summary in summaries.values())
    return f"books={len(summaries)} open_positions={positions}"


def _step_learner(context: dict[str, object]) -> str:
    mt5_config = context["mt5_config"]
    assert isinstance(mt5_config, Mapping)
    return fx_learner.run_once(
        context["connection"], context["config"], context["now"],
        server_utc_offset_hours=None if context["clock_mismatch"] else mt5_config["server_utc_offset_hours"],
    )


def _refresh_news(connection, now: datetime) -> str:
    """Update the news calendar. A failed download is only reported, so it can never stop a close."""
    try:
        result = fx_calendar.collect(connection, now)
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        return f" news calendar not updated: {type(exc).__name__}"
    return f" news calendar not updated: {result['error']}" if "error" in result else ""


def _step_intents(context: dict[str, object]) -> str:
    connection = context["connection"]
    config = context["config"]
    now = context["now"]
    assert isinstance(config, Mapping)
    news_problem = _refresh_news(connection, now)
    created = sum(
        fx_orders.create_intents(
            connection, book["id"], now, expiry_seconds=config["expiry_seconds"],
        )
        for book in config["books"]  # type: ignore[union-attr]
    )
    counts = fx_orders.run_dry_run(connection, config, now, context["failed_pairs"])
    detail = f"created={created} would_send={counts['would_send']} rejected={counts['rejected']}{news_problem}"
    # Without the table the news pause can never trigger; say so instead of failing quietly.
    if not fx_calendar._calendar_exists(connection):
        detail += " news calendar missing"
    return detail


def _step_sender(context: dict[str, object]) -> str:
    connection = context["connection"]
    config = context["config"]
    now = context["now"]
    assert isinstance(connection, sqlite3.Connection)
    assert isinstance(config, Mapping)
    assert isinstance(now, datetime)
    mt5_config = context["mt5_config"]
    assert isinstance(mt5_config, Mapping)
    offset = None if context["clock_mismatch"] else mt5_config["server_utc_offset_hours"]
    counts = mt5_demo_sender.run_once(connection, config, now, offset)
    return (
        f"filled={counts['filled']} failed={counts['failed']} "
        f"rejected_at_send={counts['rejected_at_send']} blocked={counts['blocked']}"
    )


_DEFAULT_STEPS: dict[str, Callable[[dict[str, object]], object]] = {
    "collect": _step_collect,
    "signals": _step_signals,
    "volatility": _step_volatility,
    "gate": _step_gate,
    "book": _step_book,
    "learner": _step_learner,
    "intents": _step_intents,
    "sender": _step_sender,
}


def _record_step(
    connection: sqlite3.Connection,
    run_id: str,
    step: str,
    ok: bool,
    detail: str,
    started_at: str,
    finished_at: str,
    *,
    fatal: bool = False,
) -> StepResult:
    with connection:
        connection.execute(
            """
            INSERT INTO fx_loop_runs (run_id, started_at, step, ok, detail, finished_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (run_id, started_at, step, 1 if ok else 0, detail, finished_at),
        )
    return StepResult(
        run_id=run_id,
        step=step,
        ok=ok,
        detail=detail,
        started_at=started_at,
        finished_at=finished_at,
        fatal=fatal,
    )


def run_loop(
    connection: sqlite3.Connection,
    config: Mapping[str, object],
    mt5_config: Mapping[str, object],
    now: datetime | str,
    *,
    steps: Mapping[str, Callable[[dict[str, object]], object]] | None = None,
) -> list[StepResult]:
    now_dt = _as_utc(now)
    now_iso = now_dt.isoformat()
    run_id = uuid.uuid4().hex

    step_funcs = dict(_DEFAULT_STEPS)
    if steps is not None:
        unknown = sorted(set(steps) - set(_DEFAULT_STEPS))
        if unknown:
            raise ValueError(f"unknown step(s): {', '.join(unknown)}")
        step_funcs.update(steps)

    with connection:
        init_tables(connection)

    context: dict[str, object] = {
        "connection": connection,
        "config": config,
        "mt5_config": mt5_config,
        "now": now_dt,
        "eligible": [],
        "failed_pairs": [],
        "clock_mismatch": False,
    }

    results: list[StepResult] = []
    step_ok: dict[str, bool] = {}
    collect_skip: str | None = None

    for name in STEP_ORDER:
        if collect_skip is not None and name in _COLLECT_DEPENDENT_STEPS:
            results.append(_record_step(connection, run_id, name, False, collect_skip, now_iso, now_iso))
            continue

        if name == "sender":
            failed_prereqs = [
                req for req in _SENDER_REQUIRED_STEPS if not step_ok.get(req, False)
                and not (req == "collect" and context["clock_mismatch"])
            ]
            if failed_prereqs:
                detail = f"skipped: {', '.join(failed_prereqs)}"
                results.append(_record_step(connection, run_id, name, False, detail, now_iso, now_iso))
                step_ok[name] = False
                continue

        fatal = False
        try:
            outcome = step_funcs[name](context)
            if isinstance(outcome, tuple) and len(outcome) == 2 and isinstance(outcome[0], bool):
                ok, detail = outcome[0], str(outcome[1])
            elif outcome is None:
                ok, detail = True, "ok"
            else:
                ok, detail = True, str(outcome)
        except mt5_collector.TerminalUnavailable as exc:
            ok = False
            detail = f"skipped: {exc}"
            if name == "collect":
                collect_skip = detail
        except mt5_demo_sender.DemoAccountError as exc:
            ok = False
            detail = str(exc) or type(exc).__name__
            fatal = True
        except Exception as exc:
            ok = False
            detail = str(exc) or type(exc).__name__
            fatal = name == "sender"

        results.append(_record_step(connection, run_id, name, ok, detail, now_iso, now_iso, fatal=fatal))
        step_ok[name] = ok
        if fatal:
            break

    return results


def _journal_error(message: str) -> None:
    try:
        with ERROR_LOG.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({
                "at": datetime.now(UTC).isoformat(), "event": "error", "error": message,
            }) + "\n")
    except OSError as exc:
        print(f"Could not write forex loop error log: {exc}", file=sys.stderr)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--mt5-config", type=Path, required=True)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--now", metavar="ISO")
    parser.add_argument("--lock-stale-seconds", type=float, required=True)
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    steps: Mapping[str, Callable[[dict[str, object]], object]] | None = None,
) -> int:
    args = _build_parser().parse_args(argv)

    try:
        now = _as_utc(args.now) if args.now is not None else datetime.now(UTC)
    except ValueError as exc:
        print(f"Invalid --now: {exc}", file=sys.stderr)
        _journal_error(f"Invalid --now: {exc}")
        return 1

    if not _is_finite_number(args.lock_stale_seconds) or float(args.lock_stale_seconds) <= 0:
        print("Invalid --lock-stale-seconds: must be a positive finite number", file=sys.stderr)
        _journal_error("Invalid --lock-stale-seconds: must be a positive finite number")
        return 1

    try:
        config = json.loads(args.config.read_text(encoding="utf-8"))
        validate_config(config)
        mt5_config = mt5_collector.load_config(args.mt5_config)
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        print(f"Invalid config: {exc}", file=sys.stderr)
        _journal_error(f"Invalid config: {exc}")
        return 1

    os.environ["FX_PRICE_VENUE"] = str(config["venue"])

    db_path = Path(args.db)
    if not db_path.is_file():
        print(f"Database does not exist: {db_path}", file=sys.stderr)
        _journal_error(f"Database does not exist: {db_path}")
        return 1

    lock_path = Path(f"{db_path}.lock")
    try:
        acquired = acquire_lock(lock_path, now, stale_after_seconds=args.lock_stale_seconds)
    except OSError as exc:
        _journal_error(str(exc))
        raise
    if not acquired:
        print(f"fx_loop: skipped (lock active: {lock_path})")
        return 0

    try:
        with closing(connect(db_path)) as connection:
            with connection:
                _init_all_tables(connection)
            results = run_loop(connection, config, mt5_config, now, steps=steps)
    except Exception as exc:
        _journal_error(str(exc))
        raise
    finally:
        release_lock(lock_path)

    for result in results:
        if result.detail.startswith("skipped: "):
            print(f"{result.step}: skipped ({result.detail.removeprefix('skipped: ')})")
        else:
            status = "ok" if result.ok else "FAILED"
            print(f"{result.step}: {status} ({result.detail})")
            if not result.ok:
                _journal_error(f"{result.step}: {result.detail}")
    ok_count = sum(result.ok for result in results)
    print(f"fx_loop summary: {ok_count}/{len(results)} steps ok")

    return 1 if any(result.fatal for result in results) else 0


if __name__ == "__main__":
    raise SystemExit(main())
