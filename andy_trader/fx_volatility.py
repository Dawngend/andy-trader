"""Paper-only forecasts of mean squared daily FX log returns."""

import argparse
from bisect import bisect_left
from collections import defaultdict
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from itertools import groupby
import json
from math import inf, isfinite, log, log1p, sqrt
from pathlib import Path
from statistics import NormalDist, fmean

import numpy as np
from numpy.lib.stride_tricks import sliding_window_view

from .fx_backtest import load_daily_closes
from .instruments import list_instruments
from .registry import initialize_registry
from .store import connect, default_database_path

BASELINE = "ewma(0.94)"
ROLLING = {"rolling_std(20)": 20, "rolling_std(60)": 60}
DECAYS = {BASELINE: 0.94, "ewma(0.97)": 0.97}
MODELS = ("long_run_mean", *ROLLING, *DECAYS, "har")
HORIZONS = (5, 20)


def _squared_returns(closes):
    prices = np.asarray(closes, dtype=float)
    return np.log(prices[1:] / prices[:-1]) ** 2


def _means(squares, window):
    if len(squares) < window:
        return np.empty(0)
    return sliding_window_view(squares, window).mean(axis=1)


def long_run_mean(returns, h):
    return float(np.mean(np.square(returns)))


def rolling_std(window):
    def forecast(returns, h):
        if len(returns) < window:
            return None
        return long_run_mean(returns[-window:], h)
    return forecast


def _ewma(squares, lam, values=None):
    if len(squares) < 20:
        return None
    value = float(squares[:20].mean())
    if values is not None:
        values[19] = value
    for i in range(20, len(squares)):
        value = lam * value + (1 - lam) * squares[i]
        if values is not None:
            values[i] = value
    return float(value)


def ewma(lam):
    def forecast(returns, h):
        return _ewma(np.square(returns), lam)
    return forecast


def _features(squares):
    """Row zero is the close with 22 known returns."""
    day = squares[21:]
    return np.column_stack((np.ones(len(day)), day, _means(squares, 5)[17:], _means(squares, 22)))


def _har_fit(features, targets, known_returns, h):
    # Row i uses returns through i+21; its target ends at i+21+h.
    count = known_returns - 21 - h
    if count < 4:
        return None
    y = targets[22:22 + count]
    positive = y[y > 0]
    if not len(positive):
        return None
    coefficients = np.linalg.lstsq(features[:count], y, rcond=None)[0]
    return coefficients, float(positive.min())


def har():
    def forecast(returns, h):
        squares = np.square(returns)
        features = _features(squares)
        fit = _har_fit(features, _means(squares, h), len(squares), h)
        if fit is None:
            return None
        coefficients, floor = fit
        return max(floor, float(features[-1] @ coefficients))
    return forecast


def _forecast_series(days, squares, name, h, first_year):
    """Align forecasts to return dates, with NaN for unavailable history."""
    if name == "long_run_mean":
        return squares.cumsum() / np.arange(1, len(days) + 1)
    values = np.full(len(days), np.nan)
    if name in ROLLING:
        window = ROLLING[name]
        values[window - 1:] = _means(squares, window)
    elif name in DECAYS:
        _ewma(squares, DECAYS[name], values)
    elif name == "har":
        features = _features(squares)
        targets = _means(squares, h)
        start = bisect_left(days, date(first_year, 1, 1))
        while start < len(days):
            end = bisect_left(days, date(days[start].year + 1, 1, 1), lo=start)
            fit = _har_fit(features, targets, start, h)
            if fit is not None:
                coefficients, floor = fit
                values[start:end] = np.maximum(floor, features[start - 21:end - 21] @ coefficients)
            start = end
    else:
        raise ValueError(f"Unknown forecaster: {name}")
    return values


def walk_forward_forecasts(dates, closes, forecaster_name, h, *, first_test_year):
    days = dates[1:]
    squares = _squared_returns(closes)
    values = _forecast_series(days, squares, forecaster_name, h, first_test_year)
    targets = _means(squares, h)[1:]
    start = bisect_left(days, date(first_test_year, 1, 1))
    return [(days[i], float(values[i]), float(targets[i])) for i in range(start, len(targets))
            if not np.isnan(values[i])]


def qlike(forecast, target):
    if target == 0:
        return None
    if forecast == 0:
        return inf
    ratio = target / forecast
    delta = ratio - 1
    return delta - (log1p(delta) if abs(delta) < 0.5 else log(ratio))


def diebold_mariano(loss_a, loss_b, lag):
    """Baseline losses first. Positive statistics favor the second model."""
    diff = np.subtract(loss_a, loss_b)
    n = len(diff)
    if n < 2 or not np.isfinite(diff).all() or np.all(diff == diff[0]):
        return None
    mean = diff.mean()
    centered = diff - mean
    variance = centered @ centered
    for k in range(1, min(n, lag + 1)):
        variance += 2 * (1 - k / (lag + 1)) * (centered[k:] @ centered[:-k])
    if variance <= 0:
        return None
    statistic = float(n * mean / sqrt(variance))
    return statistic, 2 * NormalDist().cdf(-abs(statistic))


def _skill(losses, baseline_losses):
    if baseline_losses:
        baseline = fmean(baseline_losses)
        if baseline > 0 and isfinite(baseline):
            return 1 - fmean(losses) / baseline
    return None


def _track_score(pairs, baseline, h, models_tried):
    losses, reference, squared_errors = [], [], []
    zero_targets = 0
    for day, forecast, target in pairs:
        if day not in baseline:
            continue
        squared_errors.append((sqrt(forecast) - sqrt(target)) ** 2)
        if target == 0:
            zero_targets += 1
            continue
        losses.append(qlike(forecast, target))
        reference.append(qlike(baseline[day], target))
    skill = _skill(losses, reference)
    test = diebold_mariano(reference, losses, h - 1) if all(map(isfinite, reference)) and all(map(isfinite, losses)) else None
    p = test[1] if test else None
    adjusted = min(1.0, p * models_tried) if test else None
    return dict(samples=len(losses), zero_targets=zero_targets, mean_qlike=fmean(losses) if losses else None,
                mse_vol=fmean(squared_errors) if squared_errors else None, skill=skill, raw_p=p,
                models_tried=models_tried, adjusted_p=adjusted,
                beats_baseline=adjusted is not None and adjusted < 0.05 and skill is not None and skill > 0)


def run_track(connection, instruments, horizons, first_test_year):
    rows = []
    for instrument in instruments:
        dates, closes = load_daily_closes(connection, instrument)
        for h in horizons:
            def pairs(model):
                return walk_forward_forecasts(dates, closes, model, h, first_test_year=first_test_year)

            baseline_pairs = pairs(BASELINE)
            baseline = {day: value for day, value, _ in baseline_pairs}
            for model in MODELS:
                scores = _track_score(baseline_pairs if model == BASELINE else pairs(model), baseline, h, len(MODELS))
                rows.append(dict(instrument=instrument, horizon=h, model=model, **scores))
    return rows


def write_report(path, rows):
    columns = ("instrument", "horizon", "model", "samples", "zero_targets", "mean_qlike", "mse_vol",
               "skill", "models_tried", "raw_p", "adjusted_p", "beats_baseline")
    lines = ["# FX volatility forecasts", "", "| " + " | ".join(columns) + " |",
             "| " + " | ".join("---" for _ in columns) + " |"]
    for row in sorted(rows, key=lambda r: (r['skill'] is not None, r['skill']), reverse=True):
        values = [row[col] for col in columns]
        lines.append("| " + " | ".join("NA" if v is None else f"{v:.6g}" if isinstance(v, float) else str(v)
                                       for v in values) + " |")
    lines.extend(["", f"Models that beat the baseline: {sum(row['beats_baseline'] for row in rows)}.", "",
                  "Daily closes are a noisy proxy for variance without intraday data; results with intraday data may differ."])
    Path(path).write_text("\n".join(lines) + "\n", encoding="utf-8")


def _weekday_after(day, h):
    while h:
        day += timedelta(days=1)
        h -= day.weekday() < 5
    return day


def log_forecasts(connection, instruments, now, models):
    logged = 0
    now = now.astimezone(UTC)
    with connection:
        # Serialize the duplicate check and insert without changing the registry schema.
        if not connection.in_transaction:
            connection.execute("BEGIN IMMEDIATE")
        initialize_registry(connection)
        for instrument in instruments:
            dates, closes = load_daily_closes(connection, instrument)
            if len(dates) < 2 or dates[-1] > now.date():
                continue
            last = dates[-1]
            existing = set(tuple(row) for row in connection.execute("""
                SELECT predictor, horizon FROM continuous_predictions
                WHERE instrument = ? AND target_type = 'volatility' AND mode = 'forward'
                  AND json_extract(features_json, '$.last_close_date') = ?
                """, (instrument, last.isoformat())))
            squares = _squared_returns(closes)
            days = dates[1:]
            for h in HORIZONS:
                horizon = f"{h}d"
                for model in models:
                    if (model, horizon) in existing:
                        continue
                    value = _forecast_series(days, squares, model, h, last.year)[-1]
                    if np.isnan(value):
                        continue
                    connection.execute("""
                        INSERT INTO continuous_predictions
                            (predictor, instrument, horizon, target_type, predicted_value, reference_value,
                             mode, features_json, created_at, resolves_at)
                        VALUES (?, ?, ?, 'volatility', ?, ?, 'forward', ?, ?, ?)
                        """, (model, instrument, horizon, float(value), closes[-1],
                              json.dumps({"last_close_date": last.isoformat()}), now.isoformat(),
                              _weekday_after(last, h).isoformat()))
                    existing.add((model, horizon))
                    logged += 1
    return logged


def settle_forecasts(connection, now):
    settled = 0
    now = now.astimezone(UTC)
    with connection:
        initialize_registry(connection)
        pending = connection.execute("""
            SELECT instrument, id, horizon, json_extract(features_json, '$.last_close_date')
            FROM continuous_predictions WHERE target_type = 'volatility' AND settled_at IS NULL
            ORDER BY instrument
            """).fetchall()
        for instrument, group in groupby(pending, key=lambda row: row[0]):
            dates, closes = load_daily_closes(connection, instrument)
            for _, row_id, horizon, origin in group:
                day = date.fromisoformat(origin)
                start = bisect_left(dates, day)
                end = start + int(horizon.removesuffix('d'))
                if end >= len(dates) or dates[start] != day or dates[end] > now.date():
                    continue
                realized = float(_squared_returns(closes[start:end + 1]).mean())
                settled += connection.execute("""
                    UPDATE continuous_predictions SET realized_value = ?, settled_at = ?, settle_note = ?
                    WHERE id = ? AND settled_at IS NULL
                    """, (realized, now.isoformat(), f"{dates[start + 1]} to {dates[end]}", row_id)).rowcount
    return settled


def forward_scores(connection, model_names, baseline, *, min_settled):
    initialize_registry(connection)
    names = set(model_names)
    groups = defaultdict(dict)
    for instrument, horizon, model, origin, forecast, target, settled in connection.execute("""
        SELECT instrument, horizon, predictor, json_extract(features_json, '$.last_close_date'),
               predicted_value, realized_value, settled_at FROM continuous_predictions
        WHERE target_type = 'volatility' AND mode = 'forward'
        """):
        if model in names or model == baseline:
            by_date = groups[instrument, horizon, model]
            if settled is not None:
                by_date[origin] = qlike(forecast, target)
    rows = []
    for (instrument, horizon, model), by_date in groups.items():
        if model not in names:
            continue
        losses = [loss for loss in by_date.values() if loss is not None]
        reference = groups.get((instrument, horizon, baseline), {})
        shared = [day for day in by_date.keys() & reference.keys()
                  if by_date[day] is not None and reference[day] is not None]
        skill = _skill([by_date[d] for d in shared], [reference[d] for d in shared])
        rows.append(dict(instrument=instrument, horizon=horizon, model=model, settled=len(by_date),
                         mean_qlike=fmean(losses) if losses else None, zero_targets=len(by_date) - len(losses),
                         skill=skill, enough=len(by_date) >= min_settled))
    return rows


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for action in ("track", "log", "settle"):
        parser.add_argument(f"--{action}", action="store_true")
    parser.add_argument("--report", type=Path)
    parser.add_argument("--first-test-year", type=int)
    parser.add_argument("--db", type=Path)
    parser.add_argument("--instruments")
    args = parser.parse_args(argv)
    if args.track and (args.report is None or args.first_test_year is None):
        parser.error("--track requires --report and --first-test-year")
    if not (args.track or args.log or args.settle):
        parser.error("choose --track, --log or --settle")
    instruments = ([name.strip() for name in args.instruments.split(',')] if args.instruments else
                   [item.instrument for item in list_instruments("forex")])
    now = datetime.now(UTC)
    with closing(connect(args.db or default_database_path())) as connection:
        if args.track:
            rows = run_track(connection, instruments, HORIZONS, args.first_test_year)
            write_report(args.report, rows)
            print(f"Track: {len(rows)} results written to {args.report}")
        if args.log:
            print(f"Logged: {log_forecasts(connection, instruments, now, MODELS)} forecasts")
        if args.settle:
            print(f"Settled: {settle_forecasts(connection, now)} forecasts")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
