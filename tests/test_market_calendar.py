from datetime import UTC, datetime, timedelta

import pytest

from andy_trader.market_calendar import (
    add_trading_time,
    current_session_open,
    is_open,
    next_open,
    resolve_horizon,
    trading_age_minutes,
)


FX = "fx_ny_close"
FRIDAY_CLOSE = datetime(2026, 12, 18, 22, tzinfo=UTC)
SUNDAY_OPEN = datetime(2026, 12, 20, 22, tzinfo=UTC)
WEEKEND = datetime(2026, 12, 19, 12, tzinfo=UTC)
MINUTE = timedelta(minutes=1)


@pytest.mark.parametrize("close, reopening", [
    (FRIDAY_CLOSE, SUNDAY_OPEN),
    (datetime(2026, 6, 12, 21, tzinfo=UTC), datetime(2026, 6, 14, 21, tzinfo=UTC)),
])
def test_fx_weekly_boundaries_in_est_and_edt(close, reopening):
    assert is_open(FX, close - MINUTE)
    assert not is_open(FX, close)
    assert not is_open(FX, reopening - MINUTE)
    assert is_open(FX, reopening)
    assert current_session_open(FX, reopening) == reopening
    assert next_open(FX, reopening - MINUTE) == reopening


@pytest.mark.parametrize("calendar", [FX, "xau_ny_close"])
def test_daily_rollover_does_not_interrupt_the_weekly_session(calendar):
    monday_rollover = SUNDAY_OPEN + timedelta(days=1)
    assert is_open(calendar, monday_rollover)
    assert current_session_open(calendar, monday_rollover) == SUNDAY_OPEN
    assert next_open(calendar, monday_rollover) == monday_rollover
    assert resolve_horizon(calendar, monday_rollover - MINUTE, "2m") == monday_rollover + MINUTE
    assert not is_open(calendar, WEEKEND)
    assert next_open(calendar, WEEKEND) == SUNDAY_OPEN
    with pytest.raises(ValueError, match="closed"):
        current_session_open(calendar, WEEKEND)


def test_trading_age_excludes_weekend_closure():
    assert trading_age_minutes(FX, FRIDAY_CLOSE - MINUTE, SUNDAY_OPEN + MINUTE) == 2.0
    assert trading_age_minutes(FX, FRIDAY_CLOSE, SUNDAY_OPEN) == 0.0
    assert trading_age_minutes(FX, SUNDAY_OPEN, SUNDAY_OPEN + timedelta(seconds=30)) == 0.5


def test_trading_age_leaves_out_christmas_and_new_year():
    # Christmas 2026 is a Friday, so the week ends on Thursday 24 December at 17:00 New York.
    assert trading_age_minutes(FX, datetime(2026, 12, 24, 21, tzinfo=UTC), datetime(2026, 12, 27, 23, tzinfo=UTC)) == 120
    # New Year 2025 is a Wednesday: only the day between the two 17:00 closes is missing.
    assert trading_age_minutes(FX, datetime(2024, 12, 31, 21, tzinfo=UTC), datetime(2025, 1, 1, 23, tzinfo=UTC)) == 120
    assert trading_age_minutes(FX, datetime(2025, 1, 1, 10, tzinfo=UTC), datetime(2025, 1, 1, 12, tzinfo=UTC)) == 0


def test_market_is_closed_on_christmas_and_new_year():
    assert is_open(FX, datetime(2026, 12, 24, 21, 59, tzinfo=UTC))
    assert not is_open(FX, datetime(2026, 12, 25, 12, tzinfo=UTC))
    assert not is_open(FX, datetime(2025, 1, 1, 12, tzinfo=UTC))
    assert is_open(FX, datetime(2025, 1, 1, 22, 1, tzinfo=UTC))
    assert is_open("24x7", datetime(2026, 12, 25, 12, tzinfo=UTC))


def test_add_trading_time_starts_at_reopening_and_can_end_at_close():
    assert add_trading_time(FX, WEEKEND, timedelta(0)) == SUNDAY_OPEN
    assert add_trading_time(FX, WEEKEND, MINUTE) == SUNDAY_OPEN + MINUTE
    assert add_trading_time(FX, FRIDAY_CLOSE - MINUTE, MINUTE) == FRIDAY_CLOSE
    assert add_trading_time(FX, FRIDAY_CLOSE - MINUTE, 2 * MINUTE) == SUNDAY_OPEN + MINUTE


def test_trading_time_across_dst_change_and_multiple_weekends():
    close = datetime(2026, 3, 6, 22, tzinfo=UTC)
    reopening = datetime(2026, 3, 8, 21, tzinfo=UTC)
    start = close - MINUTE
    end = reopening + timedelta(days=7, minutes=1)
    delta = timedelta(days=5, minutes=2)
    assert next_open(FX, close) == reopening
    assert add_trading_time(FX, start, delta) == end
    assert trading_age_minutes(FX, start, end) == delta.total_seconds() / 60


def test_intraday_horizon_may_end_at_close_but_not_enter_a_closure():
    assert resolve_horizon(FX, FRIDAY_CLOSE - 30 * MINUTE, "1h") is None
    assert resolve_horizon(FX, FRIDAY_CLOSE - 60 * MINUTE, "1h") == FRIDAY_CLOSE
    assert resolve_horizon(FX, WEEKEND, "1h") is None


def test_one_day_horizon_counts_only_open_time():
    thursday_1800 = FRIDAY_CLOSE - timedelta(hours=23)
    assert resolve_horizon(FX, thursday_1800, "1d") == SUNDAY_OPEN + timedelta(hours=1)
    assert resolve_horizon(FX, FRIDAY_CLOSE - timedelta(days=1), "1d") == FRIDAY_CLOSE
    assert resolve_horizon(FX, WEEKEND, "1d") is None


@pytest.mark.parametrize("horizon, minutes", [
    ("1m", 1), ("2m", 2), ("5m", 5), ("1h", 60), ("4h", 240), ("1d", 1440),
])
def test_24x7_horizons_use_elapsed_time(horizon, minutes):
    created = FRIDAY_CLOSE - 30 * MINUTE
    assert resolve_horizon("24x7", created, horizon) == created + minutes * MINUTE


def test_24x7_has_no_closures_or_session_start():
    assert is_open("24x7", WEEKEND)
    assert current_session_open("24x7", WEEKEND) == WEEKEND
    assert next_open("24x7", WEEKEND) == WEEKEND
    assert add_trading_time("24x7", WEEKEND, MINUTE) == WEEKEND + MINUTE
    assert trading_age_minutes("24x7", FRIDAY_CLOSE, SUNDAY_OPEN) == 48 * 60


@pytest.mark.parametrize("function, args", [
    (is_open, (WEEKEND,)),
    (current_session_open, (WEEKEND,)),
    (next_open, (WEEKEND,)),
    (add_trading_time, (WEEKEND, MINUTE)),
    (trading_age_minutes, (WEEKEND, WEEKEND)),
    (resolve_horizon, (WEEKEND, "1h")),
])
def test_unknown_calendar_raises_value_error(function, args):
    with pytest.raises(ValueError, match="unknown_id"):
        function("unknown_id", *args)
