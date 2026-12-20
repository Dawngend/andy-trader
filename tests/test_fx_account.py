from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from andy_trader.fx_account import MarginAccount
from andy_trader.fx_sizing import spec_from_registry


ENTRY = datetime(2026, 1, 5, 21, tzinfo=UTC)  # Monday, before the New York close
EXIT = ENTRY + timedelta(hours=1)
EUR = spec_from_registry("EUR-USD")


def open_eur(account, side="long", lots=0.1, bid=1.0, ask=1.0, leverage=100, *, when=ENTRY, **levels):
    return account.open_position(
        EUR, side, lots, bid, ask, leverage, when,
        base_to_account_rate=1.0, quote_to_account_rate=1.0, **levels,
    )


@pytest.mark.parametrize("side,fill,exit_price", [("long", 1.0002, 1.0), ("short", 1.0, 1.0002)])
def test_unchanged_quote_costs_one_spread_round_trip(side, fill, exit_price):
    account = MarginAccount("USD", 10_000, 0.5)
    quotes = {"EUR-USD": (1.0, 1.0002, 1.0)}
    position = open_eur(account, side, bid=1.0, ask=1.0002)
    spread_cost = 0.0002 * 0.1 * 100_000
    margin = 0.1 * 100_000 / 100
    assert position.entry_price == fill
    assert position.entry_time == ENTRY
    assert account.balance == 10_000
    assert account.used_margin() == margin
    assert account.equity(quotes) == pytest.approx(10_000 - spread_cost)
    assert account.free_margin(quotes) == pytest.approx(10_000 - spread_cost - margin)
    assert account.margin_level(quotes) == pytest.approx((10_000 - spread_cost) / margin)

    trade = account.close_position(position.id, 1.0, 1.0002, EXIT, 1.0)
    assert trade.position == position
    assert (trade.exit_price, trade.exit_time, trade.exit_reason) == (exit_price, EXIT, "manual")
    assert trade.gross_pnl == pytest.approx(-spread_cost)
    assert trade.net_pnl == pytest.approx(-spread_cost)
    assert account.trades == [trade]
    assert account.positions == []
    assert account.balance == pytest.approx(10_000 - spread_cost)
    assert account.used_margin() == 0
    assert account.free_margin({}) == account.balance
    assert account.margin_level({}) is None


@pytest.mark.parametrize("side,mark,move", [("long", 154.0, 3.0), ("short", 156.0, -6.0)])
def test_margin_uses_entry_base_rate_but_pnl_uses_current_quote_rate(side, mark, move):
    account = MarginAccount("EUR", 10_000, 0.5)
    spec = spec_from_registry("USD-JPY")
    position = account.open_position(spec, side, 0.2, 150, 151, 50, ENTRY,
                                     base_to_account_rate=0.9, quote_to_account_rate=0.006)
    assert position.base_to_account_rate_at_entry == 0.9
    assert position.margin == 0.2 * 100_000 * 0.9 / 50
    pnl = move * 0.2 * 100_000 * 0.0058
    assert account.equity({"USD-JPY": (154, 156, 0.0058)}) == pytest.approx(10_000 + pnl)
    trade = account.close_position(position.id, 154, 156, EXIT, 0.0058)
    assert trade.exit_price == mark
    assert trade.net_pnl == pytest.approx(pnl)


@pytest.mark.parametrize("changes", [
    {"side": "flat"}, {"lots": 0}, {"lots": 0.015}, {"bid": 0}, {"ask": 0.999},
    {"leverage": 0}, {"leverage": 101},
    {"stop_price": 1.0002}, {"stop_price": 1.0003},
    {"target_price": 1.0002}, {"target_price": 1.0001},
    {"side": "short", "stop_price": 1.0}, {"side": "short", "stop_price": 0.9999},
    {"side": "short", "target_price": 1.0}, {"side": "short", "target_price": 1.0001},
])
def test_invalid_order_leaves_existing_account_unchanged(changes):
    account = MarginAccount("USD", 10_000, 0.5)
    original = open_eur(account)
    with pytest.raises(ValueError):
        open_eur(account, **({"ask": 1.0002} | changes))
    assert account.positions == [original]
    assert account.trades == []
    assert account.balance == 10_000


def test_second_instrument_needs_current_marks_and_sufficient_free_margin():
    account = MarginAccount("USD", 1500, 0.5)
    original = open_eur(account, lots=0.5)
    gbp = spec_from_registry("GBP-USD")

    def open_gbp(**marks):
        return account.open_position(gbp, "long", 0.8, 1.25, 1.25, 100, ENTRY,
                                     base_to_account_rate=1.25, quote_to_account_rate=1.0, **marks)

    # GBP needs 0.8 * 100,000 * 1.25 / 100 = $1,000. EUR already ties up $500.
    quotes = {"EUR-USD": (0.99, 0.9902, 1.0)}
    assert account.free_margin(quotes) == pytest.approx(1500 - 0.01 * 50_000 - 500)
    for marks in ({"prices": quotes}, {}):
        with pytest.raises(ValueError):
            open_gbp(**marks)
        assert account.positions == [original]
        assert account.balance == 1500
        assert account.trades == []

    second = open_gbp(prices={"EUR-USD": (1.0, 1.0002, 1.0)})
    assert second.margin == 1000
    assert account.used_margin() == 1500


@pytest.mark.parametrize("side,bid,ask,reason,fill", [
    ("long", 1.0800, 1.0810, "stop", 1.0800),
    ("long", 1.0750, 1.0810, "stop", 1.0750),
    ("long", 1.1000, 1.1010, "target", 1.1000),
    ("long", 1.1050, 1.1060, "target", 1.1050),
    ("short", 1.0990, 1.1000, "stop", 1.1000),
    ("short", 1.0990, 1.1050, "stop", 1.1050),
    ("short", 1.0790, 1.0800, "target", 1.0800),
    ("short", 1.0740, 1.0750, "target", 1.0750),
])
def test_bracket_touches_and_gaps_fill_at_executable_quote(side, bid, ask, reason, fill):
    account = MarginAccount("USD", 10_000, 0.5)
    long = side == "long"
    position = open_eur(account, side, bid=1.09, ask=1.09,
                        stop_price=1.08 if long else 1.10, target_price=1.10 if long else 1.08)
    # Only the opposite (non-executable) side of the spread touches a level.
    assert account.check_exits({"EUR-USD": (1.09, 1.10, 1.0) if long else (1.08, 1.09, 1.0)}, EXIT) == []
    trade, = account.check_exits({"EUR-USD": (bid, ask, 1.0)}, EXIT)
    assert trade.position.id == position.id
    assert (trade.exit_reason, trade.exit_price) == (reason, fill)
    pnl = (fill - 1.09) * (1 if long else -1) * 0.1 * 100_000
    assert trade.net_pnl == pytest.approx(pnl)
    assert account.balance == pytest.approx(10_000 + pnl)
    assert account.trades == [trade]


def test_colliding_existing_brackets_choose_stop_over_target_and_stop_out():
    account = MarginAccount("USD", 1000, 0.5)
    position = open_eur(account, lots=1)
    account.positions[0] = replace(position, stop_price=0.99, target_price=0.99)
    trade, = account.check_exits({"EUR-USD": (0.99, 0.9902, 1.0)}, EXIT)
    assert trade.exit_reason == "stop"


def test_gap_can_exhaust_margin_and_leave_realized_debt():
    account = MarginAccount("USD", 1000, 0.5)
    position = open_eur(account, lots=1, stop_price=0.995)
    trade, = account.check_exits({"EUR-USD": (0.98, 0.981, 1.0)}, EXIT)
    assert position.margin == 1000
    assert (trade.exit_price, trade.exit_reason) == (0.98, "stop")
    assert trade.net_pnl == pytest.approx(-0.02 * 100_000)
    assert account.balance == pytest.approx(1000 - 2000)
    assert account.trades == [trade]


@pytest.mark.parametrize("drop,close_both", [(1 / 128, False), (1 / 64, True)])
def test_stop_out_closes_largest_loss_first_and_recomputes(drop, close_both):
    # At a 1/128 move, equity is exactly half of $1,500 posted margin.
    starting_cash = 750 + 150_000 / 128
    account = MarginAccount("USD", starting_cash, 0.5)
    smaller = open_eur(account, lots=0.5)
    larger = open_eur(account, lots=1.0)
    bid = 1 - drop
    prices = {"EUR-USD": (bid, bid + 0.0002, 1.0)}
    equity = starting_cash - 150_000 * drop
    assert account.margin_level(prices) == pytest.approx(equity / 1500)
    closed = account.check_exits(prices, EXIT)
    expected = [larger, smaller] if close_both else [larger]
    assert [trade.position for trade in closed] == expected
    assert all((trade.exit_reason, trade.exit_price) == ("stop_out", bid) for trade in closed)
    assert account.trades == closed
    assert account.positions == ([] if close_both else [smaller])
    assert account.equity(prices) == pytest.approx(equity)
    if not close_both:
        assert account.margin_level(prices) == pytest.approx(750 / 500)


@pytest.mark.parametrize("side,triple_day,charged_days,rate", [
    ("long", None, 3, 2), ("long", 2, 5, 2), ("short", 2, 5, -1),
])
def test_swap_accrues_incrementally_on_entry_notional_and_settles_once(side, triple_day, charged_days, rate):
    account = MarginAccount("USD", 10_000, 0.5)
    position = account.open_position(spec_from_registry("EUR-GBP"), side, 0.2, 0.8, 0.8, 50, ENTRY,
                                     base_to_account_rate=1.25, quote_to_account_rate=1.5625)
    notional = 0.2 * 100_000 * 1.25
    monday = EXIT
    wednesday = monday + timedelta(days=2)
    account.charge_swap(position.id, 2, -1, monday, triple_swap_weekday=triple_day)
    assert account.positions[0].accrued_swap == pytest.approx(notional * rate / 10_000)
    expected = notional * rate * charged_days / 10_000
    prices = {"EUR-GBP": (0.8, 0.8, 1.6)}
    for _ in range(2):
        account.charge_swap(position.id, 2, -1, wednesday, triple_swap_weekday=triple_day)
        assert account.positions[0].rollovers_charged == 3
        assert account.positions[0].accrued_swap == pytest.approx(expected)
        assert account.balance == 10_000
        assert account.equity(prices) == pytest.approx(10_000 - expected)

    trade = account.close_position(position.id, 0.8, 0.8, wednesday, 1.6)
    assert trade.gross_pnl == 0
    assert trade.swap == pytest.approx(expected)
    assert trade.net_pnl == pytest.approx(-expected)
    assert account.balance == pytest.approx(10_000 - expected)


def test_swap_charged_across_the_weekend_matches_a_single_charge():
    thursday = datetime(2026, 1, 8, 17, tzinfo=UTC)  # 12:00 NY
    monday = datetime(2026, 1, 12, 23, tzinfo=UTC)  # 18:00 NY
    wednesday = datetime(2026, 1, 14, 23, tzinfo=UTC)
    split = MarginAccount("USD", 10_000, 0.5)
    single = MarginAccount("USD", 10_000, 0.5)
    split_position = open_eur(split, when=thursday)
    single_position = open_eur(single, when=thursday)
    assert split_position.charged_through == thursday

    split.charge_swap(split_position.id, 0.3, 0, monday, triple_swap_weekday=2)
    monday_position = split.positions[0]
    assert monday_position.rollovers_charged == 3  # Thursday, Friday, Monday
    assert monday_position.accrued_swap == pytest.approx(0.9)
    assert monday_position.charged_through == monday - timedelta(hours=1)

    split.charge_swap(split_position.id, 0.3, 0, wednesday, triple_swap_weekday=2)
    single.charge_swap(single_position.id, 0.3, 0, wednesday, triple_swap_weekday=2)
    wednesday_position = split.positions[0]
    assert wednesday_position.rollovers_charged == 5
    assert wednesday_position.accrued_swap == pytest.approx(2.1)  # Seven days at $0.30/day
    assert wednesday_position.accrued_swap == single.positions[0].accrued_swap
    assert wednesday_position.charged_through == wednesday - timedelta(hours=1)

    split.charge_swap(split_position.id, 0.3, 0, wednesday, triple_swap_weekday=2)
    assert split.positions[0] == wednesday_position


def test_swap_from_friday_afternoon_to_monday_morning_charges_one_day():
    friday = datetime(2026, 1, 9, 21, tzinfo=UTC)  # 16:00 NY
    monday = datetime(2026, 1, 12, 15, tzinfo=UTC)  # 10:00 NY
    account = MarginAccount("USD", 10_000, 0.5)
    position = open_eur(account, when=friday)

    account.charge_swap(position.id, 1, 0, monday, triple_swap_weekday=2)

    assert account.positions[0].rollovers_charged == 1
    assert account.positions[0].accrued_swap == 1.0
    assert account.positions[0].charged_through == friday + timedelta(hours=1)


def test_profit_target_releases_margin_before_any_forced_sale():
    account = MarginAccount("USD", 1500, 0.5)
    losing_long = open_eur(account, lots=1.0)
    short = open_eur(account, "short", lots=0.5, target_price=0.99)
    mark = 1 - 1 / 64
    prices = {"EUR-USD": (mark, mark, 1.0)}
    equity = 1500 + (50_000 - 100_000) / 64
    assert account.margin_level(prices) == pytest.approx(equity / 1500)
    closed = account.check_exits(prices, EXIT)
    assert [(trade.position, trade.exit_reason) for trade in closed] == [(short, "target")]
    assert account.positions == [losing_long]
    assert account.margin_level(prices) == pytest.approx(equity / 1000)


def test_positive_whole_step_order_still_must_meet_venue_minimum():
    account = MarginAccount("USD", 10_000, 0.5)
    spec = replace(EUR, lot_step=0.01, min_lot=0.1)
    with pytest.raises(ValueError):
        account.open_position(spec, "long", 0.05, 1.0, 1.0, 100, ENTRY,
                              base_to_account_rate=1.0, quote_to_account_rate=1.0)
    assert account.positions == []
    assert account.trades == []
    assert account.balance == 10_000
