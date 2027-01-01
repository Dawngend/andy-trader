"""A weekly report: are the coin trend books better than the calm stock, bond and gold mix?

Paper money only. This only reads the database.
"""

from contextlib import closing
from datetime import date
from itertools import islice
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
    """None when the first value is not above zero: there is no starting point to measure from."""
    if values[0] <= 0:
        return None
    return (values[-1] / values[0] - 1) * 100


def worst_fall_pct(values):
    """None when the first value is not above zero, so the peak has no size to fall from."""
    if values[0] <= 0:
        return None
    worst, peak = 0.0, values[0]
    for value in values:
        peak = max(peak, value)
        worst = min(worst, (value / peak - 1) * 100)
    return worst


def share_of_days_up_pct(values):
    """Of the days after the first, how many ended higher than the day before."""
    up = sum(after > before for before, after in zip(values, islice(values, 1, None)))
    return 100 * up / (len(values) - 1)


def _format(number, template):
    return "not available" if number is None else template.format(number)


def _row(name, values):
    """The table line and the return, so the verdict can reuse the return."""
    book_return = return_pct(values)
    line = (f"| {name} | {_format(book_return, '{:+.1f}%')} | {_format(worst_fall_pct(values), '{:.1f}%')} "
            f"| {share_of_days_up_pct(values):.0f}% |")
    return line, book_return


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


def _btc_line(days, btc):
    """Said even for a short window, so a reader knows why BTC has no row."""
    if not days or not all(day in btc for day in days):
        return "Holding BTC: not available (the stored candles do not cover these days)."
    return "Holding BTC: covered, but one common day gives no return yet."


def _pair_section(book, book_values, calm_values, btc):
    """One trend book against the calm mix, on the days only these two share."""
    days = common_days(book_values, calm_values)
    lines = [f"## {book} against the calm mix", "", _days_line(days), ""]
    if len(days) < MIN_DAYS:
        lines += [f"Too early to tell (fewer than {MIN_DAYS} common days).", ""]
    if len(days) < 2:
        return lines + [_btc_line(days, btc), ""]
    book_series = [book_values[day] for day in days]
    calm_series = [calm_values[day] for day in days]
    book_row, book_return = _row(book, book_series)
    calm_row, calm_return = _row(CALM_MIX, calm_series)
    rows = [book_row, calm_row]
    if all(day in btc for day in days):
        rows.append(_row("Holding BTC", [btc[day] for day in days])[0])
    else:
        rows.append("| Holding BTC | not available | not available | not available |")
    lines.append(_table(rows))
    if len(days) >= MIN_DAYS and book_return is not None and calm_return is not None:
        lines += ["", _verdict(book, book_return, calm_return)]
    elif len(days) >= MIN_DAYS:
        lines += ["", f"No verdict for {book}: a book starts at zero, so its return is not available."]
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
