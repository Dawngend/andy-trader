from contextlib import closing
from datetime import UTC, date, datetime, timedelta
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys

import pytest

from andy_trader import fx_book, fx_forward, fx_gate, fx_orders, fx_readiness
from andy_trader.store import connect


NOW = datetime(2026, 2, 10, 14, 0, tzinfo=UTC)
LABEL = "momentum(lookback=20)"
NULL_LABEL = "seeded_random(seed=0)"
DEFAULT_THRESHOLDS = {
    "min_forward_days": 5,
    "min_eligible_labels": 1,
    "min_would_send": 3,
    "min_book_trades": 2,
    "min_soak_days": 7,
    "max_drill_age_days": 7,
}


def make_config(tmp_path, **overrides) -> dict:
    config = {
        "kill_switch_path": str(tmp_path / "kill.switch"),
        "blackout_minutes_before": 30,
        "blackout_minutes_after": 30,
        "blackout_min_impact": "high",
        "max_lots_per_order": 1.0,
        "max_leverage": 20.0,
        "max_orders_per_hour": 5,
        "exposure_cap_units": 2,
        "max_price_drift_bps": 10.0,
        "expiry_seconds": 300,
        "daily_loss_cap": 250.0,
        "demo_venue": "oanda_practice",
        "min_demo_fills": 3,
        "max_demo_slippage_bps": 5.0,
        "instruments": ["EUR-USD", "GBP-USD"],
        "gate": {
            "round_trip_cost_bps": 2.0,
            "min_effective_days": 10,
            "recent_days": 5,
            "null_labels": [NULL_LABEL],
        },
    }
    config.update(overrides)
    return config


def check_by_name(report: fx_readiness.ReadinessReport, name: str) -> fx_readiness.ReadinessCheck:
    for check in report.checks:
        if check.name == name:
            return check
    raise AssertionError(f"missing check {name!r}")


def copy_clean_sources(dest: Path) -> Path:
    dest.mkdir(parents=True, exist_ok=True)
    src_dir = Path(fx_orders.__file__).resolve().parent
    for filename in ("fx_orders.py", "fx_book.py", "mt5_demo_sender.py"):
        shutil.copy2(src_dir / filename, dest / filename)
    return dest


def seed_settled_signals(connection, days: int, *, start: date = date(2026, 1, 1)) -> None:
    fx_forward.settle_signals(connection, NOW)
    rows = []
    for offset in range(days):
        day = (start + timedelta(days=offset)).isoformat()
        next_day = (start + timedelta(days=offset + 1)).isoformat()
        strat_ret = 0.002 if offset % 2 == 0 else 0.004
        null_ret = -0.001 if offset % 2 == 0 else 0.001
        for inst in ("EUR-USD", "GBP-USD"):
            rows.append((inst, LABEL, day, 1, 1.0, fx_gate._FIRST_CLEAN_SIGNAL_AT, next_day, 1.0 + strat_ret,
                         strat_ret, NOW.isoformat()))
            rows.append((inst, NULL_LABEL, day, 1, 1.0, fx_gate._FIRST_CLEAN_SIGNAL_AT, next_day, 1.0 + null_ret,
                         null_ret, NOW.isoformat()))
    with connection:
        connection.executemany(
            """
            INSERT INTO fx_signals (
                instrument, label, close_date, position, reference_close, created_at,
                outcome_date, outcome_close, gross_return, settled_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )


def insert_book_equity(connection, as_of: datetime, equity: float = 10000.0) -> None:
    with connection:
        connection.execute(
            """
            INSERT INTO fx_book_equity (book_id, as_of, balance, equity, used_margin, margin_level)
            VALUES ('flat_x10', ?, ?, ?, 0.0, NULL)
            """,
            (as_of.isoformat(), equity, equity),
        )


def insert_book_trade(connection, exit_time: datetime) -> None:
    with connection:
        connection.execute(
            """
            INSERT INTO fx_book_trades (
                book_id, slot, instrument, label, side, lots, entry_price, entry_time,
                exit_price, exit_time, exit_reason, gross_pnl, swap, net_pnl,
                assumed_half_spread_bps
            ) VALUES (
                'flat_x10', 's|EUR-USD', 'EUR-USD', ?, 'long', 0.1, 1.10, ?,
                1.105, ?, 'manual', 50.0, 0.0, 50.0, 1.0
            )
            """,
            (LABEL, (exit_time - timedelta(hours=2)).isoformat(), exit_time.isoformat()),
        )


def insert_order_decision(connection, slot: str, decision: str, reasons: str = "", ref_price: float = 1.10) -> int:
    created = NOW.isoformat()
    expires = (NOW + timedelta(seconds=300)).isoformat()
    with connection:
        cur = connection.execute(
            """
            INSERT INTO fx_order_intents (
                source, book_id, slot, action, instrument, label, side, lots,
                leverage, stop_price, target_price, reference_price, created_at, expires_at
            ) VALUES ('fx_book', 'flat_x10', ?, 'open', 'EUR-USD', ?, 'long', 0.1,
                      10.0, NULL, NULL, ?, ?, ?)
            """,
            (slot, LABEL, ref_price, created, expires),
        )
        intent_id = int(cur.lastrowid)
        connection.execute(
            """
            INSERT INTO fx_order_decisions (intent_id, checked_at, decision, reasons, price_checked)
            VALUES (?, ?, ?, ?, ?)
            """,
            (intent_id, created, decision, reasons, ref_price),
        )
    return intent_id


@pytest.fixture
def db(tmp_path):
    with closing(connect(tmp_path / "readiness.db")) as connection:
        yield connection


def test_empty_database_fails_closed_without_exception(tmp_path, monkeypatch):
    # Completely empty SQLite database with no tables and an empty source scan root:
    # every single check must fail closed with no exception.
    empty_src = tmp_path / "no_sources"
    empty_src.mkdir()
    monkeypatch.setattr(fx_readiness, "source_root", lambda: empty_src)

    with closing(sqlite3.connect(tmp_path / "empty.db")) as raw_conn:
        report = fx_readiness.evaluate_readiness(raw_conn, {}, NOW, **DEFAULT_THRESHOLDS)

    assert len(report.checks) == 12
    assert report.ready is False
    assert all(not check.passed for check in report.checks)

    # With real repo sources and an empty DB, checks 1-11 fail and report is still NOT READY.
    monkeypatch.undo()
    with closing(sqlite3.connect(tmp_path / "empty2.db")) as raw_conn:
        report_real_src = fx_readiness.evaluate_readiness(raw_conn, {}, NOW, **DEFAULT_THRESHOLDS)
    assert report_real_src.ready is False
    assert all(not check.passed for check in report_real_src.checks[:-1])
    assert check_by_name(report_real_src, "live_send_path").passed is True


def test_forward_evidence_gate_and_cost_aware_skill_checks(db, tmp_path):
    cfg = make_config(tmp_path)
    seed_settled_signals(db, days=20)

    report = fx_readiness.evaluate_readiness(db, cfg, NOW, **DEFAULT_THRESHOLDS)

    fwd = check_by_name(report, "forward_evidence")
    assert fwd.passed is True
    assert "20" in fwd.evidence
    assert "5" in fwd.evidence

    gate = check_by_name(report, "gate")
    assert gate.passed is True
    assert "1 of 2" in gate.evidence

    skill = check_by_name(report, "cost_aware_skill")
    assert skill.passed is True
    assert "1 eligible" in skill.evidence
    assert "0.002995" in skill.evidence


def test_gate_failure_and_non_positive_skill_fail_closed(db, tmp_path, monkeypatch):
    cfg = make_config(tmp_path)

    def broken_gate(connection, config):
        raise RuntimeError("boom")

    monkeypatch.setattr(fx_readiness, "evaluate_gate", broken_gate)
    report = fx_readiness.evaluate_readiness(db, cfg, NOW, **DEFAULT_THRESHOLDS)
    assert check_by_name(report, "gate").passed is False
    assert "boom" in check_by_name(report, "gate").evidence
    assert check_by_name(report, "cost_aware_skill").passed is False

    # Eligible verdict with non-positive mean fails check 3 while passing check 2.
    bad_verdict = fx_gate.GateVerdict(LABEL, True, [], 25.0, 50, -0.0005, 1.0, 0.001, 0.5)
    monkeypatch.setattr(fx_readiness, "evaluate_gate", lambda conn, c: [bad_verdict])
    report_neg = fx_readiness.evaluate_readiness(db, cfg, NOW, **DEFAULT_THRESHOLDS)
    assert check_by_name(report_neg, "gate").passed is True
    assert check_by_name(report_neg, "cost_aware_skill").passed is False
    assert "-0.000500" in check_by_name(report_neg, "cost_aware_skill").evidence


def test_paper_book_soak_check(db, tmp_path):
    fx_book.init_tables(db)
    cfg = make_config(tmp_path)

    # 6 calendar days is short of 7.
    insert_book_equity(db, NOW - timedelta(days=6))
    insert_book_equity(db, NOW)
    insert_book_trade(db, NOW - timedelta(days=1))
    insert_book_trade(db, NOW)
    short_report = fx_readiness.evaluate_readiness(db, cfg, NOW, **DEFAULT_THRESHOLDS)
    short_soak = check_by_name(short_report, "paper_book_soak")
    assert short_soak.passed is False
    assert "6 calendar days" in short_soak.evidence
    assert "2 rows" in short_soak.evidence

    # Extend to 7 calendar days -> passes.
    insert_book_equity(db, NOW - timedelta(days=7))
    pass_report = fx_readiness.evaluate_readiness(db, cfg, NOW, **DEFAULT_THRESHOLDS)
    pass_soak = check_by_name(pass_report, "paper_book_soak")
    assert pass_soak.passed is True
    assert "7 calendar days" in pass_soak.evidence
    assert "2 rows" in pass_soak.evidence


def test_dry_run_history_check_counts_would_send_and_breaks_down_rejections(db, tmp_path):
    fx_orders.init_tables(db)
    cfg = make_config(tmp_path)

    insert_order_decision(db, "s1|EUR-USD", "would_send")
    insert_order_decision(db, "s2|EUR-USD", "would_send")
    insert_order_decision(db, "s3|EUR-USD", "would_send")
    insert_order_decision(db, "s4|EUR-USD", "rejected", "news blackout active; gate rejected")
    insert_order_decision(db, "s5|EUR-USD", "rejected", "news blackout active")

    report = fx_readiness.evaluate_readiness(db, cfg, NOW, **DEFAULT_THRESHOLDS)
    dry = check_by_name(report, "dry_run_history")
    assert dry.passed is True
    assert "3 would_send" in dry.evidence
    assert "2 rejected" in dry.evidence
    assert "news blackout active (2)" in dry.evidence
    assert "gate rejected (1)" in dry.evidence


def test_caps_configured_check_requires_all_five_positive_finite_keys(db, tmp_path):
    cfg = make_config(tmp_path)
    report = fx_readiness.evaluate_readiness(db, cfg, NOW, **DEFAULT_THRESHOLDS)
    caps = check_by_name(report, "caps_configured")
    assert caps.passed is True
    for expected in (
        "max_lots_per_order=1",
        "max_leverage=20",
        "max_orders_per_hour=5",
        "exposure_cap_units=2",
        "daily_loss_cap=250",
    ):
        assert expected in caps.evidence

    missing_cap = make_config(tmp_path)
    del missing_cap["daily_loss_cap"]
    report_missing = fx_readiness.evaluate_readiness(db, missing_cap, NOW, **DEFAULT_THRESHOLDS)
    caps_missing = check_by_name(report_missing, "caps_configured")
    assert caps_missing.passed is False
    assert "daily_loss_cap=missing" in caps_missing.evidence

    zero_cap = make_config(tmp_path, max_orders_per_hour=0)
    report_zero = fx_readiness.evaluate_readiness(db, zero_cap, NOW, **DEFAULT_THRESHOLDS)
    assert check_by_name(report_zero, "caps_configured").passed is False


def test_demo_venue_fails_on_today_repo_shape_and_passes_with_fills(db, tmp_path):
    fx_orders.init_tables(db)
    cfg = make_config(tmp_path)

    # Today's repo has no fx_demo_fills table -> exact required evidence.
    report_today = fx_readiness.evaluate_readiness(db, cfg, NOW, **DEFAULT_THRESHOLDS)
    demo = check_by_name(report_today, "demo_venue")
    assert demo.passed is False
    assert demo.evidence == "no demo venue adapter or demo fills recorded yet"
    assert check_by_name(report_today, "demo_vs_dry_run").passed is False

    # Supply fx_demo_fills and matching intents to verify checks 8 and 9 pass.
    id1 = insert_order_decision(db, "d1|EUR-USD", "would_send", ref_price=1.0000)
    id2 = insert_order_decision(db, "d2|EUR-USD", "would_send", ref_price=1.0000)
    id3 = insert_order_decision(db, "d3|EUR-USD", "would_send", ref_price=1.0000)
    with db:
        db.execute(
            "CREATE TABLE fx_demo_fills (id INTEGER PRIMARY KEY AUTOINCREMENT, intent_id INTEGER NOT NULL, fill_price REAL NOT NULL)"
        )
        # Slippages: 1.0 bps, 4.0 bps, 8.0 bps -> median is 4.0 bps <= 5.0 bps.
        db.executemany(
            "INSERT INTO fx_demo_fills (intent_id, fill_price) VALUES (?, ?)",
            [(id1, 1.0001), (id2, 1.0004), (id3, 1.0008)],
        )

    report_ok = fx_readiness.evaluate_readiness(db, cfg, NOW, **DEFAULT_THRESHOLDS)
    demo_ok = check_by_name(report_ok, "demo_venue")
    assert demo_ok.passed is True
    assert "3 fills" in demo_ok.evidence
    assert "oanda_practice" in demo_ok.evidence

    slip_ok = check_by_name(report_ok, "demo_vs_dry_run")
    assert slip_ok.passed is True
    assert "4.00 bps" in slip_ok.evidence
    assert "3 demo fills" in slip_ok.evidence

    # Tighter max_demo_slippage_bps fails check 9.
    tight_cfg = make_config(tmp_path, max_demo_slippage_bps=3.0)
    report_tight = fx_readiness.evaluate_readiness(db, tight_cfg, NOW, **DEFAULT_THRESHOLDS)
    assert check_by_name(report_tight, "demo_vs_dry_run").passed is False

    # A fourth fill with extreme slippage belongs to the learner. It must
    # neither meet the four-fill threshold nor change the book's median.
    learner_id = insert_order_decision(db, "learner|EUR-USD", "would_send", ref_price=1.0)
    with db:
        db.execute("UPDATE fx_order_intents SET source = 'fx_learner' WHERE id = ?", (learner_id,))
        db.execute("INSERT INTO fx_demo_fills (intent_id, fill_price) VALUES (?, 1.1)", (learner_id,))
    mixed_cfg = make_config(tmp_path, min_demo_fills=4)
    mixed = fx_readiness.evaluate_readiness(db, mixed_cfg, NOW, **DEFAULT_THRESHOLDS)
    assert not check_by_name(mixed, "demo_venue").passed
    mixed_slip = check_by_name(mixed, "demo_vs_dry_run")
    assert mixed_slip.passed
    assert "4.00 bps across 3 demo fills" in mixed_slip.evidence


def test_kill_drill_real_evaluator_cleanup_isolation_and_age_limit(db, tmp_path, monkeypatch):
    cfg = make_config(tmp_path)
    real_switch = Path(cfg["kill_switch_path"])
    drill_file = real_switch.parent / f"{real_switch.name}.drill"

    # Pre-create the real switch to verify the drill never touches or deletes it.
    real_switch.write_text("real switch stays untouched", encoding="utf-8")

    row = fx_readiness.run_kill_drill(db, cfg, NOW)
    assert row["engaged_rejects"] == 1
    assert row["released_allows"] == 1
    assert row["passed"] == 1
    assert row["kill_switch_path"] == str(real_switch)
    assert not drill_file.exists()
    assert real_switch.read_text(encoding="utf-8") == "real switch stays untouched"

    # Live DB should have the drill row and no fx_order_intents/fx_order_decisions created.
    drill_count = db.execute("SELECT COUNT(*) FROM fx_kill_drills").fetchone()[0]
    assert drill_count == 1
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert "fx_order_intents" not in tables
    assert "fx_order_decisions" not in tables

    # Fresh drill passes check 6; drill older than max_drill_age_days fails check 6.
    fresh = fx_readiness.evaluate_readiness(db, cfg, NOW + timedelta(days=7), **DEFAULT_THRESHOLDS)
    fresh_check = check_by_name(fresh, "kill_switch_drill")
    assert fresh_check.passed is True
    assert "7.00 days" in fresh_check.evidence

    stale = fx_readiness.evaluate_readiness(
        db, cfg, NOW + timedelta(days=7, minutes=1), **DEFAULT_THRESHOLDS,
    )
    stale_check = check_by_name(stale, "kill_switch_drill")
    assert stale_check.passed is False
    assert "7.00 days" in stale_check.evidence or "7.0" in stale_check.evidence

    # If evaluate_intent raises mid-drill, the drill file must still be cleaned up.
    def explode(*args, **kwargs):
        assert drill_file.exists()
        raise RuntimeError("evaluator failed")

    monkeypatch.setattr(fx_orders, "evaluate_intent", explode)
    with pytest.raises(RuntimeError, match="evaluator failed"):
        fx_readiness.run_kill_drill(db, cfg, NOW)
    assert not drill_file.exists()
    assert real_switch.read_text(encoding="utf-8") == "real switch stays untouched"


def test_record_human_validations_and_checks_10_and_11(db, tmp_path):
    cfg = make_config(tmp_path, demo_venue="oanda_practice")

    with pytest.raises(ValueError, match="kind"):
        fx_readiness.record_human(db, "unknown_kind", "ok", NOW)
    with pytest.raises(ValueError, match="statement"):
        fx_readiness.record_human(db, "broker_legality", "   ", NOW, venue="oanda_practice")
    with pytest.raises(ValueError, match="expires_at"):
        fx_readiness.record_human(db, "session_arm", "armed for London", NOW)
    with pytest.raises(ValueError, match="24 hours"):
        fx_readiness.record_human(
            db, "session_arm", "too long", NOW,
            expires_at=(NOW + timedelta(hours=24, seconds=1)).isoformat(),
        )

    # Broker legality for a different venue fails check 10.
    fx_readiness.record_human(
        db, "broker_legality", "checked different broker", NOW, venue="other_broker",
    )
    report_wrong_venue = fx_readiness.evaluate_readiness(db, cfg, NOW, **DEFAULT_THRESHOLDS)
    assert check_by_name(report_wrong_venue, "broker_legality").passed is False

    # Broker legality for the configured demo_venue passes check 10.
    fx_readiness.record_human(
        db, "broker_legality", "confirmed PH status", NOW, venue="oanda_practice",
    )
    report_right_venue = fx_readiness.evaluate_readiness(db, cfg, NOW, **DEFAULT_THRESHOLDS)
    legality = check_by_name(report_right_venue, "broker_legality")
    assert legality.passed is True
    assert "oanda_practice" in legality.evidence

    # Session arm for 2 hours passes before expiry and fails once expired.
    expiry = NOW + timedelta(hours=2)
    fx_readiness.record_human(
        db, "session_arm", "arming NY session", NOW, expires_at=expiry.isoformat(),
    )
    armed_report = fx_readiness.evaluate_readiness(
        db, cfg, NOW + timedelta(hours=1), **DEFAULT_THRESHOLDS,
    )
    armed = check_by_name(armed_report, "human_arm")
    assert armed.passed is True
    assert expiry.isoformat() in armed.evidence

    expired_report = fx_readiness.evaluate_readiness(
        db, cfg, expiry + timedelta(seconds=1), **DEFAULT_THRESHOLDS,
    )
    expired = check_by_name(expired_report, "human_arm")
    assert expired.passed is False
    assert "no session is armed" in expired.evidence


def test_live_send_path_check_passes_clean_and_fails_on_send_or_network_import(db, tmp_path, monkeypatch):
    cfg = make_config(tmp_path)
    src = copy_clean_sources(tmp_path / "src_clean")
    monkeypatch.setattr(fx_readiness, "source_root", lambda: src)

    clean_report = fx_readiness.evaluate_readiness(db, cfg, NOW, **DEFAULT_THRESHOLDS)
    clean_check = check_by_name(clean_report, "live_send_path")
    assert clean_check.passed is True
    assert "NotImplementedError" in clean_check.evidence
    assert "ACCOUNT_TRADE_MODE_DEMO" in clean_check.evidence
    assert "demo only" in clean_check.evidence
    assert "no real money sender exists" in clean_check.evidence

    # Stray order_send( in another file -> fails check 12.
    src_stray = copy_clean_sources(tmp_path / "src_stray")
    (src_stray / "stray_sender.py").write_text("mt5.order_send({})\n", encoding="utf-8")
    monkeypatch.setattr(fx_readiness, "source_root", lambda: src_stray)

    stray_report = fx_readiness.evaluate_readiness(db, cfg, NOW, **DEFAULT_THRESHOLDS)
    stray_check = check_by_name(stray_report, "live_send_path")
    assert stray_check.passed is False
    assert "stray_sender.py" in stray_check.evidence

    # Sender without ACCOUNT_TRADE_MODE_DEMO guard -> fails check 12.
    src_no_guard = copy_clean_sources(tmp_path / "src_no_guard")
    sender_file = src_no_guard / "mt5_demo_sender.py"
    sender_text = sender_file.read_text(encoding="utf-8")
    assert "ACCOUNT_TRADE_MODE_DEMO" in sender_text
    sender_file.write_text(
        sender_text.replace("ACCOUNT_TRADE_MODE_DEMO", "REMOVED_GUARD"),
        encoding="utf-8",
    )
    monkeypatch.setattr(fx_readiness, "source_root", lambda: src_no_guard)

    no_guard_report = fx_readiness.evaluate_readiness(db, cfg, NOW, **DEFAULT_THRESHOLDS)
    no_guard_check = check_by_name(no_guard_report, "live_send_path")
    assert no_guard_check.passed is False
    assert "ACCOUNT_TRADE_MODE_DEMO" in no_guard_check.evidence

    # Missing mt5_demo_sender.py -> fails check 12 and reports missing sender only once.
    src_missing_sender = copy_clean_sources(tmp_path / "src_missing_sender")
    (src_missing_sender / "mt5_demo_sender.py").unlink()
    monkeypatch.setattr(fx_readiness, "source_root", lambda: src_missing_sender)

    missing_sender_report = fx_readiness.evaluate_readiness(db, cfg, NOW, **DEFAULT_THRESHOLDS)
    missing_sender_check = check_by_name(missing_sender_report, "live_send_path")
    assert missing_sender_check.passed is False
    assert missing_sender_check.evidence.count("missing mt5_demo_sender.py") == 1

    # Change send_order to return normally -> fails check 12.
    src_return = copy_clean_sources(tmp_path / "src_return")
    orders_file = src_return / "fx_orders.py"
    text = orders_file.read_text(encoding="utf-8")
    mutated = text.replace(
        'raise SendNotImplemented("fx_orders is dry run only; sending orders is not implemented")',
        'return None',
    )
    assert mutated != text
    orders_file.write_text(mutated, encoding="utf-8")
    monkeypatch.setattr(fx_readiness, "source_root", lambda: src_return)

    return_report = fx_readiness.evaluate_readiness(db, cfg, NOW, **DEFAULT_THRESHOLDS)
    return_check = check_by_name(return_report, "live_send_path")
    assert return_check.passed is False
    assert "NotImplementedError" in return_check.evidence

    # Add a urllib import to fx_orders.py -> fails check 12.
    src_urllib = copy_clean_sources(tmp_path / "src_urllib")
    orders_urllib = src_urllib / "fx_orders.py"
    orders_urllib.write_text(
        "import urllib.request\n" + orders_urllib.read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    monkeypatch.setattr(fx_readiness, "source_root", lambda: src_urllib)

    urllib_report = fx_readiness.evaluate_readiness(db, cfg, NOW, **DEFAULT_THRESHOLDS)
    urllib_check = check_by_name(urllib_report, "live_send_path")
    assert urllib_check.passed is False
    assert "urllib" in urllib_check.evidence

    # Add http.client import to fx_book.py -> fails check 12.
    src_http = copy_clean_sources(tmp_path / "src_http")
    book_http = src_http / "fx_book.py"
    book_http.write_text(
        "from http import client\n" + book_http.read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    monkeypatch.setattr(fx_readiness, "source_root", lambda: src_http)

    http_report = fx_readiness.evaluate_readiness(db, cfg, NOW, **DEFAULT_THRESHOLDS)
    http_check = check_by_name(http_report, "live_send_path")
    assert http_check.passed is False
    assert "http.client" in http_check.evidence


def test_ready_true_only_when_all_twelve_checks_pass_and_report_cannot_unlock(
    db, tmp_path, monkeypatch, capsys,
):
    cfg = make_config(tmp_path)
    first_eleven = (
        ("_check_forward_evidence", "forward_evidence"),
        ("_check_gate", "gate"),
        ("_check_cost_aware_skill", "cost_aware_skill"),
        ("_check_paper_book_soak", "paper_book_soak"),
        ("_check_dry_run_history", "dry_run_history"),
        ("_check_kill_switch_drill", "kill_switch_drill"),
        ("_check_caps_configured", "caps_configured"),
        ("_check_demo_venue", "demo_venue"),
        ("_check_demo_vs_dry_run", "demo_vs_dry_run"),
        ("_check_broker_legality", "broker_legality"),
        ("_check_human_arm", "human_arm"),
    )
    for fn_name, check_name in first_eleven:
        monkeypatch.setattr(
            fx_readiness,
            fn_name,
            lambda *args, _name=check_name, **kwargs: fx_readiness.ReadinessCheck(_name, True, "stubbed pass"),
        )

    # All 11 stubbed + real check 12 passing -> ready is True.
    report = fx_readiness.evaluate_readiness(db, cfg, NOW, **DEFAULT_THRESHOLDS)
    assert len(report.checks) == 12
    assert report.ready is True

    fx_readiness.print_report(report)
    lines = capsys.readouterr().out.strip().splitlines()
    assert len(lines) == 14
    assert all(line.startswith("PASS ") for line in lines[:12])
    assert lines[12] == "READY"
    assert lines[13] == "This report does not place orders and cannot unlock trading."

    # Turning any single check false makes ready False.
    monkeypatch.setattr(
        fx_readiness,
        "_check_human_arm",
        lambda *args, **kwargs: fx_readiness.ReadinessCheck("human_arm", False, "no session is armed"),
    )
    not_ready = fx_readiness.evaluate_readiness(db, cfg, NOW, **DEFAULT_THRESHOLDS)
    assert not_ready.ready is False


def test_cli_missing_thresholds_exits_nonzero_and_record_human_and_report(tmp_path):
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(json.dumps(make_config(tmp_path)), encoding="utf-8")
    db_path = tmp_path / "cli.db"

    # Missing required threshold options exits non-zero.
    missing_run = subprocess.run(
        [sys.executable, "-m", "andy_trader.fx_readiness", "--config", str(cfg_path), "--db", str(db_path)],
        capture_output=True, text=True, check=False,
    )
    assert missing_run.returncode != 0
    assert "--min-forward-days" in missing_run.stderr

    # --record-human writes one row and prints it.
    rec_run = subprocess.run(
        [
            sys.executable, "-m", "andy_trader.fx_readiness",
            "--config", str(cfg_path),
            "--db", str(db_path),
            "--now", NOW.isoformat(),
            "--record-human", "broker_legality",
            "--venue", "oanda_practice",
            "--statement", "verified PH access",
        ],
        capture_output=True, text=True, check=False,
    )
    assert rec_run.returncode == 0, rec_run.stderr
    recorded = json.loads(rec_run.stdout)
    assert recorded["kind"] == "broker_legality"
    assert recorded["venue"] == "oanda_practice"
    assert recorded["statement"] == "verified PH access"

    with closing(connect(db_path)) as conn:
        rows = conn.execute("SELECT kind, venue, statement FROM fx_human_records").fetchall()
    assert len(rows) == 1
    assert tuple(rows[0]) == ("broker_legality", "oanda_practice", "verified PH access")

    # --kill-drill runs the drill and records one row.
    drill_run = subprocess.run(
        [
            sys.executable, "-m", "andy_trader.fx_readiness",
            "--config", str(cfg_path),
            "--db", str(db_path),
            "--now", NOW.isoformat(),
            "--kill-drill",
        ],
        capture_output=True, text=True, check=False,
    )
    assert drill_run.returncode == 0, drill_run.stderr
    drilled = json.loads(drill_run.stdout)
    assert drilled["passed"] == 1

    # Report mode prints all checks, NOT READY, disclaimer, and exits 0 regardless of readiness.
    report_run = subprocess.run(
        [
            sys.executable, "-m", "andy_trader.fx_readiness",
            "--config", str(cfg_path),
            "--db", str(db_path),
            "--now", NOW.isoformat(),
            "--min-forward-days", "5",
            "--min-eligible-labels", "1",
            "--min-would-send", "3",
            "--min-book-trades", "2",
            "--min-soak-days", "7",
            "--max-drill-age-days", "7",
        ],
        capture_output=True, text=True, check=False,
    )
    assert report_run.returncode == 0, report_run.stderr
    out_lines = report_run.stdout.strip().splitlines()
    assert len(out_lines) == 14
    assert out_lines[-2] == "NOT READY"
    assert out_lines[-1] == "This report does not place orders and cannot unlock trading."
