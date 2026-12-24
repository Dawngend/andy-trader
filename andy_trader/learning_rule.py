"""Decide when a paper strategy should stop opening positions."""
from __future__ import annotations

import argparse
from contextlib import closing
from datetime import UTC, datetime
from math import sqrt
import sqlite3
from statistics import mean, stdev
import sys
from typing import Iterator

from andy_trader.env import REPO_ROOT
from andy_trader.store import BUSY_TIMEOUT_SECONDS, default_database_path

MIN_EVENTS_TO_CUT = 30
APPLY = True
NEVER_CUT: set[str] = set()

DEFAULT_OUTPUT_PATH = REPO_ROOT / "research" / "learning_rule.md"


def t90(df: int) -> float:
    z = 1.2815515655446004
    return z + (z**3 + z) / (4 * df) + (5 * z**5 + 16 * z**3 + 3 * z) / (96 * df**2)


def _table_exists(connection: sqlite3.Connection, table: str) -> bool:
    return connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
    ).fetchone() is not None


def _positions(connection: sqlite3.Connection, key: str) -> Iterator[tuple[str, str | None, float | None]]:
    book, _, name = key.partition(":")
    if book not in ("bond", "price_target", "copy"):
        return
    table = f"{book}_book_positions"
    if not _table_exists(connection, table):
        return

    if book == "copy":
        for slug, condition_id, settled_at, pnl in connection.execute("""
            SELECT event_slug, condition_id, settled_at, pnl
            FROM copy_book_positions WHERE wallet_name = ?
        """, (name,)):
            yield slug or condition_id, settled_at, pnl
    elif book == "bond":
        from andy_trader.bond_book import strategy_slice

        for event_id, market_id, title, side, settled_at, pnl in connection.execute("""
            SELECT event_id, market_id, title, side, settled_at, pnl FROM bond_book_positions
        """):
            if strategy_slice(title, side) == name:
                yield event_id or market_id, settled_at, pnl
    else:
        for event_id, market_id, settled_at, pnl in connection.execute("""
            SELECT event_id, market_id, settled_at, pnl FROM price_target_book_positions
        """):
            yield event_id or market_id, settled_at, pnl


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _event_results(connection: sqlite3.Connection, key: str, now: datetime) -> list[float]:
    totals: dict[str, float | None] = {}
    for event_id, settled_at, pnl in _positions(connection, key):
        total = totals.get(event_id, 0.0)
        if total is None:
            continue
        # One unsettled or too-recent position disqualifies the whole event.
        if not settled_at or pnl is None or _utc(datetime.fromisoformat(settled_at)) >= now:
            totals[event_id] = None
        else:
            totals[event_id] = total + pnl
    return [total for total in totals.values() if total is not None]


def _decision(results: list[float]) -> tuple[str, int, float | None, float | None]:
    events = len(results)
    if not events:
        return "normal", 0, None, None
    average = mean(results)
    upper90 = average + t90(events - 1) * stdev(results, xbar=average) / sqrt(events) if events > 1 else None
    if events >= MIN_EVENTS_TO_CUT and upper90 is not None and upper90 < 0:
        decision = "cut"
    elif average < 0:
        decision = "would_halve"
    else:
        decision = "normal"
    return decision, events, average, upper90


def _applied(key: str, decision: str) -> bool:
    return APPLY and key not in NEVER_CUT and decision == "cut"


def _journal(connection: sqlite3.Connection, key: str, now: datetime, decision: str,
             events: int, average: float | None, upper90: float | None) -> None:
    connection.execute("""
        CREATE TABLE IF NOT EXISTS learning_rule_journal (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            decided_at TEXT NOT NULL,
            strategy_key TEXT NOT NULL,
            decision TEXT NOT NULL,
            events INTEGER NOT NULL,
            mean REAL,
            upper90 REAL,
            applied INTEGER NOT NULL,
            reason TEXT NOT NULL
        )
    """)
    previous = connection.execute("""
        SELECT decision FROM learning_rule_journal WHERE strategy_key = ? ORDER BY id DESC LIMIT 1
    """, (key,)).fetchone()
    if previous is not None and previous[0] == decision:
        return

    reason = f"{decision}: {events} events"
    if average is not None:
        reason += f", mean {average:.2f}"
    if upper90 is not None:
        reason += f", upper90 {upper90:.2f}"
    with connection:
        connection.execute("""
            INSERT INTO learning_rule_journal (decided_at, strategy_key, decision, events,
                                               mean, upper90, applied, reason)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, (now.isoformat(), key, decision, events, average, upper90, int(_applied(key, decision)), reason))


def evaluate(connection: sqlite3.Connection, key: str, now: datetime | None = None) -> str:
    """Return the decision and journal it if it changed for this key."""
    now = _utc(now) if now is not None else datetime.now(UTC)
    decision, _, _, _ = _evaluate(connection, key, now, write_journal=True)
    return decision


def _evaluate(connection: sqlite3.Connection, key: str, now: datetime, *,
              write_journal: bool) -> tuple[str, int, float | None, float | None]:
    stats = _decision(_event_results(connection, key, now))
    if write_journal:
        _journal(connection, key, now, *stats)
    return stats


def is_cut(connection: sqlite3.Connection, key: str, now: datetime | None = None) -> bool:
    """Evaluate the rule even when applying cuts is disabled."""
    return _applied(key, evaluate(connection, key, now))


def _strategy_keys(connection: sqlite3.Connection) -> list[str]:
    keys = set()
    if _table_exists(connection, "bond_book_positions"):
        from andy_trader.bond_book import strategy_slice

        keys.update(f"bond:{strategy_slice(title, side)}" for title, side in connection.execute(
            "SELECT DISTINCT title, side FROM bond_book_positions"
        ))
    if _table_exists(connection, "copy_book_positions"):
        keys.update(f"copy:{name}" for (name,) in connection.execute(
            "SELECT DISTINCT wallet_name FROM copy_book_positions"
        ))
    if _table_exists(connection, "price_target_book_positions") and connection.execute(
        "SELECT 1 FROM price_target_book_positions LIMIT 1"
    ).fetchone() is not None:
        keys.add("price_target")
    return sorted(keys)


def _stat(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.2f}"


def _row(*cells: object) -> str:
    return "| " + " | ".join(
        str(cell).replace("|", "\\|").replace("\r", " ").replace("\n", " ") for cell in cells
    ) + " |"


def _report(connection: sqlite3.Connection, now: datetime, *, write_journal: bool) -> str:
    lines = [
        "# Learning Rule",
        "",
        f"Evaluated at {now.isoformat()}",
        "",
        "| Key | Decision | Settled events | Mean | Upper90 | Applied |",
        "| --- | --- | ---: | ---: | ---: | ---: |",
    ]
    for key in _strategy_keys(connection):
        decision, events, average, upper90 = _evaluate(connection, key, now, write_journal=write_journal)
        lines.append(_row(key, decision, events, _stat(average), _stat(upper90), int(_applied(key, decision))))

    lines.extend(("", "## Recent journal (newest first)", ""))
    if _table_exists(connection, "learning_rule_journal"):
        lines.extend((
            "| ID | Decided at | Key | Decision | Settled events | Mean | Upper90 | Applied | Reason |",
            "| ---: | --- | --- | --- | ---: | ---: | ---: | ---: | --- |",
        ))
        for row in connection.execute("""
            SELECT id, decided_at, strategy_key, decision, events, mean, upper90, applied, reason
            FROM learning_rule_journal ORDER BY id DESC LIMIT 20
        """):
            entry_id, decided_at, key, decision, events, average, upper90, applied, reason = row
            lines.append(_row(entry_id, decided_at, key, decision, events, _stat(average), _stat(upper90),
                              applied, reason))
    else:
        lines.append("No journal entries.")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="Print the report and write nothing")
    args = parser.parse_args(argv)
    database = default_database_path().resolve()
    mode = "ro" if args.dry_run else "rw"
    try:
        with closing(sqlite3.connect(
            f"{database.as_uri()}?mode={mode}", uri=True, timeout=BUSY_TIMEOUT_SECONDS
        )) as connection:
            report = _report(connection, datetime.now(UTC), write_journal=not args.dry_run)
        if args.dry_run:
            print(report, end="")
        else:
            DEFAULT_OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
            DEFAULT_OUTPUT_PATH.write_text(report, encoding="utf-8")
    except (OSError, sqlite3.Error) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
