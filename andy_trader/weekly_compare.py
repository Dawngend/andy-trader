"""A weekly report: are the coin trend books better than the calm stock, bond and gold mix?

Paper money only. This only reads the database.
"""

from contextlib import closing
from datetime import date
import sqlite3
from pathlib import Path

from andy_trader import dashboard
from andy_trader.total_pnl import _table_exists

CRYPTO_BOOKS = ("trend40", "trend_vote", "trend40_nostop", "acct500", "opus")
CALM_MIX = "calm mix"
MIN_DAYS = 60


def read_crypto_book(connection, book):
    """{day: value}, the last value saved on each day."""
    if not _table_exists(connection, "total_pnl_snapshots"):
        return {}
    rows = connection.execute("""
        SELECT recorded_at, value FROM total_pnl_snapshots
        WHERE group_name = ? AND value IS NOT NULL ORDER BY recorded_at
    """, (book,))
    return {stamp[:10]: value for stamp, value in rows}


def read_calm_mix(connection):
    if not _table_exists(connection, "grow_book_days"):
        return {}
    return dict(connection.execute("SELECT day, worth FROM grow_book_days ORDER BY day"))


def read_btc(connection):
    """{day: close} from the stored daily candles."""
    if not _table_exists(connection, "crypto_observations"):
        return {}
    rows = connection.execute("""
        SELECT open_time, close FROM crypto_observations
        WHERE instrument = 'BTC-USD' AND venue = 'bybit' AND interval = '1d'
          AND degraded = 0 AND close IS NOT NULL
        ORDER BY last_seen_at
    """)
    return {open_time[:10]: close for open_time, close in rows}


def common_days(first, second):
    """The days both books have a value for, oldest first."""
    return sorted(set(first) & set(second))


def return_pct(values):
    return (values[-1] / values[0] - 1) * 100


def worst_fall_pct(values):
    worst, peak = 0.0, values[0]
    for value in values:
        peak = max(peak, value)
        worst = min(worst, (value / peak - 1) * 100)
    return worst


def share_of_days_up_pct(values):
    """Of the days after the first, how many ended higher than the day before."""
    steps = list(zip(values, values[1:]))
    return 100 * sum(after > before for before, after in steps) / len(steps)


def _row(name, values):
    return f"| {name} | {return_pct(values):+.1f}% | {worst_fall_pct(values):.1f}% | {share_of_days_up_pct(values):.0f}% |"


def _table(rows):
    header = ["| Book | Return | Worst fall from a peak | Days up |", "|---|---|---|---|"]
    return "\n".join(header + rows)


def _days_line(days):
    if not days:
        return "Common days: 0."
    span = (date.fromisoformat(days[-1]) - date.fromisoformat(days[0])).days + 1
    return f"Common days: {len(days)} (first {days[0]}, last {days[-1]}, {span} calendar days)."


def _verdict(book, book_return, calm_return):
    gap = round(book_return - calm_return, 1)
    if gap == 0:
        return f"- {book} is level with the calm mix (under 0.05 percentage points apart)."
    side = "ahead of" if gap > 0 else "behind"
    return f"- {book} is {side} the calm mix by {abs(gap):.1f} percentage points."


def _pair_section(book, book_values, calm_values, btc):
    """One trend book against the calm mix, on the days only these two share."""
    days = common_days(book_values, calm_values)
    lines = [f"## {book} against the calm mix", "", _days_line(days), ""]
    if len(days) < 2:
        return lines + [f"Too early to tell (fewer than {MIN_DAYS} common days).", ""]
    book_series = [book_values[day] for day in days]
    calm_series = [calm_values[day] for day in days]
    rows = [_row(book, book_series), _row(CALM_MIX, calm_series)]
    if all(day in btc for day in days):
        rows.append(_row("Holding BTC", [btc[day] for day in days]))
    else:
        rows.append("| Holding BTC | not available | not available | not available |")
    if len(days) < MIN_DAYS:
        lines += [f"Too early to tell (fewer than {MIN_DAYS} common days).", ""]
    lines.append(_table(rows))
    if len(days) >= MIN_DAYS:
        lines += ["", _verdict(book, return_pct(book_series), return_pct(calm_series))]
    return lines + [""]


def build_report(database_path):
    lines = ["# Weekly trend books against the calm mix", "", "Paper money only. One value per book per day, the last of the day."]
    if not Path(database_path).is_file():
        return "\n".join(lines + ["", "The database is missing, so there is nothing to compare."]) + "\n"
    with closing(dashboard._read_only(Path(database_path))) as connection:
        books = {book: read_crypto_book(connection, book) for book in CRYPTO_BOOKS}
        calm = read_calm_mix(connection)
        btc = read_btc(connection)

    lines += [""] + [f"No data for {name}: it is left out." for name, values in books.items() if not values]
    if not calm:
        lines.append(f"No data for {CALM_MIX}: there is nothing to compare the books with.")
        return "\n".join(lines) + "\n"
    lines.append("")
    for book, values in books.items():
        if values:
            lines += _pair_section(book, values, calm, btc)
    return "\n".join(lines).rstrip("\n") + "\n"
