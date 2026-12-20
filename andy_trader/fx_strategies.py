"""Daily target positions for paper FX research."""

import random
from functools import partial
from math import isfinite
from statistics import fmean, pstdev


def _check_lookback(value, name):
    if type(value) is not int or value <= 0:
        raise ValueError(f"{name} must be a positive integer")


def trend_ma(closes, fast, slow):
    _check_lookback(fast, "fast")
    _check_lookback(slow, "slow")
    if fast >= slow:
        raise ValueError("fast must be shorter than slow")

    positions = [0] * len(closes)
    for end in range(slow, len(closes) + 1):
        fast_ma = fmean(closes[i] for i in range(end - fast, end))
        slow_ma = fmean(closes[i] for i in range(end - slow, end))
        positions[end - 1] = (fast_ma > slow_ma) - (fast_ma < slow_ma)
    return positions


def momentum(closes, lookback):
    _check_lookback(lookback, "lookback")
    positions = [0] * len(closes)
    for t in range(lookback, len(closes)):
        close, past = closes[t], closes[t - lookback]
        positions[t] = (close > past) - (close < past)
    return positions


def breakout(closes, window):
    _check_lookback(window, "window")
    positions = [0] * len(closes)
    position = 0
    for t in range(window, len(closes)):
        previous = closes[t - window:t]
        if closes[t] > max(previous):
            position = 1
        elif closes[t] < min(previous):
            position = -1
        positions[t] = position
    return positions


def mean_reversion(closes, window, entry_z, exit_z):
    _check_lookback(window, "window")
    if not (0 <= exit_z < entry_z and isfinite(entry_z)):
        raise ValueError("thresholds must satisfy 0 <= exit_z < entry_z < infinity")

    positions = [0] * len(closes)
    position = 0
    for end in range(window, len(closes) + 1):
        recent = closes[end - window:end]
        deviation = pstdev(recent)
        if deviation == 0:
            position = 0
        else:
            z = (recent[-1] - fmean(recent)) / deviation
            if z >= entry_z:
                position = -1
            elif z <= -entry_z:
                position = 1
            elif abs(z) <= exit_z:
                position = 0
        positions[end - 1] = position
    return positions


def buy_and_hold(closes):
    return [1] * len(closes)


def always_flat(closes):
    return [0] * len(closes)


def seeded_random(closes, seed):
    if type(seed) is not int:
        raise ValueError("seed must be an integer")
    rng = random.Random(seed)
    return [rng.choice((-1, 1)) for _ in closes]


STRATEGIES = {
    "trend_ma": (trend_ma, [
        {"fast": fast, "slow": slow}
        for fast in (5, 10, 20, 50)
        for slow in (20, 50, 100, 200)
        if fast < slow
    ]),
    "momentum": (momentum, [{"lookback": lookback} for lookback in (20, 60, 120, 250)]),
    "breakout": (breakout, [{"window": window} for window in (20, 55, 100)]),
    "mean_reversion": (mean_reversion, [
        {"window": window, "entry_z": entry_z, "exit_z": exit_z}
        for window in (20, 50)
        for entry_z in (1.5, 2.0, 2.5)
        for exit_z in (0.0, 0.5)
    ]),
    "buy_and_hold": (buy_and_hold, [{}]),
    "always_flat": (always_flat, [{}]),
    "seeded_random": (seeded_random, [{"seed": seed} for seed in range(10)]),
}


def expand(name):
    strategy, grid = STRATEGIES[name]
    variants = []
    for parameters in grid:
        args = ", ".join(f"{key}={value}" for key, value in parameters.items())
        variants.append((f"{name}({args})", partial(strategy, **parameters)))
    return variants
