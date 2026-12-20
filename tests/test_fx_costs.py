from contextlib import closing
from datetime import UTC, datetime, timedelta, timezone

import pytest

from andy_trader.fx_costs import (
    count_rollovers,
    measured_spread_bps,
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


@pytest.mark.parametrize("rollover", [
    datetime(2026, 1, 9, 22, tzinfo=UTC),
    datetime(2026, 7, 10, 21, tzinfo=UTC),
])
def test_friday_rollover_boundaries_in_winter_and_summer(rollover):
    minute = timedelta(minutes=1)
    assert count_rollovers(rollover - minute, rollover - minute) == 0
    assert count_rollovers(rollover - minute, rollover) == 1
    assert count_rollovers(rollover, rollover + minute) == 0
    assert count_rollovers(rollover - minute, rollover + minute) == 1


def test_count_rollovers_tracks_the_local_clock_across_dst():
    entry = datetime(2026, 3, 7, 22, tzinfo=UTC)
    exit = datetime(2026, 3, 8, 21, tzinfo=UTC)
    assert count_rollovers(entry, exit) == 1


def test_swap_uses_the_rate_for_the_side_without_a_default_triple_day():
    monday = datetime(2026, 1, 5, 22, tzinfo=UTC)
    assert swap_cost_bps("long", 0.5, -0.25, 3, first_rollover=monday) == 1.5
    assert swap_cost_bps("short", 0.5, -0.25, 3, first_rollover=monday) == -0.75


def test_swap_counts_only_the_supplied_new_york_weekday_triple():
    # The supplied timestamp is Tuesday, but the rollover is Monday in New York.
    first = datetime(2026, 1, 6, 0, tzinfo=timezone(timedelta(hours=2)))
    assert swap_cost_bps("long", 0.5, -0.25, 3, 0, first) == 2.5
    assert swap_cost_bps("long", 0.5, -0.25, 3, 3, first) == 1.5
    assert swap_cost_bps("short", 0.5, -0.25, 8, 0, first) == -3.0


def test_swap_requires_a_first_rollover_when_counting_triple_days():
    with pytest.raises(ValueError, match="first_rollover"):
        swap_cost_bps("long", 0.5, -0.25, 3, triple_swap_weekday=2)
    assert swap_cost_bps("long", 0.5, -0.25, 0, triple_swap_weekday=2) == 0.0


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
