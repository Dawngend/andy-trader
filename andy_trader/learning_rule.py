"""Decide when a paper strategy should stop opening positions."""
from __future__ import annotations

from datetime import UTC, datetime
from math import sqrt
import sqlite3
from statistics import mean, stdev
from typing import Iterator

MIN_EVENTS_TO_CUT = 30
APPLY = True
NEVER_CUT: set[str] = set()


def t90(df: int) -> float:
    z = 1.2815515655446004
    return z + (z**3 + z) / (4 * df) + (5 * z**5 + 16 * z**3 + 3 * z) / (96 * df**2)


def _positions(connection: sqlite3.Connection, key: str) -> Iterator[tuple[str, str | None, float | None]]:
    book, _, name = key.partition(":")
    if book not in ("bond", "price_target", "copy"):
        return
    table = f"{book}_book_positions"
    if not connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
    ).fetchone():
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
    decision, events, average, upper90 = _decision(_event_results(connection, key, now))
    _journal(connection, key, now, decision, events, average, upper90)
    return decision


def is_cut(connection: sqlite3.Connection, key: str, now: datetime | None = None) -> bool:
    """Evaluate the rule even when applying cuts is disabled."""
    return _applied(key, evaluate(connection, key, now))
