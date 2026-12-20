import pytest

from andy_trader.fx_sizing import (
    lots_for_flat_margin,
    lots_for_risk,
    margin_required,
    notional_account,
    pip_value_per_lot,
    spec_from_registry,
)


def test_gold_requires_all_unknown_venue_terms():
    with pytest.raises(ValueError, match="venue spec is unknown"):
        spec_from_registry("XAU-USD")
    terms = dict(pip_size=0.1, contract_size=100, lot_step=0.05)
    with pytest.raises(ValueError, match="min_lot"):
        spec_from_registry("XAU-USD", **terms)
    gold = spec_from_registry("XAU-USD", **terms, min_lot=0.1)
    assert (gold.instrument, gold.base_currency, gold.quote_currency) == ("XAU-USD", "XAU", "USD")
    assert (gold.pip_size, gold.contract_size, gold.lot_step, gold.min_lot) == (0.1, 100, 0.05, 0.1)
    assert gold.max_leverage == 100


def test_pip_value_converts_quote_currency_to_usd():
    assert pip_value_per_lot(spec_from_registry("EUR-USD"), 1.0) == 10  # 100,000 * 0.0001
    yen = spec_from_registry("USD-JPY")
    assert pip_value_per_lot(yen, 1 / 155) == pytest.approx(100_000 * 0.01 / 155)


def test_notional_converts_base_currency_directly():
    cross = spec_from_registry("EUR-JPY")
    assert notional_account(cross, 0.25, 1.16) == 25_000 * 1.16


@pytest.mark.parametrize("rate", [0, -1, float("nan"), float("inf")])
def test_invalid_conversion_cannot_create_zero_or_undefined_margin(rate):
    with pytest.raises(ValueError, match="base-to-account rate"):
        notional_account(spec_from_registry("EUR-JPY"), 0.25, rate)


@pytest.mark.parametrize("rate", [0, -1, float("nan"), float("inf"), float("-inf")])
def test_pip_value_and_lot_sizing_reject_invalid_conversion_rates(rate):
    spec = spec_from_registry("EUR-USD")
    with pytest.raises(ValueError, match="quote-to-account rate"):
        pip_value_per_lot(spec, rate)
    with pytest.raises(ValueError, match="quote-to-account rate"):
        lots_for_risk(spec, 10_000, 0.01, 0.002, rate)
    with pytest.raises(ValueError, match="base-to-account rate"):
        lots_for_flat_margin(spec, 1000, 50, 1.12, rate)


@pytest.mark.parametrize(("equity", "expected"), [
    (10_000, 0.50),  # $100 risk / $200 per lot
    (10_199, 0.50),  # $101.99 / $200 = 0.50995
    (199, 0.0),  # $1.99 / $200 is below 0.01 lots
])
def test_risk_budget_at_twenty_pip_stop(equity, expected):
    spec = spec_from_registry("EUR-USD")
    assert lots_for_risk(spec, equity, 0.01, 20 * spec.pip_size, 1) == expected


def test_stop_risk_in_non_account_quote_currency():
    spec = spec_from_registry("USD-JPY")
    # A 0.20 JPY stop costs 20,000 JPY per lot, or 125 USD at 160 JPY/USD.
    assert lots_for_risk(spec, 10_000, 0.01, 0.20, 1 / 160) == 0.8


@pytest.mark.parametrize(("fraction", "distance"), [(0, 0.002), (-0.01, 0.002), (0.01, 0), (0.01, -0.002)])
def test_nonpositive_risk_or_stop_rejected(fraction, distance):
    with pytest.raises(ValueError):
        lots_for_risk(spec_from_registry("EUR-USD"), 10_000, fraction, distance, 1)


@pytest.mark.parametrize(("leverage", "expected"), [(10, 10_000), (50, 2_000), (100, 1_000)])
def test_margin_divides_notional_by_leverage(leverage, expected):
    assert margin_required(100_000, leverage, spec_from_registry("EUR-USD")) == expected


def test_only_supplied_spec_caps_leverage():
    assert margin_required(100_000, 200) == 500
    spec = spec_from_registry("EUR-USD", max_leverage=50)
    with pytest.raises(ValueError, match="leverage"):
        margin_required(100_000, 51, spec)


def test_infinite_leverage_cannot_eliminate_margin_without_a_spec():
    with pytest.raises(ValueError, match="leverage"):
        margin_required(100_000, float("inf"))


@pytest.mark.parametrize("leverage", [0, -1, 101])
def test_invalid_leverage_cannot_fund_a_position(leverage):
    spec = spec_from_registry("EUR-USD")
    with pytest.raises(ValueError):
        margin_required(100_000, leverage, spec)
    with pytest.raises(ValueError):
        lots_for_flat_margin(spec, 1000, leverage, 1.12, 1.12)


@pytest.mark.parametrize(("budget", "expected"), [(330.6, 0.29), (330.59999999999997, 0.28), (45.6, 0.0)])
def test_flat_margin_floors_steps_without_double_conversion(budget, expected):
    spec = spec_from_registry("EUR-JPY", min_lot=0.05)
    # 1 EUR = 1.14 USD: margin at 100x is 1,140 USD/lot, so 0.29 lots cost 330.60.
    assert lots_for_flat_margin(spec, budget, 100, price=177.5, base_to_account_rate=1.14) == expected
