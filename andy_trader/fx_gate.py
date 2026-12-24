"""Report whether settled FX signals clear the paper research gate."""

import argparse
import sqlite3
from collections import Counter, defaultdict
from contextlib import closing
from dataclasses import dataclass
from math import fsum, isclose, log, sqrt
from pathlib import Path
from statistics import quantiles

from andy_trader.instruments import currencies, get_instrument, list_instruments
from andy_trader.store import default_database_path


_BASELINES = {"buy_and_hold", "always_flat"}
# Signals logged before commit a15fd90 (23 Dec 2026) were built on unfinished daily bars.
_FIRST_CLEAN_SIGNAL_AT = "2026-12-23T05:13:40+00:00"


def currency_legs(instrument):
    return currencies(instrument)


def bucket_weights(instruments_by_date):
    legs = {}
    weights = {}
    for close_date, instruments in instruments_by_date.items():
        counts = Counter()
        for instrument in instruments:
            if instrument not in legs:
                legs[instrument] = currency_legs(instrument)
            counts.update(legs[instrument])
        for instrument in instruments:
            weights[close_date, instrument] = min(1 / counts[leg] for leg in legs[instrument])
    return weights


def effective_days(weights):
    return fsum(weights.values())


def net_currency_exposure(positions):
    exposure = defaultdict(int)
    for instrument, units in positions.items():
        pair = get_instrument(instrument)
        exposure[pair.base_currency] += units
        exposure[pair.quote_currency] -= units
    return dict(exposure)


def check_exposure(exposure, cap):
    return [currency for currency, units in exposure.items() if abs(units) > cap]


def settled_returns(connection, label, instruments, *, round_trip_cost_bps):
    instruments = tuple(instruments)
    if not instruments:
        return {}
    slots = ", ".join("?" for _ in instruments)
    rows = connection.execute(
        f"""
        SELECT instrument, close_date, position, gross_return, settled_at
        FROM fx_signals
        WHERE label = ? AND instrument IN ({slots}) AND julianday(created_at) >= julianday(?)
        ORDER BY instrument, close_date
        """,
        (label, *instruments, _FIRST_CLEAN_SIGNAL_AT),
    )
    half_cost = round_trip_cost_bps / 2 / 10_000
    previous = {}
    returns = defaultdict(list)
    for instrument, close_date, position, gross, settled_at in rows:
        if settled_at is not None and gross is not None:
            cost = abs(position - previous.get(instrument, 0)) * half_cost
            returns[instrument].append((close_date, gross - cost))
        previous[instrument] = position
    return dict(returns)


@dataclass(frozen=True)
class GateVerdict:
    label: str
    eligible: bool
    reasons: list[str]
    effective_days: float
    raw_days: int
    weighted_mean_daily: float | None
    weighted_sharpe: float | None
    recent_weighted_mean_daily: float | None
    null_band_sharpe: float | None


def _pair_days(connection, label, instruments, cost_bps):
    returns = settled_returns(connection, label, instruments, round_trip_cost_bps=cost_bps)
    return {(day, instrument): value for instrument, rows in returns.items() for day, value in rows}


def _weighted_mean(returns, weights, days):
    return fsum(weight * returns[key] for key, weight in weights.items()) / days


def _weighted_sharpe(returns, weights, days, mean):
    first = returns[next(iter(weights))]
    if all(returns[key] == first for key in weights):
        return None
    variance = fsum(weight * (returns[key] - mean) ** 2 for key, weight in weights.items()) / days
    return mean / sqrt(variance) * sqrt(252) if variance else None


def _recent_mean(returns, weights, instruments_by_date, recent_days):
    if not 0 < recent_days <= effective_days(weights):
        return None
    total = 0.0
    daily_returns = []
    for day in sorted(instruments_by_date, reverse=True):
        keys = [(day, instrument) for instrument in instruments_by_date[day]]
        total += fsum(weights[key] for key in keys)
        daily_returns.append(fsum(weights[key] * returns[key] for key in keys))
        if total >= recent_days or isclose(total, recent_days, rel_tol=1e-12):
            return fsum(daily_returns) / total
    return None


def _null_band(connection, null_labels, instruments, weights, days, cost_bps):
    if not null_labels:
        return None, ["No null labels configured"]
    sharpes, reasons = [], []
    for label in null_labels:
        returns = _pair_days(connection, label, instruments, cost_bps)
        if not weights.keys() <= returns.keys():
            reasons.append(f"Null label {label} is missing settled rows on the matching pair-days")
            continue
        mean = _weighted_mean(returns, weights, days)
        sharpe = _weighted_sharpe(returns, weights, days, mean)
        if sharpe is None:
            reasons.append(f"Null label {label} has undefined Sharpe (zero volatility)")
        else:
            sharpes.append(sharpe)
    if reasons:
        return None, reasons
    band = sharpes[0] if len(sharpes) == 1 else quantiles(sharpes, n=20, method="inclusive")[-1]
    return band, []


def _family(label):
    return label.split("(", 1)[0]


def evaluate_label(connection, label, instruments, *, round_trip_cost_bps,
                   min_effective_days, recent_days, null_labels):
    instruments = tuple(instruments)
    null_labels = tuple(null_labels)
    returns = _pair_days(connection, label, instruments, round_trip_cost_bps)
    instruments_by_date = defaultdict(list)
    for day, instrument in returns:
        instruments_by_date[day].append(instrument)
    weights = bucket_weights(instruments_by_date)
    days = effective_days(weights)

    reasons = []
    if _family(label) in _BASELINES or _family(label) == "seeded_random" or label in null_labels:
        reasons.append("Baseline or null label is not eligible")
    if not days >= min_effective_days:
        reasons.append(f"Only {days:g} effective days; need at least {min_effective_days:g}")
    if not weights:
        reasons.append("No settled rows")
        return GateVerdict(label, False, reasons, days, 0, None, None, None, None)

    mean = _weighted_mean(returns, weights, days)
    if not mean > 0:
        reasons.append("Weighted mean daily net return is not positive")
    recent = _recent_mean(returns, weights, instruments_by_date, recent_days)
    if recent is None:
        reasons.append(f"Not enough data for the recent window of {recent_days:g} effective days")
    elif not recent > 0:
        reasons.append("Weighted mean daily net return in the recent window is not positive")

    sharpe = _weighted_sharpe(returns, weights, days, mean)
    band, null_reasons = _null_band(connection, null_labels, instruments, weights, days, round_trip_cost_bps)
    reasons.extend(null_reasons)
    if sharpe is None:
        reasons.append("Weighted Sharpe is undefined (zero volatility)")
    elif band is not None and not sharpe > band:
        reasons.append("Weighted Sharpe does not beat the 95th percentile null band")

    by_instrument = defaultdict(list)
    for (_, instrument), weight in weights.items():
        by_instrument[instrument].append(weight)
    for instrument, counts in by_instrument.items():
        if fsum(counts) > days / 2:
            reasons.append(f"{instrument} supplies more than half of the effective days")
    return GateVerdict(label, not reasons, reasons, days, len(weights), mean, sharpe, recent, band)


def evaluate_all(connection, labels, instruments, *, round_trip_cost_bps,
                 min_effective_days, recent_days, null_labels):
    instruments, null_labels = tuple(instruments), tuple(null_labels)
    verdicts = [
        evaluate_label(
            connection, label, instruments, round_trip_cost_bps=round_trip_cost_bps,
            min_effective_days=min_effective_days, recent_days=recent_days, null_labels=null_labels,
        )
        for label in labels
    ]
    return sorted(verdicts, key=lambda verdict: not verdict.eligible)


def propose(verdicts, wanted):
    candidates = len(verdicts)
    picks = [verdict.label for verdict in verdicts if verdict.eligible][:max(0, wanted)]
    premium = sqrt(2 * log(candidates)) if candidates > 1 else 0.0
    note = (
        f"Selection premium: {premium:.2f} standard errors. "
        f"Picking the best of {candidates} inflates apparent skill; "
        "the pick must be confirmed on a window it was not selected on. "
        "A ranking is not evidence."
    )
    return picks, note


def _read_verdicts(path, instruments, *, cost_bps, min_effective_days, recent_days):
    with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)) as connection:
        labels = [label for (label,) in connection.execute("SELECT DISTINCT label FROM fx_signals ORDER BY label")]
        null_labels = [label for label in labels if _family(label) == "seeded_random"]
        return evaluate_all(
            connection, labels, instruments, round_trip_cost_bps=cost_bps,
            min_effective_days=min_effective_days, recent_days=recent_days, null_labels=null_labels,
        )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cost-bps", type=float, required=True)
    parser.add_argument("--min-effective-days", type=float, required=True)
    parser.add_argument("--recent-days", type=float, required=True)
    parser.add_argument("--db", type=Path)
    parser.add_argument("--instruments")
    parser.add_argument("--wanted", type=int)
    args = parser.parse_args(argv)

    instruments = ([item.instrument for item in list_instruments("forex")]
                   if args.instruments is None else [name.strip() for name in args.instruments.split(",")])
    try:
        verdicts = _read_verdicts(
            args.db or default_database_path(), instruments, cost_bps=args.cost_bps,
            min_effective_days=args.min_effective_days, recent_days=args.recent_days,
        )
    except sqlite3.Error as exc:
        print(f"Cannot read FX signals: {exc}")
        verdicts = []

    wanted = len(verdicts) if args.wanted is None else max(0, args.wanted)
    print(f"Eligible FX labels: {sum(verdict.eligible for verdict in verdicts)} of {len(verdicts)}")
    for index, verdict in enumerate(verdicts):
        if index < wanted or _family(verdict.label) in _BASELINES:
            status = "eligible" if verdict.eligible else "blocked"
            reasons = f"; {'; '.join(verdict.reasons)}" if verdict.reasons else ""
            print(f"{verdict.label}: {status} ({verdict.effective_days:g} effective days, "
                  f"{verdict.raw_days} pair-days){reasons}")
    picks, note = propose(verdicts, wanted)
    print(f"Proposed labels: {', '.join(picks) if picks else 'none'}")
    print(note)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
