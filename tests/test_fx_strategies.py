import pytest

from andy_trader.fx_strategies import (
    STRATEGIES,
    always_flat,
    breakout,
    buy_and_hold,
    expand,
    mean_reversion,
    momentum,
    seeded_random,
    trend_ma,
)


PRICES = [1, 2, 3, 4, 5, 4, 3, 2, 1]


def test_trend_ma():
    assert trend_ma(PRICES, 2, 3) == [0, 0, 1, 1, 1, 1, -1, -1, -1]
    assert trend_ma([2, 2, 2], 1, 3) == [0, 0, 0]


def test_momentum():
    assert momentum(PRICES, 2) == [0, 0, 1, 1, 1, 0, -1, -1, -1]


def test_breakout_holds_until_a_new_breakout():
    assert breakout(PRICES, 2) == [0, 0, 1, 1, 1, 1, -1, -1, -1]
    assert breakout([5, 4, 3, 3, 4], 2) == [0, 0, -1, -1, 1]


def test_mean_reversion_holds_and_exits():
    assert mean_reversion(PRICES, 3, 1.0, 0.75) == [0, 0, -1, -1, -1, 0, 1, 1, 1]
    assert mean_reversion([1, 2, 3, 2.9, 2.95], 3, 1.0, 0.25) == [0, 0, -1, -1, 0]


def test_mean_reversion_enters_at_threshold_and_flattens_at_zero_deviation():
    assert mean_reversion([1, 2, 2, 1, 1], 2, 1.0, 0.0) == [0, -1, 0, 1, 0]


def test_benchmarks():
    assert buy_and_hold(PRICES) == [1] * len(PRICES)
    assert always_flat(PRICES) == [0] * len(PRICES)
    closes = PRICES * 3
    positions = seeded_random(closes, 0)
    assert set(positions) == {-1, 1}
    assert positions == seeded_random(closes, 0)
    assert positions != seeded_random(closes, 1)


@pytest.mark.parametrize("name", STRATEGIES)
def test_strategy_positions_do_not_depend_on_future_bars(name):
    closes = [100.0 + t % 21 - (t // 21) % 4 for t in range(270)]
    for label, strategy in expand(name):
        full = strategy(closes)
        assert len(full) == len(closes), label
        for k in (0, 1, 19, 20, 57, 119, 200, 251, 269):
            assert strategy(closes[:k]) == full[:k], (label, k)


@pytest.mark.parametrize(("name", "count"), [
    ("trend_ma", 13), ("momentum", 4), ("breakout", 3), ("mean_reversion", 12),
    ("buy_and_hold", 1), ("always_flat", 1), ("seeded_random", 10),
])
def test_expand_grid_sizes_and_unique_labels(name, count):
    variants = expand(name)
    assert len(variants) == len({label for label, _ in variants}) == count


def test_expanded_label_uses_its_own_parameters():
    strategy = dict(expand("trend_ma"))["trend_ma(fast=10, slow=50)"]
    assert strategy(list(range(51))) == [0] * 49 + [1, 1]


@pytest.mark.parametrize(("strategy", "args"), [
    (trend_ma, (0, 3)), (trend_ma, (1, -1)), (trend_ma, (3, 3)), (trend_ma, (4, 3)),
    (momentum, (0,)), (momentum, (1.5,)),
    (breakout, (-2,)),
    (mean_reversion, (0, 1.5, 0)), (mean_reversion, (3, 0, 0)),
    (mean_reversion, (3, 1.5, -0.5)), (mean_reversion, (3, 1.5, 1.5)),
    (mean_reversion, (3, 1.5, 2)), (mean_reversion, (3, float("inf"), 0)),
    (seeded_random, (None,)),
])
def test_invalid_strategy_parameters(strategy, args):
    with pytest.raises(ValueError):
        strategy([], *args)
