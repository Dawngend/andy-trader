from contextlib import closing
from datetime import UTC, date, datetime, time, timedelta
import inspect
import json
import re
import subprocess
import sys

import pytest

from andy_trader import fx_book, fx_calendar, fx_forward, fx_gate, fx_orders, mt5_demo_sender
from andy_trader.store import Candle, connect, record_observations


# Wednesday 2026-01-07 14:00 UTC (09:00 America/New_York): FX market open.
OPEN_DAY = date(2026, 1, 7)
OPEN_NOW = datetime(2026, 1, 7, 14, 0, tzinfo=UTC)
# Saturday 2026-01-10 14:00 UTC: fx_ny_close market closed.
SATURDAY_NOW = datetime(2026, 1, 10, 14, 0, tzinfo=UTC)

BOOK_ID = "flat_x10"
LABEL = "momentum(lookback=20)"
NULL_LABEL = "seeded_random(seed=0)"


def make_config(tmp_path, **overrides) -> dict:
    config = {
        "kill_switch_path": str(tmp_path / "kill.switch"),
        "blackout_minutes_before": 30,
        "blackout_minutes_after": 30,
        "blackout_min_impact": "high",
        "max_lots_per_order": 1.0,
        "max_leverage": 30.0,
        "max_orders_per_hour": 5,
        "exposure_cap_units": 2,
        "max_price_drift_bps": 10.0,
        "expiry_seconds": 300,
        "gate": {
            "round_trip_cost_bps": 2.0,
            "min_effective_days": 20,
            "recent_days": 5,
            "null_labels": [NULL_LABEL],
        },
    }
    config.update(overrides)
    return config


def allow_gate(connection, label, config):
    return fx_gate.GateVerdict(label, True, [], 30.0, 60, 0.002, 1.5, 0.002, 0.5)


def block_gate(connection, label, config):
    return fx_gate.GateVerdict(label, False, ["insufficient skill"], 5.0, 10, -0.001, -0.2, -0.001, 0.5)


@pytest.fixture
def db(tmp_path):
    with closing(connect(tmp_path / "orders.db")) as connection:
        fx_book.init_tables(connection)
        fx_forward.settle_signals(connection, OPEN_NOW)
        yield connection


def record_close(connection, instrument: str, close: float, day: date = OPEN_DAY) -> None:
    candle = Candle(
        instrument, "ecb", "1d", f"{day.isoformat()}T00:00:00+00:00",
        None, None, None, close, None,
    )
    record_observations(connection, [candle], observed_at=datetime.combine(day, time(16, 0), UTC).isoformat())


def insert_book_state(connection, book_id: str = BOOK_ID) -> None:
    with connection:
        connection.execute(
            """
            INSERT OR REPLACE INTO fx_book_state (book_id, account_currency, balance, updated_at)
            VALUES (?, 'USD', 10000.0, ?)
            """,
            (book_id, OPEN_NOW.isoformat()),
        )


def insert_position(
    connection,
    *,
    book_id: str = BOOK_ID,
    slot: str = f"{LABEL}|EUR-USD",
    instrument: str = "EUR-USD",
    label: str = LABEL,
    side: str = "long",
    lots: float = 0.10,
    entry_price: float = 1.10,
    entry_time: datetime = OPEN_NOW,
    leverage: float = 10.0,
    margin: float = 1100.0,
    stop_price: float | None = None,
    target_price: float | None = None,
    closed: int = 0,
) -> int:
    stamp = entry_time.isoformat()
    with connection:
        cursor = connection.execute(
            """
            INSERT INTO fx_book_positions (
                book_id, slot, instrument, label, side, lots, entry_price, entry_time,
                leverage, margin, stop_price, target_price, contract_size, pip_size,
                base_to_account_rate_at_entry, accrued_swap, swap_charged_through, closed
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 100000.0, 0.0001, 1.1, 0.0, ?, ?)
            """,
            (
                book_id, slot, instrument, label, side, lots, entry_price, stamp,
                leverage, margin, stop_price, target_price, stamp, closed,
            ),
        )
    return int(cursor.lastrowid)


def insert_trade(
    connection,
    *,
    book_id: str = BOOK_ID,
    slot: str = f"{LABEL}|EUR-USD",
    instrument: str = "EUR-USD",
    label: str = LABEL,
    side: str = "long",
    lots: float = 0.10,
    entry_price: float = 1.10,
    entry_time: datetime = OPEN_NOW - timedelta(hours=2),
    exit_price: float = 1.105,
    exit_time: datetime = OPEN_NOW,
    exit_reason: str = "manual",
    net_pnl: float = 50.0,
) -> int:
    with connection:
        cursor = connection.execute(
            """
            INSERT INTO fx_book_trades (
                book_id, slot, instrument, label, side, lots, entry_price, entry_time,
                exit_price, exit_time, exit_reason, gross_pnl, swap, net_pnl,
                assumed_half_spread_bps
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0.0, ?, 1.0)
            """,
            (
                book_id, slot, instrument, label, side, lots, entry_price,
                entry_time.isoformat(), exit_price, exit_time.isoformat(),
                exit_reason, net_pnl, net_pnl,
            ),
        )
    return int(cursor.lastrowid)


def fetch_intents(connection) -> list[dict]:
    cursor = connection.execute("SELECT * FROM fx_order_intents ORDER BY id ASC")
    cols = [col[0] for col in cursor.description]
    return [dict(zip(cols, row)) for row in cursor.fetchall()]


def test_create_intents_is_idempotent_and_read_only_on_fx_book(db):
    insert_position(
        db, slot=f"{LABEL}|EUR-USD", instrument="EUR-USD", side="long",
        lots=0.10, entry_price=1.10, entry_time=OPEN_NOW, leverage=10.0,
        stop_price=1.09, target_price=1.12, closed=0,
    )
    # Closed position row should not generate an open intent, only supply leverage for the trade.
    closed_entry = OPEN_NOW - timedelta(hours=4)
    insert_position(
        db, slot=f"{LABEL}|GBP-USD", instrument="GBP-USD", side="short",
        lots=0.20, entry_price=1.25, entry_time=closed_entry, leverage=20.0, closed=1,
    )
    insert_trade(
        db, slot=f"{LABEL}|GBP-USD", instrument="GBP-USD", side="short",
        lots=0.20, entry_price=1.25, entry_time=closed_entry,
        exit_price=1.24, exit_time=OPEN_NOW,
    )
    # Position in another book must not be picked up.
    insert_position(db, book_id="other_book", slot=f"{LABEL}|USD-JPY", instrument="USD-JPY", closed=0)

    def book_snapshot():
        return (
            [tuple(r) for r in db.execute("SELECT * FROM fx_book_positions ORDER BY id")],
            [tuple(r) for r in db.execute("SELECT * FROM fx_book_trades ORDER BY id")],
            [tuple(r) for r in db.execute("SELECT * FROM fx_book_state ORDER BY book_id")],
        )

    before = book_snapshot()
    created_first = fx_orders.create_intents(db, BOOK_ID, OPEN_NOW, expiry_seconds=300)
    created_second = fx_orders.create_intents(db, BOOK_ID, OPEN_NOW + timedelta(seconds=60), expiry_seconds=300)

    assert created_first == 2
    assert created_second == 0
    assert book_snapshot() == before

    intents = fetch_intents(db)
    assert len(intents) == 2
    open_intent, close_intent = intents
    expected_expiry = (OPEN_NOW + timedelta(seconds=300)).isoformat()

    assert open_intent["source"] == "fx_book"
    assert open_intent["book_id"] == BOOK_ID
    assert open_intent["action"] == "open"
    assert open_intent["instrument"] == "EUR-USD"
    assert open_intent["side"] == "long"
    assert open_intent["lots"] == pytest.approx(0.10)
    assert open_intent["leverage"] == pytest.approx(10.0)
    assert open_intent["stop_price"] == pytest.approx(1.09)
    assert open_intent["target_price"] == pytest.approx(1.12)
    assert open_intent["reference_price"] == pytest.approx(1.10)
    assert open_intent["created_at"] == OPEN_NOW.isoformat()
    assert open_intent["expires_at"] == expected_expiry

    assert close_intent["source"] == "fx_book"
    assert close_intent["book_id"] == BOOK_ID
    assert close_intent["action"] == "close"
    assert close_intent["instrument"] == "GBP-USD"
    assert close_intent["side"] == "short"
    assert close_intent["lots"] == pytest.approx(0.20)
    assert close_intent["leverage"] == pytest.approx(20.0)
    assert close_intent["stop_price"] is None
    assert close_intent["target_price"] is None
    assert close_intent["reference_price"] == pytest.approx(1.24)
    assert close_intent["created_at"] == OPEN_NOW.isoformat()
    assert close_intent["expires_at"] == expected_expiry


def test_clean_intent_would_send_and_recorded_once(db, tmp_path, monkeypatch):
    monkeypatch.setattr(fx_orders, "gate_verdict", allow_gate)
    record_close(db, "EUR-USD", 1.10)
    insert_position(db, entry_price=1.10, entry_time=OPEN_NOW)
    cfg = make_config(tmp_path)

    assert fx_orders.create_intents(db, BOOK_ID, OPEN_NOW, expiry_seconds=cfg["expiry_seconds"]) == 1
    first = fx_orders.run_dry_run(db, cfg, OPEN_NOW + timedelta(seconds=10))
    second = fx_orders.run_dry_run(db, cfg, OPEN_NOW + timedelta(seconds=20))

    assert first == {"would_send": 1, "rejected": 0}
    assert second == {"would_send": 0, "rejected": 0}
    rows = db.execute("SELECT intent_id, decision, reasons, price_checked FROM fx_order_decisions").fetchall()
    assert len(rows) == 1
    assert tuple(rows[0]) == (1, "would_send", "", pytest.approx(1.10))


def test_expiry_boundary_exact_passes_one_second_later_fails(db, tmp_path, monkeypatch):
    monkeypatch.setattr(fx_orders, "gate_verdict", allow_gate)
    record_close(db, "EUR-USD", 1.10)
    insert_position(db, entry_price=1.10, entry_time=OPEN_NOW)
    cfg = make_config(tmp_path, expiry_seconds=300)
    fx_orders.create_intents(db, BOOK_ID, OPEN_NOW, expiry_seconds=300)
    [intent] = fetch_intents(db)
    expires_at = OPEN_NOW + timedelta(seconds=300)

    at_limit = fx_orders.evaluate_intent(db, intent, cfg, expires_at)
    after_limit = fx_orders.evaluate_intent(db, intent, cfg, expires_at + timedelta(seconds=1))

    assert at_limit.decision == "would_send"
    assert at_limit.reasons == ()
    assert after_limit.decision == "rejected"
    assert len(after_limit.reasons) == 1
    assert "expired" in after_limit.reasons[0]


def test_kill_switch_rejects_open_but_never_a_close(db, tmp_path, monkeypatch):
    monkeypatch.setattr(fx_orders, "gate_verdict", allow_gate)
    record_close(db, "EUR-USD", 1.10)
    insert_position(db, slot=f"{LABEL}|EUR-USD", entry_price=1.10, entry_time=OPEN_NOW)
    insert_trade(db, slot="other|EUR-USD", exit_price=1.10, exit_time=OPEN_NOW)
    cfg = make_config(tmp_path)
    fx_orders.create_intents(db, BOOK_ID, OPEN_NOW, expiry_seconds=300)
    open_intent, close_intent = fetch_intents(db)

    switch_path = tmp_path / "kill.switch"
    switch_path.write_text("engaged", encoding="utf-8")
    blocked = fx_orders.evaluate_intent(db, open_intent, cfg, OPEN_NOW)
    assert blocked.decision == "rejected"
    assert len(blocked.reasons) == 1
    assert "kill switch" in blocked.reasons[0]
    assert fx_orders.evaluate_intent(db, close_intent, cfg, OPEN_NOW).decision == "would_send"

    switch_path.unlink()
    for intent in (open_intent, close_intent):
        decision = fx_orders.evaluate_intent(db, intent, cfg, OPEN_NOW)
        assert decision.decision == "would_send"
        assert decision.reasons == ()


def test_market_closed_blackout_and_gate_blocks_open_only(db, tmp_path, monkeypatch):
    monkeypatch.setattr(fx_orders, "gate_verdict", allow_gate)
    record_close(db, "EUR-USD", 1.10)
    insert_position(db, slot=f"{LABEL}|EUR-USD", entry_price=1.10, entry_time=OPEN_NOW)
    insert_trade(db, slot="closed|EUR-USD", exit_price=1.10, exit_time=OPEN_NOW)
    cfg = make_config(tmp_path, expiry_seconds=86400 * 7)
    fx_orders.create_intents(db, BOOK_ID, OPEN_NOW, expiry_seconds=cfg["expiry_seconds"])
    open_intent, close_intent = fetch_intents(db)

    # Saturday clock on fx_ny_close rejects.
    sat_decision = fx_orders.evaluate_intent(db, open_intent, cfg, SATURDAY_NOW)
    assert sat_decision.decision == "rejected"
    assert len(sat_decision.reasons) == 1
    assert "closed" in sat_decision.reasons[0]

    # News blackout rejects.
    fx_calendar.record_events(db, [{
        "event_id": "nfp-1",
        "currency": "USD",
        "title": "Non-Farm Payrolls",
        "impact": "high",
        "scheduled_at": (OPEN_NOW + timedelta(minutes=10)).isoformat(),
        "forecast": None,
        "previous": None,
    }], OPEN_NOW)
    blackout_decision = fx_orders.evaluate_intent(db, open_intent, cfg, OPEN_NOW)
    assert blackout_decision.decision == "rejected"
    assert len(blackout_decision.reasons) == 1
    assert "blackout" in blackout_decision.reasons[0]

    # Clear blackout by checking 2 hours later, then make gate ineligible.
    later = OPEN_NOW + timedelta(hours=2)
    monkeypatch.setattr(fx_orders, "gate_verdict", block_gate)
    open_blocked = fx_orders.evaluate_intent(db, open_intent, cfg, later)
    close_allowed = fx_orders.evaluate_intent(db, close_intent, cfg, later)

    assert open_blocked.decision == "rejected"
    assert len(open_blocked.reasons) == 1
    assert "gate" in open_blocked.reasons[0]
    assert close_allowed.decision == "would_send"
    assert close_allowed.reasons == ()


def test_only_learner_opens_skip_empty_gate_but_remain_subject_to_limits(db, tmp_path):
    record_close(db, "EUR-USD", 1.10)
    insert_position(db)
    cfg = make_config(tmp_path)
    fx_orders.create_intents(db, BOOK_ID, OPEN_NOW, expiry_seconds=300)
    [intent] = fetch_intents(db)
    for source in ("fx_book", "other"):
        rejected = fx_orders.evaluate_intent(db, dict(intent, source=source), cfg, OPEN_NOW)
        assert rejected.decision == "rejected"
        assert any("gate rejected" in reason for reason in rejected.reasons)

    learner = dict(intent, source="fx_learner", book_id="learner", slot="EUR-USD")
    assert fx_orders.evaluate_intent(db, learner, cfg, OPEN_NOW).decision == "would_send"

    (tmp_path / "kill.switch").touch()
    capped = dict(cfg, exposure_cap_units=0)
    rejected = fx_orders.evaluate_intent(db, learner, capped, OPEN_NOW)
    assert rejected.decision == "rejected"
    assert any("kill switch" in reason for reason in rejected.reasons)
    assert any("exposure cap" in reason for reason in rejected.reasons)


def test_real_gate_verdict_uses_fx_signals_table(db, tmp_path):
    # Verify default gate_verdict path against real fx_signals rows without monkeypatching.
    record_close(db, "EUR-USD", 1.10)
    insert_position(db, entry_price=1.10, entry_time=OPEN_NOW)
    cfg = make_config(tmp_path)
    fx_orders.create_intents(db, BOOK_ID, OPEN_NOW, expiry_seconds=300)
    [intent] = fetch_intents(db)

    # No settled signals yet -> real gate rejects fail-closed.
    rejected = fx_orders.evaluate_intent(db, intent, cfg, OPEN_NOW)
    assert rejected.decision == "rejected"
    assert any("gate" in r for r in rejected.reasons)

    # Populate enough positive settled rows across EUR-USD and GBP-USD to pass the real gate.
    start = date(2025, 11, 1)
    rows = []
    for offset in range(40):
        day = (start + timedelta(days=offset)).isoformat()
        next_day = (start + timedelta(days=offset + 1)).isoformat()
        strat_ret = 0.002 if offset % 2 == 0 else 0.004
        null_ret = -0.001 if offset % 2 == 0 else 0.001
        for inst in ("EUR-USD", "GBP-USD"):
            rows.append((inst, LABEL, day, 1, 1.0, day, next_day, 1.0 + strat_ret, strat_ret, OPEN_NOW.isoformat()))
            rows.append((inst, NULL_LABEL, day, 1, 1.0, day, next_day, 1.0 + null_ret, null_ret, OPEN_NOW.isoformat()))
    with db:
        db.executemany(
            """
            INSERT INTO fx_signals (
                instrument, label, close_date, position, reference_close, created_at,
                outcome_date, outcome_close, gross_return, settled_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )

    cfg["instruments"] = ["EUR-USD", "GBP-USD"]
    allowed = fx_orders.evaluate_intent(db, intent, cfg, OPEN_NOW)
    assert allowed.decision == "would_send"
    assert allowed.reasons == ()


def test_size_and_leverage_checks_fail_independently(db, tmp_path, monkeypatch):
    monkeypatch.setattr(fx_orders, "gate_verdict", allow_gate)
    record_close(db, "EUR-USD", 1.10)
    insert_position(db, lots=1.5, leverage=40.0, entry_price=1.10, entry_time=OPEN_NOW)
    fx_orders.create_intents(db, BOOK_ID, OPEN_NOW, expiry_seconds=300)
    [intent] = fetch_intents(db)

    lots_only = fx_orders.evaluate_intent(
        db, intent, make_config(tmp_path, max_lots_per_order=1.0, max_leverage=50.0), OPEN_NOW,
    )
    assert lots_only.decision == "rejected"
    assert len(lots_only.reasons) == 1
    assert "lots" in lots_only.reasons[0]

    lev_only = fx_orders.evaluate_intent(
        db, intent, make_config(tmp_path, max_lots_per_order=2.0, max_leverage=30.0), OPEN_NOW,
    )
    assert lev_only.decision == "rejected"
    assert len(lev_only.reasons) == 1
    assert "leverage" in lev_only.reasons[0]

    exact_limits = fx_orders.evaluate_intent(
        db, intent, make_config(tmp_path, max_lots_per_order=1.5, max_leverage=40.0), OPEN_NOW,
    )
    assert exact_limits.decision == "would_send"


def test_hourly_limit_counts_new_trades_over_all_pairs_and_never_blocks_a_close(db, tmp_path, monkeypatch):
    monkeypatch.setattr(fx_orders, "gate_verdict", allow_gate)
    record_close(db, "EUR-USD", 1.10)
    record_close(db, "GBP-USD", 1.25)
    fx_orders.init_tables(db)
    mt5_demo_sender.init_tables(db)

    def seed_decided(slot: str, instrument: str, checked_at: datetime, decision: str, action: str = "open") -> int:
        created = checked_at.isoformat()
        expires = (checked_at + timedelta(seconds=300)).isoformat()
        with db:
            cur = db.execute(
                """
                INSERT INTO fx_order_intents (
                    source, book_id, slot, action, instrument, label, side, lots,
                    leverage, stop_price, target_price, reference_price, created_at, expires_at
                ) VALUES ('fx_book', ?, ?, ?, ?, ?, 'long', 0.1, 10.0, NULL, NULL, 1.10, ?, ?)
                """,
                (BOOK_ID, slot, action, instrument, LABEL, created, expires),
            )
            db.execute(
                """
                INSERT INTO fx_order_decisions (intent_id, checked_at, decision, reasons, price_checked)
                VALUES (?, ?, ?, '', 1.10)
                """,
                (cur.lastrowid, checked_at.isoformat(), decision),
            )
        return int(cur.lastrowid)

    def seed_order_status(intent_id: int, status: str) -> None:
        with db:
            db.execute(
                "INSERT INTO fx_demo_orders (intent_id, status, created_at, updated_at) VALUES (?, ?, ?, ?)",
                (intent_id, status, OPEN_NOW.isoformat(), OPEN_NOW.isoformat()),
            )

    # Counted: approved opens from the last hour, on two different pairs.
    seed_decided("a|EUR-USD", "EUR-USD", OPEN_NOW - timedelta(minutes=4), "would_send")
    seed_decided("b|GBP-USD", "GBP-USD", OPEN_NOW - timedelta(minutes=3), "would_send")
    # Not counted: too old, rejected, a close, an approval that expired without being sent,
    # and an approval the sender refused.
    seed_decided("old|EUR-USD", "EUR-USD", OPEN_NOW - timedelta(seconds=3600), "would_send")
    seed_decided("rej|GBP-USD", "GBP-USD", OPEN_NOW - timedelta(minutes=2), "rejected")
    seed_decided("shut|GBP-USD", "GBP-USD", OPEN_NOW - timedelta(minutes=2), "would_send", action="close")
    stale = seed_decided("stale|EUR-USD", "EUR-USD", OPEN_NOW - timedelta(minutes=30), "would_send")
    refused = seed_decided("refused|GBP-USD", "GBP-USD", OPEN_NOW - timedelta(minutes=1), "would_send")
    seed_order_status(refused, "rejected_at_send")

    insert_position(db, slot="new|EUR-USD", instrument="EUR-USD", entry_price=1.10, entry_time=OPEN_NOW)
    insert_trade(db, slot="done|EUR-USD", exit_price=1.10, exit_time=OPEN_NOW)
    fx_orders.create_intents(db, BOOK_ID, OPEN_NOW, expiry_seconds=300)
    by_slot = {intent["slot"]: intent for intent in fetch_intents(db)}
    new_open, close = by_slot["new|EUR-USD"], by_slot["done|EUR-USD"]
    cfg = make_config(tmp_path, max_orders_per_hour=3)

    assert fx_orders.evaluate_intent(db, new_open, cfg, OPEN_NOW).decision == "would_send"

    # A sent open still counts after its intent expired.
    seed_order_status(stale, "filled")
    decision = fx_orders.evaluate_intent(db, new_open, cfg, OPEN_NOW)
    assert decision.decision == "rejected"
    assert decision.reasons == ("3 new trades in the last hour >= max_orders_per_hour 3",)
    assert fx_orders.evaluate_intent(db, close, cfg, OPEN_NOW).decision == "would_send"


def test_exposure_cap_hand_calculated_rejects_usd_stack_and_allows_offset(db, tmp_path, monkeypatch):
    monkeypatch.setattr(fx_orders, "gate_verdict", allow_gate)
    record_close(db, "EUR-USD", 1.10)
    record_close(db, "GBP-USD", 1.25)
    record_close(db, "USD-JPY", 150.0)

    # Open positions already in the book:
    #   long EUR-USD -> EUR +1, USD -1
    #   long GBP-USD -> GBP +1, USD -1
    # Existing net exposure: EUR +1, GBP +1, USD -2.
    insert_position(db, slot="s1|EUR-USD", instrument="EUR-USD", side="long", entry_price=1.10,
                    entry_time=OPEN_NOW - timedelta(minutes=20))
    insert_position(db, slot="s1|GBP-USD", instrument="GBP-USD", side="long", entry_price=1.25,
                    entry_time=OPEN_NOW - timedelta(minutes=10))

    cfg = make_config(tmp_path, exposure_cap_units=2)
    expires = (OPEN_NOW + timedelta(seconds=300)).isoformat()

    # Second long EUR-USD -> EUR +2, GBP +1, USD -3 (|USD| = 3 > cap 2) -> rejected.
    second_eur = {
        "id": 101, "book_id": BOOK_ID, "slot": "s2|EUR-USD", "action": "open",
        "instrument": "EUR-USD", "label": LABEL, "side": "long", "lots": 0.1,
        "leverage": 10.0, "reference_price": 1.10, "created_at": OPEN_NOW.isoformat(),
        "expires_at": expires,
    }
    rejected = fx_orders.evaluate_intent(db, second_eur, cfg, OPEN_NOW)
    assert rejected.decision == "rejected"
    assert len(rejected.reasons) == 1
    assert "exposure" in rejected.reasons[0] and "USD" in rejected.reasons[0]

    # Offsetting long USD-JPY (USD +1, JPY -1) -> EUR +1, GBP +1, USD -1, JPY -1 (all <= cap 2) -> allowed.
    offset_usdjpy = {
        "id": 102, "book_id": BOOK_ID, "slot": "s2|USD-JPY", "action": "open",
        "instrument": "USD-JPY", "label": LABEL, "side": "long", "lots": 0.1,
        "leverage": 10.0, "reference_price": 150.0, "created_at": OPEN_NOW.isoformat(),
        "expires_at": expires,
    }
    allowed = fx_orders.evaluate_intent(db, offset_usdjpy, cfg, OPEN_NOW)
    assert allowed.decision == "would_send"
    assert allowed.reasons == ()


def test_price_drift_exact_limit_just_over_and_missing_price(db, tmp_path, monkeypatch):
    monkeypatch.setattr(fx_orders, "gate_verdict", allow_gate)
    insert_position(db, entry_price=1.10, entry_time=OPEN_NOW)
    cfg = make_config(tmp_path, max_price_drift_bps=10.0)
    fx_orders.create_intents(db, BOOK_ID, OPEN_NOW, expiry_seconds=300)
    [intent] = fetch_intents(db)

    # Missing daily close rejects with price_checked=None.
    missing = fx_orders.evaluate_intent(db, intent, cfg, OPEN_NOW)
    assert missing.decision == "rejected"
    assert missing.price_checked is None
    assert len(missing.reasons) == 1
    assert "missing daily close" in missing.reasons[0]

    # Exact 10 bps drift: 1.10 * (1 + 10 / 10_000) = 1.1011 -> passes.
    record_close(db, "EUR-USD", 1.1011, day=OPEN_DAY)
    exact = fx_orders.evaluate_intent(db, intent, cfg, OPEN_NOW)
    assert exact.decision == "would_send"
    assert exact.price_checked == pytest.approx(1.1011)

    # Just over 10 bps: 1.101101 -> 10.009 bps -> fails.
    record_close(db, "EUR-USD", 1.101101, day=OPEN_DAY + timedelta(days=1))
    over = fx_orders.evaluate_intent(db, intent, cfg, OPEN_NOW)
    assert over.decision == "rejected"
    assert over.price_checked == pytest.approx(1.101101)
    assert len(over.reasons) == 1
    assert "price drift" in over.reasons[0]


def test_all_checks_failing_together_lists_every_reason(db, tmp_path, monkeypatch):
    monkeypatch.setattr(fx_orders, "gate_verdict", block_gate)
    # Seed 1 recent would_send on EUR-USD to trigger max_orders_per_hour=1.
    fx_orders.init_tables(db)
    with db:
        cur = db.execute(
            """
            INSERT INTO fx_order_intents (
                source, book_id, slot, action, instrument, label, side, lots,
                leverage, stop_price, target_price, reference_price, created_at, expires_at
            ) VALUES ('fx_book', ?, 'prev|EUR-USD', 'open', 'EUR-USD', ?, 'long', 0.1,
                      10.0, NULL, NULL, 1.10, ?, ?)
            """,
            (BOOK_ID, LABEL, (SATURDAY_NOW - timedelta(minutes=10)).isoformat(), SATURDAY_NOW.isoformat()),
        )
        db.execute(
            """
            INSERT INTO fx_order_decisions (intent_id, checked_at, decision, reasons, price_checked)
            VALUES (?, ?, 'would_send', '', 1.10)
            """,
            (cur.lastrowid, (SATURDAY_NOW - timedelta(minutes=5)).isoformat()),
        )
    # Seed existing long GBP-USD so adding long EUR-USD hits USD=-2 > cap 1.
    insert_position(db, slot="other|GBP-USD", instrument="GBP-USD", side="long",
                    entry_price=1.25, entry_time=OPEN_NOW)
    # Seed blackout event at SATURDAY_NOW.
    fx_calendar.record_events(db, [{
        "event_id": "sat-event",
        "currency": "EUR",
        "title": "Emergency Statement",
        "impact": "high",
        "scheduled_at": SATURDAY_NOW.isoformat(),
        "forecast": None,
        "previous": None,
    }], SATURDAY_NOW)
    # Engage kill switch.
    switch = tmp_path / "kill.switch"
    switch.write_text("stop", encoding="utf-8")
    # Price drifted well past 10 bps.
    record_close(db, "EUR-USD", 1.20)

    # Create open intent that expired days before SATURDAY_NOW, exceeds lots & leverage.
    insert_position(db, slot=f"{LABEL}|EUR-USD", instrument="EUR-USD", side="long",
                    lots=5.0, leverage=50.0, entry_price=1.10, entry_time=OPEN_NOW)
    fx_orders.create_intents(db, BOOK_ID, OPEN_NOW, expiry_seconds=60)
    bad_intent = [row for row in fetch_intents(db) if row["slot"] == f"{LABEL}|EUR-USD"][0]

    cfg = make_config(
        tmp_path,
        max_lots_per_order=1.0,
        max_leverage=20.0,
        max_orders_per_hour=1,
        exposure_cap_units=1,
        max_price_drift_bps=10.0,
    )
    decision = fx_orders.evaluate_intent(db, bad_intent, cfg, SATURDAY_NOW)
    assert decision.decision == "rejected"
    assert decision.price_checked == pytest.approx(1.20)

    joined = " | ".join(decision.reasons)
    expected_keywords = (
        "expired",
        "kill switch",
        "closed",
        "blackout",
        "lots",
        "leverage",
        "last hour",
        "gate",
        "exposure",
        "price drift",
    )
    for keyword in expected_keywords:
        assert keyword in joined, f"missing failure reason for {keyword}: {decision.reasons}"
    assert len(decision.reasons) == len(expected_keywords)


def test_send_order_raises_and_is_never_called_in_module():
    with pytest.raises(NotImplementedError, match="dry run only"):
        fx_orders.send_order({"id": 1})
    assert issubclass(fx_orders.SendNotImplemented, NotImplementedError)

    source = inspect.getsource(fx_orders)
    calls = [
        line.strip()
        for line in source.splitlines()
        if "send_order(" in line and not re.match(r"^\s*def\s+send_order\(", line)
    ]
    assert calls == []


@pytest.mark.parametrize("missing_key", [
    "kill_switch_path",
    "blackout_minutes_before",
    "blackout_minutes_after",
    "blackout_min_impact",
    "max_lots_per_order",
    "max_leverage",
    "max_orders_per_hour",
    "exposure_cap_units",
    "max_price_drift_bps",
    "expiry_seconds",
    "gate",
])
def test_validate_config_names_missing_top_level_key(tmp_path, missing_key):
    cfg = make_config(tmp_path)
    del cfg[missing_key]
    with pytest.raises(ValueError, match=missing_key):
        fx_orders.validate_config(cfg)


@pytest.mark.parametrize("missing_gate_key", [
    "round_trip_cost_bps",
    "min_effective_days",
    "recent_days",
    "null_labels",
])
def test_validate_config_names_missing_gate_key(tmp_path, missing_gate_key):
    cfg = make_config(tmp_path)
    del cfg["gate"][missing_gate_key]
    with pytest.raises(ValueError, match=missing_gate_key):
        fx_orders.validate_config(cfg)


def test_cli_bad_config_exits_nonzero_and_happy_path_summarizes(tmp_path):
    bad_cfg = make_config(tmp_path)
    del bad_cfg["max_price_drift_bps"]
    bad_path = tmp_path / "bad.json"
    bad_path.write_text(json.dumps(bad_cfg), encoding="utf-8")

    bad_run = subprocess.run(
        [sys.executable, "-m", "andy_trader.fx_orders", "--config", str(bad_path)],
        capture_output=True, text=True, check=False,
    )
    assert bad_run.returncode != 0
    assert "max_price_drift_bps" in bad_run.stderr

    # Build a DB with one book: 1 open intent (rejected by real gate with no signals) + 1 clean close intent.
    db_path = tmp_path / "cli.db"
    with closing(connect(db_path)) as connection:
        fx_book.init_tables(connection)
        insert_book_state(connection, BOOK_ID)
        record_close(connection, "EUR-USD", 1.10)
        insert_position(connection, slot=f"{LABEL}|EUR-USD", entry_price=1.10, entry_time=OPEN_NOW)
        insert_trade(connection, slot="closed|EUR-USD", exit_price=1.10, exit_time=OPEN_NOW)

    good_path = tmp_path / "good.json"
    good_path.write_text(json.dumps(make_config(tmp_path)), encoding="utf-8")

    good_run = subprocess.run(
        [
            sys.executable, "-m", "andy_trader.fx_orders",
            "--config", str(good_path),
            "--db", str(db_path),
            "--now", OPEN_NOW.isoformat(),
        ],
        capture_output=True, text=True, check=False,
    )
    assert good_run.returncode == 0, good_run.stderr
    assert "created=2" in good_run.stdout
    assert "would_send=1" in good_run.stdout
    assert "rejected=1" in good_run.stdout
    assert "gate" in good_run.stdout
