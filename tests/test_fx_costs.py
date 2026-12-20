from contextlib import closing
from datetime import UTC, datetime, timedelta, timezone

import pytest

from andy_trader.fx_costs import (
    count_rollovers,
    measured_spread_bps,
    next_rollover_after,
    rollover_times,
    round_trip_bps,
    spread_cost_bps,
    spread_for,
    swap_cost_bps,
)
from andy_trader.store import Candle, connect, record_observations


def test_round_trip_pays_one_spread_two_slippages_and_swap():
    assert spread_cost_bps(1.5) == 1.5
    assert round_trip_bps(1.5, 0.5) == 2.5
    assert round_trip_bps(1.5, 0.5, -0.25) == 2.25


@pytest.mark.parametrize("month,monday,utc_close", [(1, 5, 22), (7, 6, 21)])
def test_full_new_york_week_has_five_rollovers_in_winter_and_summer(month, monday, utc_close):
    entry = datetime(2026, month, monday, utc_close - 7, tzinfo=UTC)
    exit = entry + timedelta(days=7)
    assert rollover_times(entry, exit) == [
        datetime(2026, month, day, utc_close, tzinfo=UTC)
        for day in range(monday, monday + 5)
    ]
    assert count_rollovers(entry, exit) == 5


@pytest.mark.parametrize("entry,exit,expected", [
    ((9, 21), (12, 15), [(9, 22)]),  # Friday 16:00 to Monday 10:00 NY
    ((9, 23), (13, 23), [(12, 22), (13, 22)]),  # Friday 18:00 to Tuesday 18:00 NY
    ((9, 22), (12, 22), [(12, 22)]),  # Exclude entry close, include exit close
    ((10, 15), (11, 23), []),  # Entirely on the weekend
    ((12, 22), (12, 22), []),  # No time elapsed, even at a close
])
def test_rollover_times_skip_weekends_and_respect_boundaries(entry, exit, expected):
    entry = datetime(2026, 1, *entry, tzinfo=UTC)
    exit = datetime(2026, 1, *exit, tzinfo=UTC)
    assert rollover_times(entry, exit) == [datetime(2026, 1, *stamp, tzinfo=UTC) for stamp in expected]
    assert count_rollovers(entry, exit) == len(expected)


def test_rollovers_follow_the_new_york_clock_across_dst():
    friday = datetime(2026, 3, 6, 22, tzinfo=UTC)
    monday = datetime(2026, 3, 9, 21, tzinfo=UTC)
    entry = friday - timedelta(minutes=1)
    assert next_rollover_after(entry) == friday
    assert next_rollover_after(friday) == monday
    assert rollover_times(entry, monday) == [friday, monday]
    assert count_rollovers(entry, monday) == 2


def test_rollover_times_reject_exit_before_entry():
    entry = datetime(2026, 1, 5, 22, tzinfo=UTC)
    with pytest.raises(ValueError, match="exit cannot precede entry"):
        rollover_times(entry, entry - timedelta(minutes=1))


def test_swap_prices_five_weekday_rollovers_with_or_without_a_triple_day():
    monday = datetime(2026, 1, 5, 22, tzinfo=UTC)
    assert swap_cost_bps("long", 1.0, -1.0, 5, 2, monday) == 7.0
    assert swap_cost_bps("long", 1.0, -1.0, 5) == 5.0
    assert swap_cost_bps("short", 1.0, -1.0, 5, 2, monday) == -7.0


def test_swap_counts_only_the_supplied_new_york_weekday_triple():
    # The supplied timestamp is Tuesday, but the rollover is Monday in New York.
    first = datetime(2026, 1, 6, 0, tzinfo=timezone(timedelta(hours=2)))
    assert swap_cost_bps("long", 0.5, -0.25, 3, 0, first) == 2.5
    assert swap_cost_bps("long", 0.5, -0.25, 3, 3, first) == 1.5
    assert swap_cost_bps("short", 0.5, -0.25, 6, 0, first) == -2.5


def test_swap_requires_a_first_rollover_when_counting_triple_days():
    with pytest.raises(ValueError, match="first_rollover"):
        swap_cost_bps("long", 0.5, -0.25, 3, triple_swap_weekday=2)
    assert swap_cost_bps("long", 0.5, -0.25, 0, triple_swap_weekday=2) == 0.0


@pytest.mark.parametrize("weekday", [5, 6])
def test_swap_rejects_weekend_triple_weekdays(weekday):
    monday = datetime(2026, 1, 5, 22, tzinfo=UTC)
    with pytest.raises(ValueError, match="triple_swap_weekday"):
        swap_cost_bps("long", 1.0, -1.0, 5, weekday, monday)


@pytest.mark.parametrize("first", [
    datetime(2026, 1, 5, 21, 59, tzinfo=UTC),
    datetime(2026, 1, 5, 22, 0, 1, tzinfo=UTC),
    datetime(2026, 1, 10, 22, tzinfo=UTC),
])
@pytest.mark.parametrize("triple_day", [None, 2])
def test_swap_rejects_first_rollover_outside_a_weekday_close(first, triple_day):
    with pytest.raises(ValueError, match="first_rollover"):
        swap_cost_bps("long", 1.0, -1.0, 1, triple_day, first)


def test_measured_spreads_use_utc_hours_non_null_rows_and_venue(tmp_path):
    with closing(connect(tmp_path / "spreads.db")) as connection:
        record_observations(connection, [
            Candle(instrument, venue, "1m", when, 1.0, 1.0, 1.0, 1.0, 1.0, spread_bps=spread)
            for instrument, venue, when, spread in [
                ("EUR-USD", "paper-a", "2026-01-05T09:05:00+00:00", 1.0),
                ("EUR-USD", "paper-a", "2026-01-12T09:59:00+00:00", 3.0),
                ("EUR-USD", "paper-b", "2026-01-05T12:00:00+03:00", 8.0),
                ("EUR-USD", "paper-a", "2026-01-06T09:00:00+00:00", 2.0),
                ("EUR-USD", "paper-b", "2026-01-13T09:00:00+00:00", 4.0),
                ("EUR-USD", "paper-a", "2026-01-07T09:00:00+00:00", 6.0),
                ("EUR-USD", "paper-a", "2026-01-14T09:00:00+00:00", None),
                ("BTC-USD", "paper-a", "2026-01-05T09:00:00+00:00", None),
                ("XAU-USD", "paper-a", "2026-01-05T09:00:00+00:00", 10.0),
            ]
        ])
        assert measured_spread_bps(connection, "EUR-USD", min_rows=2) == {9: 3.0, 33: 3.0}
        assert measured_spread_bps(connection, "EUR-USD", venue="paper-a", min_rows=2) == {9: 2.0}
        assert measured_spread_bps(connection, "BTC-USD", min_rows=1) == {}


def test_spread_for_uses_utc_hour_and_reports_missing_hours():
    sunday = datetime(2026, 1, 4, 21, tzinfo=timezone(timedelta(hours=-5)))
    assert spread_for({2: 1.5, 165: 4.0}, sunday) == 1.5
    assert spread_for({2: 1.5, 165: 4.0}, sunday + timedelta(hours=1)) is None
