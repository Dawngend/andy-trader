import sqlite3
from contextlib import closing
from datetime import date, timedelta
from math import sqrt

import pytest

from andy_trader.fx_backtest import load_daily_closes, run_backtest, summarize, walk_forward_slices


def _run(closes, positions, *, leverage=1, cost=0, dates=None, **kwargs):
    if dates is None:
        dates = [date(2024, 1, 1) + timedelta(days=t) for t in range(len(closes))]
    return run_backtest(
        "test", "EUR-USD", dates, closes, positions,
        leverage=leverage, round_trip_cost_bps=cost, **kwargs,
    )


def test_unleveraged_long_compounds_and_reports_risk():
    result = _run([100, 110, 99], [1, 1, 1], periods_per_year=4)
    assert result.daily_returns == pytest.approx([0.10, -0.10])
    assert result.equity == pytest.approx([1.0, 1.10, 1.10 * 0.90])
    assert summarize(result) == {
        "label": "test",
        "instrument": "EUR-USD",
        "start": date(2024, 1, 1),
        "end": date(2024, 1, 3),
        "bars": 3,
        "total_return": pytest.approx(0.99 - 1),
        "annual_return": pytest.approx(0.99 ** (4 / 2) - 1),
        "annual_volatility": pytest.approx(0.10 * sqrt(4)),
        "sharpe": pytest.approx(0.0),
        "max_drawdown": pytest.approx(0.10),
        "turnover": 1,
        "trades": 1,
        "time_in_market": 1.0,
        "ruined": False,
    }


def test_flat_earns_nothing():
    result = _run([100, 110, 99], [0, 0, 0], leverage=10, cost=2,
                  swap_bps_per_day_long=3, swap_bps_per_day_short=-2)
    assert result.daily_returns == [0.0, 0.0]
    assert result.equity == [1.0, 1.0, 1.0]
    assert result.sharpe is None
    assert result.turnover == result.trades == result.time_in_market == 0


def test_short_earns_the_negative_move():
    result = _run([100, 105, 126], [-1, -1, -1], periods_per_year=4)
    assert result.daily_returns == pytest.approx([-0.05, -0.20])
    assert result.equity[-1] == pytest.approx(0.95 * 0.80)
    assert result.sharpe == pytest.approx((-0.125 / 0.075) * sqrt(4))


def test_entry_and_exit_pay_one_round_trip_in_two_halves():
    result = _run([100, 100, 100], [1, 0, 0], cost=2)
    half_cost = 2 / 2 / 10_000
    assert result.daily_returns == pytest.approx([-half_cost, -half_cost])
    assert -sum(result.daily_returns) == pytest.approx(0.0002)
    assert result.equity[-1] == pytest.approx((1 - half_cost) ** 2)
    assert result.turnover == 2
    assert result.trades == 2
    assert result.time_in_market == 0.5


def test_flip_pays_two_halves_and_counts_as_one_change():
    result = _run([100, 100, 100, 100], [1, -1, 0, 0], leverage=3, cost=2)
    half_cost = 2 / 2 / 10_000 * 3
    assert result.daily_returns == pytest.approx([-half_cost, -2 * half_cost, -half_cost])
    assert result.equity[-1] == pytest.approx((1 - half_cost) ** 2 * (1 - 2 * half_cost))
    assert result.turnover == 4
    assert result.trades == 3


def test_swap_charges_or_credits_each_held_bar_even_over_a_weekend():
    dates = [date(2024, 1, day) for day in (5, 8, 9, 10, 11, 12)]
    result = _run(
        [100] * 6, [1, 1, -1, -1, 0, 0], dates=dates, leverage=2,
        swap_bps_per_day_long=3, swap_bps_per_day_short=-2,
    )
    long_charge = 2 * 3 / 10_000
    short_credit = 2 * 2 / 10_000
    assert result.daily_returns == pytest.approx([-long_charge] * 2 + [short_credit] * 2 + [0])
    assert result.equity[-1] == pytest.approx((1 - long_charge) ** 2 * (1 + short_credit) ** 2)


def test_signal_earns_only_the_following_move_and_last_signal_is_not_traded():
    result = _run([100, 200, 100, 125], [0, 1, 0, -1], cost=2)
    half_cost = 2 / 2 / 10_000
    assert result.daily_returns == pytest.approx([0, -0.50 - half_cost, -half_cost])
    assert result.trades == result.turnover == 2
    assert result.time_in_market == pytest.approx(1 / 3)


@pytest.mark.parametrize("trough", [99, 90])
def test_ruin_at_or_below_zero_stops_trading(trough):
    result = _run([100, 110, trough, 200, 50], [1, 1, -1, 1, 0], leverage=10)
    assert result.daily_returns == pytest.approx([1.0, -1.0, 0.0, 0.0])
    assert result.equity == pytest.approx([1.0, 2.0, 0.0, 0.0, 0.0])
    assert result.ruined
    assert result.total_return == result.annual_return == -1.0
    assert result.max_drawdown == 1.0
    assert result.time_in_market == 2 / 4
    assert result.trades == result.turnover == 1


@pytest.mark.parametrize("closes", [[], [100]])
def test_no_forward_bar_means_no_trade(closes):
    result = _run(closes, [1] * len(closes), cost=2)
    assert result.equity == [1.0]
    assert result.daily_returns == []
    assert result.sharpe is None
    assert result.annual_return == result.annual_volatility == result.turnover == 0
    assert result.start == result.end == (date(2024, 1, 1) if closes else None)


def test_load_daily_closes_filters_before_choosing_the_latest_row():
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.execute("""
            CREATE TABLE crypto_observations (
                instrument TEXT, venue TEXT, interval TEXT, open_time TEXT,
                close REAL, degraded INTEGER, last_seen_at TEXT
            )
        """)
        connection.executemany(
            "INSERT INTO crypto_observations VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                (instrument, venue, interval, f"2024-01-{day:02}T00:00:00+00:00",
                 close, degraded, f"2024-01-{seen:02}T00:00:00+00:00")
                for instrument, venue, interval, day, close, degraded, seen in [
                    ("EUR-USD", "ecb", "1d", 3, 1.11, 0, 5),
                    ("EUR-USD", "ecb", "1d", 2, 1.10, 0, 4),
                    ("EUR-USD", "ecb", "1d", 2, 0.90, 0, 3),
                    ("EUR-USD", "ecb", "1d", 2, 2.00, 1, 5),
                    ("EUR-USD", "ecb", "1d", 2, None, 0, 6),
                    ("EUR-USD", "other", "1d", 2, 3.00, 0, 6),
                    ("EUR-USD", "ecb", "1h", 2, 4.00, 0, 6),
                    ("USD-JPY", "ecb", "1d", 2, 5.00, 0, 6),
                    ("EUR-USD", "ecb", "1d", 4, 6.00, 1, 6),
                    ("EUR-USD", "ecb", "1d", 5, None, 0, 6),
                ]
            ],
        )
        assert load_daily_closes(connection, "EUR-USD") == (
            [date(2024, 1, 2), date(2024, 1, 3)], [1.10, 1.11],
        )
        assert load_daily_closes(connection, "EUR-USD", venue="other") == ([date(2024, 1, 2)], [3.00])
        assert load_daily_closes(connection, "GBP-USD") == ([], [])


def test_walk_forward_uses_calendar_years_and_contiguous_half_open_ranges():
    first = date(2010, 1, 1)
    dates = [first + timedelta(days=i) for i in range((date(2020, 1, 1) - first).days)]
    slices = walk_forward_slices(dates, 3, 1)
    assert len(slices) == 7
    for year, (train_start, train_end, test_start, test_end) in enumerate(slices, 2010):
        assert dates[train_start] == date(year, 1, 1)
        assert train_end == test_start
        assert dates[train_end - 1] == date(year + 2, 12, 31)
        assert dates[test_start] == date(year + 3, 1, 1)
        assert dates[test_end - 1] == date(year + 3, 12, 31)
        assert test_end - test_start == (date(year + 4, 1, 1) - dates[test_start]).days
    assert all(left[3] == right[2] for left, right in zip(slices, slices[1:]))


def test_walk_forward_handles_leap_day_anchor_and_skips_partial_final_window():
    first = date(2020, 2, 29)
    dates = [first + timedelta(days=i) for i in range((date(2024, 2, 29) - first).days)]
    slices = walk_forward_slices(dates, 1, 2)
    train_start, train_end, test_start, test_end = slices[0]
    assert len(slices) == 1
    assert dates[train_start] == first
    assert train_end == test_start
    assert dates[test_start] == date(2021, 2, 28)
    assert dates[test_end] == date(2023, 2, 28)
    assert walk_forward_slices([], 1, 2) == []


@pytest.mark.parametrize(("train_years", "test_years"), [(0, 1), (1, -1), (1.5, 1)])
def test_walk_forward_validates_year_lengths(train_years, test_years):
    with pytest.raises(ValueError):
        walk_forward_slices([], train_years, test_years)


@pytest.mark.parametrize("kwargs", [
    {"leverage": 0}, {"leverage": -1}, {"leverage": float("nan")},
    {"cost": -2}, {"cost": float("inf")}, {"periods_per_year": 0},
    {"periods_per_year": float("inf")},
])
def test_backtest_validates_cost_leverage_and_annualization(kwargs):
    with pytest.raises(ValueError):
        _run([100, 110], [1, 1], **kwargs)


@pytest.mark.parametrize(("closes", "positions"), [([100], [1, 1]), ([100, 110], [1]), ([100], [1])])
def test_backtest_rejects_mismatched_lengths(closes, positions):
    with pytest.raises(ValueError):
        _run(closes, positions, dates=[date(2024, 1, 1), date(2024, 1, 2)])
