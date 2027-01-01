from contextlib import closing
from datetime import UTC, datetime, timedelta
from math import fsum, sqrt
import sqlite3
from statistics import pstdev
from types import SimpleNamespace

import pytest

from andy_trader import fx_calendar, fx_learner, fx_orders, fx_strategies, mt5_collector, mt5_demo_sender, opus_trader
from andy_trader.store import Candle, connect, record_observations


NOW = datetime(2026, 6, 3, 12, tzinfo=UTC)
HOUR = timedelta(hours=1)
OFFSET = 2
EUR = "EUR-USD"
GBP = "GBP-USD"
XAU = "XAU-USD"
VENUE = "mt5_demo"
MAGIC = 721


class DemoTerminal:
    ACCOUNT_TRADE_MODE_DEMO = 0
    POSITION_TYPE_BUY = ORDER_TYPE_BUY = 0
    POSITION_TYPE_SELL = ORDER_TYPE_SELL = 1
    DEAL_ENTRY_IN = 0
    DEAL_ENTRY_OUT = 1
    DEAL_ENTRY_OUT_BY = 3

    def __init__(self):
        self.account = SimpleNamespace(trade_mode=0, leverage=200, balance=50_100, equity=50_000, currency="USD")
        self.positions = ()
        self.history = {}
        self.shutdowns = 0

    def initialize(self, *, timeout):
        return True

    def terminal_info(self):
        return SimpleNamespace(connected=True)

    def shutdown(self):
        self.shutdowns += 1

    def account_info(self):
        return self.account

    def positions_get(self):
        return self.positions

    def history_deals_get(self, *, position):
        return self.history.get(position, ())

    def last_error(self):
        return (-1, "terminal data unavailable")


@pytest.fixture
def broker(monkeypatch, mt5_processes):
    terminal = DemoTerminal()
    monkeypatch.setattr(mt5_collector, "_mt5", lambda: terminal)
    monkeypatch.setenv("FX_PRICE_VENUE", VENUE)
    return terminal


@pytest.fixture
def db(tmp_path):
    with closing(connect(tmp_path / "learner.db")) as connection:
        fx_orders.init_tables(connection)
        mt5_demo_sender.init_tables(connection)
        fx_learner.init_tables(connection)
        yield connection


@pytest.fixture
def config():
    return {
        "instruments": [EUR], "venue": VENUE, "magic": MAGIC,
        "symbol_map": {EUR: "EURUSD", GBP: "GBPUSD"},
        "account_currency": "USD", "quote_to_account_rate": {EUR: 1, GBP: 1},
        "max_lots_per_order": 0.12, "max_leverage": 50, "exposure_cap_units": 2,
        "learner": {
            "bars": 300, "half_life_bars": 24, "trade_weight": 3,
            "risk_fraction": 0.005, "stop_vol_multiple": 2,
            "target_vol_multiple": 4, "expiry_seconds": 1800,
        },
    }


def candle(instrument, at, price, *, spread=1, venue=VENUE, degraded=False):
    return Candle(instrument, venue, "1h", at.isoformat(), price, price, price,
                  price, 100, spread_bps=spread, degraded=degraded)


def seed_spec(db, instrument=EUR, *, venue=VENUE, contract_size=100_000.0,
              lot_step=0.01, min_lot=0.01, point=0.00001, digits=5, now=NOW):
    mt5_collector.record_spec(db, venue, instrument, {
        "symbol": instrument.replace("-", ""),
        "digits": digits,
        "point": point,
        "trade_contract_size": contract_size,
        "volume_step": lot_step,
        "volume_min": min_lot,
        "volume_max": 100.0,
    }, now)


def seed(db, instrument=EUR, *, end=NOW, count=300, slope=0.0002, spread=1, base=1.0, with_spec=True):
    prices = [base + slope * (i + 0.25 * (i % 2)) for i in range(count)]
    bars = [candle(instrument, end - (count - i) * HOUR, price, spread=spread)
            for i, price in enumerate(prices)]
    record_observations(db, bars, observed_at=end.isoformat())
    if with_spec:
        seed_spec(db, instrument, now=end)
    return prices


def run(db, config, now=NOW):
    return fx_learner.run_once(db, config, now, OFFSET)


def decision(db, instrument=EUR):
    return db.execute("SELECT * FROM fx_learner_decisions WHERE instrument = ? "
                      "ORDER BY decided_at DESC LIMIT 1", (instrument,)).fetchone()


def intents(db):
    return db.execute("SELECT * FROM fx_order_intents ORDER BY id").fetchall()


def position(intent, *, comment=None, volume=0.08):
    return SimpleNamespace(ticket=81, magic=MAGIC, symbol=intent["instrument"].replace("-", ""),
                           type=0 if intent["side"] == "long" else 1, volume=volume, profit=-90.0, swap=-10.0,
                           comment=f"fxi{intent['id']}" if comment is None else comment)


def fill(db, intent, volume=0.08, price=1.06, ticket=81):
    db.execute("""INSERT INTO fx_demo_fills
        (intent_id, position_ticket, symbol, side, action, volume, fill_price, retcode, filled_at)
        VALUES (?, ?, ?, ?, 'open', ?, ?, 10009, ?)""",
        (intent["id"], ticket, intent["instrument"].replace("-", ""), intent["side"], volume, price, NOW.isoformat()))
    db.commit()


def deal(at, entry, volume, price, *, profit=0, swap=0, commission=0, fee=0, ticket=81, reason=None):
    return SimpleNamespace(position_id=ticket, time=int((at + OFFSET * HOUR).timestamp()),
                           entry=entry, volume=volume, price=price, profit=profit,
                           swap=swap, commission=commission, fee=fee, reason=reason)


def test_disabled_learner_needs_no_terminal(db, config, monkeypatch):
    del config["learner"]
    monkeypatch.setattr(mt5_collector, "_mt5", lambda: pytest.fail("disabled learner queried MT5"))
    fx_learner.validate_config(config)
    assert run(db, config) == "off"
    assert not intents(db)


@pytest.mark.parametrize("invalid", [None, {}, {"bars": 1500}])
def test_present_incomplete_settings_are_not_off(config, invalid):
    config["learner"] = invalid
    with pytest.raises(ValueError):
        fx_learner.validate_config(config)


@pytest.mark.parametrize(("key", "value"), [
    ("bars", 299), ("half_life_bars", 0), ("trade_weight", -1),
    ("risk_fraction", float("nan")), ("stop_vol_multiple", 0),
    ("target_vol_multiple", -1), ("expiry_seconds", False),
])
def test_invalid_settings_are_rejected(config, key, value):
    config["learner"][key] = value
    with pytest.raises(ValueError):
        fx_learner.validate_config(config)


def test_open_uses_finished_revised_bars_and_caps_lots(db, config, broker):
    prices = seed(db)
    # These would reverse the pick or corrupt its score/stop if treated as valid closes.
    record_observations(db, [candle(EUR, NOW - HOUR, 0.4)],
                        observed_at=(NOW - timedelta(minutes=2)).isoformat())
    record_observations(db, [candle(EUR, NOW, 0.1), candle(EUR, NOW - HOUR, 0.2, degraded=True),
                             candle(EUR, NOW - HOUR, 0.3, venue="other")], observed_at=NOW.isoformat())
    run(db, config)

    picked = decision(db)
    assert (picked["action"], picked["target"], picked["trade_count"]) == ("open", 1, 0)
    assert picked["label"] == "breakout(window=100)"  # first label among tied long strategies
    returns = [b / a - 1 for a, b in zip(prices, prices[1:])]
    weights = [0.5 ** (age / 24) for age in reversed(range(len(returns) - 250))]
    expected_score = fsum(r * w for r, w in zip(returns[250:], weights)) / fsum(weights)
    assert picked["score"] == pytest.approx(expected_score)
    order, = intents(db)
    assert (order["source"], order["book_id"], order["slot"], order["instrument"], order["label"]) == (
        "fx_learner", "learner", EUR, EUR, picked["label"])
    assert (order["action"], order["side"], order["lots"], order["leverage"]) == ("open", "long", 0.12, 50)
    assert datetime.fromisoformat(order["created_at"]) == NOW
    assert datetime.fromisoformat(order["expires_at"]) == NOW + timedelta(minutes=30)
    assert order["reference_price"] == prices[-1]  # newest hourly close; the sender compares it with the live price
    distance = prices[-1] * sqrt(24) * pstdev(returns[-240:])
    # Both 240 closes and 240 returns give the same economic distance here (within 1%).
    assert prices[-1] - order["stop_price"] == pytest.approx(2 * distance, rel=0.01)
    assert order["target_price"] - prices[-1] == pytest.approx(4 * distance, rel=0.01)
    assert broker.shutdowns == 1


def test_uncapped_lots_use_current_demo_equity(db, config, broker):
    prices = seed(db)
    broker.account.equity = 1_000
    config["max_lots_per_order"] = 10
    run(db, config)
    order, = intents(db)
    loss_per_lot = (prices[-1] - order["stop_price"]) * 100_000
    risk_budget = broker.account.equity * config["learner"]["risk_fraction"]
    assert order["lots"] * loss_per_lot <= risk_budget < (order["lots"] + 0.01) * loss_per_lot


def test_score_charges_half_mean_spread_per_unit_of_turnover(db, config, broker):
    # The trend changes inside the scored window, so the winner must pay to reverse.
    prices = [1 + 0.001 * min(i, 520 - i) for i in range(300)]
    spreads = [1 if i % 3 else 4 for i in range(300)]
    bars = [candle(EUR, NOW - (300 - i) * HOUR, price, spread=spreads[i])
            for i, price in enumerate(prices)]
    record_observations(db, bars, observed_at=NOW.isoformat())
    run(db, config)
    pick = decision(db)
    family = pick["label"].split("(")[0]
    positions = dict(fx_strategies.expand(family))[pick["label"]](prices)
    gross = cost = total_weight = 0
    for t in range(250, 299):
        weight = 0.5 ** ((298 - t) / 24)
        gross += weight * positions[t] * (prices[t + 1] / prices[t] - 1)
        cost += weight * abs(positions[t] - positions[t - 1]) * 2 / 20_000
        total_weight += weight
    assert cost > 0
    assert pick["score"] == pytest.approx((gross - cost) / total_weight)


def opus_decides(db, target, at=NOW - 11 * HOUR, *, conviction=0.6, instrument=EUR):
    opus_trader.create_decisions_table(db)
    db.execute("""
        INSERT INTO opus_decisions (day, instrument, decided_at, model, effort, evidence_hash, target, conviction,
                                    probability_up, reason, proves_wrong)
        VALUES (?, ?, ?, 'claude-opus-5-6', 'max', '', ?, ?, 0.4, 'why', 'when')
    """, (at.date().isoformat(), instrument, at.isoformat(), target, conviction))
    db.commit()


def shadows(db):
    return [tuple(row) for row in db.execute("SELECT instrument, label, target FROM fx_learner_shadow")]


def test_opus_sets_only_the_target_and_the_strategy_pick_is_kept_as_a_shadow(db, config, broker):
    prices = seed(db)
    run(db, config)
    strategy_order, = intents(db)
    assert strategy_order["side"] == "long" and strategy_order["label"] != "opus"

    db.execute("DELETE FROM fx_order_intents")
    config["learner"]["decided_by"] = "opus"
    opus_decides(db, "long", NOW - 30 * HOUR)
    opus_decides(db, "short")
    run(db, config, NOW + timedelta(minutes=1))
    order, = intents(db)
    assert (order["side"], order["label"], order["source"]) == ("short", "opus", "fx_learner")
    for same in ("lots", "leverage", "reference_price"):
        assert order[same] == strategy_order[same]
    assert order["stop_price"] - prices[-1] == pytest.approx(prices[-1] - strategy_order["stop_price"])
    assert (decision(db)["label"], decision(db)["target"], decision(db)["action"]) == ("opus", -1, "open")
    assert shadows(db) == [(EUR, strategy_order["label"], 1)]


def test_without_the_key_opus_decisions_change_nothing(db, config, broker):
    seed(db)
    opus_decides(db, "short")
    run(db, config)
    assert intents(db)[0]["side"] == "long"
    assert not db.execute("SELECT 1 FROM sqlite_master WHERE name = 'fx_learner_shadow'").fetchone()


@pytest.mark.parametrize("target, conviction, action", [
    ("long", 0.6, "hold"), ("short", 0.6, "close"), ("flat", 0.6, "close"), ("long", 0, "close"),
])
def test_opus_manages_a_trade_that_a_strategy_opened(db, config, broker, target, conviction, action):
    seed(db)
    run(db, config)
    broker.positions = (position(intents(db)[0]),)
    config["learner"]["decided_by"] = "opus"
    opus_decides(db, target, conviction=conviction)
    run(db, config, NOW + timedelta(minutes=1))
    assert decision(db)["action"] == action
    assert [order["action"] for order in intents(db)] == ["open"] + ["close"] * (action == "close")


@pytest.mark.parametrize("open_trade", [True, False])
def test_an_old_opus_decision_keeps_trades_and_opens_nothing(db, config, broker, open_trade):
    seed(db)
    run(db, config)
    if open_trade:
        broker.positions = (position(intents(db)[0]),)
    db.execute("DELETE FROM fx_order_intents WHERE ?", (not open_trade,))
    before = intents(db)
    config["learner"]["decided_by"] = "opus"
    opus_decides(db, "short", NOW - 31 * HOUR)
    run(db, config, NOW + timedelta(minutes=1))
    assert (decision(db)["action"], decision(db)["reason"]) == ("skip", "no Opus decision in the last 30 market hours")
    assert [order["id"] for order in intents(db)] == [order["id"] for order in before]


def test_the_weekend_does_not_age_an_opus_decision(db, config, broker):
    monday = datetime(2026, 6, 8, 12, tzinfo=UTC)
    friday = datetime(2026, 6, 5, 12, tzinfo=UTC)  # 72 hours earlier, but 24 market hours
    for start, stop in ((friday - 280 * HOUR, friday + 9 * HOUR), (monday - 15 * HOUR, monday)):
        hours = int((stop - start) / HOUR)
        record_observations(db, [candle(EUR, start + i * HOUR, 1 + 0.0002 * i) for i in range(hours)],
                            observed_at=monday.isoformat())
    seed_spec(db, now=monday)
    config["learner"]["decided_by"] = "opus"
    opus_decides(db, "short", friday)
    run(db, config, monday)
    assert [order["side"] for order in intents(db)] == ["short"]


def test_the_exposure_cap_still_limits_opus_and_takes_the_highest_conviction(db, config, broker):
    config.update(instruments=[EUR, GBP], exposure_cap_units=1)
    config["learner"]["decided_by"] = "opus"
    for instrument, conviction in ((EUR, 0.3), (GBP, 0.7)):
        seed(db, instrument)
        opus_decides(db, "short", instrument=instrument, conviction=conviction)
    run(db, config)
    assert [order["instrument"] for order in intents(db)] == [GBP]
    assert "exposure cap" in decision(db, EUR)["reason"]


def hold(db, broker, sides):
    """Open demo trades that belong to the learner."""
    broker.positions = ()
    for ticket, (instrument, side) in enumerate(sides.items(), 1):
        db.execute("""INSERT INTO fx_order_intents (source, book_id, slot, action, instrument, label, side, lots, leverage,
                                                    reference_price, created_at, expires_at)
                      VALUES ('fx_learner', 'learner', ?, 'open', ?, 'old strategy', ?, 0.08, 50, 1, ?, ?)""",
                   (instrument, instrument, side, (NOW - 9 * HOUR).isoformat(), (NOW - 8 * HOUR).isoformat()))
        broker.positions += (position(intents(db)[-1]),)
    db.commit()


@pytest.mark.parametrize("held, wanted", [
    ({EUR: "long", GBP: "short"}, {EUR: "long", GBP: "flat", "AUD-USD": "long"}),  # too much once the close is done
    ({EUR: "short"}, {EUR: "flat", GBP: "flat", "AUD-USD": "short"}),  # too much while the close is still open
    ({EUR: "long", GBP: "short"}, {EUR: "flat", GBP: "flat", "AUD-USD": "long"}),  # too much if only one close works
])
def test_an_open_must_fit_the_cap_whichever_planned_closes_succeed(db, config, broker, held, wanted):
    config.update(instruments=list(wanted), exposure_cap_units=1)
    config["symbol_map"]["AUD-USD"] = "AUDUSD"
    config["quote_to_account_rate"]["AUD-USD"] = 1
    config["learner"]["decided_by"] = "opus"
    hold(db, broker, held)
    for instrument, target in wanted.items():
        seed(db, instrument)
        opus_decides(db, target, instrument=instrument, conviction=0.9 if instrument == "AUD-USD" else 0.2)
    run(db, config)
    assert decision(db, "AUD-USD")["reason"] == "exposure cap exceeded for USD"
    assert {row["action"] for row in intents(db)[len(held):]} == {"close"}


def test_an_open_must_fit_the_cap_even_if_an_earlier_open_is_rejected(db, config, broker):
    config.update(instruments=[EUR, GBP, "AUD-USD"], exposure_cap_units=1)
    config["symbol_map"]["AUD-USD"] = "AUDUSD"
    config["quote_to_account_rate"]["AUD-USD"] = 1
    config["learner"]["decided_by"] = "opus"
    # The first two balance each other. The third fits only as long as the first one is really opened.
    for instrument, target, conviction in ((EUR, "long", 0.9), (GBP, "short", 0.8), ("AUD-USD", "short", 0.7)):
        seed(db, instrument)
        opus_decides(db, target, instrument=instrument, conviction=conviction)
    run(db, config)
    assert [row["instrument"] for row in intents(db)] == [EUR, GBP]
    assert decision(db, "AUD-USD")["reason"].startswith("exposure cap exceeded for")


@pytest.mark.parametrize("exit_hours_ago, own_close, action", [
    (1, False, "skip"),  # a stop after the decision, first recorded in this run
    (None, False, "skip"),  # the trade is gone, but the broker's history does not show the exit yet
    (3, False, "open"),  # a stop from before the decision
    (1, True, "open"),  # the learner closed it itself to follow this decision
])
def test_opus_opens_a_pair_only_on_a_decision_from_after_its_last_exit(db, config, broker, exit_hours_ago, own_close, action):
    seed(db)
    hold(db, broker, {EUR: "short"})
    order, = intents(db)
    fill(db, order)
    broker.positions = ()
    if exit_hours_ago:
        broker.history[81] = (deal(NOW - 5 * HOUR, 0, 0.08, 1.05), deal(NOW - exit_hours_ago * HOUR, 1, 0.08, 1.06))
    if own_close:
        db.execute("""INSERT INTO fx_demo_fills (intent_id, position_ticket, symbol, side, action, volume, fill_price, retcode, filled_at)
                      VALUES (999, 81, 'EURUSD', 'short', 'close', 0.08, 1.06, 10009, ?)""", (NOW.isoformat(),))
    config["learner"]["decided_by"] = "opus"
    opus_decides(db, "long", NOW - 2 * HOUR)
    run(db, config)
    assert decision(db)["action"] == action
    assert [row["action"] for row in intents(db)[1:]] == ["open"] * (action == "open")
    if action == "skip":
        assert decision(db)["reason"] == "the last trade ended after this Opus decision"


def test_monday_morning_closes_at_the_open_and_opens_with_the_first_finished_bar(db, config, broker):
    """28 December in Manila: the market opens at 06:00, and the newest stored bar is from before Christmas."""
    six_ten, seven_ten = (datetime(2026, 12, 27, hour, 10, tzinfo=UTC) for hour in (22, 23))
    news = {"event_id": "a", "currency": "USD", "title": "Speech", "impact": "high", "scheduled_at": six_ten.isoformat(),
            "forecast": None, "previous": None}
    fx_calendar.record_events(db, [news], six_ten - 24 * HOUR)
    config.update(instruments=[EUR, GBP], kill_switch_path="no-such-file", blackout_minutes_before=30, blackout_minutes_after=15,
                  blackout_min_impact="high", max_orders_per_hour=12, max_price_drift_bps=100, expiry_seconds=3600,
                  gate={"round_trip_cost_bps": 2, "min_effective_days": 100, "recent_days": 60, "null_labels": []})
    config["learner"]["decided_by"] = "opus"
    hold(db, broker, {EUR: "short"})
    for instrument in (EUR, GBP):
        last_close = seed(db, instrument, end=datetime(2026, 12, 24, 21, tzinfo=UTC))[-1]
        opus_decides(db, "long", datetime(2026, 12, 27, 0, 37, tzinfo=UTC), instrument=instrument)

    run(db, config, six_ten)
    *_, close = intents(db)
    assert (close["action"], close["instrument"], close["lots"], close["reference_price"]) == ("close", EUR, 0.08, last_close)
    assert decision(db, GBP)["reason"].startswith("stale hourly prices")
    assert fx_orders.run_dry_run(db, config, six_ten) == {"would_send": 1, "rejected": 1}  # the seeded old open has expired
    assert db.execute("SELECT decision FROM fx_order_decisions WHERE intent_id = ?", (close["id"],)).fetchone()[0] == "would_send"

    broker.positions = ()
    for instrument in (EUR, GBP):
        record_observations(db, [candle(instrument, six_ten.replace(minute=0), 1.07)], observed_at=seven_ten.isoformat())
    run(db, config, seven_ten)
    opened = [row for row in intents(db) if row["created_at"] == seven_ten.isoformat()]
    assert [(row["action"], row["instrument"], row["side"], row["reference_price"]) for row in opened] == [
        ("open", EUR, "long", 1.07), ("open", GBP, "long", 1.07)]
    assert fx_orders.run_dry_run(db, config, seven_ten) == {"would_send": 2, "rejected": 0}


def test_opus_does_not_plan_a_close_while_the_market_is_closed(db, config, broker):
    config["learner"]["decided_by"] = "opus"
    hold(db, broker, {EUR: "short"})
    seed(db)
    saturday = datetime(2026, 6, 6, 12, tzinfo=UTC)
    opus_decides(db, "flat", saturday - 11 * HOUR)
    run(db, config, saturday)
    assert decision(db)["action"] == "skip"
    assert [row["action"] for row in intents(db)] == ["open"]


def test_only_opus_can_be_named_as_the_decider(config):
    config["learner"]["decided_by"] = "opus"
    fx_learner.validate_config(config)
    config["learner"]["decided_by"] = "strategy"
    with pytest.raises(ValueError):
        fx_learner.validate_config(config)


@pytest.mark.parametrize("bad_data", ["stale", "too few", "no spread"])
def test_unusable_history_skips_instrument(db, config, broker, bad_data):
    seed(db, count=299 if bad_data == "too few" else 300,
         end=NOW - (2 * HOUR + timedelta(seconds=1)) if bad_data == "stale" else NOW,
         spread=None if bad_data == "no spread" else 1)
    run(db, config)
    assert not intents(db)
    assert decision(db)["action"] == "skip"
    assert decision(db)["reason"]


def test_zero_score_means_flat(db, config, broker):
    seed(db, slope=0)
    # A breakout at the very last close signals long but has earned no return yet.
    now = NOW + timedelta(minutes=1)
    record_observations(db, [candle(EUR, NOW - HOUR, 1.01)], observed_at=now.isoformat())
    run(db, config, now)
    picked = decision(db)
    assert (picked["score"], picked["target"], picked["action"]) == (0, 0, "flat")
    assert not intents(db)


@pytest.mark.parametrize("mapping", ["intent comment only", "fill ticket only"])
def test_existing_same_side_holds_even_if_label_changed(db, config, broker, mapping):
    seed(db)
    run(db, config)
    order, = intents(db)
    db.execute("UPDATE fx_order_intents SET label='momentum(lookback=20)' WHERE id=?", (order["id"],))
    if mapping == "fill ticket only":
        fill(db, order)
    broker.positions = (position(order, comment="broker text" if mapping == "fill ticket only" else None),)
    run(db, config, NOW + HOUR)
    assert decision(db)["action"] == "hold"
    assert decision(db)["label"] != "momentum(lookback=20)"
    assert [row["action"] for row in intents(db)] == ["open"]


@pytest.mark.parametrize("next_slope", [0.0002, 0])
def test_close_real_lots_before_reversal_or_flat(db, config, broker, next_slope):
    seed(db, slope=-0.0002)
    run(db, config)
    opened, = intents(db)
    assert opened["side"] == "short"
    broker.positions = (position(opened, volume=0.07),)
    later = NOW + 300 * HOUR
    seed(db, end=later, slope=next_slope)
    run(db, config, later)
    _, close = intents(db)
    assert decision(db)["action"] == "close"
    assert (close["action"], close["side"], close["label"], close["lots"]) == (
        "close", "short", opened["label"], 0.07)
    broker.positions = ()
    run(db, config, later + HOUR)
    if next_slope:
        _, _, reopened = intents(db)
        assert (reopened["action"], reopened["side"]) == ("open", "long")
    else:
        assert decision(db)["action"] == "flat"
        assert [row["action"] for row in intents(db)] == ["open", "close"]


@pytest.mark.parametrize("action", ["hold", "flat", "skip", "close"])
def test_new_decision_expires_unsent_learner_open_but_leaves_book_intent(db, config, broker, action):
    seed(db)
    run(db, config)
    old, = intents(db)
    book_id = db.execute("""
        INSERT INTO fx_order_intents
            (source, book_id, slot, action, instrument, label, side, lots, leverage,
             reference_price, created_at, expires_at)
        SELECT 'fx_book', 'flat_x10', slot, action, instrument, label, side, lots, leverage,
               reference_price, created_at, expires_at
        FROM fx_order_intents WHERE id = ?
    """, (old["id"],)).lastrowid
    book = intents(db)[1]
    db.execute("""
        INSERT INTO fx_order_decisions (intent_id, checked_at, decision, reasons)
        VALUES (?, ?, 'would_send', '')
    """, (old["id"], NOW.isoformat()))

    if action in ("hold", "close"):
        broker.positions = (position(old),)
    if action in ("flat", "close"):
        seed(db, slope=0 if action == "flat" else -0.0002)
    elif action == "skip":
        db.execute("UPDATE crypto_observations SET degraded = 1 WHERE interval = '1h'")

    later = NOW + timedelta(minutes=1)
    run(db, config, later)
    assert decision(db)["action"] == action
    expired, unchanged_book, *new = intents(db)
    assert expired["id"] == old["id"]
    assert [intent["action"] for intent in new] == (["close"] if action == "close" else [])
    assert unchanged_book["id"] == book_id and unchanged_book == book
    assert datetime.fromisoformat(expired["expires_at"]) < later < datetime.fromisoformat(book["expires_at"])
    assert mt5_demo_sender.send_one(db, broker, dict(expired), config, later) is None
    assert db.execute("SELECT 1 FROM fx_demo_orders").fetchone() is None


@pytest.mark.parametrize("status", ["sending", "blocked"])
def test_demo_order_preserves_intent_and_only_sending_blocks_new_open(db, config, broker, status):
    seed(db)
    run(db, config)
    old, = intents(db)
    db.execute("""
        INSERT INTO fx_demo_orders (intent_id, status, created_at, updated_at)
        VALUES (?, ?, ?, ?)
    """, (old["id"], status, NOW.isoformat(), NOW.isoformat()))
    order = db.execute("SELECT * FROM fx_demo_orders").fetchone()

    run(db, config, NOW + timedelta(minutes=1))
    unchanged, *new = intents(db)
    assert unchanged == old
    assert db.execute("SELECT * FROM fx_demo_orders").fetchone() == order
    if status == "sending":
        assert not new
        assert decision(db)["action"] == "skip"
        assert decision(db)["reason"] == "previous open order is awaiting confirmation"
    else:
        fresh, = new
        assert (fresh["action"], fresh["instrument"]) == ("open", EUR)


def test_positions_unavailable_is_not_an_empty_account(db, config, broker):
    seed(db)
    broker.positions = None
    with pytest.raises(RuntimeError):
        run(db, config)
    assert not intents(db)
    assert broker.shutdowns == 1


def test_non_demo_is_fatal(db, config, broker):
    seed(db)
    broker.account.trade_mode = 2
    with pytest.raises(mt5_demo_sender.DemoAccountError):
        run(db, config)
    assert not intents(db)
    assert broker.shutdowns == 1


def test_unmapped_position_blocks_only_its_symbol(db, config, broker):
    config["instruments"] = [EUR, GBP]
    for instrument in config["instruments"]:
        seed(db, instrument)
    broker.positions = (SimpleNamespace(ticket=123, magic=MAGIC, symbol="EURUSD", type=0,
                                        volume=0.1, profit=0.0, swap=0.0, comment="fxi999"),)
    run(db, config)
    assert decision(db)["action"] == "skip"
    assert decision(db)["reason"]
    assert [order["instrument"] for order in intents(db)] == [GBP]


def test_exposure_cap_prefers_best_score_and_counts_real_positions(db, config, broker):
    config.update(instruments=[EUR, GBP], exposure_cap_units=1)
    seed(db, EUR)
    seed(db, GBP, slope=0.0005)
    run(db, config)
    first, = intents(db)
    assert first["instrument"] == GBP
    assert decision(db, GBP)["score"] > decision(db, EUR)["score"]
    assert decision(db, EUR)["action"] == "skip"
    broker.positions = (position(first),)
    # The higher-ranking EUR trade cannot consume USD exposure already held by GBP.
    later = NOW + 300 * HOUR
    seed(db, EUR, end=later, slope=0.001)
    seed(db, GBP, end=later)
    run(db, config, later)
    assert decision(db, EUR)["score"] > decision(db, GBP)["score"]
    assert decision(db, GBP)["action"] == "hold"
    assert decision(db, EUR)["action"] == "skip"
    assert len(intents(db)) == 1


def test_broker_stop_pending_until_fully_closed_then_loss_changes_pick(db, config, broker):
    seed(db)
    run(db, config)
    order, = intents(db)
    fill(db, order)
    opened = NOW + timedelta(minutes=2)
    closed = NOW + timedelta(minutes=35)
    entry = deal(opened, 0, 0.08, 1.06, commission=-1)
    stop = deal(closed, 1, 0.05, 1.05, profit=-50, swap=-2, commission=-1, fee=-0.25, reason=3)
    final = deal(closed, 1, 0.03, 1.05, profit=-30, commission=-0.75, reason=4)
    stop.time_msc, final.time_msc = stop.time * 1000, final.time * 1000 + 1

    run(db, config, NOW + HOUR)  # no history from broker yet
    assert not db.execute("SELECT 1 FROM fx_learner_trades").fetchall()
    assert decision(db)["label"] == order["label"]
    broker.history[81] = (entry, stop)
    run(db, config, NOW + 1.5 * HOUR)
    assert not db.execute("SELECT 1 FROM fx_learner_trades").fetchall()
    assert decision(db)["label"] == order["label"]
    broker.history[81] = (entry, final, stop)
    # Keep the very same scoreable bars; only new evidence can change this pick.
    run(db, config, NOW + 2 * HOUR)
    result, = db.execute("SELECT * FROM fx_learner_trades").fetchall()
    assert (result["intent_id"], result["instrument"], result["label"], result["side"],
            result["volume"]) == (order["id"], EUR, order["label"], "long", 0.08)
    assert datetime.fromisoformat(result["opened_at"]) == opened
    assert datetime.fromisoformat(result["closed_at"]) == closed
    assert result["net_pnl"] == -85
    assert result["net_return"] == pytest.approx(-85 / (100_000 * 0.08 * 1.06))
    assert (result["gross_pnl"], result["swap"], result["commission"]) == (-80, -2, -3)
    assert result["exit_reason"] == "stop"
    assert result["recorded_at"] == (NOW + 2 * HOUR).isoformat()
    picked = decision(db)
    assert picked["label"] != order["label"] and picked["target"] == 1
    run(db, config, NOW + 3 * HOUR)
    assert db.execute("SELECT count(*) FROM fx_learner_trades").fetchone()[0] == 1


@pytest.mark.parametrize("code, reason", [
    (0, "by hand"), (1, "by hand"), (2, "by hand"), (3, "own close"),
    (4, "stop"), (5, "target"), (6, "other"), (None, "other"),
])
def test_trade_exit_reason_comes_from_the_closing_deal(db, config, broker, code, reason):
    seed(db)
    run(db, config)
    order, = intents(db)
    fill(db, order)
    broker.history[81] = (deal(NOW, 0, 0.08, 1.06, reason=3),
                          deal(NOW + HOUR, 1, 0.08, 1.06, reason=code))
    run(db, config, NOW + 2 * HOUR)
    assert db.execute("SELECT exit_reason FROM fx_learner_trades").fetchone()[0] == reason


@pytest.mark.parametrize("duration", [0.5, 1.5])
def test_real_trade_adds_decayed_per_bar_evidence(db, config, broker, duration):
    seed(db)
    config["learner"]["half_life_bars"] = 2
    run(db, config)
    paper_score = decision(db)["score"]
    order, = intents(db)
    fill(db, order)
    broker.history[81] = (deal(NOW, 0, 0.08, 1.06),
                          deal(NOW + duration * HOUR, 1, 0.08, 1.07, profit=80))
    run(db, config, NOW + 2 * HOUR)
    picked = decision(db)
    hours = max(1, duration)
    age = 2 - duration
    paper_weight = fsum(0.5 ** (age_in_bars / 2) for age_in_bars in range(49))
    trade_weight = 3 * hours * 0.5 ** (age / 2)
    per_bar = 80 / (0.08 * 100_000 * 1.06) / hours
    expected = (paper_score * paper_weight + per_bar * trade_weight) / (paper_weight + trade_weight)
    assert (picked["label"], picked["trade_count"]) == (order["label"], 1)
    assert picked["score"] == pytest.approx(expected)


def test_offline_report_lists_latest_decisions_and_groups_realized_pnl(db, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(mt5_collector, "_mt5", lambda: pytest.fail("offline report queried MT5"))
    earlier, latest = NOW.isoformat(), (NOW + HOUR).isoformat()
    db.executemany("""INSERT INTO fx_learner_decisions
        (decided_at, instrument, label, score, trade_count, target, action, reason)
        VALUES (?, ?, ?, 0.001, 0, 1, ?, ?)""", [
        (earlier, EUR, "old pick", "skip", "obsolete reason"),
        (earlier, GBP, "strategy B", "open", "no position"),
        (latest, EUR, "strategy A", "hold", "already long"),
    ])
    db.executemany("""INSERT INTO fx_learner_trades
        (intent_id, instrument, label, side, volume, opened_at, closed_at, net_pnl, net_return)
        VALUES (?, ?, ?, 'long', 0.1, ?, ?, ?, ?)""", [
        (1, EUR, "strategy A", earlier, latest, 8, 0.0008),
        (2, GBP, "strategy B", earlier, latest, -3, -0.0003),
        (3, GBP, "strategy A", earlier, latest, 5, 0.0005),
    ])
    db.commit()
    assert fx_learner.main(["--db", str(tmp_path / "learner.db"), "--report"]) == 0
    out = capsys.readouterr().out
    assert "old pick" not in out and "obsolete reason" not in out
    assert any(EUR in line and "hold" in line for line in out.splitlines())
    assert any(GBP in line and "open" in line for line in out.splitlines())
    assert "Finished trades: 3" in out and "Net P&L: 10.00" in out
    assert "strategy A: 13.00" in out and "strategy B: -3.00" in out


def test_gold_opens_with_broker_spec_and_sizes_by_contract_size(db, config, broker):
    config["instruments"] = [XAU]
    config["symbol_map"][XAU] = "XAUUSD"
    config["quote_to_account_rate"][XAU] = 1
    config["max_lots_per_order"] = 10
    broker.account.equity = 10_000
    prices = seed(db, XAU, base=3000.0, slope=2.0, with_spec=False)
    seed_spec(db, XAU, contract_size=50.0, point=0.01, digits=2, now=NOW - HOUR)
    seed_spec(db, XAU, contract_size=100.0, lot_step=0.01, min_lot=0.01, point=0.01, digits=2, now=NOW)

    run(db, config)
    assert decision(db, XAU)["action"] == "open"
    order, = intents(db)
    assert (order["instrument"], order["side"]) == (XAU, "long")
    stop_distance = prices[-1] - order["stop_price"]
    loss_per_lot = stop_distance * 100
    risk_budget = broker.account.equity * config["learner"]["risk_fraction"]
    assert order["lots"] >= 0.01
    assert order["lots"] * loss_per_lot <= risk_budget < (order["lots"] + 0.01) * loss_per_lot


@pytest.mark.parametrize("bad_spec", [None, {"symbol": "EURUSD", "point": 0.00001,
                                             "trade_contract_size": 0, "volume_step": 0.01, "volume_min": 0.01}])
def test_missing_or_invalid_broker_spec_skips_only_that_instrument(db, config, broker, bad_spec):
    config["instruments"] = [EUR, GBP]
    seed(db, EUR, with_spec=False)
    if bad_spec is not None:
        mt5_collector.record_spec(db, VENUE, EUR, bad_spec, NOW)
    seed(db, GBP)

    run(db, config)
    assert decision(db, EUR)["action"] == "skip"
    assert "broker spec" in decision(db, EUR)["reason"]
    assert decision(db, GBP)["action"] == "open"
    assert [order["instrument"] for order in intents(db)] == [GBP]


def test_finished_gold_trade_records_net_return_and_missing_spec_stays_pending(db, config, broker):
    config["instruments"] = [XAU, EUR]
    config["symbol_map"][XAU] = "XAUUSD"
    config["quote_to_account_rate"][XAU] = 1
    config["max_lots_per_order"] = 10
    seed(db, XAU, base=3000.0, slope=2.0, with_spec=False)
    seed_spec(db, XAU, contract_size=100.0, lot_step=0.01, min_lot=0.01, point=0.01, digits=2)
    seed(db, EUR)

    run(db, config)
    by_instrument = {order["instrument"]: order for order in intents(db)}
    fill(db, by_instrument[XAU], volume=0.05, price=3000.0, ticket=81)
    fill(db, by_instrument[EUR], volume=0.08, price=1.06, ticket=82)
    broker.history[81] = (
        deal(NOW + timedelta(minutes=2), 0, 0.05, 3000.0, ticket=81),
        deal(NOW + timedelta(minutes=40), 1, 0.05, 3030.0, profit=150.0, commission=-5.0, ticket=81),
    )
    broker.history[82] = (
        deal(NOW + timedelta(minutes=2), 0, 0.08, 1.06, ticket=82),
        deal(NOW + timedelta(minutes=40), 1, 0.08, 1.07, profit=80.0, ticket=82),
    )

    db.execute("DELETE FROM mt5_symbol_specs WHERE instrument = ?", (XAU,))
    db.commit()
    run(db, config, NOW + HOUR)
    recorded = {row["instrument"]: row for row in db.execute("SELECT * FROM fx_learner_trades").fetchall()}
    assert list(recorded) == [EUR]

    seed_spec(db, XAU, contract_size=100.0, lot_step=0.01, min_lot=0.01, point=0.01, digits=2)
    run(db, config, NOW + 2 * HOUR)
    recorded = {row["instrument"]: row for row in db.execute("SELECT * FROM fx_learner_trades").fetchall()}
    assert set(recorded) == {EUR, XAU}
    assert recorded[XAU]["net_pnl"] == 145.0
    assert recorded[XAU]["net_return"] == pytest.approx(145.0 / (0.05 * 100.0 * 3000.0))


@pytest.mark.parametrize("closed_market", [False, True])
def test_hole_in_last_48_market_hours_skips_the_pair(db, config, broker, closed_market):
    if closed_market:
        now = datetime(2026, 6, 1, 12, tzinfo=UTC)  # Monday
        friday_close = datetime(2026, 5, 29, 21, tzinfo=UTC)
        missing = [friday_close + hour * HOUR for hour in range(48)]
    else:
        now = NOW  # Wednesday
        missing = [NOW - hour * HOUR for hour in range(7, 11)]
    seed(db, end=now, count=400)
    db.executemany("DELETE FROM crypto_observations WHERE interval = '1h' AND open_time = ?",
                   [(at.isoformat(),) for at in missing])
    run(db, config, now)
    if closed_market:
        assert decision(db)["action"] == "open"
    else:
        assert decision(db)["action"] == "skip"
        assert decision(db)["reason"].startswith("hole in hourly prices: 4.0 market hours missing")
        assert not intents(db)


def test_forced_closes_stay_in_the_report_but_not_in_learning(config):
    with closing(sqlite3.connect(":memory:")) as old:
        old.execute("""CREATE TABLE fx_learner_trades (
            intent_id INTEGER PRIMARY KEY, instrument TEXT NOT NULL, label TEXT NOT NULL,
            side TEXT NOT NULL, volume REAL NOT NULL, opened_at TEXT NOT NULL,
            closed_at TEXT NOT NULL, net_pnl REAL NOT NULL, net_return REAL NOT NULL)""")
        old.executemany("INSERT INTO fx_learner_trades VALUES (?, ?, 'strategy A', 'long', 0.1, ?, ?, 1, 0.001)",
                        [(i, EUR, (NOW - 2 * HOUR).isoformat(), (NOW - HOUR).isoformat()) for i in range(11, 21)])
        fx_learner.init_tables(old)
        fx_learner.init_tables(old)
        details = old.execute("SELECT gross_pnl, swap, commission, exit_reason, recorded_at FROM fx_learner_trades")
        assert set(details) == {(None, None, None, None, None)}
        forced = [row[0] for row in old.execute("SELECT intent_id FROM fx_learner_trades WHERE counts = 0")]
        assert forced == list(range(12, 20))
        assert fx_learner._trade_evidence(old, EUR, NOW, config["learner"])["strategy A"][2] == 2
        assert "Finished trades: 10" in fx_learner.report(old)


def test_trade_held_over_a_weekend_is_scored_by_market_hours(db, config):
    opened = datetime(2026, 5, 29, 20, tzinfo=UTC)  # Friday, one market hour before the close
    closed = datetime(2026, 6, 1, 0, tzinfo=UTC)  # three market hours after the Sunday open
    db.execute("""INSERT INTO fx_learner_trades
        (intent_id, instrument, label, side, volume, opened_at, closed_at, net_pnl, net_return)
        VALUES (1, ?, 'strategy A', 'long', 0.1, ?, ?, 8, 0.0008)""", (EUR, opened.isoformat(), closed.isoformat()))
    total, weight, _ = fx_learner._trade_evidence(db, EUR, closed, config["learner"])["strategy A"]
    assert weight == 3 * 4  # trade_weight x 4 market hours, not 52 clock hours
    assert total == pytest.approx(weight * 0.0008 / 4)


def test_every_run_saves_the_account_and_its_own_trades_once(db, config, broker):
    broker.positions = (
        SimpleNamespace(ticket=5, magic=MAGIC, symbol="EURUSD", type=1, volume=0.2, profit=-30.0, swap=-1.5, comment=""),
        SimpleNamespace(ticket=6, magic=MAGIC + 1, symbol="GBPUSD", type=0, volume=0.2, profit=9.0, swap=0.0, comment=""),
    )
    run(db, config)
    run(db, config)
    assert [tuple(row) for row in db.execute("SELECT balance, equity, estimated FROM fx_account_history")] == [(50_100, 50_000, 0)]
    assert [tuple(row) for row in db.execute("SELECT ticket, instrument, side, volume, profit FROM fx_position_history")] == [
        (5, EUR, "short", 0.2, -31.5)]


def test_a_failed_save_for_the_dashboard_does_not_stop_a_trade(db, config, broker, monkeypatch):
    def locked(*args):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(fx_learner, "_record_account", locked)
    for instrument in config["instruments"]:
        seed(db, instrument)
    run(db, config)
    assert intents(db)
