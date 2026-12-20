"""Cost-aware close-to-close backtests for paper FX research."""

import os
from bisect import bisect_left
from dataclasses import dataclass
from datetime import date, timedelta
from math import isfinite, sqrt
from statistics import fmean, pstdev


def load_daily_closes(connection, instrument, venue=None):
    """Venue defaults to FX_PRICE_VENUE or 'ecb'; MT5 daily bars are labelled by start (22:00 UTC prior day), so stick to one venue per run."""
    if venue is None:
        venue = os.environ.get("FX_PRICE_VENUE") or "ecb"
    rows = connection.execute(
        """
        SELECT open_time, close
        FROM crypto_observations
        WHERE instrument = ? AND venue = ? AND interval = '1d'
          AND close IS NOT NULL AND degraded = 0
        ORDER BY open_time, last_seen_at DESC
        """,
        (instrument, venue),
    )
    dates = []
    closes = []
    previous_time = None
    for open_time, close in rows:
        if open_time != previous_time:
            dates.append(date.fromisoformat(open_time[:10]))
            closes.append(float(close))
            previous_time = open_time
    return dates, closes


@dataclass(frozen=True)
class BacktestResult:
    label: str
    instrument: str
    start: date | None
    end: date | None
    bars: int
    total_return: float
    annual_return: float
    annual_volatility: float
    sharpe: float | None
    max_drawdown: float
    turnover: int
    trades: int
    time_in_market: float
    ruined: bool
    equity: list[float]
    daily_returns: list[float]


def run_backtest(
    label, instrument, dates, closes, positions, *, leverage, round_trip_cost_bps,
    swap_bps_per_day_long=0.0, swap_bps_per_day_short=0.0, periods_per_year=252,
):
    """A target chosen at close t earns only the return from close t to close t+1.

    The last target has no holding interval and is not executed.
    Swap is charged once per held bar, ignoring the triple-swap day.
    Close-to-close bars miss intraday moves, a favorable approximation at high leverage.
    """
    if not (len(dates) == len(closes) == len(positions)):
        raise ValueError("dates, closes, and positions must have the same length")
    if leverage <= 0 or not isfinite(leverage):
        raise ValueError("leverage must be positive and finite")
    if round_trip_cost_bps < 0 or not isfinite(round_trip_cost_bps):
        raise ValueError("round_trip_cost_bps must be nonnegative and finite")
    if periods_per_year <= 0 or not isfinite(periods_per_year):
        raise ValueError("periods_per_year must be positive and finite")

    periods = max(0, len(closes) - 1)
    half_cost = round_trip_cost_bps / 2 / 10_000 * leverage
    long_swap = swap_bps_per_day_long / 10_000 * leverage
    short_swap = swap_bps_per_day_short / 10_000 * leverage
    equity = [0.0] * (periods + 1)
    equity[0] = 1.0
    daily_returns = [0.0] * periods
    peak = 1.0
    max_drawdown = 0.0
    previous = turnover = trades = held = 0
    ruined = False
    for t in range(periods):
        position = positions[t]
        change = abs(position - previous)
        turnover += change
        trades += change != 0
        previous = position
        daily_return = -change * half_cost
        if position:
            held += 1
            move = (closes[t + 1] - closes[t]) / closes[t]
            daily_return += leverage * position * move
            daily_return -= long_swap if position > 0 else short_swap
        next_equity = equity[t] * (1 + daily_return)
        if next_equity <= 0:
            daily_returns[t] = -1.0
            max_drawdown = 1.0
            ruined = True
            break

        equity[t + 1] = next_equity
        daily_returns[t] = daily_return
        peak = max(peak, equity[t + 1])
        max_drawdown = max(max_drawdown, 1 - equity[t + 1] / peak)

    annual_return = equity[-1] ** (periods_per_year / periods) - 1 if periods else 0.0
    volatility = pstdev(daily_returns) if periods else 0.0
    annual_scale = sqrt(periods_per_year)
    annual_volatility = volatility * annual_scale
    sharpe = fmean(daily_returns) / volatility * annual_scale if volatility else None
    return BacktestResult(
        label=label, instrument=instrument, start=dates[0] if dates else None,
        end=dates[-1] if dates else None, bars=len(dates), total_return=equity[-1] - 1,
        annual_return=annual_return, annual_volatility=annual_volatility, sharpe=sharpe,
        max_drawdown=max_drawdown, turnover=turnover, trades=trades,
        time_in_market=held / periods if periods else 0.0, ruined=ruined,
        equity=equity, daily_returns=daily_returns,
    )


def _years_after(day, years):
    year = day.year + years
    try:
        return day.replace(year=year)
    except ValueError:
        return day.replace(year=year, day=28)


def walk_forward_slices(dates, train_years, test_years):
    """Return half-open index ranges for complete calendar-year test windows."""
    if any(type(years) is not int or years <= 0 for years in (train_years, test_years)):
        raise ValueError("train_years and test_years must be positive integers")
    if not dates:
        return []

    first = dates[0]
    end_of_data = dates[-1] + timedelta(days=1)
    last_offset = end_of_data.year - first.year - train_years - test_years
    slices = []
    for offset in range(0, last_offset + 1, test_years):
        test_end = _years_after(first, offset + train_years + test_years)
        if test_end > end_of_data:
            break
        train_start = bisect_left(dates, _years_after(first, offset))
        test_start = bisect_left(dates, _years_after(first, offset + train_years))
        test_stop = bisect_left(dates, test_end)
        if train_start < test_start < test_stop:
            slices.append((train_start, test_start, test_start, test_stop))
    return slices


def summarize(result):
    return {
        "label": result.label,
        "instrument": result.instrument,
        "start": result.start,
        "end": result.end,
        "bars": result.bars,
        "total_return": result.total_return,
        "annual_return": result.annual_return,
        "annual_volatility": result.annual_volatility,
        "sharpe": result.sharpe,
        "max_drawdown": result.max_drawdown,
        "turnover": result.turnover,
        "trades": result.trades,
        "time_in_market": result.time_in_market,
        "ruined": result.ruined,
    }
