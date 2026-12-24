import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from math import sqrt

import pytest

from andy_trader import fx_forward, fx_gate


PAIRS = ("EUR-USD", "GBP-USD")
USD_PAIRS = (*PAIRS, "USD-JPY", "AUD-USD", "USD-CAD")
NULL = "seeded_random(seed=0)"
STRATEGY = "momentum(lookback=20)"
# Signals logged before 23 Dec 2026 are left out of the gate, so these dates come after it.
START = date(2027, 1, 1)
NOW = datetime(2027, 6, 1, tzinfo=UTC)


def day(offset):
    return (START + timedelta(days=offset)).isoformat()


@pytest.fixture
def connection(tmp_path):
    with closing(sqlite3.connect(tmp_path / "gate.db")) as db:
        fx_forward.settle_signals(db, NOW)
        yield db


def log_rows(connection, rows):
    with connection:
        connection.executemany(
            """
            INSERT INTO fx_signals (
                instrument, label, close_date, position, reference_close, created_at,
                outcome_date, outcome_close, gross_return, settled_at
            ) VALUES (?, ?, ?, ?, 1, ?, ?, ?, ?, ?)
            """,
            (
                (instrument, label, day(offset), position, day(offset),
                 day(offset + 1) if gross is not None else None,
                 1 + gross / position if gross is not None and position else
                 1 if gross is not None else None,
                 gross, NOW.isoformat() if gross is not None else None)
                for instrument, label, offset, position, gross in rows
            ),
        )


def log_series(connection, label, instruments, gross_returns):
    log_rows(connection, (
        (instrument, label, offset, 1, gross)
        for instrument in instruments
        for offset, gross in enumerate(gross_returns)
    ))


@pytest.mark.parametrize(("buckets", "expected"), [
    ({0: PAIRS[:1]}, {(0, "EUR-USD"): 1.0}),
    ({0: PAIRS}, {(0, "EUR-USD"): 0.5, (0, "GBP-USD"): 0.5}),
    ({0: ("EUR-USD", "USD-JPY", "AUD-USD")}, {
        (0, "EUR-USD"): 1 / 3, (0, "USD-JPY"): 1 / 3, (0, "AUD-USD"): 1 / 3,
    }),
    ({0: ("EUR-GBP", "EUR-USD")}, {(0, "EUR-GBP"): 0.5, (0, "EUR-USD"): 0.5}),
    ({0: ("EUR-USD", "GBP-JPY")}, {(0, "EUR-USD"): 1.0, (0, "GBP-JPY"): 1.0}),
    ({0: PAIRS[:1], 1: PAIRS[:1]}, {(0, "EUR-USD"): 1.0, (1, "EUR-USD"): 1.0}),
])
def test_bucket_weights(buckets, expected):
    assert fx_gate.bucket_weights(buckets) == expected


def test_currency_legs():
    assert fx_gate.currency_legs("USD-JPY") == {"USD", "JPY"}


def test_net_currency_exposure():
    offset = fx_gate.net_currency_exposure({"EUR-USD": 100, "USD-JPY": 100})
    assert offset == {"EUR": 100, "USD": 0, "JPY": -100}
    assert set(fx_gate.check_exposure(offset, cap=90)) == {"EUR", "JPY"}
    stacked = fx_gate.net_currency_exposure({"EUR-USD": 100, "USD-JPY": -100})
    assert stacked == {"EUR": 100, "USD": -200, "JPY": 100}
    assert fx_gate.check_exposure(stacked, cap=100) == ["USD"]


def test_settled_returns_charge_position_changes_from_previous_log(connection):
    log_rows(connection, [
        ("EUR-USD", STRATEGY, 4, -1, 0.02),
        ("EUR-USD", STRATEGY, 0, 1, 0.02),
        ("EUR-USD", STRATEGY, 1, 1, 0.02),
        ("EUR-USD", STRATEGY, 2, -1, 0.02),
        ("EUR-USD", STRATEGY, 3, 0, None),
        ("EUR-USD", STRATEGY, 5, 0, None),
        ("EUR-USD", NULL, 0, -1, 0.02),
        ("GBP-USD", STRATEGY, 0, -1, 0.02),
        ("USD-JPY", STRATEGY, 0, 1, 0.02),
    ])
    returns = fx_gate.settled_returns(connection, STRATEGY, PAIRS, round_trip_cost_bps=100)
    assert set(returns) == set(PAIRS)
    assert [stamp for stamp, _ in returns["EUR-USD"]] == [day(n) for n in (0, 1, 2, 4)]
    assert [value for _, value in returns["EUR-USD"]] == pytest.approx([0.015, 0.02, 0.01, 0.015])
    [(stamp, net_return)] = returns["GBP-USD"]
    assert stamp == day(0)
    assert net_return == pytest.approx(0.015)


def test_signals_logged_on_unfinished_daily_bars_are_left_out(connection):
    log_rows(connection, [("EUR-USD", STRATEGY, 0, 1, 0.02), ("EUR-USD", STRATEGY, 1, 1, 0.01)])
    with connection:
        connection.execute("UPDATE fx_signals SET created_at = '2026-12-22T07:10:01+00:00' WHERE close_date = ?",
                           (day(0),))
    returns = fx_gate.settled_returns(connection, STRATEGY, PAIRS, round_trip_cost_bps=0)
    assert returns == {"EUR-USD": [(day(1), 0.01)]}
    assert connection.execute("SELECT count(*) FROM fx_signals").fetchone()[0] == 2


def test_five_usd_pairs_do_not_multiply_the_sample(connection):
    log_series(connection, STRATEGY, USD_PAIRS, [0.002, 0.004] * 20)
    log_series(connection, NULL, USD_PAIRS, [-0.001, 0.001] * 20)
    verdict = fx_gate.evaluate_label(
        connection, STRATEGY, USD_PAIRS, round_trip_cost_bps=0,
        min_effective_days=100, recent_days=10, null_labels=[NULL],
    )
    assert verdict.raw_days == 200
    assert verdict.effective_days == pytest.approx(40)
    assert not verdict.eligible
    assert verdict.reasons == ["Only 40 effective days; need at least 100"]


@pytest.mark.parametrize(("recent_returns", "eligible"), [([0.002, 0.004], True), ([-0.001, -0.002], False)])
def test_effective_history_and_recent_window(connection, recent_returns, eligible):
    log_series(connection, STRATEGY, PAIRS, [0.002, 0.004] * 19 + recent_returns)
    log_series(connection, NULL, PAIRS, [-0.001, 0.001] * 20)
    verdict = fx_gate.evaluate_label(
        connection, STRATEGY, PAIRS, round_trip_cost_bps=0,
        min_effective_days=40, recent_days=2, null_labels=[NULL],
    )
    assert verdict.effective_days == 40
    assert verdict.raw_days == 80
    assert verdict.eligible is eligible
    assert verdict.weighted_mean_daily > 0
    assert verdict.recent_weighted_mean_daily == pytest.approx(sum(recent_returns) / 2)
    assert verdict.weighted_sharpe > verdict.null_band_sharpe == pytest.approx(0)
    assert verdict.reasons == ([] if eligible else [
        "Weighted mean daily net return in the recent window is not positive",
    ])


def test_missing_and_concentrated_labels_are_blocked(connection):
    log_series(connection, STRATEGY, PAIRS[:1], [0.002, 0.004] * 20)
    log_series(connection, NULL, PAIRS, [-0.001, 0.001] * 20)
    log_series(connection, "pending", PAIRS, [None])
    single, pending = fx_gate.evaluate_all(
        connection, [STRATEGY, "pending"], PAIRS, round_trip_cost_bps=0,
        min_effective_days=20, recent_days=10, null_labels=[NULL],
    )
    assert not single.eligible
    assert single.reasons == ["EUR-USD supplies more than half of the effective days"]
    assert not pending.eligible
    assert "No settled rows" in pending.reasons
    assert pending.effective_days == pending.raw_days == 0
    assert pending.weighted_mean_daily is pending.weighted_sharpe is None


def test_pool_weights_and_whole_recent_dates(connection):
    instruments = (*PAIRS, "USD-JPY", "GBP-JPY")
    log_rows(connection, [
        ("EUR-USD", STRATEGY, 0, 1, 0.02),
        ("GBP-USD", STRATEGY, 0, 1, 0.02),
        ("USD-JPY", STRATEGY, 0, 1, 0.02),
        ("EUR-USD", STRATEGY, 1, 1, 0.04),
        ("GBP-JPY", STRATEGY, 1, 1, -0.02),
    ])
    log_series(connection, NULL, instruments, [-0.01, 0.01])
    verdict = fx_gate.evaluate_label(
        connection, STRATEGY, instruments, round_trip_cost_bps=0,
        min_effective_days=3, recent_days=1, null_labels=[NULL],
    )
    # The three shared pair-days have combined weight 1; the independent days have weight 1 each.
    assert verdict.effective_days == 3
    assert verdict.weighted_mean_daily == pytest.approx(0.04 / 3)
    assert verdict.weighted_sharpe == pytest.approx(0.04 / sqrt(0.0056) * sqrt(252))
    assert verdict.recent_weighted_mean_daily == pytest.approx(0.01)
    assert verdict.eligible


def test_null_band_uses_only_matching_dates_and_the_95th_percentile(connection):
    second = "seeded_random(seed=1)"
    log_series(connection, STRATEGY, PAIRS, [0.001, 0.003])
    log_series(connection, NULL, PAIRS, [-0.001, 0.001, 0.1])
    log_series(connection, second, PAIRS, [0.0, 0.002])
    verdict = fx_gate.evaluate_label(
        connection, STRATEGY, PAIRS, round_trip_cost_bps=0,
        min_effective_days=2, recent_days=2, null_labels=[NULL, second],
    )
    assert verdict.null_band_sharpe == pytest.approx(0.95 * sqrt(252))
    assert verdict.eligible


@pytest.mark.parametrize(("null_labels", "null_returns", "reason"), [
    ([], [], "No null labels configured"),
    ([NULL], [], "missing settled rows"),
    ([NULL], [-0.001, None], "missing settled rows"),
    ([NULL], [0.0, 0.0], "undefined Sharpe"),
    ([NULL], [0.002, 0.004], "does not beat"),
])
def test_null_comparison_fails_closed(connection, null_labels, null_returns, reason):
    log_series(connection, STRATEGY, PAIRS, [0.002, 0.004])
    log_series(connection, NULL, PAIRS, null_returns)
    verdict = fx_gate.evaluate_label(
        connection, STRATEGY, PAIRS, round_trip_cost_bps=0,
        min_effective_days=2, recent_days=2, null_labels=null_labels,
    )
    assert not verdict.eligible
    assert any(reason in failure for failure in verdict.reasons)


def test_undefined_sharpe_and_short_recent_window_accumulate_reasons(connection):
    log_series(connection, STRATEGY, PAIRS, [0.003, 0.003])
    log_series(connection, NULL, PAIRS, [-0.001, 0.001])
    verdict = fx_gate.evaluate_label(
        connection, STRATEGY, PAIRS, round_trip_cost_bps=0,
        min_effective_days=2, recent_days=3, null_labels=[NULL],
    )
    assert not verdict.eligible
    assert verdict.weighted_sharpe is verdict.recent_weighted_mean_daily is None
    assert verdict.reasons == [
        "Not enough data for the recent window of 3 effective days",
        "Weighted Sharpe is undefined (zero volatility)",
    ]


def test_evaluate_all_and_propose(connection):
    log_series(connection, STRATEGY, PAIRS, [0.002, 0.004])
    log_series(connection, "breakout(window=20)", PAIRS, [0.002, 0.004])
    log_series(connection, NULL, PAIRS, [-0.001, 0.001])
    verdicts = fx_gate.evaluate_all(
        connection, ["pending", STRATEGY, NULL, "breakout(window=20)"], PAIRS,
        round_trip_cost_bps=0, min_effective_days=2, recent_days=2, null_labels=[NULL],
    )
    assert [verdict.label for verdict in verdicts] == [STRATEGY, "breakout(window=20)", "pending", NULL]
    picks, note = fx_gate.propose(verdicts, wanted=1)
    assert picks == [STRATEGY]
    assert fx_gate.propose(verdicts, wanted=4)[0] == [STRATEGY, "breakout(window=20)"]
    assert "Selection premium: 1.67 standard errors" in note  # sqrt(2 ln(4)) = 1.6651...
    assert "Picking the best of 4 inflates apparent skill" in note
    assert "the pick must be confirmed on a window it was not selected on" in note


CLI = [sys.executable, "-m", "andy_trader.fx_gate"]
GATE_OPTIONS = {"--cost-bps": "0", "--min-effective-days": "2", "--recent-days": "2"}


def test_cli_prints_count_and_baselines_without_writing(connection, tmp_path):
    log_series(connection, STRATEGY, PAIRS, [0.002, 0.004])
    log_series(connection, NULL, PAIRS, [-0.001, 0.001])
    log_series(connection, "buy_and_hold()", PAIRS, [0.002, 0.004])
    log_rows(connection, [(instrument, "always_flat()", 0, 0, 0.0) for instrument in PAIRS])
    db = tmp_path / "gate.db"
    before = db.read_bytes()
    options = [arg for pair in GATE_OPTIONS.items() for arg in pair]
    result = subprocess.run(
        [*CLI, *options, "--db", str(db), "--instruments", ",".join(PAIRS), "--wanted", "1"],
        capture_output=True, text=True, check=True,
    )
    assert "Eligible FX labels: 1 of 4" in result.stdout
    assert f"{STRATEGY}: eligible" in result.stdout
    assert "buy_and_hold(): blocked" in result.stdout
    assert "always_flat(): blocked" in result.stdout
    assert f"Proposed labels: {STRATEGY}" in result.stdout
    assert "Selection premium:" in result.stdout
    assert db.read_bytes() == before


@pytest.mark.parametrize("missing", GATE_OPTIONS)
def test_cli_rejects_missing_required_option(missing):
    options = [arg for key, value in GATE_OPTIONS.items() if key != missing for arg in (key, value)]
    result = subprocess.run([*CLI, *options], capture_output=True, text=True)
    assert result.returncode != 0
    assert f"required: {missing}" in result.stderr


def test_cli_reports_missing_database_without_creating_it(tmp_path):
    db = tmp_path / "missing.db"
    options = [arg for pair in GATE_OPTIONS.items() for arg in pair]
    result = subprocess.run([*CLI, *options, "--db", str(db)], capture_output=True, text=True, check=True)
    assert "Eligible FX labels: 0 of 0" in result.stdout
    assert "Cannot read FX signals" in result.stdout
    assert not db.exists()
