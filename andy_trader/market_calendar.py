"""Market hours for UTC timestamps.

Gold's venue-dependent daily break is unknown until a feed is chosen.
"""

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from andy_trader.store import horizon_delta


def _has_weekly_close(calendar_id: str) -> bool:
    if calendar_id == "24x7":
        return False
    if calendar_id in ("fx_ny_close", "xau_ny_close"):
        return True
    raise ValueError(f"Unknown market calendar {calendar_id!r}")


def _new_york(when: datetime) -> datetime:
    return when.astimezone(ZoneInfo("America/New_York"))


def _is_weekly_open(local: datetime) -> bool:
    day = local.weekday()
    if day < 4:
        return True
    if day == 4:
        return local.hour < 17
    return day == 6 and local.hour >= 17


def _at_five(local: datetime, days: int) -> datetime:
    day = local + timedelta(days=days)
    return day.replace(hour=17, minute=0, second=0, microsecond=0).astimezone(UTC)


def _session_close(when: datetime) -> datetime:
    local = _new_york(when)
    return _at_five(local, (4 - local.weekday()) % 7)


def is_open(calendar_id: str, when: datetime) -> bool:
    if not _has_weekly_close(calendar_id):
        return True
    return _is_weekly_open(_new_york(when)) and not _holiday_closure(when, when + timedelta(seconds=1))


def current_session_open(calendar_id: str, when: datetime) -> datetime:
    if not _has_weekly_close(calendar_id):
        return when
    local = _new_york(when)
    if not _is_weekly_open(local):
        raise ValueError(f"Market {calendar_id!r} is closed at {when.isoformat()}")
    return _at_five(local, -((local.weekday() + 1) % 7))


def next_open(calendar_id: str, when: datetime) -> datetime:
    if not _has_weekly_close(calendar_id):
        return when
    local = _new_york(when)
    if _is_weekly_open(local):
        return when
    return _at_five(local, 6 - local.weekday())


def add_trading_time(calendar_id: str, start: datetime, delta: timedelta) -> datetime:
    if not _has_weekly_close(calendar_id):
        return start + delta
    if delta < timedelta(0):
        raise ValueError("Trading time must advance by a nonnegative duration")
    start = next_open(calendar_id, start)
    while True:
        close = _session_close(start)
        available = close - start
        if delta <= available:
            return start + delta
        delta -= available
        start = next_open(calendar_id, close)


def _holiday_closure(start: datetime, stop: datetime) -> timedelta:
    """Closed time between start and stop, inside one trading week, for Christmas and New Year.

    Spot markets skip the trading day that ends at 17:00 New York on 25 December and 1 January.
    """
    closed = timedelta(0)
    day = _new_york(start)
    while _at_five(day, -1) < stop:
        if (day.month, day.day) in ((12, 25), (1, 1)):
            closed += max(min(stop, _at_five(day, 0)) - max(start, _at_five(day, -1)), timedelta(0))
        day += timedelta(days=1)
    return closed


def trading_age_minutes(calendar_id: str, earlier: datetime, later: datetime) -> float:
    if not _has_weekly_close(calendar_id):
        return (later - earlier).total_seconds() / 60
    elapsed = timedelta(0)
    start = next_open(calendar_id, earlier)
    while start < later:
        close = _session_close(start)
        stop = min(close, later)
        elapsed += stop - start - _holiday_closure(start, stop)
        if later <= close:
            break
        start = next_open(calendar_id, close)
    return elapsed.total_seconds() / 60


def resolve_horizon(calendar_id: str, created_at: datetime, horizon: str) -> datetime | None:
    if not is_open(calendar_id, created_at):
        return None
    delta = horizon_delta(horizon)
    if calendar_id == "24x7":
        return created_at + delta
    if horizon == "1d":
        return add_trading_time(calendar_id, created_at, delta)
    end = created_at + delta
    return end if end <= _session_close(created_at) else None
