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

from andy_trader.copy_bids import load_last_bids
from andy_trader.env import REPO_ROOT
from andy_trader.store import BUSY_TIMEOUT_SECONDS, default_database_path

# A decision turns to cut only when the event count crosses one of these, so checking
# on every pass does not cut a good strategy by chance.
CUT_CHECKPOINTS = (30, 60, 100, 200, 400)
# The one-copy-per-event limit started with commit 96c042b at this time. Before it, 51 copies
# of one game made 2,535.84 for dromedaryy, a single lucky match that would protect the wallet.
COPY_JUDGED_FROM = datetime(2026, 11, 18, 2, 15, 56, tzinfo=UTC)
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


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _judged(opened_at: str) -> bool:
    return _utc(datetime.fromisoformat(opened_at)) >= COPY_JUDGED_FROM


def _positions(connection: sqlite3.Connection,
               key: str) -> Iterator[tuple[str, str | None, float | None, float | None]]:
    """Yield event id, settled time, pnl and open value (at the last stored bid, copy book only)."""
    book, _, name = key.partition(":")
    if book not in ("bond", "price_target", "copy"):
        return
    table = f"{book}_book_positions"
    if not _table_exists(connection, table):
        return

    if book == "copy":
        last_bids = load_last_bids(connection)
        for slug, condition_id, token_id, opened_at, settled_at, pnl, shares, fill_price, fee in connection.execute("""
            SELECT event_slug, condition_id, token_id, opened_at, settled_at, pnl, shares, fill_price, fee
            FROM copy_book_positions WHERE wallet_name = ?
        """, (name,)):
            if _judged(opened_at):
                bid, read_at = last_bids.get(token_id, (None, None))
                # A bid read before the copy opened says nothing about the copy.
                if bid is None or _utc(datetime.fromisoformat(read_at)) < _utc(datetime.fromisoformat(opened_at)):
                    open_value = None
                else:
                    open_value = shares * (bid - fill_price) - fee
                yield slug or condition_id, settled_at, pnl, open_value
    elif book == "bond":
        from andy_trader.bond_book import strategy_slice

        for event_id, market_id, title, side, settled_at, pnl in connection.execute("""
            SELECT event_id, market_id, title, side, settled_at, pnl FROM bond_book_positions
        """):
            if strategy_slice(title, side) == name:
                yield event_id or market_id, settled_at, pnl, None
    else:
        for event_id, market_id, settled_at, pnl in connection.execute("""
            SELECT event_id, market_id, settled_at, pnl FROM price_target_book_positions
        """):
            yield event_id or market_id, settled_at, pnl, None


def _event_results(connection: sqlite3.Connection, key: str, now: datetime) -> tuple[list[float], int]:
    """Total result of each event, and how many open copies were left out for having no stored bid."""
    totals: dict[str, float | None] = {}
    without_bid = 0
    for event_id, settled_at, pnl, open_value in _positions(connection, key):
        if key.startswith("copy:") and not settled_at:
            if open_value is None:
                without_bid += 1
                continue
            result = open_value
        elif settled_at and _utc(datetime.fromisoformat(settled_at)) < now:
            result = pnl
        else:
            result = None
        total = totals.get(event_id, 0.0)
        # One position without a result disqualifies the whole event.
        totals[event_id] = None if total is None or result is None else total + result
    return [total for total in totals.values() if total is not None], without_bid


def _decision(results: list[float]) -> tuple[str, int, float | None, float | None]:
    events = len(results)
    if not events:
        return "normal", 0, None, None
    average = mean(results)
    upper90 = average + t90(events - 1) * stdev(results, xbar=average) / sqrt(events) if events > 1 else None
    if events >= CUT_CHECKPOINTS[0] and upper90 is not None and upper90 < 0:
        decision = "cut"
    elif average < 0:
        decision = "would_halve"
    else:
        decision = "normal"
    return decision, events, average, upper90


def _applied(key: str, decision: str | None) -> bool:
    return APPLY and key not in NEVER_CUT and decision == "cut"


def _checkpoint(events: int) -> int:
    """The highest cut checkpoint the event count has reached, 0 before the first."""
    return max((checkpoint for checkpoint in CUT_CHECKPOINTS if checkpoint <= events), default=0)


def _stored_checkpoint(connection: sqlite3.Connection, key: str) -> int | None:
    if not _table_exists(connection, "learning_rule_checkpoints"):
        return None
    row = connection.execute(
        "SELECT checkpoint FROM learning_rule_checkpoints WHERE strategy_key = ?", (key,)
    ).fetchone()
    return None if row is None else row[0]


def _save_checkpoint(connection: sqlite3.Connection, key: str, checkpoint: int) -> None:
    connection.execute("""
        CREATE TABLE IF NOT EXISTS learning_rule_checkpoints (
            strategy_key TEXT PRIMARY KEY,
            checkpoint INTEGER NOT NULL
        )
    """)
    connection.execute("""
        INSERT INTO learning_rule_checkpoints (strategy_key, checkpoint) VALUES (?, ?)
        ON CONFLICT(strategy_key) DO UPDATE SET checkpoint = excluded.checkpoint
    """, (key, checkpoint))


def _last_journaled(connection: sqlite3.Connection, key: str) -> tuple[str | None, int]:
    """The last journaled decision and its event count."""
    if not _table_exists(connection, "learning_rule_journal"):
        return None, 0
    row = connection.execute("""
        SELECT decision, events FROM learning_rule_journal WHERE strategy_key = ? ORDER BY id DESC LIMIT 1
    """, (key,)).fetchone()
    return (None, 0) if row is None else (row[0], row[1])


def _journal(connection: sqlite3.Connection, key: str, now: datetime, decision: str,
             events: int, average: float | None, upper90: float | None, without_bid: int = 0) -> None:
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
    reason = f"{decision}: {events} events"
    if average is not None:
        reason += f", mean {average:.2f}"
    if upper90 is not None:
        reason += f", upper90 {upper90:.2f}"
    if without_bid:
        reason += f", {without_bid} open positions without a stored bid left out"
    connection.execute("""
        INSERT INTO learning_rule_journal (decided_at, strategy_key, decision, events,
                                           mean, upper90, applied, reason)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
    """, (now.isoformat(), key, decision, events, average, upper90, int(_applied(key, decision)), reason))


def evaluate(connection: sqlite3.Connection, key: str, now: datetime | None = None) -> str:
    """Return the decision and journal it if it changed for this key."""
    now = _utc(now) if now is not None else datetime.now(UTC)
    return _evaluate(connection, key, now, write_journal=True)[0]


def _evaluate(connection: sqlite3.Connection, key: str, now: datetime, *,
              write_journal: bool) -> tuple[str, int, float | None, float | None, int]:
    """Return decision, events, mean, upper90 and the open copies left out for having no stored bid."""
    with connection:
        if write_journal:
            # Overlapping runs wait here, so each reads what the other saved, and the
            # checkpoint and the decision are saved together or not at all.
            connection.execute("BEGIN IMMEDIATE")
        results, without_bid = _event_results(connection, key, now)
        decision, events, average, upper90 = _decision(results)
        previous, previous_events = _last_journaled(connection, key)
        stored = _stored_checkpoint(connection, key)
        # Decisions journaled before checkpoints were stored still used up their checkpoint.
        last_checkpoint = _checkpoint(previous_events) if stored is None else stored
        checkpoint = max(last_checkpoint, _checkpoint(events))
        if previous == "cut":
            decision = "cut"  # Only a person lifts a cut.
        elif decision == "cut" and checkpoint == last_checkpoint:
            decision = "would_halve"
        if write_journal:
            if checkpoint != stored:
                _save_checkpoint(connection, key, checkpoint)
            if decision != previous:
                _journal(connection, key, now, decision, events, average, upper90, without_bid)
    return decision, events, average, upper90, without_bid


def is_cut(connection: sqlite3.Connection, key: str, now: datetime | None = None) -> bool:
    """Evaluate the rule even when applying cuts is disabled."""
    return _applied(key, evaluate(connection, key, now))


def stored_cut(connection: sqlite3.Connection, key: str) -> bool:
    """Whether the last journaled decision is a cut that applies. Reads only."""
    return _applied(key, _last_journaled(connection, key)[0])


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
        "| Key | Decision | Events | Mean | Upper90 | Applied | Open Without Bid |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: |",
    ]
    for key in _strategy_keys(connection):
        decision, events, average, upper90, without_bid = _evaluate(
            connection, key, now, write_journal=write_journal)
        lines.append(_row(key, decision, events, _stat(average), _stat(upper90),
                          int(_applied(key, decision)), without_bid))

    lines.extend(("", "## Recent journal (newest first)", ""))
    if _table_exists(connection, "learning_rule_journal"):
        lines.extend((
            "| ID | Decided at | Key | Decision | Events | Mean | Upper90 | Applied | Reason |",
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
