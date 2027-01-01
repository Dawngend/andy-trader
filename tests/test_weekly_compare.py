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


def test_only_the_common_days_are_compared(database):
    _fill_all(database, 10)
    with closing(connect(database)) as connection:
        connection.execute("DELETE FROM grow_book_days WHERE day < ?", (_day(2),))  # the calm mix starts on day 2
        connection.execute(
            "DELETE FROM total_pnl_snapshots WHERE group_name = 'trend40' AND recorded_at LIKE ?", (_day(5) + "%",))
        connection.commit()  # trend40 has no value on day 5
    report = build_report(database)
    assert "Common days: 7 (first 2026-10-03, last 2026-10-10, 8 calendar days)" in report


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
    assert "not enough common days" in report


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
