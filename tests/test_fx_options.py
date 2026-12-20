import sqlite3
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from math import exp

import pytest

from andy_trader.fx_options import (
    annual_vol_from_daily_variance,
    garman_kohlhagen,
    greeks,
    open_option_position,
    price_paper_option,
    record_quote,
    settle_intrinsic,
    settle_option_position,
    trading_years,
)
from andy_trader.instruments import get_instrument


UNDERLYING = get_instrument("EUR-USD")
WEEK_OPEN = datetime(2026, 1, 4, 22, tzinfo=UTC)
WEEK_CLOSE = WEEK_OPEN + timedelta(days=5)
DAILY_VARIANCE = 0.2**2 / 252


@pytest.fixture
def database(tmp_path):
    connection = sqlite3.connect(tmp_path / "options.sqlite")
    connection.row_factory = sqlite3.Row
    try:
        yield connection
    finally:
        connection.close()


@pytest.mark.parametrize("option_type, expected", [("call", 10.4506), ("put", 5.5735)])
def test_textbook_price(option_type, expected):
    assert garman_kohlhagen(option_type, 100, 100, 1, 0.2, 0.05, 0) == pytest.approx(expected, abs=1e-3)


@pytest.mark.parametrize("spot, strike, years, vol, rd, rf", [
    (100, 100, 1, 0.2, 0.05, 0),
    (1.1, 1.5, 0.2, 0.1, 0.03, 0.04),
    (150, 130, 2, 0.3, -0.01, 0.02),
])
def test_put_call_parity(spot, strike, years, vol, rd, rf):
    call = garman_kohlhagen("call", spot, strike, years, vol, rd, rf)
    put = garman_kohlhagen("put", spot, strike, years, vol, rd, rf)
    assert call - put == pytest.approx(spot * exp(-rf * years) - strike * exp(-rd * years))


@pytest.mark.parametrize("option_type, spot, intrinsic, delta", [
    ("call", 120, 20, 1), ("call", 95, 0, 0), ("call", 100, 0, 0.5),
    ("put", 120, 0, 0), ("put", 95, 5, -1), ("put", 100, 0, -0.5),
])
def test_expiry(option_type, spot, intrinsic, delta):
    assert settle_intrinsic(option_type, 100, spot) == intrinsic
    assert garman_kohlhagen(option_type, spot, 100, 0, 0.2, 0.05, 0.03) == intrinsic
    assert greeks(option_type, spot, 100, 0, 0.2, 0.05, 0.03) == {"delta": delta, "vega": 0.0}


@pytest.mark.parametrize("changes, message", [
    ({"option_type": "swap"}, "option_type"), ({"spot": 0}, "spot"),
    ({"strike": -1}, "strike"), ({"vol": 0}, "volatility"),
    ({"t_years": -0.1}, "time to expiry"), ({"r_domestic": float("nan")}, "interest rates"),
])
def test_invalid_model_inputs(changes, message):
    inputs = dict(option_type="call", spot=100, strike=100, t_years=1, vol=0.2, r_domestic=0.05, r_foreign=0.03)
    inputs.update(changes)
    for model in (garman_kohlhagen, greeks):
        with pytest.raises(ValueError, match=message):
            model(**inputs)


@pytest.mark.parametrize("option_type", ["call", "put"])
def test_volatility_raises_price_and_greeks_match_price_slopes(option_type):
    def price(spot, vol):
        return garman_kohlhagen(option_type, spot, 100, 1, vol, 0.05, 0.03)

    step = 1e-5
    result = greeks(option_type, 100, 100, 1, 0.2, 0.05, 0.03)
    assert price(100, 0.3) > price(100, 0.2)
    assert result["vega"] > 0
    assert result["vega"] == pytest.approx((price(100, 0.2 + step) - price(100, 0.2 - step)) / (2 * step))
    assert result["delta"] == pytest.approx((price(100 + step, 0.2) - price(100 - step, 0.2)) / (2 * step))


def test_deep_in_the_money_call_delta():
    assert greeks("call", 200, 20, 1, 0.2, 0.05, 0.03)["delta"] == pytest.approx(exp(-0.03))


def test_trading_years_counts_only_open_time():
    # The Monday-Friday FX session starts Sunday at 17:00 in New York.
    assert trading_years(UNDERLYING.calendar_id, WEEK_OPEN, WEEK_CLOSE) == 120 / (252 * 24)
    before_close = WEEK_CLOSE - timedelta(hours=2)
    after_reopen = WEEK_CLOSE + timedelta(hours=49)
    assert trading_years(UNDERLYING.calendar_id, before_close, after_reopen) == 3 / (252 * 24)
    assert trading_years("24x7", before_close, after_reopen) == 51 / (252 * 24)


@pytest.mark.parametrize("markup", [0, 0.25])
def test_paper_quote_prices_mid_spot_at_each_volatility(markup):
    quote = price_paper_option("call", 100, 99, 101, WEEK_OPEN, WEEK_CLOSE, UNDERLYING.calendar_id,
                               DAILY_VARIANCE, 0.05, 0.03, markup)
    assert quote.model_priced is True
    assert quote.spot_mid == 100
    assert quote.time_to_expiry_years == 5 / 252
    assert annual_vol_from_daily_variance(DAILY_VARIANCE) == pytest.approx(0.2)
    assert (quote.bid_iv, quote.model_iv, quote.ask_iv) == pytest.approx((0.2 * (1 - markup), 0.2, 0.2 * (1 + markup)))
    years = 5 / 252
    for premium, vol in [(quote.bid_price, quote.bid_iv), (quote.theoretical_price, quote.model_iv),
                         (quote.ask_price, quote.ask_iv)]:
        assert premium == garman_kohlhagen("call", 100, 100, years, vol, 0.05, 0.03)
    assert {"delta": quote.delta, "vega": quote.vega} == greeks("call", 100, 100, years, 0.2, 0.05, 0.03)
    if markup:
        assert quote.bid_price < quote.theoretical_price < quote.ask_price
    else:
        assert quote.bid_price == quote.theoretical_price == quote.ask_price


@pytest.mark.parametrize("markup", [-0.01, 1, 1.1])
def test_vol_markup_out_of_range(markup):
    with pytest.raises(ValueError, match="vol_markup"):
        price_paper_option("call", 100, 99, 101, WEEK_OPEN, WEEK_CLOSE, UNDERLYING.calendar_id,
                           DAILY_VARIANCE, 0.05, 0.03, markup)


def test_paper_quote_at_expiry():
    quote = price_paper_option("put", 105, 99, 101, WEEK_CLOSE, WEEK_CLOSE, UNDERLYING.calendar_id,
                               DAILY_VARIANCE, 0.05, 0.03, 0.25)
    assert (quote.bid_price, quote.theoretical_price, quote.ask_price) == (5, 5, 5)


@pytest.mark.parametrize("changes, message", [
    ({"spot_ask": 98}, "spot requires"), ({"expiry": WEEK_OPEN - timedelta(hours=1)}, "expiry"),
])
def test_invalid_paper_quote(changes, message):
    inputs = dict(option_type="call", strike=100, spot_bid=99, spot_ask=101, now=WEEK_OPEN,
                  expiry=WEEK_CLOSE, calendar_id=UNDERLYING.calendar_id, daily_variance_forecast=DAILY_VARIANCE,
                  r_domestic=0.05, r_foreign=0.03, vol_markup=0.25)
    inputs.update(changes)
    with pytest.raises(ValueError, match=message):
        price_paper_option(**inputs)


def test_quote_rows_store_reproducible_inputs_and_are_appended(database):
    quote = price_paper_option("call", 100, 99, 101, WEEK_OPEN, WEEK_CLOSE, UNDERLYING.calendar_id,
                               DAILY_VARIANCE, 0.05, 0.03, 0.25)
    first = record_quote(database, UNDERLYING.instrument, quote, "policy rate snapshot", "ewma(0.94)")
    newer = price_paper_option("call", 100, 99, 101, WEEK_OPEN, WEEK_CLOSE, UNDERLYING.calendar_id,
                               DAILY_VARIANCE, 0.05, 0.03, 0.5)
    second = record_quote(database, UNDERLYING.instrument, newer, "policy rate snapshot", "ewma(0.94)")
    original, appended = database.execute("SELECT * FROM paper_option_quotes ORDER BY id").fetchall()
    assert second > first
    assert dict(original) == {
        **asdict(quote), "id": first, "underlying": UNDERLYING.instrument,
        "expiry": WEEK_CLOSE.isoformat(), "quoted_at": WEEK_OPEN.isoformat(),
        "rate_source": "policy rate snapshot", "vol_source": "ewma(0.94)",
    }
    assert appended["id"] == second
    assert appended["ask_price"] > original["ask_price"]
    reproduced = garman_kohlhagen(original["option_type"], original["spot_mid"], original["strike"],
                                  original["time_to_expiry_years"], original["ask_iv"],
                                  original["r_domestic"], original["r_foreign"])
    assert reproduced == original["ask_price"]


@pytest.mark.parametrize("option_type, side, fixing, payout", [
    ("call", "long", 110, 25), ("call", "long", 95, 0), ("put", "short", 95, 12.5),
])
def test_position_entry_and_settlement(database, option_type, side, fixing, payout):
    quote = price_paper_option(option_type, 100, 99, 101, WEEK_OPEN, WEEK_CLOSE, UNDERLYING.calendar_id,
                               DAILY_VARIANCE, 0.05, 0.03, 0.25)
    quote_id = record_quote(database, UNDERLYING.instrument, quote, "policy rate snapshot", "ewma(0.94)")
    original_quote = dict(database.execute("SELECT * FROM paper_option_quotes WHERE id = ?", (quote_id,)).fetchone())
    position_id = open_option_position(database, "paper-fx", UNDERLYING.instrument, quote, side, 2.5)
    if side == "long":
        premium, iv = quote.ask_price, quote.ask_iv
        pnl = payout - 2.5 * premium
    else:
        premium, iv = quote.bid_price, quote.bid_iv
        pnl = 2.5 * premium - payout
    opened = database.execute("SELECT * FROM paper_option_positions WHERE id = ?", (position_id,)).fetchone()
    assert dict(opened) == {
        "id": position_id, "book": "paper-fx", "underlying": UNDERLYING.instrument,
        "option_type": option_type, "side": side, "strike": 100, "expiry": WEEK_CLOSE.isoformat(),
        "contracts": 2.5, "entry_price": premium, "entry_iv": iv, "opened_at": WEEK_OPEN.isoformat(),
        "settled_at": None, "settle_spot": None, "payout": None, "pnl": None,
    }
    with pytest.raises(ValueError, match="before expiry"):
        settle_option_position(database, position_id, fixing, WEEK_OPEN)
    settle_option_position(database, position_id, fixing, WEEK_CLOSE)
    with pytest.raises(ValueError, match="already settled"):
        settle_option_position(database, position_id, fixing + 15, WEEK_CLOSE + timedelta(hours=1))
    settled = database.execute("SELECT * FROM paper_option_positions WHERE id = ?", (position_id,)).fetchone()
    assert dict(settled) == {**dict(opened), "settled_at": WEEK_CLOSE.isoformat(),
                             "settle_spot": fixing, "payout": payout, "pnl": pnl}
    stored_quote = database.execute("SELECT * FROM paper_option_quotes WHERE id = ?", (quote_id,)).fetchone()
    assert dict(stored_quote) == original_quote


@pytest.mark.parametrize("side, contracts, message", [("buy", 2.5, "side"), ("long", 0, "contracts")])
def test_invalid_position(database, side, contracts, message):
    quote = price_paper_option("call", 100, 99, 101, WEEK_OPEN, WEEK_CLOSE, UNDERLYING.calendar_id,
                               DAILY_VARIANCE, 0.05, 0.03, 0.25)
    with pytest.raises(ValueError, match=message):
        open_option_position(database, "paper-fx", UNDERLYING.instrument, quote, side, contracts)


def test_settlement_requires_existing_position_and_positive_fixing(database):
    with pytest.raises(ValueError, match="No paper option position"):
        settle_option_position(database, 1, 100, WEEK_CLOSE)
    with pytest.raises(ValueError, match="spot_at_expiry"):
        settle_option_position(database, 1, 0, WEEK_CLOSE)
