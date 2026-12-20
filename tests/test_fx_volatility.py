from bisect import bisect_left
from contextlib import closing
from datetime import UTC, date, datetime, time, timedelta
import json
from math import exp, log, sqrt
from random import Random
from statistics import fmean

import pytest

from andy_trader import fx_volatility as fx
from andy_trader.store import Candle, connect, record_observations


@pytest.fixture
def db(tmp_path):
    with closing(connect(tmp_path / 'volatility.db')) as connection:
        yield connection


def weekdays(start, count):
    days = []
    while len(days) < count:
        if start.weekday() < 5:
            days.append(start)
        start += timedelta(days=1)
    return days


def prices(returns, initial=1.2):
    closes = [initial]
    for r in returns:
        closes.append(closes[-1] * exp(r))
    return closes


def at_close(day):
    return datetime.combine(day, time(18), UTC)


def record(db, days, closes, instrument='EUR-USD'):
    candles = [Candle(instrument, 'ecb', '1d', day.isoformat(), None, None, None, close, None)
               for day, close in zip(days, closes, strict=True)]
    record_observations(db, candles, observed_at=at_close(days[-1]).isoformat())


def test_forecaster_arithmetic():
    assert fx.long_run_mean([1, -2, 3], 5) == pytest.approx((1 + 4 + 9) / 3)
    for window in (20, 60):
        assert fx.rolling_std(window)([10] + [1] * (window - 1) + [-3], 5) == (window - 1 + 9) / window
    returns = [1, -3] * 10 + [2, -1]
    seed = (10 * 1 + 10 * 9) / 20
    for lam in (0.94, 0.97):
        assert fx.ewma(lam)(returns[:20], 20) == seed
        assert fx.ewma(lam)(returns, 20) == pytest.approx(lam * (lam * seed + (1 - lam) * 4) + (1 - lam))
    # With squares 1, 2, ..., the next five squares average today's square + 3.
    assert fx.har()([sqrt(i) for i in range(1, 51)], 5) == pytest.approx((51 + 52 + 53 + 54 + 55) / 5)
    # With decreasing squares the extrapolation is negative. The last target is the minimum.
    assert fx.har()([sqrt(i) for i in range(50, 0, -1)], 5) == pytest.approx((5 + 4 + 3 + 2 + 1) / 5)


@pytest.mark.parametrize('h', [5, 20])
def test_every_origin_uses_only_known_returns(h):
    rng = Random(32)
    days = weekdays(date(2021, 1, 1), 345)
    returns = [rng.gauss(0, 0.011) for _ in days[1:]]
    closes = prices(returns)
    start = bisect_left(days, date(2022, 1, 1))
    cut = start + 30
    direct = {'long_run_mean': fx.long_run_mean, **{k: fx.rolling_std(w) for k, w in fx.ROLLING.items()},
              **{k: fx.ewma(lam) for k, lam in fx.DECAYS.items()}}
    for name in fx.MODELS:
        def walk(values):
            return fx.walk_forward_forecasts(days[:len(values)], values, name, h, first_test_year=2022)

        full = walk(closes)
        assert [day for day, _, _ in full] == days[start:-h]
        day, forecast, target = full[cut - start]
        assert target == pytest.approx(fmean(x * x for x in returns[cut:cut + h]))
        if name in direct:
            assert forecast == pytest.approx(direct[name](returns[:cut], h))
        else:
            # Held annual fit at the first test close equals an as-of fit if its
            # newest training target is excluded (checked independently below).
            assert forecast > 0
        prefix = walk(closes[:cut + h + 1])
        assert prefix[-1] == pytest.approx((day, forecast, target))
        changed = walk(prices(returns[:cut] + [0.07] * (len(returns) - cut)))
        assert changed[cut - start][1] == forecast
        assert changed[cut - start][2] != pytest.approx(target)


def test_har_fit_stops_before_january_and_is_held_until_next_year():
    days = weekdays(date(2020, 1, 1), 600)
    rng = Random(45)
    returns = [rng.gauss(0, 0.01) for _ in days[1:]]
    january = bisect_left(days, date(2021, 1, 1))
    closes = prices(returns)
    changed = closes.copy()
    for i in range(january, january + 15):
        changed[i] *= 1.08 if i % 2 else 0.92

    def forecasts(values):
        return {d: f for d, f, _ in fx.walk_forward_forecasts(days, values, 'har', 20, first_test_year=2021)}

    original, altered = forecasts(closes), forecasts(changed)
    # After the bad bars leave the 22-day feature window only a leaky fit could differ.
    for day in days[january + 40:bisect_left(days, date(2022, 1, 1))]:
        assert altered[day] == original[day] > 0
    assert altered[days[-25]] != pytest.approx(original[days[-25]])


def test_qlike_and_zero_target_accounting(db):
    assert fx.qlike(3, 3) == 0
    assert fx.qlike(2, 3) == pytest.approx(1.5 - log(1.5) - 1)
    assert fx.qlike(3, 2) > 0
    assert fx.qlike(2, 0) is None
    days = weekdays(date(2020, 10, 1), 90)
    closes = prices([0.02, -0.01] * 35 + [0] * 19)
    record(db, days, closes)
    row = next(r for r in fx.run_track(db, ['EUR-USD'], [5], 2021) if r['model'] == fx.BASELINE)
    pairs = fx.walk_forward_forecasts(days, closes, fx.BASELINE, 5, first_test_year=2021)
    assert row['zero_targets'] == 19 - 5 + 1
    assert row['samples'] == len(pairs) - row['zero_targets']
    assert row['mean_qlike'] == pytest.approx(fmean(fx.qlike(f, y) for _, f, y in pairs if y))
    assert row['mse_vol'] == pytest.approx(fmean((sqrt(f) - sqrt(y)) ** 2 for _, f, y in pairs))


def test_dm_sign_bartlett_weights_and_null():
    losses = [0.3, 0.5, 0.2, 0.6] * 40
    stat, p = fx.diebold_mariano(losses, [0.1] * len(losses), 4)
    assert stat > 0 and p < 0.001
    assert fx.diebold_mariano(losses, losses, 4) is None
    assert fx.diebold_mariano([1, 2] * 30, [2, 1] * 30, 4)[1] == pytest.approx(1)
    # Differences 1, 1, 3, 3: centered sum of squares 4, lag-one cross product 1.
    stat, _ = fx.diebold_mariano([2, 2, 4, 4], [1] * 4, 1)
    assert stat == pytest.approx(2 * 4 / sqrt(4 + 2 * 0.5 * 1))


def test_clustered_series_and_iid_control(db, tmp_path):
    rng = Random(17)
    days = weekdays(date(2011, 1, 3), 2300)
    variance = 0.0001
    clustered = []
    for _ in days[1:]:
        r = rng.gauss(0, sqrt(variance))
        clustered.append(r)
        variance = 0.0000004 + 0.15 * r * r + 0.845 * variance
    record(db, days, prices(clustered))
    rows = fx.run_track(db, ['EUR-USD'], [5], 2013)
    long_run = next(r for r in rows if r['model'] == 'long_run_mean')
    assert long_run['models_tried'] == 6
    assert long_run['adjusted_p'] == min(1, 6 * long_run['raw_p'])
    assert long_run['adjusted_p'] < 0.05 and long_run['skill'] < 0
    assert not long_run['beats_baseline']

    iid_days = weekdays(date(2020, 1, 1), 310)
    iid = [rng.gauss(0, 0.01) for _ in iid_days[1:]]
    record(db, iid_days, prices(iid), 'GBP-USD')
    control = fx.run_track(db, ['GBP-USD'], [5, 20], 2021)
    assert all(r['samples'] > 0 and not r['beats_baseline'] for r in control)
    assert any(0 < r['raw_p'] < 1 for r in control if r['raw_p'] is not None)
    for r in control:
        if r['raw_p'] is not None:
            assert r['adjusted_p'] == min(1, 6 * r['raw_p'])

    report = tmp_path / 'track.md'
    fx.write_report(report, rows + control)
    text = report.read_text(encoding='utf-8')
    assert '| instrument | horizon | model |' in text
    scores = [float(line.split('|')[8]) for line in text.splitlines() if line.startswith(('| EUR', '| GBP'))]
    assert scores == sorted(scores, reverse=True)
    assert f"Models that beat the baseline: {sum(r['beats_baseline'] for r in rows + control)}." in text
    assert 'noisy proxy for variance' in text and 'results with intraday data may differ' in text


def test_forward_log_and_immutable_settlement(db):
    days = weekdays(date(2021, 10, 4), 105)
    origin = 84  # Friday
    history = [0.01, -0.02] * 42
    future = [0.01, -0.02, 0.03, 0, -0.04] + [0.005] * 15
    closes = prices(history + future)
    record(db, days[:origin + 1], closes[:origin + 1])
    now = at_close(days[origin])
    assert fx.log_forecasts(db, ['EUR-USD'], now, fx.MODELS) == 12
    assert fx.log_forecasts(db, ['EUR-USD'], now, fx.MODELS) == 0
    assert fx.settle_forecasts(db, now) == 0
    rows = db.execute('SELECT * FROM continuous_predictions').fetchall()
    for row in rows:
        h = int(row['horizon'][:-1])
        assert row['instrument'] == 'EUR-USD' and row['mode'] == 'forward'
        assert row['target_type'] == 'volatility' and row['reference_value'] == closes[origin]
        assert row['created_at'] == now.isoformat() and row['resolves_at'] == days[origin + h].isoformat()
        assert json.loads(row['features_json'])['last_close_date'] == days[origin].isoformat()
        pairs = fx.walk_forward_forecasts(days, closes, row['predictor'], h, first_test_year=2022)
        assert row['predicted_value'] == dict((day, f) for day, f, _ in pairs)[days[origin]]

    def add(first, stop):
        record(db, days[origin + first:origin + stop], closes[origin + first:origin + stop])

    add(1, 5)
    assert fx.settle_forecasts(db, at_close(days[origin + 4])) == 0
    add(5, 6)
    assert fx.settle_forecasts(db, at_close(days[origin + 5])) == 6
    settled = db.execute("SELECT * FROM continuous_predictions WHERE horizon = '5d' ORDER BY id").fetchall()
    realized = (0.01**2 + 0.02**2 + 0.03**2 + 0 + 0.04**2) / 5
    for row in settled:
        assert row['realized_value'] == pytest.approx(realized)
        assert row['settled_at'] == at_close(days[origin + 5]).isoformat()
        assert all(str(days[origin + i]) in row['settle_note'] for i in (1, 5))
    add(6, 21)
    assert fx.settle_forecasts(db, at_close(days[-1])) == 6
    targets = db.execute("SELECT realized_value FROM continuous_predictions WHERE horizon = '20d'")
    assert all(value == pytest.approx((5 * realized + 15 * 0.005**2) / 20) for value, in targets)
    assert fx.settle_forecasts(db, at_close(days[-1])) == 0
    assert db.execute("SELECT * FROM continuous_predictions WHERE horizon = '5d' ORDER BY id").fetchall() == settled


def test_forward_scores_on_shared_keys_only(db):
    days = weekdays(date(2020, 1, 1), 85)
    rng = Random(27)
    closes = prices([rng.gauss(0, 0.01) for _ in days[1:]])
    model = 'rolling_std(20)'
    for first, stop, names in [(0, 60, [fx.BASELINE, model]), (60, 61, [model]), (61, 62, [fx.BASELINE])]:
        record(db, days[first:stop], closes[first:stop])
        fx.log_forecasts(db, ['EUR-USD'], at_close(days[stop - 1]), names)
    record(db, days[62:], closes[62:])
    fx.settle_forecasts(db, at_close(days[-1]))
    rows = fx.forward_scores(db, [model], fx.BASELINE, min_settled=2)
    for row in rows:
        assert row['settled'] == 2 and row['enough']
        losses = {(predictor, json.loads(features)['last_close_date']): fx.qlike(value, target)
                  for predictor, features, value, target in db.execute('''
                      SELECT predictor, features_json, predicted_value, realized_value
                      FROM continuous_predictions WHERE horizon = ?''', (row['horizon'],))}
        shared = days[59].isoformat()
        assert row['mean_qlike'] == pytest.approx((losses[model, shared] + losses[model, days[60].isoformat()]) / 2)
        assert row['skill'] == pytest.approx(1 - losses[model, shared] / losses[fx.BASELINE, shared])
    assert {row['horizon'] for row in rows} == {'5d', '20d'}
    assert not any(r['enough'] for r in fx.forward_scores(db, [model], fx.BASELINE, min_settled=3))


def test_cli(tmp_path, capsys):
    for missing in ([], ['--first-test-year', '2020'], ['--report', str(tmp_path / 'report.md')]):
        with pytest.raises(SystemExit) as error:
            fx.main(['--track', *missing])
        assert error.value.code != 0
    report = tmp_path / 'report.md'
    assert fx.main(['--db', str(tmp_path / 'cli.db'), '--instruments', 'EUR-USD,GBP-USD', '--track',
                    '--report', str(report), '--first-test-year', '2020', '--log', '--settle']) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines == [f'Track: 24 results written to {report}', 'Logged: 0 forecasts', 'Settled: 0 forecasts']
