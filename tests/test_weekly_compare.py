"""Tests for the weekly report of trend books against the calm mix. They use a small temporary database."""

from contextlib import closing
from datetime import date, timedelta

import pytest

from andy_trader.grow_book import initialize_grow_book
from andy_trader.store import connect
from andy_trader.total_pnl import create_snapshot_table
from andy_trader.weekly_compare import (
    build_report, return_pct, share_of_days_up_pct, worst_fall_pct,
)

FIRST = date(2026, 10, 1)


def _day(number):
    return (FIRST + timedelta(days=number)).isoformat()


@pytest.fixture
def database(tmp_path):
    path = tmp_path / "test.db"
    with closing(connect(path)) as connection:
        create_snapshot_table(connection)
        initialize_grow_book(connection)
        connection.commit()
    return path


def _add_book(path, book, values):
    """values is {day number: value}. Two snapshots on each day, so only the last one should count."""
    with closing(connect(path)) as connection:
        for number, value in values.items():
            for hour, shown in ((8, value - 999), (20, value)):
                connection.execute(
                    "INSERT INTO total_pnl_snapshots VALUES (?, ?, 1000, ?, 0, 0)",
                    (f"{_day(number)}T{hour:02d}:00:00+00:00", book, shown))
        connection.commit()


def _add_calm_mix(path, values):
    with closing(connect(path)) as connection:
        for number, worth in values.items():
            connection.execute("INSERT INTO grow_book_days VALUES (?, ?, 0, 0, 0, 0, 0)", (_day(number), worth))
        connection.commit()


def _add_btc(path, closes):
    with closing(connect(path)) as connection:
        for number, close in closes.items():
            connection.execute(
                "INSERT INTO crypto_observations (content_hash, instrument, venue, interval, open_time, close, "
                "first_seen_at, last_seen_at) VALUES (?, 'BTC-USD', 'bybit', '1d', ?, ?, 'x', 'x')",
                (f"btc{number}", _day(number), close))
        connection.commit()


def _fill_all(path, days):
    for book in ("trend40", "trend_vote", "trend40_nostop", "acct500", "opus"):
        _add_book(path, book, {number: 1000 + number for number in range(days)})
    _add_calm_mix(path, {number: 10_000 + number for number in range(days)})


def test_known_return_and_worst_fall():
    values = [100, 120, 90, 110]
    assert return_pct(values) == pytest.approx(10)
    assert worst_fall_pct(values) == pytest.approx(-25)
    assert share_of_days_up_pct(values) == pytest.approx(200 / 3)


def test_each_pair_uses_only_its_own_common_days(database):
    # The calm mix starts on day 2. trend40 has no day 5 and wild values on days 0 and 1. opus has a crash on day 0.
    _add_calm_mix(database, {n: 10_000 + n for n in range(2, 10)})
    _add_book(database, "trend40", {0: 5000, 1: 1} | {n: 1000 + n for n in range(2, 10) if n != 5})
    _add_book(database, "opus", {0: 1} | {n: 2000 for n in range(1, 10)})
    report = build_report(database)
    trend_part = report.split("## trend40")[1].split("## opus")[0]
    opus_part = report.split("## opus")[1]
    assert "Common days: 7 (first 2026-10-03, last 2026-10-10, 8 calendar days)" in trend_part
    assert "| trend40 | +0.7% | 0.0% |" in trend_part  # 1002 to 1009 only
    assert "| calm mix | +0.1% | 0.0% |" in trend_part
    assert "Common days: 8 (first 2026-10-03, last 2026-10-10, 8 calendar days)" in opus_part
    assert "| opus | +0.0% | 0.0% | 0% |" in opus_part  # the day 0 crash is outside the window


def test_no_shared_day_still_says_too_early(database):
    _add_calm_mix(database, {0: 10_000})
    _add_book(database, "trend40", {5: 1000})
    report = build_report(database)
    assert "Common days: 0." in report and "Too early to tell" in report


def test_one_shared_day_shows_the_count_and_no_metrics(database):
    _add_calm_mix(database, {3: 10_000})
    _add_book(database, "trend40", {3: 1000})
    report = build_report(database)
    assert "Common days: 1 (first 2026-10-04, last 2026-10-04, 1 calendar days)" in report
    assert "Too early to tell" in report and "| trend40 |" not in report


def test_a_tie_is_not_called_ahead_or_behind(database):
    _add_calm_mix(database, {n: 10_000 + 10 * n for n in range(60)})
    _add_book(database, "trend40", {n: 1000 + n for n in range(60)})
    report = build_report(database)
    assert "trend40 is level with the calm mix" in report
    assert "by 0.0 percentage points" not in report


def test_the_last_value_of_the_day_is_used(database):
    _fill_all(database, 5)
    report = build_report(database)
    assert "| trend40 | +0.4% |" in report  # 1000 to 1004, not the morning value


def test_an_empty_book_gets_a_line_and_no_number(database):
    _fill_all(database, 5)
    with closing(connect(database)) as connection:
        connection.execute("DELETE FROM total_pnl_snapshots WHERE group_name = 'opus'")
        connection.commit()
    report = build_report(database)
    assert "No data for opus: it is left out." in report
    assert "| opus |" not in report


def test_missing_tables_give_a_clear_line(tmp_path):
    path = tmp_path / "empty.db"
    with closing(connect(path)) as connection:
        connection.commit()
    report = build_report(path)
    assert "No data for trend40" in report
    assert "No data for calm mix" in report


def test_missing_database_gives_a_clear_line(tmp_path):
    assert "database is missing" in build_report(tmp_path / "nothing.db")


def test_too_early_to_tell_with_few_days(database):
    _fill_all(database, 30)
    report = build_report(database)
    assert "Too early to tell" in report
    assert "ahead of" not in report and "behind" not in report


def test_a_claim_is_made_from_60_days(database):
    _fill_all(database, 60)
    report = build_report(database)
    assert "Too early to tell" not in report
    assert "trend40 is ahead of the calm mix by 5.3 percentage points." in report  # +5.9% against +0.6%


def test_btc_is_shown_when_candles_cover_every_day(database):
    _fill_all(database, 5)
    _add_btc(database, {number: 100 + 10 * number for number in range(5)})
    assert "| Holding BTC | +40.0% |" in build_report(database)


def test_btc_not_available_when_a_day_has_no_candle(database):
    _fill_all(database, 5)
    _add_btc(database, {number: 100 for number in (0, 1, 2, 4)})
    assert "| Holding BTC | not available |" in build_report(database)


def test_output_cannot_be_the_database(database):
    from run_weekly_compare import main
    with pytest.raises(SystemExit):
        main(["--database", str(database), "--output", str(database)])
    assert database.stat().st_size > 0 and database.read_bytes().startswith(b"SQLite format 3")


def test_a_zero_start_is_not_available_and_does_not_stop_the_report(database):
    _add_calm_mix(database, {n: 10_000 + n for n in range(60)})
    _add_book(database, "trend40", {n: n for n in range(60)})
    _add_book(database, "opus", {n: 1000 + n for n in range(60)})
    report = build_report(database)
    assert "| trend40 | not available | not available |" in report
    assert "No verdict for trend40" in report
    assert "opus is ahead of the calm mix" in report
    assert return_pct([0, 5]) is None and worst_fall_pct([0, 5]) is None


def test_a_drop_to_zero_after_a_peak_is_a_full_fall():
    assert worst_fall_pct([100, 200, 0]) == pytest.approx(-100)
    assert return_pct([100, 200, 0]) == pytest.approx(-100)


def test_btc_is_reported_for_short_windows(database):
    _add_calm_mix(database, {3: 10_000})
    _add_book(database, "trend40", {3: 1000})
    assert "Holding BTC: not available" in build_report(database)
    _add_btc(database, {3: 100})
    report = build_report(database)
    assert "Holding BTC: covered, but one common day" in report and "Too early to tell" in report
    _add_book(database, "opus", {9: 1000})  # shares no day with the calm mix
    no_days = build_report(database).split("## opus")[1]
    assert "Common days: 0." in no_days and "Holding BTC: not available" in no_days
