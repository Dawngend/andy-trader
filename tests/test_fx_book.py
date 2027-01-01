from contextlib import closing
from datetime import UTC, date, datetime, time, timedelta
import json
from math import sqrt
import subprocess
import sys

import pytest

from andy_trader import fx_book, fx_calendar, fx_forward, fx_orders, registry
from andy_trader.fx_sizing import lots_for_flat_margin, lots_for_risk, spec_from_registry
from andy_trader.store import Candle, connect, record_observations


DAY1 = date(2026, 1, 5)  # Monday
DAY2 = date(2026, 1, 6)  # Tuesday
DAY3 = date(2026, 1, 7)  # Wednesday
DAY4 = date(2026, 1, 8)  # Thursday
LABEL = "fake_eligible(window=20)"
def always_open(instrument: str, now: datetime, close_date: date) -> bool:
    return True


def always_closed(instrument: str, now: datetime, close_date: date) -> bool:
    return False


def at_utc(day: date, hour: int = 18, minute: int = 0) -> datetime:
    return datetime.combine(day, time(hour, minute), UTC)


def make_config(**overrides) -> dict:
    config = {
        "account_currency": "USD",
        "starting_equity": 10_000.0,
        "stop_out_fraction": 0.5,
        "assumed_half_spread_bps": {
            "EUR-USD": 1.0,
            "GBP-USD": 1.5,
            "USD-JPY": 1.0,
            "USD-CAD": 1.0,
            "XAU-USD": 2.0,
        },
        "swap_bps_per_day": {
            "EUR-USD": {"long": 0.5, "short": -0.2},
            "GBP-USD": {"long": 0.4, "short": -0.1},
            "USD-JPY": {"long": -0.3, "short": 0.6},
            "USD-CAD": {"long": -0.2, "short": 0.4},
            "XAU-USD": {"long": 0.5, "short": 0.5},
        },
        "quote_to_account_rate": {
            "EUR-USD": 1.0,
            "GBP-USD": 1.0,
            "USD-JPY": "inverse_close",
            "USD-CAD": "inverse_close",
            "XAU-USD": 1.0,
        },
        "blackout_minutes_before": 30,
        "blackout_minutes_after": 30,
        "blackout_min_impact": "high",
        "exposure_cap_units": 5,
        "books": [
            {"id": "flat_x10", "mode": "flat", "leverage": 10, "margin_budget_per_slot": 1000},
        ],
    }
    config.update(overrides)
    return config


@pytest.fixture
def db(tmp_path):
    with closing(connect(tmp_path / "book.db")) as connection:
        fx_forward.settle_signals(connection, at_utc(DAY1))
        yield connection


def record_close(connection, instrument: str, day: date, close: float, venue: str = "ecb") -> None:
    candle = Candle(instrument, venue, "1d", f"{day.isoformat()}T00:00:00+00:00",
                    None, None, None, close, None)
    record_observations(connection, [candle], observed_at=at_utc(day).isoformat())


def insert_signal(connection, instrument: str, label: str, day: date, position: int,
                  close: float = 1.0) -> None:
    with connection:
        connection.execute(
            """
            INSERT OR REPLACE INTO fx_signals
                (instrument, label, close_date, position, reference_close, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (instrument, label, day.isoformat(), position, close, at_utc(day).isoformat()),
        )


def insert_vol_forecast(connection, instrument: str, day: date, variance: float,
                        close: float = 1.0, predictor: str = "ewma(0.97)") -> None:
    with connection:
        registry.initialize_registry(connection)
        connection.execute(
            """
            INSERT INTO continuous_predictions
                (predictor, instrument, horizon, target_type, predicted_value, reference_value,
                 mode, features_json, created_at, resolves_at)
            VALUES (?, ?, '5d', 'volatility', ?, ?, 'forward', ?, ?, ?)
            """,
            (
                predictor, instrument, variance, close,
                json.dumps({"last_close_date": day.isoformat()}),
                at_utc(day).isoformat(),
                (day + timedelta(days=7)).isoformat(),
            ),
        )


@pytest.mark.parametrize("missing_key", [
    "account_currency",
    "starting_equity",
    "stop_out_fraction",
    "assumed_half_spread_bps",
    "swap_bps_per_day",
    "quote_to_account_rate",
    "blackout_minutes_before",
    "blackout_minutes_after",
    "blackout_min_impact",
    "exposure_cap_units",
    "books",
])
def test_config_validation_rejects_missing_top_level_key(missing_key):
    cfg = make_config()
    del cfg[missing_key]
    with pytest.raises(ValueError, match=missing_key):
        fx_book.validate_config(cfg)


@pytest.mark.parametrize("mode,missing_key", [
    ("flat", "id"),
    ("flat", "mode"),
    ("flat", "leverage"),
    ("flat", "margin_budget_per_slot"),
    ("shared", "risk_fraction"),
    ("shared", "stop_vol_multiple"),
    ("shared", "target_vol_multiple"),
])
def test_config_validation_rejects_missing_book_key(mode, missing_key):
    book = (
        {"id": "b1", "mode": "flat", "leverage": 10, "margin_budget_per_slot": 1000}
        if mode == "flat"
        else {"id": "b1", "mode": "shared", "leverage": 50, "risk_fraction": 0.01,
              "stop_vol_multiple": 2.0, "target_vol_multiple": 4.0}
    )
    del book[missing_key]
    cfg = make_config(books=[book])
    with pytest.raises(ValueError, match=missing_key):
        fx_book.validate_config(cfg)


@pytest.mark.parametrize("missing_key", [
    "round_trip_cost_bps",
    "min_effective_days",
    "recent_days",
    "null_labels",
])
def test_config_validation_rejects_missing_gate_key(missing_key):
    gate = {
        "round_trip_cost_bps": 2.0,
        "min_effective_days": 10,
        "recent_days": 5,
        "null_labels": ["seeded_random(seed=0)"],
    }
    del gate[missing_key]
    cfg = make_config(gate=gate)
    with pytest.raises(ValueError, match=missing_key):
        fx_book.validate_config(cfg, require_gate=True)


def test_empty_eligible_opens_nothing_logs_blocked_and_writes_equity(db):
    record_close(db, "EUR-USD", DAY1, 1.10)
    insert_signal(db, "EUR-USD", LABEL, DAY1, 1, 1.10)
    cfg = make_config(books=[
        {"id": "flat_x10", "mode": "flat", "leverage": 10, "margin_budget_per_slot": 1000},
        {"id": "shared_x50", "mode": "shared", "leverage": 50, "risk_fraction": 0.01,
         "stop_vol_multiple": 2.0, "target_vol_multiple": 4.0},
    ])

    fx_book.run_cycle(db, cfg, at_utc(DAY1), [], instruments=["EUR-USD"], calendar_check=always_open)

    assert db.execute("SELECT COUNT(*) FROM fx_book_positions").fetchone()[0] == 0
    equity_rows = db.execute(
        "SELECT book_id, balance, equity, used_margin, margin_level FROM fx_book_equity ORDER BY book_id"
    ).fetchall()
    assert [tuple(r) for r in equity_rows] == [
        ("flat_x10", 10_000.0, 10_000.0, 0.0, None),
        ("shared_x50", 10_000.0, 10_000.0, 0.0, None),
    ]
    logs = db.execute("SELECT book_id, action, reason FROM fx_book_log ORDER BY book_id").fetchall()
    assert len(logs) == 2
    assert all(action == "blocked" and "eligible" in reason for _, action, reason in logs)


def test_flat_mode_opens_at_ask_hand_calculated_and_holds_on_repeat(db):
    close = 1.25
    half_bps = 2.0
    cfg = make_config(
        assumed_half_spread_bps={"EUR-USD": half_bps},
        books=[{"id": "flat_x10", "mode": "flat", "leverage": 10, "margin_budget_per_slot": 1000}],
    )
    record_close(db, "EUR-USD", DAY1, close)
    insert_signal(db, "EUR-USD", LABEL, DAY1, 1, close)

    fx_book.run_cycle(db, cfg, at_utc(DAY1), [LABEL], instruments=["EUR-USD"], calendar_check=always_open)

    # Notional target = 1000 * 10 = $10,000; 1 lot = 100,000 EUR = $125,000 -> 10,000 / 125,000 = 0.08 lots.
    expected_lots = 0.08
    assert expected_lots == lots_for_flat_margin(spec_from_registry("EUR-USD"), 1000, 10, close, close)
    expected_ask = close * (1 + half_bps / 10_000)
    expected_margin = expected_lots * 100_000 * close / 10

    pos = db.execute(
        "SELECT slot, side, lots, entry_price, margin, stop_price, target_price, closed FROM fx_book_positions"
    ).fetchall()
    assert len(pos) == 1
    slot, side, lots, entry_price, margin, stop_price, target_price, closed = pos[0]
    assert slot == f"{LABEL}|EUR-USD"
    assert side == "long"
    assert lots == pytest.approx(expected_lots)
    assert entry_price == pytest.approx(expected_ask)
    assert margin == pytest.approx(expected_margin)
    assert stop_price is None and target_price is None and closed == 0

    state = db.execute("SELECT account_currency, balance FROM fx_book_state WHERE book_id = 'flat_x10'").fetchone()
    assert tuple(state) == ("USD", 10_000.0)
    logs = db.execute("SELECT action, slot FROM fx_book_log").fetchall()
    assert [tuple(r) for r in logs] == [("open", f"{LABEL}|EUR-USD")]

    # Running again the same day holds and does not open a second position.
    fx_book.run_cycle(db, cfg, at_utc(DAY1, 19), [LABEL], instruments=["EUR-USD"], calendar_check=always_open)
    assert db.execute("SELECT COUNT(*) FROM fx_book_positions").fetchone()[0] == 1
    actions = [r[0] for r in db.execute("SELECT action FROM fx_book_log ORDER BY id")]
    assert actions == ["open", "hold"]


def test_shared_mode_sizes_from_volatility_forecast_and_refuses_when_missing(db):
    close = 1.0
    half_bps = 1.0
    cfg = make_config(
        assumed_half_spread_bps={"EUR-USD": half_bps},
        books=[{
            "id": "shared_x50", "mode": "shared", "leverage": 50,
            "risk_fraction": 0.01, "stop_vol_multiple": 2.0, "target_vol_multiple": 4.0,
        }],
    )
    record_close(db, "EUR-USD", DAY1, close)
    insert_signal(db, "EUR-USD", LABEL, DAY1, 1, close)

    # No volatility forecast stored yet -> refused.
    fx_book.run_cycle(db, cfg, at_utc(DAY1), [LABEL], instruments=["EUR-USD"], calendar_check=always_open)
    assert db.execute("SELECT COUNT(*) FROM fx_book_positions").fetchone()[0] == 0
    action, reason = db.execute("SELECT action, reason FROM fx_book_log").fetchone()
    assert action == "refused" and "volatility forecast" in reason

    # Store EWMA(0.97) variance = 0.0001 -> daily_vol = 0.01 * 1.0 = 0.01 -> stop_dist = 0.02, target_dist = 0.04.
    # Risk budget = 10,000 * 0.01 = $100; loss per lot = 0.02 * 100,000 * 1.0 = $2,000 -> 0.05 lots.
    variance = 0.0001
    insert_vol_forecast(db, "EUR-USD", DAY1, variance, close)
    fx_book.run_cycle(db, cfg, at_utc(DAY1, 19), [LABEL], instruments=["EUR-USD"], calendar_check=always_open)

    expected_stop_dist = 2.0 * sqrt(variance) * close
    expected_lots = lots_for_risk(spec_from_registry("EUR-USD"), 10_000.0, 0.01, expected_stop_dist, 1.0)
    assert expected_lots == 0.05
    expected_ask = close * (1 + half_bps / 10_000)

    lots, entry_price, stop_price, target_price = db.execute(
        "SELECT lots, entry_price, stop_price, target_price FROM fx_book_positions WHERE closed = 0"
    ).fetchone()
    assert lots == pytest.approx(expected_lots)
    assert entry_price == pytest.approx(expected_ask)
    assert stop_price == pytest.approx(expected_ask - expected_stop_dist)
    assert target_price == pytest.approx(expected_ask + 4.0 * sqrt(variance) * close)


def test_flip_long_to_flat_closes_at_bid_with_spread_and_writes_trade(db):
    half_bps = 10.0  # 0.1% half spread -> easy hand arithmetic
    cfg = make_config(
        assumed_half_spread_bps={"EUR-USD": half_bps},
        swap_bps_per_day={"EUR-USD": {"long": 0.0, "short": 0.0}},
        books=[{"id": "flat_x10", "mode": "flat", "leverage": 10, "margin_budget_per_slot": 1000}],
    )
    record_close(db, "EUR-USD", DAY1, 1.0)
    insert_signal(db, "EUR-USD", LABEL, DAY1, 1, 1.0)
    fx_book.run_cycle(db, cfg, at_utc(DAY1), [LABEL], instruments=["EUR-USD"], calendar_check=always_open)

    # Next day close rises to 1.02 and signal flips to flat.
    record_close(db, "EUR-USD", DAY2, 1.02)
    insert_signal(db, "EUR-USD", LABEL, DAY2, 0, 1.02)
    fx_book.run_cycle(db, cfg, at_utc(DAY2), [LABEL], instruments=["EUR-USD"], calendar_check=always_open)

    # 0.10 lots (10,000 EUR): entry ask = 1.001, exit bid = 1.02 * 0.999 = 1.01898.
    entry_ask = 1.0 * (1 + half_bps / 10_000)
    exit_bid = 1.02 * (1 - half_bps / 10_000)
    expected_pnl = (exit_bid - entry_ask) * 0.10 * 100_000

    assert db.execute("SELECT COUNT(*) FROM fx_book_positions WHERE closed = 0").fetchone()[0] == 0
    row = db.execute(
        "SELECT exit_price, exit_reason, gross_pnl, swap, net_pnl, assumed_half_spread_bps FROM fx_book_trades"
    ).fetchone()
    exit_price, reason, gross_pnl, swap, net_pnl, spread = row
    assert exit_price == pytest.approx(exit_bid)
    assert reason == "manual"
    assert swap == 0.0
    assert gross_pnl == pytest.approx(expected_pnl)
    assert net_pnl == pytest.approx(expected_pnl)
    assert spread == pytest.approx(half_bps)

    balance = db.execute("SELECT balance FROM fx_book_state WHERE book_id = 'flat_x10'").fetchone()[0]
    assert balance == pytest.approx(10_000.0 + expected_pnl)


def test_gap_hits_stop_at_real_quote_and_100x_book_stops_out(db):
    half_bps = 0.0
    cfg = make_config(
        starting_equity=1000.0,
        stop_out_fraction=0.5,
        assumed_half_spread_bps={"EUR-USD": half_bps},
        swap_bps_per_day={"EUR-USD": {"long": 0.0, "short": 0.0}},
        books=[
            {"id": "shared_stop", "mode": "shared", "leverage": 50,
             "risk_fraction": 0.05, "stop_vol_multiple": 1.0, "target_vol_multiple": 2.0},
            {"id": "flat_x100", "mode": "flat", "leverage": 100, "margin_budget_per_slot": 1000},
        ],
    )
    record_close(db, "EUR-USD", DAY1, 1.0)
    insert_signal(db, "EUR-USD", LABEL, DAY1, 1, 1.0)
    # daily_vol = 0.01 -> stop_price = 0.99; lots_for_risk = 50 / 1000 = 0.05 lots.
    # flat_x100: margin = 1000, leverage = 100 -> 1.0 lot ($100,000 notional).
    insert_vol_forecast(db, "EUR-USD", DAY1, 0.0001, 1.0)
    fx_book.run_cycle(db, cfg, at_utc(DAY1), [LABEL], instruments=["EUR-USD"], calendar_check=always_open)

    # Gap down to 0.985 (past 0.99 stop, and loss for 100x 1.0 lot = -$1,500 -> equity = -$500 <= 50% of $1,000).
    record_close(db, "EUR-USD", DAY2, 0.985)
    fx_book.run_cycle(db, cfg, at_utc(DAY2), [LABEL], instruments=["EUR-USD"], calendar_check=always_open)

    trades = {
        row[0]: row[1:]
        for row in db.execute(
            "SELECT book_id, exit_price, exit_reason, net_pnl FROM fx_book_trades"
        ).fetchall()
    }
    assert set(trades) == {"shared_stop", "flat_x100"}
    # Stop filled at real quote 0.985 (worse than 0.99 stop), not 0.99.
    assert trades["shared_stop"][0] == pytest.approx(0.985)
    assert trades["shared_stop"][1] == "stop"
    assert trades["shared_stop"][2] == pytest.approx((0.985 - 1.0) * 0.05 * 100_000)

    # 100x book stopped out at 0.985.
    assert trades["flat_x100"][0] == pytest.approx(0.985)
    assert trades["flat_x100"][1] == "stop_out"
    assert trades["flat_x100"][2] == pytest.approx((0.985 - 1.0) * 1.0 * 100_000)

    # Neither book re-opened on the same cycle after exiting.
    assert db.execute("SELECT COUNT(*) FROM fx_book_positions WHERE closed = 0").fetchone()[0] == 0


def test_swap_accrues_over_weekday_rollovers_and_missing_rate_blocks_open_only(db):
    cfg = make_config(
        assumed_half_spread_bps={"EUR-USD": 0.0, "GBP-USD": 0.0},
        swap_bps_per_day={"EUR-USD": {"long": 2.0, "short": -1.0}},  # GBP-USD missing
        books=[{"id": "flat_x10", "mode": "flat", "leverage": 10, "margin_budget_per_slot": 1000}],
    )
    record_close(db, "EUR-USD", DAY1, 1.0)
    record_close(db, "GBP-USD", DAY1, 1.25)
    insert_signal(db, "EUR-USD", LABEL, DAY1, 1, 1.0)
    insert_signal(db, "GBP-USD", LABEL, DAY1, 1, 1.25)

    # Monday 18:00 UTC (13:00 NY, before Monday 17:00 NY = 22:00 UTC rollover).
    fx_book.run_cycle(
        db, cfg, at_utc(DAY1, 18), [LABEL],
        instruments=["EUR-USD", "GBP-USD"], calendar_check=always_open,
    )
    # EUR-USD opened (0.10 lots = $10,000 notional); GBP-USD refused for missing swap rate.
    open_instruments = [r[0] for r in db.execute("SELECT instrument FROM fx_book_positions WHERE closed = 0")]
    assert open_instruments == ["EUR-USD"]
    gbp_log = db.execute(
        "SELECT action, reason FROM fx_book_log WHERE slot = ?", (f"{LABEL}|GBP-USD",)
    ).fetchone()
    assert gbp_log[0] == "refused" and "swap" in gbp_log[1]

    # Advance to Wednesday 23:00 UTC (18:00 NY): Monday (1), Tuesday (1), Wednesday (3) = 5 swap days.
    record_close(db, "EUR-USD", DAY3, 1.0)
    record_close(db, "GBP-USD", DAY3, 1.25)
    fx_book.run_cycle(
        db, cfg, at_utc(DAY3, 23), [LABEL],
        instruments=["EUR-USD", "GBP-USD"], calendar_check=always_open,
    )
    expected_swap = 0.10 * 100_000 * 1.0 * 2.0 * 5 / 10_000  # $10.00
    accrued_swap, charged_through = db.execute(
        "SELECT accrued_swap, swap_charged_through FROM fx_book_positions WHERE instrument = 'EUR-USD'"
    ).fetchone()
    assert accrued_swap == pytest.approx(expected_swap)
    assert datetime.fromisoformat(charged_through) == datetime(2026, 1, 7, 22, tzinfo=UTC)

    # Removing EUR-USD swap rate later does NOT close the held position or break the cycle.
    cfg_no_swap = make_config(
        assumed_half_spread_bps={"EUR-USD": 0.0},
        swap_bps_per_day={},
        books=cfg["books"],
    )
    fx_book.run_cycle(
        db, cfg_no_swap, at_utc(DAY4, 23), [LABEL],
        instruments=["EUR-USD"], calendar_check=always_open,
    )
    assert db.execute("SELECT COUNT(*) FROM fx_book_positions WHERE closed = 0").fetchone()[0] == 1
    day4_logs = db.execute(
        "SELECT action, reason FROM fx_book_log WHERE as_of = ? ORDER BY id",
        (at_utc(DAY4, 23).isoformat(),),
    ).fetchall()
    assert any(action == "refused" and "swap not charged" in reason for action, reason in day4_logs)
    assert any(action == "hold" for action, _ in day4_logs)


def test_week_long_hold_accrues_seven_swap_days_with_wednesday_triple_swap(db):
    cfg = make_config(
        assumed_half_spread_bps={"EUR-USD": 0.0},
        swap_bps_per_day={"EUR-USD": {"long": 2.0, "short": -1.0}},
        books=[{"id": "flat_x10", "mode": "flat", "leverage": 10, "margin_budget_per_slot": 1000}],
    )
    record_close(db, "EUR-USD", DAY1, 1.0)
    insert_signal(db, "EUR-USD", LABEL, DAY1, 1, 1.0)
    fx_book.run_cycle(
        db, cfg, at_utc(DAY1, 18), [LABEL],
        instruments=["EUR-USD"], calendar_check=always_open,
    )

    next_monday = date(2026, 1, 12)
    record_close(db, "EUR-USD", next_monday, 1.0)
    insert_signal(db, "EUR-USD", LABEL, next_monday, 1, 1.0)
    fx_book.run_cycle(
        db, cfg, at_utc(next_monday, 18), [LABEL],
        instruments=["EUR-USD"], calendar_check=always_open,
    )

    accrued_swap = db.execute(
        "SELECT accrued_swap FROM fx_book_positions WHERE instrument = 'EUR-USD' AND closed = 0"
    ).fetchone()[0]
    assert accrued_swap == pytest.approx(14.0)


def test_blackout_exposure_cap_and_gold_unknown_spec(db):
    now = at_utc(DAY1, 18)
    # 1. News blackout on EUR-USD (high impact EUR event 10 minutes after now).
    fx_calendar.record_events(db, [{
        "event_id": "ecb-rate",
        "currency": "EUR",
        "title": "ECB Rate Decision",
        "impact": "high",
        "scheduled_at": (now + timedelta(minutes=10)).isoformat(),
        "forecast": None,
        "previous": None,
    }], now)
    for inst, px in (("EUR-USD", 1.10), ("USD-JPY", 150.0), ("USD-CAD", 1.35), ("XAU-USD", 2500.0)):
        record_close(db, inst, DAY1, px)
        insert_signal(db, inst, LABEL, DAY1, 1, px)

    cfg = make_config(
        exposure_cap_units=1,
        books=[{"id": "flat_x10", "mode": "flat", "leverage": 10, "margin_budget_per_slot": 1000}],
    )
    fx_book.run_cycle(
        db, cfg, now, [LABEL],
        instruments=["EUR-USD", "USD-JPY", "USD-CAD", "XAU-USD"],
        calendar_check=always_open,
    )

    logs = {
        slot: (action, reason)
        for slot, action, reason in db.execute("SELECT slot, action, reason FROM fx_book_log")
    }
    assert logs[f"{LABEL}|EUR-USD"][0] == "blocked"
    assert "blackout" in logs[f"{LABEL}|EUR-USD"][1]

    # USD-JPY long (+1 USD, -1 JPY) opens cleanly using inverse_close conversion.
    assert logs[f"{LABEL}|USD-JPY"][0] == "open"

    # USD-CAD long would make USD exposure +2 > cap 1 -> blocked.
    assert logs[f"{LABEL}|USD-CAD"][0] == "blocked"
    assert "USD" in logs[f"{LABEL}|USD-CAD"][1]

    # Gold fails with unknown venue spec.
    assert logs[f"{LABEL}|XAU-USD"][0] == "refused"
    assert "venue spec is unknown" in logs[f"{LABEL}|XAU-USD"][1]

    open_inst = [r[0] for r in db.execute("SELECT instrument FROM fx_book_positions WHERE closed = 0")]
    assert open_inst == ["USD-JPY"]


def test_account_reproducible_from_tables(db):
    cfg = make_config(
        assumed_half_spread_bps={"EUR-USD": 1.0, "USD-JPY": 1.0},
        books=[{"id": "flat_x10", "mode": "flat", "leverage": 10, "margin_budget_per_slot": 1000}],
    )
    record_close(db, "EUR-USD", DAY1, 1.10)
    record_close(db, "USD-JPY", DAY1, 150.0)
    insert_signal(db, "EUR-USD", LABEL, DAY1, 1, 1.10)
    insert_signal(db, "USD-JPY", LABEL, DAY1, -1, 150.0)

    fx_book.run_cycle(
        db, cfg, at_utc(DAY1, 18), [LABEL],
        instruments=["EUR-USD", "USD-JPY"], calendar_check=always_open,
    )
    # Advance to DAY2 with moved prices and swap rollover.
    record_close(db, "EUR-USD", DAY2, 1.11)
    record_close(db, "USD-JPY", DAY2, 148.0)
    summaries = fx_book.run_cycle(
        db, cfg, at_utc(DAY2, 23), [LABEL],
        instruments=["EUR-USD", "USD-JPY"], calendar_check=always_open,
    )

    reloaded = fx_book.load_account(db, "flat_x10", cfg)
    quotes = {
        "EUR-USD": (1.11 * (1 - 1 / 10_000), 1.11 * (1 + 1 / 10_000), 1.0),
        "USD-JPY": (148.0 * (1 - 1 / 10_000), 148.0 * (1 + 1 / 10_000), 1.0 / 148.0),
    }
    assert reloaded.balance == pytest.approx(summaries["flat_x10"]["balance"])
    assert reloaded.equity(quotes) == pytest.approx(summaries["flat_x10"]["equity"])
    assert reloaded.used_margin() == pytest.approx(summaries["flat_x10"]["used_margin"])
    assert reloaded.margin_level(quotes) == pytest.approx(summaries["flat_x10"]["margin_level"])


def test_two_books_run_independently_and_append_only_tables_stay_immutable(db):
    cfg = make_config(
        assumed_half_spread_bps={"EUR-USD": 1.0},
        books=[
            {"id": "flat_x10", "mode": "flat", "leverage": 10, "margin_budget_per_slot": 1000},
            {"id": "flat_x50", "mode": "flat", "leverage": 50, "margin_budget_per_slot": 1000},
        ],
    )
    record_close(db, "EUR-USD", DAY1, 1.0)
    insert_signal(db, "EUR-USD", LABEL, DAY1, 1, 1.0)
    fx_book.run_cycle(db, cfg, at_utc(DAY1), [LABEL], instruments=["EUR-USD"], calendar_check=always_open)

    def snapshot(table: str) -> list[tuple]:
        return [tuple(r) for r in db.execute(f"SELECT * FROM {table} ORDER BY id")]

    lots_by_book = dict(db.execute("SELECT book_id, lots FROM fx_book_positions WHERE closed = 0").fetchall())
    assert lots_by_book == {"flat_x10": pytest.approx(0.10), "flat_x50": pytest.approx(0.50)}

    eq1, log1, tr1 = snapshot("fx_book_equity"), snapshot("fx_book_log"), snapshot("fx_book_trades")
    assert len(eq1) == 2 and len(log1) == 2 and len(tr1) == 0

    # Cycle 2: close both via flat signal.
    record_close(db, "EUR-USD", DAY2, 1.01)
    insert_signal(db, "EUR-USD", LABEL, DAY2, 0, 1.01)
    fx_book.run_cycle(db, cfg, at_utc(DAY2), [LABEL], instruments=["EUR-USD"], calendar_check=always_open)

    eq2, log2, tr2 = snapshot("fx_book_equity"), snapshot("fx_book_log"), snapshot("fx_book_trades")
    assert eq2[:len(eq1)] == eq1 and len(eq2) == 4
    assert log2[:len(log1)] == log1 and len(log2) == 4
    assert len(tr2) == 2

    balances = dict(db.execute("SELECT book_id, balance FROM fx_book_state").fetchall())
    assert balances["flat_x50"] > balances["flat_x10"] > 10_000.0

    # Cycle 3: hold flat -> trades/equity/log only append, never alter existing rows.
    record_close(db, "EUR-USD", DAY3, 1.02)
    fx_book.run_cycle(db, cfg, at_utc(DAY3), [LABEL], instruments=["EUR-USD"], calendar_check=always_open)
    assert snapshot("fx_book_equity")[:len(eq2)] == eq2
    assert snapshot("fx_book_log")[:len(log2)] == log2
    assert snapshot("fx_book_trades") == tr2


def test_stale_missing_unconvertible_calendar_closed_and_below_min_lot(db):
    record_close(db, "EUR-USD", date(2026, 1, 10), 1.10)
    record_close(db, "GBP-USD", date(2026, 1, 1), 1.25)  # 9 days older -> stale
    record_close(db, "EUR-GBP", date(2026, 1, 10), 0.85)  # missing quote_to_account_rate
    for inst in ("EUR-USD", "GBP-USD", "EUR-GBP", "USD-CAD"):
        insert_signal(db, inst, LABEL, date(2026, 1, 10), 1, 1.0)

    # Calendar closed blocks EUR-USD; GBP-USD stale; EUR-GBP unconvertible; USD-CAD missing close.
    cfg = make_config(
        books=[{"id": "tiny", "mode": "flat", "leverage": 1, "margin_budget_per_slot": 10}],
    )
    fx_book.run_cycle(
        db, cfg, at_utc(date(2026, 1, 10)), [LABEL],
        instruments=["EUR-USD", "GBP-USD", "EUR-GBP", "USD-CAD"],
        calendar_check=always_closed,
    )
    logs = dict(db.execute("SELECT slot, action || ':' || reason FROM fx_book_log").fetchall())
    assert logs[f"{LABEL}|EUR-USD"].startswith("blocked:") and "calendar" in logs[f"{LABEL}|EUR-USD"]
    assert logs[f"{LABEL}|GBP-USD"].startswith("refused:") and "stale" in logs[f"{LABEL}|GBP-USD"]
    assert logs[f"{LABEL}|EUR-GBP"].startswith("refused:")
    assert logs[f"{LABEL}|USD-CAD"].startswith("refused:") and "missing daily close" in logs[f"{LABEL}|USD-CAD"]

    # With calendar open, $10 budget at 1x leverage < 0.01 lot ($1,100) -> below minimum lot.
    fx_book.run_cycle(
        db, cfg, at_utc(date(2026, 1, 10), 19), [LABEL],
        instruments=["EUR-USD"], calendar_check=always_open,
    )
    action, reason = db.execute(
        "SELECT action, reason FROM fx_book_log ORDER BY id DESC LIMIT 1"
    ).fetchone()
    assert (action, reason) == ("refused", "below minimum lot")


def test_report_includes_metrics_and_assumed_spread_note(db):
    cfg = make_config()
    record_close(db, "EUR-USD", DAY1, 1.10)
    insert_signal(db, "EUR-USD", LABEL, DAY1, 1, 1.10)
    fx_book.run_cycle(db, cfg, at_utc(DAY1), [LABEL], instruments=["EUR-USD"], calendar_check=always_open)

    text = fx_book.report(db, "flat_x10")
    assert "Book: flat_x10" in text
    assert "Balance:" in text and "Equity:" in text and "Margin level:" in text
    assert "Open positions: 1" in text
    assert "Closed trades: 0" in text
    assert "Total net PnL:" in text
    assert "open=1" in text
    assert "assumed half-spread" in text and "daily mid prices" in text


def test_cli_missing_config_key_exits_nonzero_and_happy_path_prints_report(tmp_path):
    bad_cfg = make_config()
    del bad_cfg["exposure_cap_units"]
    bad_path = tmp_path / "bad.json"
    bad_path.write_text(json.dumps(bad_cfg), encoding="utf-8")

    bad_run = subprocess.run(
        [sys.executable, "-m", "andy_trader.fx_book", "--config", str(bad_path),
         "--db", str(tmp_path / "cli.db")],
        capture_output=True, text=True,
    )
    assert bad_run.returncode != 0
    assert "exposure_cap_units" in bad_run.stderr

    good_cfg = make_config(
        instruments=["EUR-USD"],
        gate={
            "round_trip_cost_bps": 2.0,
            "min_effective_days": 10,
            "recent_days": 5,
            "null_labels": ["seeded_random(seed=0)"],
        },
    )
    good_path = tmp_path / "good.json"
    good_path.write_text(json.dumps(good_cfg), encoding="utf-8")
    good_run = subprocess.run(
        [sys.executable, "-m", "andy_trader.fx_book", "--config", str(good_path),
         "--db", str(tmp_path / "cli.db"), "--report"],
        capture_output=True, text=True, check=True,
    )
    assert "flat_x10:" in good_run.stdout
    assert "assumed spread" in good_run.stdout
    assert "assumed half-spread" in good_run.stdout
    assert "blocked=1" in good_run.stdout


def test_stale_open_position_does_not_block_healthy_exits_slots_or_equity(db):
    cfg = make_config(
        assumed_half_spread_bps={"EUR-USD": 0.0, "GBP-USD": 0.0, "USD-JPY": 0.0},
        swap_bps_per_day={
            "EUR-USD": {"long": 0.0, "short": 0.0},
            "GBP-USD": {"long": 0.0, "short": 0.0},
            "USD-JPY": {"long": 0.0, "short": 0.0},
        },
        books=[{
            "id": "shared_x50", "mode": "shared", "leverage": 50,
            "risk_fraction": 0.01, "stop_vol_multiple": 1.0, "target_vol_multiple": 2.0,
        }],
    )
    day_open = date(2026, 1, 5)
    day_later = date(2026, 1, 15)  # 10 calendar days later -> GBP-USD becomes stale (> 5 days)
    for inst, close in (("EUR-USD", 1.0), ("GBP-USD", 1.25)):
        record_close(db, inst, day_open, close)
        insert_signal(db, inst, LABEL, day_open, 1, close)
        insert_vol_forecast(db, inst, day_open, 0.0001, close)

    fx_book.run_cycle(
        db, cfg, at_utc(day_open), [LABEL],
        instruments=["EUR-USD", "GBP-USD"], calendar_check=always_open,
    )
    assert db.execute("SELECT COUNT(*) FROM fx_book_positions WHERE closed = 0").fetchone()[0] == 2

    # Advance EUR-USD (hits 0.99 stop at 0.985) and USD-JPY (healthy new open), leaving GBP-USD stale.
    record_close(db, "EUR-USD", day_later, 0.985)
    record_close(db, "USD-JPY", day_later, 150.0)
    insert_signal(db, "USD-JPY", LABEL, day_later, 1, 150.0)
    insert_vol_forecast(db, "USD-JPY", day_later, 0.0001, 150.0)

    summaries = fx_book.run_cycle(
        db, cfg, at_utc(day_later), [LABEL],
        instruments=["EUR-USD", "GBP-USD", "USD-JPY"], calendar_check=always_open,
    )
    summary = summaries["shared_x50"]
    assert summary["equity"] is not None

    # EUR-USD stopped out at real quote; GBP-USD stayed open; USD-JPY opened cleanly.
    trades = db.execute("SELECT instrument, exit_price, exit_reason FROM fx_book_trades").fetchall()
    assert [tuple(r) for r in trades] == [("EUR-USD", pytest.approx(0.985), "stop")]
    open_instruments = sorted(
        r[0] for r in db.execute("SELECT instrument FROM fx_book_positions WHERE closed = 0")
    )
    assert open_instruments == ["GBP-USD", "USD-JPY"]

    # Equity row was written for the cycle, and GBP-USD logged refused once.
    equity_rows = db.execute("SELECT equity FROM fx_book_equity ORDER BY id").fetchall()
    assert len(equity_rows) == 2
    assert equity_rows[-1][0] == pytest.approx(summary["equity"])
    gbp_logs = db.execute(
        "SELECT action, reason FROM fx_book_log WHERE as_of = ? AND slot = ?",
        (at_utc(day_later).isoformat(), f"{LABEL}|GBP-USD"),
    ).fetchall()
    assert len(gbp_logs) == 1
    assert gbp_logs[0][0] == "refused" and "stale" in gbp_logs[0][1]


def test_open_position_outside_eligible_logs_hold(db):
    cfg = make_config(
        assumed_half_spread_bps={"EUR-USD": 0.0},
        swap_bps_per_day={"EUR-USD": {"long": 0.0, "short": 0.0}},
    )
    record_close(db, "EUR-USD", DAY1, 1.10)
    insert_signal(db, "EUR-USD", LABEL, DAY1, 1, 1.10)
    fx_book.run_cycle(db, cfg, at_utc(DAY1), [LABEL], instruments=["EUR-USD"], calendar_check=always_open)

    # Next cycle with empty eligible list logs both blocked (no eligible label) and hold for the open slot.
    record_close(db, "EUR-USD", DAY2, 1.11)
    fx_book.run_cycle(db, cfg, at_utc(DAY2), [], instruments=["EUR-USD"], calendar_check=always_open)

    day2_logs = [
        (slot, action, reason)
        for slot, action, reason in db.execute(
            "SELECT slot, action, reason FROM fx_book_log WHERE as_of = ? ORDER BY id",
            (at_utc(DAY2).isoformat(),),
        )
    ]
    assert ("", "blocked", "no eligible label") in day2_logs
    assert (f"{LABEL}|EUR-USD", "hold", "label not eligible") in day2_logs


def make_demo_config(tmp_path, **overrides) -> dict:
    config = make_config(
        venue="mt5_demo",
        assumed_half_spread_bps={"EUR-USD": 0.0},
        swap_bps_per_day={"EUR-USD": {"long": 0.0, "short": 0.0}},
        books=[{"id": "flat_x10", "mode": "flat", "leverage": 10, "margin_budget_per_slot": 1000}],
        kill_switch_path=str(tmp_path / "kill.switch"),
        max_lots_per_order=1.0,
        max_leverage=30.0,
        max_orders_per_hour=5,
        max_price_drift_bps=10.0,
        expiry_seconds=300,
        gate={
            "round_trip_cost_bps": 2.0,
            "min_effective_days": 20,
            "recent_days": 5,
            "null_labels": ["seeded_random(seed=0)"],
        },
    )
    config.update(overrides)
    return config


@pytest.mark.parametrize(
    "open_at,closed_at,reopen_at",
    [
        (
            datetime(2026, 12, 18, 18, 0, tzinfo=UTC),
            datetime(2026, 12, 18, 22, 10, tzinfo=UTC),
            datetime(2026, 12, 20, 22, 10, tzinfo=UTC),
        ),
        (
            datetime(2026, 12, 24, 18, 0, tzinfo=UTC),
            datetime(2026, 12, 24, 22, 10, tzinfo=UTC),
            datetime(2026, 12, 27, 22, 10, tzinfo=UTC),
        ),
    ],
    ids=["weekend", "christmas"],
)
def test_mt5_demo_defers_signal_exit_until_market_reopens(
    db, tmp_path, monkeypatch, open_at, closed_at, reopen_at,
):
    monkeypatch.setenv("FX_PRICE_VENUE", "mt5_demo")
    cfg = make_demo_config(tmp_path)
    record_close(db, "EUR-USD", open_at.date(), 1.0, venue="mt5_demo")
    insert_signal(db, "EUR-USD", LABEL, open_at.date(), 1, 1.0)

    fx_book.run_cycle(db, cfg, open_at, [LABEL], instruments=["EUR-USD"])
    assert [tuple(r) for r in db.execute(
        "SELECT side, lots FROM fx_book_positions WHERE closed = 0"
    )] == [("long", pytest.approx(0.10))]

    insert_signal(db, "EUR-USD", LABEL, open_at.date(), 0, 1.0)
    fx_book.run_cycle(db, cfg, closed_at, [LABEL], instruments=["EUR-USD"])

    assert db.execute("SELECT COUNT(*) FROM fx_book_positions WHERE closed = 0").fetchone()[0] == 1
    assert db.execute("SELECT COUNT(*) FROM fx_book_trades").fetchone()[0] == 0
    closed_log = db.execute(
        "SELECT action, reason FROM fx_book_log WHERE as_of = ? AND slot = ?",
        (closed_at.isoformat(), f"{LABEL}|EUR-USD"),
    ).fetchone()
    assert tuple(closed_log) == ("hold", "market calendar closed")

    fx_book.run_cycle(db, cfg, reopen_at, [LABEL], instruments=["EUR-USD"])
    assert db.execute("SELECT COUNT(*) FROM fx_book_positions WHERE closed = 0").fetchone()[0] == 0
    trades = db.execute(
        "SELECT side, lots, exit_time, exit_reason FROM fx_book_trades"
    ).fetchall()
    assert [tuple(r) for r in trades] == [
        ("long", pytest.approx(0.10), reopen_at.isoformat(), "manual"),
    ]

    assert fx_orders.create_intents(db, "flat_x10", reopen_at, expiry_seconds=cfg["expiry_seconds"]) == 1
    intents = db.execute(
        "SELECT action, instrument, side, lots, created_at FROM fx_order_intents"
    ).fetchall()
    assert [tuple(r) for r in intents] == [
        ("close", "EUR-USD", "long", pytest.approx(0.10), reopen_at.isoformat()),
    ]
    assert fx_orders.run_dry_run(db, cfg, reopen_at) == {"would_send": 1, "rejected": 0}

    later = reopen_at + timedelta(hours=1)
    fx_book.run_cycle(db, cfg, later, [LABEL], instruments=["EUR-USD"])
    assert fx_orders.create_intents(db, "flat_x10", later, expiry_seconds=cfg["expiry_seconds"]) == 0
    assert fx_orders.run_dry_run(db, cfg, later) == {"would_send": 0, "rejected": 0}
    assert db.execute("SELECT COUNT(*) FROM fx_book_trades").fetchone()[0] == 1
    assert db.execute("SELECT COUNT(*) FROM fx_order_intents").fetchone()[0] == 1
    assert db.execute("SELECT COUNT(*) FROM fx_order_decisions").fetchone()[0] == 1


@pytest.mark.parametrize("reopen_signal", [1, -1], ids=["reverted_to_long", "stays_short"])
def test_mt5_demo_defers_reversal_while_closed_and_reevaluates_on_reopen(
    db, tmp_path, monkeypatch, reopen_signal,
):
    monkeypatch.setenv("FX_PRICE_VENUE", "mt5_demo")
    cfg = make_demo_config(tmp_path)
    open_at = datetime(2026, 12, 18, 18, 0, tzinfo=UTC)
    closed_at = datetime(2026, 12, 18, 22, 10, tzinfo=UTC)
    reopen_at = datetime(2026, 12, 20, 22, 10, tzinfo=UTC)

    record_close(db, "EUR-USD", open_at.date(), 1.0, venue="mt5_demo")
    insert_signal(db, "EUR-USD", LABEL, open_at.date(), 1, 1.0)
    fx_book.run_cycle(db, cfg, open_at, [LABEL], instruments=["EUR-USD"])

    insert_signal(db, "EUR-USD", LABEL, open_at.date(), -1, 1.0)
    fx_book.run_cycle(db, cfg, closed_at, [LABEL], instruments=["EUR-USD"])
    assert [tuple(r) for r in db.execute(
        "SELECT side, lots FROM fx_book_positions WHERE closed = 0"
    )] == [("long", pytest.approx(0.10))]
    assert db.execute("SELECT COUNT(*) FROM fx_book_trades").fetchone()[0] == 0

    insert_signal(db, "EUR-USD", LABEL, open_at.date(), reopen_signal, 1.0)
    fx_book.run_cycle(db, cfg, reopen_at, [LABEL], instruments=["EUR-USD"])
    if reopen_signal == 1:
        assert [tuple(r) for r in db.execute(
            "SELECT side, lots FROM fx_book_positions WHERE closed = 0"
        )] == [("long", pytest.approx(0.10))]
        assert db.execute("SELECT COUNT(*) FROM fx_book_trades").fetchone()[0] == 0
    else:
        assert [tuple(r) for r in db.execute(
            "SELECT side, lots FROM fx_book_positions WHERE closed = 0"
        )] == [("short", pytest.approx(0.10))]
        assert db.execute("SELECT COUNT(*) FROM fx_book_trades").fetchone()[0] == 1


def test_non_demo_book_and_demo_protective_exits_unchanged_while_market_closed(
    db, tmp_path, monkeypatch,
):
    open_at = datetime(2026, 12, 18, 18, 0, tzinfo=UTC)
    closed_at = datetime(2026, 12, 18, 22, 10, tzinfo=UTC)

    # Non-demo book still closes immediately on flat signal when market is closed.
    non_demo_cfg = make_config(
        assumed_half_spread_bps={"EUR-USD": 0.0},
        swap_bps_per_day={"EUR-USD": {"long": 0.0, "short": 0.0}},
    )
    record_close(db, "EUR-USD", open_at.date(), 1.0)
    insert_signal(db, "EUR-USD", LABEL, open_at.date(), 1, 1.0)
    fx_book.run_cycle(db, non_demo_cfg, open_at, [LABEL], instruments=["EUR-USD"])
    insert_signal(db, "EUR-USD", LABEL, open_at.date(), 0, 1.0)
    fx_book.run_cycle(db, non_demo_cfg, closed_at, [LABEL], instruments=["EUR-USD"])
    assert db.execute(
        "SELECT COUNT(*) FROM fx_book_positions WHERE book_id = 'flat_x10' AND closed = 0"
    ).fetchone()[0] == 0
    assert db.execute(
        "SELECT COUNT(*) FROM fx_book_trades WHERE book_id = 'flat_x10'"
    ).fetchone()[0] == 1

    # MT5 demo stop and stop-out exits still run even when market is closed.
    monkeypatch.setenv("FX_PRICE_VENUE", "mt5_demo")
    demo_cfg = make_demo_config(
        tmp_path,
        starting_equity=1000.0,
        books=[
            {"id": "demo_stop", "mode": "shared", "leverage": 50,
             "risk_fraction": 0.05, "stop_vol_multiple": 1.0, "target_vol_multiple": 2.0},
            {"id": "demo_x100", "mode": "flat", "leverage": 100, "margin_budget_per_slot": 1000},
        ],
    )
    record_close(db, "EUR-USD", open_at.date(), 1.0, venue="mt5_demo")
    insert_signal(db, "EUR-USD", LABEL, open_at.date(), 1, 1.0)
    insert_vol_forecast(db, "EUR-USD", open_at.date(), 0.0001, 1.0)
    fx_book.run_cycle(db, demo_cfg, open_at, [LABEL], instruments=["EUR-USD"])

    record_close(db, "EUR-USD", date(2026, 12, 19), 0.985, venue="mt5_demo")
    fx_book.run_cycle(db, demo_cfg, closed_at, [LABEL], instruments=["EUR-USD"])
    reasons = dict(db.execute(
        "SELECT book_id, exit_reason FROM fx_book_trades WHERE book_id IN ('demo_stop', 'demo_x100')"
    ).fetchall())
    assert reasons == {"demo_stop": "stop", "demo_x100": "stop_out"}
