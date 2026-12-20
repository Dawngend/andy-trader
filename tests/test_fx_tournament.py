import json
import math
import random
import sqlite3
from contextlib import closing
from datetime import date, timedelta
from statistics import NormalDist, fmean, pstdev

import pytest

from andy_trader import fx_tournament as fx
from andy_trader.fx_backtest import run_backtest, walk_forward_slices
from andy_trader.fx_strategies import STRATEGIES, expand


OPTIONS = dict(train_years=1, test_years=1, bootstrap=200, mean_block=8, seed=3, leverages=[1, 3])


def series(trend):
    rng = random.Random(31415)
    dates = []
    day = date(2018, 1, 1)
    end = date(2030 if trend else 2021, 1, 1)
    while day < end:
        if day.weekday() < 5:
            dates.append(day)
        day += timedelta(days=1)
    closes = [1.0]
    regime, next_switch = 1, 0
    for i in range(1, len(dates)):
        if trend and i >= next_switch:
            regime = -regime
            next_switch = i + rng.randint(12, 50)
        drift = 0.0002 + 0.004 * regime if trend else 0
        closes.append(closes[-1] * (1 + drift + rng.gauss(0, 0.003)))
    return dates, closes


def seed_database(connection, dates, closes):
    connection.execute("""CREATE TABLE crypto_observations (
        instrument TEXT, venue TEXT, interval TEXT, open_time TEXT,
        close REAL, degraded INTEGER, last_seen_at TEXT)""")
    connection.executemany("INSERT INTO crypto_observations VALUES ('EUR-USD','ecb','1d',?,?,0,?)",
                           ((d.isoformat(), c, d.isoformat()) for d, c in zip(dates, closes)))
    connection.commit()


def test_deflated_sharpe():
    normal = NormalDist()
    expected_max = 0.05 * ((1 - 0.5772156649) * normal.inv_cdf(0.9)
                           + 0.5772156649 * normal.inv_cdf(1 - 1 / (10 * math.e)))
    adjusted_sd = math.sqrt((1 - 0.2 * 0.12 + (4 - 1) * 0.12**2 / 4) / 249)
    expected = normal.cdf((0.12 - expected_max) / adjusted_sd)
    assert fx.deflated_sharpe(0.12, 10, 0.05**2, 250, 0.2, 4) == pytest.approx(expected)
    assert fx.deflated_sharpe(0.12, 1, 0.05**2, 250, 0.2, 4) is None
    assert fx.deflated_sharpe(None, 10, 0.05**2, 250, 0.2, 4) is None
    assert fx.deflated_sharpe(1, 10, 0.05**2, 250, 3, 1) is None


def test_reality_check():
    rng = random.Random(12)
    noise = [[rng.gauss(0, 0.01) for _ in range(300)] for _ in range(8)]
    kwargs = dict(bootstrap=200, mean_block=8, seed=11)
    p = fx.reality_check_pvalue(noise, **kwargs)
    assert p > 0.05
    assert fx.reality_check_pvalue(noise, **kwargs) == p
    noise[0] = [r + 0.008 for r in noise[0]]
    assert fx.reality_check_pvalue(noise, **kwargs) < 0.05
    assert fx.reality_check_pvalue([[0] * 10], **kwargs) == 1


def test_stationary_bootstrap_indices():
    rng = fx.np.random.default_rng(42)
    indices = fx._bootstrap_indices(200, 5, rng)
    assert len(indices) == 200
    assert min(indices) >= 0 and max(indices) < 200
    continuations = sum(b == (a + 1) % 200 for a, b in zip(indices, indices[1:]))
    assert 130 < continuations < 190


def test_walk_forward_scores_only_training_and_realizes_only_test_bars():
    dates, _ = series(False)
    windows = walk_forward_slices(dates, 1, 1)
    first = windows[0][2]
    closes = [1.0]
    for i in range(1, len(dates)):
        move = (0.002 + 0.001 * (i % 2)) * (1 if i < first else -1)
        closes.append(closes[-1] * (1 + move))
    candidates = [("long", lambda c: [int(i >= 20) for i in range(len(c))]),
                  ("short", lambda c: [-1] * len(c))]
    oos, labels, sharpe = fx.walk_forward_selection(dates, closes, candidates, train_years=1,
                                                    test_years=1, round_trip_cost_bps=10)
    assert labels == ["long", "short"]
    assert len(oos) == sum(end - begin for _, _, begin, end in windows)
    expected = []
    previous = 0
    for (_, _, start, end), position in zip(windows, [1, -1]):
        for i in range(start, end):
            change = abs(position - previous)
            expected.append(position * (closes[i] / closes[i-1] - 1) - change * 0.0005)
            previous = position
    assert oos == pytest.approx(expected)
    assert sharpe == pytest.approx(fmean(expected) / pstdev(expected) * math.sqrt(252))
    flat = fx.walk_forward_selection(dates, closes, [("flat", lambda c: [0] * len(c))],
                                     train_years=1, test_years=1, round_trip_cost_bps=0)
    assert flat == ([0] * len(oos), [None, None], None)


def test_noise_loser_log_and_append_only_runs(tmp_path):
    dates, closes = series(False)
    with closing(sqlite3.connect(tmp_path / "paper.db")) as db:
        seed_database(db, dates, closes)
        summary = fx.run_tournament(db, ["EUR-USD"], run_id="first", round_trip_cost_bps=2, **OPTIONS)
        rows = summary["rows"]
        assert {r["label"] for r in rows} == {label for family in STRATEGIES for label, _ in expand(family)}
        losers = [r for r in rows if r["verdict"] == "loser"]
        assert len(losers) == len(rows) - 12
        assert all(r["reasons"] and r["next_try"] for r in losers)
        assert not summary["leverage_rows"]
        original = db.execute("SELECT * FROM strategy_results ORDER BY id").fetchall()
        assert len(original) == len(rows)
        stored = db.execute("SELECT reasons, next_try FROM strategy_results WHERE label = ?",
                            (losers[0]["label"],)).fetchone()
        assert (json.loads(stored[0]), stored[1]) == (losers[0]["reasons"], losers[0]["next_try"])
        fx.run_tournament(db, ["EUR-USD"], run_id="second", round_trip_cost_bps=2, **OPTIONS)
        assert db.execute("SELECT * FROM strategy_results WHERE run_id='first' ORDER BY id").fetchall() == original
        assert db.execute("SELECT count(*) FROM strategy_results").fetchone()[0] == 2 * len(original)

    path = tmp_path / "report.md"
    fx.write_report(path, summary)
    report = path.read_text(encoding="utf-8")
    for text in ["No candidate survived.", "Run id: first", f"{dates[0]} to {dates[-1]}",
                 f"Trials: {len(losers)}", "cost: 2 bps", "Bootstrap: 200", "Seed: 3",
                 "Top 10 losers by Sharpe", "Reasons | Next try", "Random null band", "Losers by reason"]:
        assert text in report
    top = max((r for r in losers if r["sharpe"] is not None), key=lambda r: r["sharpe"])
    rule = dict(expand(top["family"]))[top["label"]]
    returns = run_backtest(top["label"], "EUR-USD", dates, closes, rule(closes),
                           leverage=1, round_trip_cost_bps=2).daily_returns
    mean, sd = fmean(returns), pstdev(returns)
    trial_sharpes = [r["sharpe"] / math.sqrt(252) for r in losers if r["sharpe"] is not None]
    expected_dsr = fx.deflated_sharpe(mean / sd, len(losers), pstdev(trial_sharpes)**2, len(returns),
                                      fmean(((r - mean) / sd)**3 for r in returns),
                                      fmean(((r - mean) / sd)**4 for r in returns))
    assert top["deflated_sharpe"] == pytest.approx(expected_dsr)
    assert top["label"] in report and top["next_try"] in report
    count = sum("Deflated Sharpe" in r["reason_types"] for r in losers)
    assert f"| Deflated Sharpe | {count} |" in report


def test_trend_survives_at_low_cost_but_not_high_cost(tmp_path):
    dates, closes = series(True)
    with closing(sqlite3.connect(tmp_path / "trend.db")) as db:
        seed_database(db, dates, closes)
        low = fx.run_tournament(db, ["EUR-USD"], round_trip_cost_bps=2, **OPTIONS)
        high = fx.run_tournament(db, ["EUR-USD"], round_trip_cost_bps=1500, **OPTIONS)
        survivors = [r for r in low["rows"] if r["verdict"] == "survivor"]
        winner = next(r for r in survivors if r["family"] in {"trend_ma", "momentum"})
        random_sharpes = sorted(r["sharpe"] for r in low["rows"] if r["family"] == "seeded_random")
        assert winner["null_band"] == pytest.approx(random_sharpes[8] * 0.45 + random_sharpes[9] * 0.55)
        for r in survivors:
            assert r["family"] not in fx.NULL_FAMILIES and r["sharpe"] > max(0, r["null_band"])
            assert r["deflated_sharpe"] >= 0.95 and r["group_rc_pvalue"] < 0.05 and r["oos_sharpe"] > 0
        assert sorted((r["label"], r["leverage"]) for r in low["leverage_rows"]) == sorted(
            (r["label"], leverage) for r in survivors for leverage in OPTIONS["leverages"])
        baseline = db.execute("SELECT label FROM strategy_results WHERE run_id=? AND leverage=1 ORDER BY label",
                              (low["run_id"],)).fetchall()
        assert baseline == sorted((r["label"],) for r in low["rows"])
        rule = dict(expand(winner["family"]))[winner["label"]]
        expected = run_backtest(winner["label"], "EUR-USD", dates, closes, rule(closes),
                                round_trip_cost_bps=2, leverage=3)
        stored = db.execute("""SELECT annual_return, max_drawdown, ruined FROM strategy_results
                               WHERE run_id=? AND label=? AND leverage=3""",
                            (low["run_id"], winner["label"])).fetchall()
        assert stored == [(expected.annual_return, expected.max_drawdown, expected.ruined)]
        assert not any(r["verdict"] == "survivor" for r in high["rows"])
        expensive = next(r for r in high["rows"] if r["label"] == winner["label"])
        assert expensive["cost_drag_annual"] > winner["cost_drag_annual"] > 0
        assert expensive["cost_drag_annual"] - winner["cost_drag_annual"] == pytest.approx(
            winner["annual_return"] - expensive["annual_return"])


def test_cli_requires_cost(capsys):
    with pytest.raises(SystemExit) as error:
        fx.main(["--instruments", "EUR-USD", "--leverage", "1"])
    assert error.value.code != 0 and "--cost-bps" in capsys.readouterr().err


def test_cli_reports_each_cost_and_instrument(tmp_path, capsys):
    database = tmp_path / "cli.db"
    with closing(sqlite3.connect(database)) as db:
        seed_database(db, [date(2020, 1, d) for d in (1, 2, 3)], [1, 1.01, 1.003])
        db.execute("""INSERT INTO crypto_observations
                      SELECT 'GBP-USD', venue, interval, open_time, close, degraded, last_seen_at
                      FROM crypto_observations""")
        db.commit()
    report = tmp_path / "report.md"
    assert fx.main(["--instruments", "EUR-USD,GBP-USD", "--cost-bps", "2,5", "--leverage", "1,10,50",
                    "--train-years", "10", "--test-years", "1", "--bootstrap", "200", "--mean-block", "20",
                    "--seed", "0", "--report", str(report), "--db", str(database)]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 4
    for instrument in ("EUR-USD", "GBP-USD"):
        for cost in (2, 5):
            assert any(line.startswith(f"{instrument} cost {cost} bps:") and "RC p-value" in line for line in lines)
    assert report.read_text(encoding="utf-8").count("Run id:") == 2
    with closing(sqlite3.connect(database)) as db:
        assert db.execute("SELECT COUNT(DISTINCT run_id) FROM strategy_results").fetchone() == (2,)
