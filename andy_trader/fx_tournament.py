"""Paper-only tournament for daily FX strategies."""

import argparse
import json
import math
import sqlite3
from collections import Counter
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from statistics import NormalDist
from uuid import uuid4

import numpy as np

from .fx_backtest import load_daily_closes, run_backtest, walk_forward_slices
from .fx_strategies import STRATEGIES, expand
from .store import default_database_path


NULL_FAMILIES = {"buy_and_hold", "always_flat", "seeded_random"}
ANNUAL_SCALE = math.sqrt(252)


def _bootstrap_indices(n, mean_block, rng):
    """At a restart draw uniformly; otherwise take (previous + 1) % n."""
    steps = np.arange(n)
    starts = np.r_[0, np.flatnonzero(rng.random(n - 1) < 1 / mean_block) + 1]
    offsets = np.zeros(n, dtype=int)
    offsets[starts] = rng.integers(n, size=len(starts)) - starts
    last_start = np.zeros(n, dtype=int)
    last_start[starts] = starts
    return (steps + offsets[np.maximum.accumulate(last_start)]) % n


def reality_check_pvalue(returns_matrix, *, bootstrap, mean_block, seed):
    """V = max(sqrt(n) * mean); p = (1 + count(V_b >= V)) / (1 + B).

    V_b uses the resampled mean minus the original mean for each candidate.
    All rows share one stationary resample. The common sqrt(n) cancels.
    """
    matrix = np.asarray(returns_matrix, dtype=float)
    if matrix.ndim != 2 or not matrix.size or not np.isfinite(matrix).all():
        raise ValueError("expected a nonempty finite matrix of daily returns")
    if bootstrap < 1 or mean_block < 1 or not math.isfinite(mean_block):
        raise ValueError("bootstrap and mean_block must be at least one")
    rng = np.random.default_rng(seed)
    n = matrix.shape[1]
    observed = matrix.mean(axis=1).max()
    count = 0
    for _ in range(bootstrap):
        indices = _bootstrap_indices(n, mean_block, rng)
        # Subtracting one original visit per date centers every candidate.
        weights = np.bincount(indices, minlength=n) - 1
        centered = np.einsum("ij,j->i", matrix, weights) / n
        count += int(centered.max() >= observed)
    return (1 + count) / (bootstrap + 1)


def deflated_sharpe(sharpe_daily, trials, sharpe_variance, days, skew, kurtosis):
    """SR0 = sd(SR) * ((1-gamma)*q(1-1/N) + gamma*q(1-1/(N*e))).

    DSR = Phi((SR-SR0)*sqrt(days-1) / sqrt(1-skew*SR+(kurtosis-1)*SR²/4)).
    SR is daily, kurtosis is raw, and q is the inverse standard normal CDF.
    """
    inputs = (sharpe_daily, sharpe_variance, skew, kurtosis)
    if any(v is None or not math.isfinite(v) for v in inputs):
        return None
    if trials < 2 or days < 2 or sharpe_variance <= 0:
        return None
    denominator = 1 - skew * sharpe_daily + (kurtosis - 1) * sharpe_daily**2 / 4
    if denominator <= 0:
        return None
    normal = NormalDist()
    euler = 0.5772156649
    sr0 = math.sqrt(sharpe_variance) * (
        (1 - euler) * normal.inv_cdf(1 - 1 / trials)
        + euler * normal.inv_cdf(1 - 1 / (trials * math.e))
    )
    return normal.cdf((sharpe_daily - sr0) * math.sqrt((days - 1) / denominator))


def null_band(group_results):
    """Luck threshold = 95th percentile of defined seeded_random annual Sharpes."""
    values = [r.sharpe for r in group_results
              if r.label.startswith("seeded_random(") and r.sharpe is not None]
    return float(np.percentile(values, 95)) if values else None


def _family(label):
    return label.partition("(")[0]


def _walk_forward(dates, closes, positions, train_years, test_years, cost):
    windows = walk_forward_slices(dates, train_years, test_years)
    selected = [0] * len(dates)
    labels = []
    for start, stop, first, end in windows:
        train_dates, train_closes = dates[start:stop], closes[start:stop]
        best, best_score = None, -math.inf
        for label, targets in positions.items():
            if _family(label) in NULL_FAMILIES:
                continue
            train = run_backtest(label, "", train_dates, train_closes, targets[start:stop],
                                 leverage=1.0, round_trip_cost_bps=cost)
            if train.sharpe is not None and train.sharpe > best_score:
                best, best_score = label, train.sharpe
        labels.append(best)
        if best is not None:
            # Test bars are realization dates. Yesterday's target earns today's return.
            selected[first-1:end-1] = positions[best][first-1:end-1]
    if not windows:
        return [], [], None
    result = run_backtest("walk forward", "", dates, closes, selected,
                          leverage=1.0, round_trip_cost_bps=cost)
    returns = [r for _, _, first, end in windows for r in result.daily_returns[first-1:end-1]]
    volatility = np.std(returns) if min(returns) != max(returns) else 0
    sharpe = float(np.mean(returns) / volatility * ANNUAL_SCALE) if volatility else None
    return returns, labels, sharpe


def walk_forward_selection(dates, closes, candidates, *, train_years, test_years, round_trip_cost_bps):
    """Pick argmax(training Sharpe); OOS Sharpe = sqrt(252) * mean(test) / sd(test).

    Candidates are (label, causal position function) pairs as returned by expand.
    A window with no defined training Sharpe stays flat.
    """
    positions = {label: rule(closes) for label, rule in candidates}
    return _walk_forward(dates, closes, positions, train_years, test_years, round_trip_cost_bps)


def _candidate_dsr(result, returns, trials, variance):
    if result.sharpe is None:
        return None
    z = (returns - returns.mean()) / (result.annual_volatility / ANNUAL_SCALE)
    return deflated_sharpe(result.sharpe / ANNUAL_SCALE, trials, variance, len(z),
                           float(np.mean(z**3)), float(np.mean(z**4)))


def _reasons(sharpe, dsr, trials, rc, band, oos):
    reasons = {}
    if sharpe is None or sharpe <= 0:
        reasons["Sharpe after costs"] = ("undefined" if sharpe is None else
                                         "negative" if sharpe < 0 else "zero") + " Sharpe after costs"
    if dsr is None or dsr < 0.95:
        score = "undefined" if dsr is None else f"{dsr:.3g} below 0.95"
        reasons["Deflated Sharpe"] = f"deflated Sharpe {score} (luck from trying {trials} variants)"
    if rc >= 0.05:
        reasons["Group reality check"] = f"group reality check p {rc:.3g} not below 0.05"
    if band is None or sharpe is None or sharpe <= band:
        reasons["Random null band"] = ("random null band comparison undefined" if band is None or sharpe is None
                                       else f"inside the random null band {band:.3g}")
    if oos is None or oos <= 0:
        state = "undefined" if oos is None else "negative" if oos < 0 else "zero"
        reasons["Walk forward out of sample"] = f"walk forward out of sample Sharpe {state}"
    return reasons


def _next_try(result, family, drag, dsr):
    # Frequent trading: at least one unit of turnover per five return bars.
    if result.turnover >= (result.bars - 1) / 5 and drag >= 0.02:
        return "slow it down: longer lookback or a minimum move before changing position"
    if result.sharpe is not None and result.sharpe < 0:
        if family == "mean_reversion":
            return "fade only extremes with a wider entry and a time stop"
        if family in {"trend_ma", "momentum", "breakout"}:
            return "test only on pairs and years where trends persisted, or add a volatility filter"
    if result.sharpe is not None and result.sharpe > 0 and (dsr is None or dsr < 0.95):
        return "needs more data or a rule set fixed in advance, do not tune further on the same years"
    return "no change suggested, keep as a recorded negative result"


def _metrics(result):
    return dict(start_date=result.start.isoformat(), end_date=result.end.isoformat(), bars=result.bars,
                annual_return=result.annual_return, annual_volatility=result.annual_volatility,
                sharpe=result.sharpe, max_drawdown=result.max_drawdown, turnover=result.turnover,
                ruined=result.ruined)


def run_group(instrument, dates, closes, *, round_trip_cost_bps, leverages, train_years,
              test_years, bootstrap, mean_block, seed):
    if len(dates) < 2:
        raise ValueError(f"{instrument} needs at least two daily closes")
    positions = {label: rule(closes) for family in STRATEGIES for label, rule in expand(family)}

    def backtest(label, leverage, cost):
        return run_backtest(label, instrument, dates, closes, positions[label],
                            leverage=leverage, round_trip_cost_bps=cost)

    results = [backtest(label, 1.0, round_trip_cost_bps) for label in positions]
    matrix = np.asarray([r.daily_returns for r in results])
    rc = reality_check_pvalue(matrix, bootstrap=bootstrap, mean_block=mean_block, seed=seed)
    band = null_band(results)
    _, _, oos = _walk_forward(dates, closes, positions, train_years, test_years, round_trip_cost_bps)
    sharpes = [r.sharpe / ANNUAL_SCALE for r in results
               if _family(r.label) not in NULL_FAMILIES and r.sharpe is not None]
    variance = float(np.var(sharpes)) if sharpes else None
    trials = sum(_family(label) not in NULL_FAMILIES for label in positions)
    rows, leverage_rows = [], []
    for result, returns in zip(results, matrix):
        label = result.label
        family = _family(label)
        gross = backtest(label, 1.0, 0) if round_trip_cost_bps else result
        drag = gross.annual_return - result.annual_return
        dsr, reasons, suggestion, verdict = None, {}, None, "null"
        if family not in NULL_FAMILIES:
            dsr = _candidate_dsr(result, returns, trials, variance)
            reasons = _reasons(result.sharpe, dsr, trials, rc, band, oos)
            verdict = "loser" if reasons else "survivor"
            if reasons:
                if drag >= 0.02:
                    reasons["Cost drag"] = f"cost drag {100 * drag:.1f} percent a year"
                suggestion = _next_try(result, family, drag, dsr)
        row = dict(instrument=instrument, label=label, family=family, cost_bps=round_trip_cost_bps,
                   leverage=1.0, **_metrics(result), deflated_sharpe=dsr, group_rc_pvalue=rc,
                   null_band=band, oos_sharpe=oos, verdict=verdict, reasons=list(reasons.values()),
                   reason_types=list(reasons), next_try=suggestion, cost_drag_annual=drag)
        rows.append(row)
        if verdict == "survivor":
            for leverage in leverages:
                leveraged = backtest(label, leverage, round_trip_cost_bps)
                leverage_rows.append({**row, **_metrics(leveraged), "leverage": leverage})
    return rows, leverage_rows


_SCHEMA = """CREATE TABLE IF NOT EXISTS strategy_results (
    id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT, created_at TEXT, instrument TEXT,
    label TEXT, family TEXT, cost_bps REAL, leverage REAL, start_date TEXT, end_date TEXT,
    bars INTEGER, annual_return REAL, annual_volatility REAL, sharpe REAL, max_drawdown REAL,
    turnover REAL, ruined INTEGER, deflated_sharpe REAL, group_rc_pvalue REAL, null_band REAL,
    oos_sharpe REAL, verdict TEXT, reasons TEXT, next_try TEXT
)"""
_INSERT = """INSERT INTO strategy_results (
    run_id, created_at, instrument, label, family, cost_bps, leverage, start_date, end_date,
    bars, annual_return, annual_volatility, sharpe, max_drawdown, turnover, ruined,
    deflated_sharpe, group_rc_pvalue, null_band, oos_sharpe, verdict, reasons, next_try
) VALUES (
    :run_id, :created_at, :instrument, :label, :family, :cost_bps, :leverage, :start_date, :end_date,
    :bars, :annual_return, :annual_volatility, :sharpe, :max_drawdown, :turnover, :ruined,
    :deflated_sharpe, :group_rc_pvalue, :null_band, :oos_sharpe, :verdict, :reasons, :next_try
)"""


def run_tournament(connection, instruments, *, round_trip_cost_bps, leverages, train_years,
                   test_years, bootstrap, mean_block, seed, run_id=None):
    run_id = run_id or str(uuid4())
    created = datetime.now(UTC).isoformat()
    rows, leverage_rows = [], []
    for instrument in instruments:
        dates, closes = load_daily_closes(connection, instrument)
        base, extra = run_group(instrument, dates, closes, round_trip_cost_bps=round_trip_cost_bps,
                                leverages=leverages, train_years=train_years, test_years=test_years,
                                bootstrap=bootstrap, mean_block=mean_block, seed=seed)
        rows.extend(base)
        leverage_rows.extend(extra)
    with connection:
        connection.execute(_SCHEMA)
        for batch in (rows, (row for row in leverage_rows if row["leverage"] != 1.0)):
            connection.executemany(_INSERT, ({**row, "run_id": run_id, "created_at": created,
                                              "reasons": json.dumps(row["reasons"])} for row in batch))
    return dict(run_id=run_id, cost_bps=round_trip_cost_bps, bootstrap=bootstrap, seed=seed,
                rows=rows, leverage_rows=leverage_rows)


def _fmt(value):
    return "undefined" if value is None else f"{value:.4g}"


def write_report(path, run_summary):
    runs = [run_summary] if isinstance(run_summary, dict) else run_summary
    rows = [row for run in runs for row in run["rows"]]
    losers = sorted((r for r in rows if r["verdict"] == "loser"),
                    key=lambda r: r["sharpe"] if r["sharpe"] is not None else -math.inf, reverse=True)
    lines = ["# Paper FX strategy tournament", ""]
    for run in runs:
        base = run["rows"]
        start, end = min(r["start_date"] for r in base), max(r["end_date"] for r in base)
        trials = sum(r["verdict"] != "null" for r in base)
        lines += [f"Run id: {run['run_id']}. Date range: {start} to {end}. Trials: {trials}. "
                  f"Round trip cost: {run['cost_bps']:g} bps. Bootstrap: {run['bootstrap']}. Seed: {run['seed']}.", ""]
    lines += ["## Survivors", ""]
    if any(r["verdict"] == "survivor" for r in rows):
        lines += ["| Instrument | Cost (bps) | Candidate | Leverage | Annual return | Max drawdown | Ruined |",
                  "|---|---:|---|---:|---:|---:|---|"]
        for run in runs:
            for r in run["leverage_rows"]:
                lines.append(f"| {r['instrument']} | {r['cost_bps']:g} | {r['label']} | {r['leverage']:g} | "
                             f"{r['annual_return']:.2%} | {r['max_drawdown']:.2%} | {'yes' if r['ruined'] else 'no'} |")
    else:
        lines.append("No candidate survived.")
    lines += ["", "## Top 10 losers by Sharpe", "", "| Instrument | Cost (bps) | Candidate | Sharpe | Reasons | Next try |",
              "|---|---:|---|---:|---|---|"]
    for r in losers[:10]:
        lines.append(f"| {r['instrument']} | {r['cost_bps']:g} | {r['label']} | {_fmt(r['sharpe'])} | "
                     f"{'; '.join(r['reasons'])} | {r['next_try']} |")
    lines += ["", "## Random null band", "", "| Instrument | Cost (bps) | 95th percentile Sharpe |", "|---|---:|---:|"]
    bands = {(r['instrument'], r['cost_bps']): r['null_band'] for r in rows}
    for (instrument, cost), band in bands.items():
        lines.append(f"| {instrument} | {cost:g} | {_fmt(band)} |")
    lines += ["", "## Losers by reason", "", "| Reason | Count |", "|---|---:|"]
    for reason, count in Counter(key for r in losers for key in r["reason_types"]).most_common():
        lines.append(f"| {reason} | {count} |")
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--instruments", required=True)
    parser.add_argument("--cost-bps", required=True)
    parser.add_argument("--leverage", required=True)
    parser.add_argument("--train-years", type=int, default=10)
    parser.add_argument("--test-years", type=int, default=1)
    parser.add_argument("--bootstrap", type=int, default=1000)
    parser.add_argument("--mean-block", type=float, default=20)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--report", type=Path, default=Path("research/FX_TOURNAMENT.md"))
    parser.add_argument("--db", type=Path)
    args = parser.parse_args(argv)
    instruments = list(dict.fromkeys(s.strip() for s in args.instruments.split(",")))
    if not all(instruments):
        parser.error("--instruments requires instrument names")
    try:
        costs = list(dict.fromkeys(float(s) for s in args.cost_bps.split(",")))
        leverages = list(dict.fromkeys(float(s) for s in args.leverage.split(",")))
        if any(not math.isfinite(v) or v <= 0 for v in leverages):
            raise ValueError("--leverage must contain positive finite numbers")
        runs = []
        with closing(sqlite3.connect(args.db or default_database_path())) as connection:
            for cost in costs:
                run = run_tournament(connection, instruments, round_trip_cost_bps=cost, leverages=leverages,
                                     train_years=args.train_years, test_years=args.test_years,
                                     bootstrap=args.bootstrap, mean_block=args.mean_block, seed=args.seed)
                runs.append(run)
                for instrument in instruments:
                    group = [r for r in run["rows"] if r["instrument"] == instrument]
                    best = max((r["sharpe"] for r in group if r["sharpe"] is not None), default=None)
                    survivors = sum(r["verdict"] == "survivor" for r in group)
                    print(f"{instrument} cost {cost:g} bps: {len(group)} candidates, {survivors} survivors, "
                          f"best Sharpe {_fmt(best)}, null band {_fmt(group[0]['null_band'])}, "
                          f"RC p-value {_fmt(group[0]['group_rc_pvalue'])}")
        write_report(args.report, runs)
    except ValueError as error:
        parser.error(str(error))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
