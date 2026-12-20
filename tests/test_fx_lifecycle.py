from contextlib import closing
from datetime import UTC, date, datetime, timedelta
import json
from math import log
from statistics import fmean

import pytest

from andy_trader import fx_lifecycle as lifecycle
from andy_trader import fx_volatility as fx
from andy_trader.registry import initialize_registry
from andy_trader.store import connect

BASELINE = "ewma(0.94)"
NOW = datetime(2026, 6, 1, 18, 0, tzinfo=UTC)


@pytest.fixture
def db(tmp_path):
    with closing(connect(tmp_path / "lifecycle.db")) as connection:
        yield connection


def dates_from(start, count):
    return [(start + timedelta(days=i)).isoformat() for i in range(count)]


def insert_forecast(
    db,
    *,
    predictor,
    origin,
    predicted,
    realized,
    instrument="EUR-USD",
    horizon="5d",
    settled=True,
    mode="forward",
    target_type="volatility",
):
    settled_at = f"{origin}T18:00:00+00:00" if settled else None
    db.execute(
        """
        INSERT INTO continuous_predictions (
            predictor, instrument, horizon, target_type, predicted_value, reference_value,
            mode, features_json, created_at, resolves_at, settled_at, realized_value, settle_note
        )
        VALUES (?, ?, ?, ?, ?, 1.1, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            predictor,
            instrument,
            horizon,
            target_type,
            predicted,
            mode,
            json.dumps({"last_close_date": origin}),
            f"{origin}T17:00:00+00:00",
            origin,
            settled_at,
            realized if settled else None,
            "settled" if settled else None,
        ),
    )


def seed_series(db, predictor, days, predictions, targets, *, instrument="EUR-USD", horizon="5d", settled=True):
    with db:
        initialize_registry(db)
        for origin, pred, target in zip(days, predictions, targets, strict=True):
            insert_forecast(
                db,
                predictor=predictor,
                origin=origin,
                predicted=pred,
                realized=target,
                instrument=instrument,
                horizon=horizon,
                settled=settled,
            )


def test_no_status_returns_baseline_and_first_eval_writes_init(db):
    assert lifecycle.promoted_model(db, "EUR-USD", "5d", baseline=BASELINE) == BASELINE
    assert db.execute("SELECT COUNT(*) FROM fx_model_status").fetchone()[0] == 0
    assert db.execute("SELECT COUNT(*) FROM fx_model_events").fetchone()[0] == 0

    event = lifecycle.evaluate_pair(
        db,
        "EUR-USD",
        "5d",
        baseline=BASELINE,
        challengers=["har"],
        min_settled=10,
        alpha=0.05,
        recent_n=5,
        now=NOW,
    )
    assert event["event"] == "hold"
    assert event["model"] == BASELINE
    assert lifecycle.promoted_model(db, "EUR-USD", "5d", baseline=BASELINE) == BASELINE

    events = db.execute("SELECT event, model, previous_model FROM fx_model_events ORDER BY id").fetchall()
    assert [(row["event"], row["model"], row["previous_model"]) for row in events] == [
        ("init", BASELINE, None),
        ("hold", BASELINE, BASELINE),
    ]


def test_too_few_settled_holds_and_never_promotes(db):
    days = dates_from(date(2026, 1, 1), 8)
    seed_series(db, BASELINE, days, [2.0] * 8, [1.0] * 8)
    seed_series(db, "har", days, [1.05, 1.1] * 4, [1.0] * 8)
    # Extra unsettled dates must not count toward settled forecasts.
    extra = dates_from(date(2026, 2, 1), 10)
    seed_series(db, BASELINE, extra, [2.0] * 10, [1.0] * 10, settled=False)
    seed_series(db, "har", extra, [1.05] * 10, [1.0] * 10, settled=False)

    event = lifecycle.evaluate_pair(
        db,
        "EUR-USD",
        "5d",
        baseline=BASELINE,
        challengers=["har"],
        min_settled=10,
        alpha=0.05,
        recent_n=5,
        now=NOW,
    )
    assert event["event"] == "hold"
    assert event["model"] == BASELINE
    assert event["settled_count"] == 8
    assert "not enough settled" in event["reason"]
    assert lifecycle.promoted_model(db, "EUR-USD", "5d", baseline=BASELINE) == BASELINE


def test_clear_winner_promotes_and_stores_exact_metrics(db):
    days = dates_from(date(2026, 1, 1), 20)
    base_preds = [2.0, 2.2] * 10
    har_preds = [1.05, 1.10] * 10
    targets = [1.0] * 20
    seed_series(db, BASELINE, days, base_preds, targets)
    seed_series(db, "har", days, har_preds, targets)

    event = lifecycle.evaluate_pair(
        db,
        "EUR-USD",
        "5d",
        baseline=BASELINE,
        challengers=["har"],
        min_settled=20,
        alpha=0.05,
        recent_n=5,
        now=NOW,
    )
    base_losses = [fx.qlike(p, t) for p, t in zip(base_preds, targets)]
    har_losses = [fx.qlike(p, t) for p, t in zip(har_preds, targets)]
    assert base_losses[0] == pytest.approx(0.5 - 1.0 - log(0.5))
    expected_skill = 1.0 - fmean(har_losses) / fmean(base_losses)
    expected_recent = 1.0 - fmean(har_losses[-5:]) / fmean(base_losses[-5:])
    _, expected_p = fx.diebold_mariano(base_losses, har_losses, 4)

    assert event["event"] == "promote"
    assert event["model"] == "har"
    assert event["previous_model"] == BASELINE
    assert event["settled_count"] == 20
    assert event["skill"] == pytest.approx(expected_skill)
    assert event["raw_p"] == pytest.approx(expected_p)
    assert event["adjusted_p"] == pytest.approx(expected_p)
    assert event["recent_skill"] == pytest.approx(expected_recent)
    assert event["adjusted_p"] < 0.05
    assert event["recent_skill"] > 0

    assert lifecycle.promoted_model(db, "EUR-USD", "5d", baseline=BASELINE) == "har"
    status = db.execute(
        "SELECT promoted_model, since FROM fx_model_status WHERE instrument = 'EUR-USD' AND horizon = '5d'"
    ).fetchone()
    assert status["promoted_model"] == "har"
    assert status["since"] == NOW.isoformat()

    stored = db.execute("SELECT * FROM fx_model_events WHERE id = ?", (event["id"],)).fetchone()
    assert stored["event"] == "promote"
    assert stored["skill"] == pytest.approx(expected_skill)
    assert stored["raw_p"] == pytest.approx(expected_p)
    assert stored["adjusted_p"] == pytest.approx(expected_p)
    assert stored["recent_skill"] == pytest.approx(expected_recent)


def test_better_on_average_but_worse_recently_does_not_promote(db):
    days = dates_from(date(2026, 1, 1), 25)
    base_preds = [2.5, 2.7] * 10 + [1.1] * 5
    har_preds = [1.05, 1.1] * 10 + [2.5] * 5
    targets = [1.0] * 25
    seed_series(db, BASELINE, days, base_preds, targets)
    seed_series(db, "har", days, har_preds, targets)

    base_losses = [fx.qlike(p, t) for p, t in zip(base_preds, targets)]
    har_losses = [fx.qlike(p, t) for p, t in zip(har_preds, targets)]
    assert 1.0 - fmean(har_losses) / fmean(base_losses) > 0
    assert fx.diebold_mariano(base_losses, har_losses, 4)[1] < 0.05
    assert 1.0 - fmean(har_losses[-5:]) / fmean(base_losses[-5:]) < 0

    event = lifecycle.evaluate_pair(
        db,
        "EUR-USD",
        "5d",
        baseline=BASELINE,
        challengers=["har"],
        min_settled=20,
        alpha=0.05,
        recent_n=5,
        now=NOW,
    )
    assert event["event"] == "hold"
    assert event["model"] == BASELINE
    assert event["skill"] > 0
    assert event["adjusted_p"] < 0.05
    assert event["recent_skill"] < 0
    assert "recent skill" in event["reason"]
    assert lifecycle.promoted_model(db, "EUR-USD", "5d", baseline=BASELINE) == BASELINE


def test_lucky_large_p_and_bonferroni_rejection_hand_calculated(db):
    # Case 1: small positive average skill on few noisy dates -> large p, not promoted.
    days_noisy = dates_from(date(2026, 1, 1), 10)
    base_noisy = [2.0, 1.1, 2.0, 1.1, 2.0, 1.1, 2.0, 1.1, 2.0, 2.0]
    chal_noisy = [1.1, 2.0, 1.1, 2.0, 1.1, 2.0, 1.1, 2.0, 1.5, 1.5]
    targets_noisy = [1.0] * 10
    seed_series(db, BASELINE, days_noisy, base_noisy, targets_noisy, horizon="1d")
    seed_series(db, "har", days_noisy, chal_noisy, targets_noisy, horizon="1d")

    noisy_event = lifecycle.evaluate_pair(
        db,
        "EUR-USD",
        "1d",
        baseline=BASELINE,
        challengers=["har"],
        min_settled=10,
        alpha=0.05,
        recent_n=2,
        now=NOW,
    )
    assert noisy_event["event"] == "hold"
    assert noisy_event["skill"] > 0
    assert noisy_event["raw_p"] > 0.2

    # Case 2: borderline raw_p passes alone (k=1) but fails Bonferroni when k=3 challengers have enough data.
    # For horizon 1d (lag=0), alternating diffs d1 and d2 give mean=(d1+d2)/2 and variance=n*((d1-d2)/2)^2.
    # Choose base=2.0 (loss = log(2) - 0.5 ~ 0.193147), chal alternating 1.0 (loss=0) and 2.5 (loss=0.4-1+log(2.5) ~ 0.316291)
    # Wait: pick values directly so raw_p sits cleanly in (0.02, 0.04).
    days_b = dates_from(date(2026, 1, 1), 20)
    targets_b = [1.0] * 20
    base_b = [2.0] * 20
    # 13 wins (pred=1.1 -> loss~0.00440) and 7 losses (pred=2.6 -> loss~0.34011), ending with 5 wins for positive recent skill.
    borderline_preds = [2.6, 1.1] * 7 + [1.1] * 6
    base_losses = [fx.qlike(p, 1.0) for p in base_b]
    borderline_losses = [fx.qlike(p, 1.0) for p in borderline_preds]
    _, raw_p = fx.diebold_mariano(base_losses, borderline_losses, 0)
    assert 0.017 < raw_p < 0.049
    assert raw_p * 3 > 0.05

    # Seed into GBP-USD 1d with 3 eligible challengers (2 worse than baseline, 1 borderline) and 1 short challenger (<20).
    seed_series(db, BASELINE, days_b, base_b, targets_b, instrument="GBP-USD", horizon="1d")
    seed_series(db, "har", days_b, borderline_preds, targets_b, instrument="GBP-USD", horizon="1d")
    seed_series(db, "rolling_std(20)", days_b, [2.5] * 20, targets_b, instrument="GBP-USD", horizon="1d")
    seed_series(db, "rolling_std(60)", days_b, [2.6] * 20, targets_b, instrument="GBP-USD", horizon="1d")
    seed_series(db, "short_model", days_b[:5], [1.05] * 5, targets_b[:5], instrument="GBP-USD", horizon="1d")

    # With 3 eligible challengers (short_model has <20 so excluded from Bonferroni), adjusted_p = 3 * raw_p > 0.05 -> hold.
    bonf_event = lifecycle.evaluate_pair(
        db,
        "GBP-USD",
        "1d",
        baseline=BASELINE,
        challengers=["har", "rolling_std(20)", "rolling_std(60)", "short_model"],
        min_settled=20,
        alpha=0.05,
        recent_n=5,
        now=NOW,
    )
    assert bonf_event["event"] == "hold"
    assert bonf_event["raw_p"] == pytest.approx(raw_p)
    assert bonf_event["adjusted_p"] == pytest.approx(min(1.0, raw_p * 3))
    assert bonf_event["adjusted_p"] >= 0.05
    assert lifecycle.promoted_model(db, "GBP-USD", "1d", baseline=BASELINE) == BASELINE

    # With only har and short_model (eligible_count = 1), adjusted_p = raw_p < 0.05 -> promote.
    single_event = lifecycle.evaluate_pair(
        db,
        "GBP-USD",
        "1d",
        baseline=BASELINE,
        challengers=["har", "short_model"],
        min_settled=20,
        alpha=0.05,
        recent_n=5,
        now=NOW + timedelta(hours=1),
    )
    assert single_event["event"] == "promote"
    assert single_event["model"] == "har"
    assert single_event["adjusted_p"] == pytest.approx(raw_p)


def test_promoted_model_held_while_positive_and_demoted_on_zero_or_negative_recent_skill(db):
    days = dates_from(date(2026, 1, 1), 20)
    seed_series(db, BASELINE, days, [2.0, 2.2] * 10, [1.0] * 20)
    seed_series(db, "har", days, [1.05, 1.1] * 10, [1.0] * 20)

    first = lifecycle.evaluate_pair(
        db, "EUR-USD", "5d", baseline=BASELINE, challengers=["har"], min_settled=20, alpha=0.05, recent_n=5, now=NOW
    )
    assert first["event"] == "promote"
    assert lifecycle.promoted_model(db, "EUR-USD", "5d", baseline=BASELINE) == "har"

    # Still positive recent skill -> held.
    held = lifecycle.evaluate_pair(
        db,
        "EUR-USD",
        "5d",
        baseline=BASELINE,
        challengers=["har"],
        min_settled=20,
        alpha=0.05,
        recent_n=5,
        now=NOW + timedelta(days=1),
    )
    assert held["event"] == "hold"
    assert held["model"] == "har"
    assert held["recent_skill"] > 0
    assert lifecycle.promoted_model(db, "EUR-USD", "5d", baseline=BASELINE) == "har"

    # Append 5 dates where har ties baseline exactly -> recent_skill == 0.0 -> demote.
    tie_days = dates_from(date(2026, 2, 1), 5)
    seed_series(db, BASELINE, tie_days, [2.0] * 5, [1.0] * 5)
    seed_series(db, "har", tie_days, [2.0] * 5, [1.0] * 5)

    demoted_zero = lifecycle.evaluate_pair(
        db,
        "EUR-USD",
        "5d",
        baseline=BASELINE,
        challengers=["har"],
        min_settled=20,
        alpha=0.05,
        recent_n=5,
        now=NOW + timedelta(days=2),
    )
    assert demoted_zero["event"] == "demote"
    assert demoted_zero["model"] == BASELINE
    assert demoted_zero["previous_model"] == "har"
    assert demoted_zero["recent_skill"] == pytest.approx(0.0)
    assert lifecycle.promoted_model(db, "EUR-USD", "5d", baseline=BASELINE) == BASELINE

    # Test negative recent skill demotion on a separate pair.
    days2 = dates_from(date(2026, 1, 1), 20)
    seed_series(db, BASELINE, days2, [2.0, 2.2] * 10, [1.0] * 20, instrument="USD-JPY")
    seed_series(db, "har", days2, [1.05, 1.1] * 10, [1.0] * 20, instrument="USD-JPY")
    promoted = lifecycle.evaluate_pair(
        db, "USD-JPY", "5d", baseline=BASELINE, challengers=["har"], min_settled=20, alpha=0.05, recent_n=5, now=NOW
    )
    assert promoted["event"] == "promote"

    bad_days = dates_from(date(2026, 2, 1), 5)
    seed_series(db, BASELINE, bad_days, [1.1] * 5, [1.0] * 5, instrument="USD-JPY")
    seed_series(db, "har", bad_days, [2.5] * 5, [1.0] * 5, instrument="USD-JPY")
    demoted_neg = lifecycle.evaluate_pair(
        db,
        "USD-JPY",
        "5d",
        baseline=BASELINE,
        challengers=["har"],
        min_settled=20,
        alpha=0.05,
        recent_n=5,
        now=NOW + timedelta(days=3),
    )
    expected_neg = 1.0 - fx.qlike(2.5, 1.0) / fx.qlike(1.1, 1.0)
    assert demoted_neg["event"] == "demote"
    assert demoted_neg["model"] == BASELINE
    assert demoted_neg["previous_model"] == "har"
    assert demoted_neg["recent_skill"] == pytest.approx(expected_neg)
    assert demoted_neg["recent_skill"] < 0
    assert lifecycle.promoted_model(db, "USD-JPY", "5d", baseline=BASELINE) == BASELINE


def test_missing_baseline_dates_are_ignored_for_alignment(db):
    shared_days = dates_from(date(2026, 1, 1), 20)
    seed_series(db, BASELINE, shared_days, [2.0, 2.2] * 10, [1.0] * 20)
    seed_series(db, "har", shared_days, [1.05, 1.1] * 10, [1.0] * 20)
    # Extra challenger-only dates with awful forecasts and no baseline rows must be ignored.
    extra_days = dates_from(date(2026, 2, 1), 10)
    seed_series(db, "har", extra_days, [50.0] * 10, [1.0] * 10)
    # Extra baseline-only dates must also be ignored.
    base_only = dates_from(date(2026, 3, 1), 5)
    seed_series(db, BASELINE, base_only, [1.0] * 5, [1.0] * 5)

    event = lifecycle.evaluate_pair(
        db,
        "EUR-USD",
        "5d",
        baseline=BASELINE,
        challengers=["har"],
        min_settled=20,
        alpha=0.05,
        recent_n=5,
        now=NOW,
    )
    assert event["event"] == "promote"
    assert event["settled_count"] == 20
    # Verify exact hand calculation uses only the 20 shared dates.
    base_mean = (fx.qlike(2.0, 1.0) + fx.qlike(2.2, 1.0)) / 2
    har_mean = (fx.qlike(1.05, 1.0) + fx.qlike(1.1, 1.0)) / 2
    assert event["skill"] == pytest.approx(1.0 - har_mean / base_mean)


def test_events_are_append_only(db):
    days = dates_from(date(2026, 1, 1), 20)
    seed_series(db, BASELINE, days, [2.0, 2.2] * 10, [1.0] * 20)
    seed_series(db, "har", days, [1.05, 1.1] * 10, [1.0] * 20)

    lifecycle.evaluate_pair(
        db, "EUR-USD", "5d", baseline=BASELINE, challengers=["har"], min_settled=20, alpha=0.05, recent_n=5, now=NOW
    )
    before = [dict(row) for row in db.execute("SELECT * FROM fx_model_events ORDER BY id").fetchall()]
    assert [row["event"] for row in before] == ["init", "promote"]

    lifecycle.evaluate_pair(
        db,
        "EUR-USD",
        "5d",
        baseline=BASELINE,
        challengers=["har"],
        min_settled=20,
        alpha=0.05,
        recent_n=5,
        now=NOW + timedelta(days=1),
    )
    after = [dict(row) for row in db.execute("SELECT * FROM fx_model_events ORDER BY id").fetchall()]
    assert len(after) == len(before) + 1
    assert after[: len(before)] == before
    assert after[-1]["event"] == "hold"


def test_cli_required_options_output_and_report(tmp_path, capsys):
    base_args = [
        "--evaluate",
        "--baseline",
        BASELINE,
        "--challengers",
        "har,rolling_std(20)",
        "--min-settled",
        "10",
        "--alpha",
        "0.05",
        "--recent-n",
        "5",
    ]
    # Dropping any required flag or option must exit non-zero.
    for drop in ("--evaluate", "--baseline", "--challengers", "--min-settled", "--alpha", "--recent-n"):
        trimmed = []
        skip_next = False
        for token in base_args:
            if skip_next:
                skip_next = False
                continue
            if token == drop:
                skip_next = token != "--evaluate"
                continue
            trimmed.append(token)
        with pytest.raises(SystemExit) as error:
            lifecycle.main(trimmed)
        assert error.value.code != 0

    db_path = tmp_path / "cli.db"
    days = dates_from(date(2026, 1, 1), 15)
    with closing(connect(db_path)) as conn:
        seed_series(conn, BASELINE, days, [2.0, 2.2] * 7 + [2.0], [1.0] * 15, instrument="EUR-USD", horizon="5d")
        seed_series(conn, "har", days, [1.05, 1.1] * 7 + [1.05], [1.0] * 15, instrument="EUR-USD", horizon="5d")

    report = tmp_path / "report.txt"
    exit_code = lifecycle.main(
        [
            *base_args,
            "--db",
            str(db_path),
            "--instruments",
            "EUR-USD,GBP-USD",
            "--horizons",
            "5,20",
            "--report",
            str(report),
        ]
    )
    assert exit_code == 0
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 4
    assert lines[0].startswith("EUR-USD 5d promote har:")
    assert lines[1].startswith("EUR-USD 20d hold ")
    assert lines[2].startswith("GBP-USD 5d hold ")
    assert lines[3].startswith("GBP-USD 20d hold ")

    text = report.read_text(encoding="utf-8")
    assert "—" not in text
    assert "EUR-USD 5d: active model is har." in text
    assert "GBP-USD 20d: active model is ewma(0.94)." in text


def test_highest_skill_challenger_wins_and_zero_targets_excluded(db):
    days = dates_from(date(2026, 1, 1), 22)
    targets = [1.0] * 20 + [0.0, 0.0]
    seed_series(db, BASELINE, days, [2.0, 2.2] * 11, targets)
    seed_series(db, "rolling_std(20)", days, [1.3, 1.4] * 11, targets)
    seed_series(db, "har", days, [1.05, 1.1] * 11, targets)

    events = lifecycle.evaluate_all(
        db,
        ["EUR-USD", "GBP-USD"],
        [5, 20],
        baseline=BASELINE,
        challengers=["rolling_std(20)", "har"],
        min_settled=20,
        alpha=0.05,
        recent_n=5,
        now=NOW,
    )
    assert len(events) == 4
    first = events[0]
    assert first["instrument"] == "EUR-USD"
    assert first["horizon"] == "5d"
    assert first["event"] == "promote"
    assert first["model"] == "har"
    assert first["settled_count"] == 20
    assert all(ev["event"] == "hold" for ev in events[1:])

