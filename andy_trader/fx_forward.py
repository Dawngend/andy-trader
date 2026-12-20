"""Log and score paper FX signals against subsequent ECB daily closes."""

import argparse
from bisect import bisect_right
from contextlib import closing
from datetime import UTC, date, datetime
from itertools import groupby
from math import prod, sqrt
from pathlib import Path
from statistics import fmean, pstdev

from andy_trader import collect_forex, fx_backtest, fx_strategies
from andy_trader.instruments import list_instruments
from andy_trader.store import connect, default_database_path

_SCHEMA = """
CREATE TABLE IF NOT EXISTS fx_signals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    instrument TEXT NOT NULL,
    label TEXT NOT NULL,
    close_date TEXT NOT NULL,
    position INTEGER NOT NULL CHECK (position IN (-1, 0, 1)),
    reference_close REAL NOT NULL,
    created_at TEXT NOT NULL,
    outcome_date TEXT,
    outcome_close REAL,
    gross_return REAL,
    settled_at TEXT,
    UNIQUE (instrument, label, close_date)
)
"""


def log_signals(connection, instruments, now):
    """Return (inserted, skipped for a future close); duplicates are unchanged."""
    now = now.astimezone(UTC)
    today, created_at = now.date(), now.isoformat()
    candidates = [variant for name in fx_strategies.STRATEGIES for variant in fx_strategies.expand(name)]
    logged = skipped = 0
    with connection:
        connection.execute(_SCHEMA)
        for instrument in instruments:
            dates, closes = fx_backtest.load_daily_closes(connection, instrument)
            if not dates:
                continue
            if dates[-1] > today:
                skipped += len(candidates)
                continue
            close_date = dates[-1].isoformat()
            existing = {label for (label,) in connection.execute(
                "SELECT label FROM fx_signals WHERE instrument = ? AND close_date = ?",
                (instrument, close_date),
            )}
            logged += connection.executemany(
                """
                INSERT OR IGNORE INTO fx_signals
                    (instrument, label, close_date, position, reference_close, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    (instrument, label, close_date, strategy(closes)[-1], closes[-1], created_at)
                    for label, strategy in candidates if label not in existing
                ),
            ).rowcount
    return logged, skipped


def settle_signals(connection, now):
    settled_at = now.astimezone(UTC).isoformat()
    settled = 0
    with connection:
        connection.execute(_SCHEMA)
        pending = connection.execute(
            """
            SELECT instrument, id, close_date, position, reference_close
            FROM fx_signals WHERE outcome_date IS NULL ORDER BY instrument
            """
        ).fetchall()
        for instrument, signals in groupby(pending, key=lambda row: row[0]):
            dates, closes = fx_backtest.load_daily_closes(connection, instrument)
            for _, signal_id, close_date, position, reference_close in signals:
                next_index = bisect_right(dates, date.fromisoformat(close_date))
                if next_index == len(dates):
                    continue
                outcome_close = closes[next_index]
                gross_return = position * (outcome_close / reference_close - 1)
                settled += connection.execute(
                    """
                    UPDATE fx_signals
                    SET outcome_date = ?, outcome_close = ?, gross_return = ?, settled_at = ?
                    WHERE id = ? AND outcome_date IS NULL
                    """,
                    (dates[next_index].isoformat(), outcome_close, gross_return, settled_at, signal_id),
                ).rowcount
    return settled


def _net_returns(signals, half_cost):
    previous = 0
    for _, _, position, gross_return in signals:
        yield gross_return - abs(position - previous) * half_cost
        previous = position


def forward_scoreboard(connection, *, round_trip_cost_bps, min_days):
    connection.execute(_SCHEMA)
    signals = connection.execute(
        """
        SELECT instrument, label, position, gross_return FROM fx_signals
        WHERE outcome_date IS NOT NULL ORDER BY instrument, label, close_date
        """
    )
    half_cost = round_trip_cost_bps / 2 / 10_000
    rows = []
    for (instrument, label), group in groupby(signals, key=lambda row: (row[0], row[1])):
        returns = list(_net_returns(group, half_cost))
        days = len(returns)
        enough_days = days >= min_days
        volatility = pstdev(returns) if enough_days else 0
        rows.append(dict(
            instrument=instrument, label=label, days=days,
            net_return=prod(1 + value for value in returns) - 1,
            sharpe=fmean(returns) / volatility * sqrt(252) if volatility else None,
            enough_days=enough_days,
        ))
    rows.sort(key=lambda row: (row["sharpe"] is None, -(row["sharpe"] or 0)))
    return rows


def print_scoreboard(rows, top):
    for title, section in (("Best", rows[:top]), ("Worst", rows[-top:] if top else [])):
        print(f"{title} by Sharpe")
        print(f"{'Instrument':<12} {'Label':<54} {'Days':>5} {'Net return':>12} {'Sharpe':>9}")
        for row in section:
            sharpe = "--" if row["sharpe"] is None else f"{row['sharpe']:.2f}"
            print(f"{row['instrument']:<12} {row['label']:<54} {row['days']:>5} "
                  f"{row['net_return']:>12.2%} {sharpe:>9}")
    below = sum(not row["enough_days"] for row in rows)
    print(f"Labels with fewer than min_days settled days: {below}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--collect", action="store_true")
    parser.add_argument("--db", type=Path)
    parser.add_argument("--cost-bps", type=float)
    parser.add_argument("--min-days", type=int)
    parser.add_argument("--instruments")
    args = parser.parse_args(argv)

    instruments = ([item.instrument for item in list_instruments("forex")]
                   if args.instruments is None else [name.strip() for name in args.instruments.split(",")])
    if args.collect:
        collector_args = ["--skip-bybit"]
        if args.db is not None:
            collector_args.extend(("--db", str(args.db)))
        collect_forex.main(collector_args)
    now = datetime.now(UTC)
    with closing(connect(args.db or default_database_path())) as connection:
        settled = settle_signals(connection, now)
        logged, skipped = log_signals(connection, instruments, now)
        print(f"FX signals: {logged} logged, {skipped} skipped, {settled} settled")
        if args.cost_bps is not None and args.min_days is not None:
            rows = forward_scoreboard(connection, round_trip_cost_bps=args.cost_bps, min_days=args.min_days)
            print_scoreboard(rows, top=5)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
