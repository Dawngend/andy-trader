"""Paper FX and gold trading costs in basis points."""

from collections import defaultdict
from datetime import UTC, datetime, time, timedelta
import sqlite3
from statistics import median
from zoneinfo import ZoneInfo

_ROLLOVER_TIME = time(17)


def spread_cost_bps(spread_bps: float) -> float:
    """Entering at the ask and exiting at the bid costs one full spread per round trip."""
    return spread_bps


def _utc(when: datetime) -> datetime:
    return when.replace(tzinfo=UTC) if when.tzinfo is None else when.astimezone(UTC)


def next_rollover_after(when: datetime) -> datetime:
    """Return the first weekday 17:00 New York rollover strictly after when, in UTC."""
    local = _utc(when).astimezone(ZoneInfo("America/New_York"))
    rollover = datetime.combine(local.date(), _ROLLOVER_TIME, local.tzinfo)
    day = timedelta(days=1)
    if local >= rollover:
        rollover += day
    while rollover.weekday() >= 5:
        rollover += day
    return rollover.astimezone(UTC)


def rollover_times(entry: datetime, exit: datetime) -> list[datetime]:
    """List weekday rollovers in UTC, excluding entry and including exit."""
    entry, exit = _utc(entry), _utc(exit)
    if exit < entry:
        raise ValueError("exit cannot precede entry")
    times = []
    while entry < exit:
        entry = next_rollover_after(entry)
        if entry <= exit:
            times.append(entry)
    return times


def count_rollovers(entry: datetime, exit: datetime) -> int:
    return len(rollover_times(entry, exit))


def swap_cost_bps(
    side: str,
    swap_long_bps_per_day: float,
    swap_short_bps_per_day: float,
    rollovers: int,
    triple_swap_weekday: int | None = None,
    first_rollover: datetime | None = None,
) -> float:
    """Charge the supplied daily rate, with negative rates treated as credits."""
    if side == "long":
        rate = swap_long_bps_per_day
    elif side == "short":
        rate = swap_short_bps_per_day
    else:
        raise ValueError("side must be 'long' or 'short'")
    if rollovers < 0:
        raise ValueError("rollovers cannot be negative")
    if triple_swap_weekday is not None:
        if not 0 <= triple_swap_weekday <= 4:
            raise ValueError("triple_swap_weekday must be between 0 and 4")
        if rollovers and first_rollover is None:
            raise ValueError("first_rollover is required to count triple swaps")
    if first_rollover is None:
        return rate * rollovers
    new_york = ZoneInfo("America/New_York")
    rollover = _utc(first_rollover).astimezone(new_york)
    if rollover.weekday() >= 5 or rollover.time() != _ROLLOVER_TIME:
        raise ValueError("first_rollover must be a weekday 17:00 New York rollover")
    if triple_swap_weekday is None or not rollovers:
        return rate * rollovers
    days = rollovers + 2 * (rollover.weekday() == triple_swap_weekday)
    for _ in range(rollovers - 1):
        rollover = next_rollover_after(rollover).astimezone(new_york)
        if rollover.weekday() == triple_swap_weekday:
            days += 2
    return rate * days


def round_trip_bps(spread_bps: float, slippage_bps: float, swap_bps: float = 0.0) -> float:
    return spread_cost_bps(spread_bps) + 2 * slippage_bps + swap_bps


def _hour_of_week(when: datetime) -> int:
    when = _utc(when)
    return when.weekday() * 24 + when.hour


def measured_spread_bps(
    connection: sqlite3.Connection,
    instrument: str,
    *,
    venue: str | None = None,
    min_rows: int,
) -> dict[int, float]:
    """Return median stored spreads by UTC bar-open hour of week."""
    rows = connection.execute(
        """
        SELECT open_time, spread_bps FROM crypto_observations
        WHERE instrument = ? AND spread_bps IS NOT NULL AND (? IS NULL OR venue = ?)
        """,
        (instrument, venue, venue),
    )
    spreads: defaultdict[int, list[float]] = defaultdict(list)
    for open_time, spread in rows:
        hour = _hour_of_week(datetime.fromisoformat(open_time))
        spreads[hour].append(spread)
    return {hour: median(values) for hour, values in spreads.items() if len(values) >= min_rows}


def spread_for(profile: dict[int, float], when: datetime) -> float | None:
    return profile.get(_hour_of_week(when))
