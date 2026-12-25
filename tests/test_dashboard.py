"""Tests for the dashboard's read-only state projection."""

from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
import json
from http.server import ThreadingHTTPServer
import sqlite3
from threading import Thread, Timer
from urllib.request import urlopen

import pytest

from andy_trader import fx_learner, fx_loop, fx_orders, learning_rule, mt5_collector, mt5_demo_sender
from andy_trader import cheap_ask_book, weather

from andy_trader.dashboard import (
    _Handler,
    _PAGE,
    _chart_prices,
    _collector_health,
    _forex_overview,
    _json_safe,
    _latest_prices,
    _portfolios,
    _registry,
    build_dashboard_state,
)
from andy_trader.portfolio import execute_paper_trade, mark_to_market, run_paper_cycle
from andy_trader.risk import initialize_risk
from andy_trader.store import Candle, initialize_database, record_observations
from andy_trader.total_pnl import create_snapshot_table, set_baseline


def _conn(path=":memory:") -> sqlite3.Connection:
    connection = sqlite3.connect(path)
    connection.row_factory = sqlite3.Row
    initialize_database(connection)
    return connection


def _candle(*, venue: str, open_time: str, close: float | None, degraded: bool = False) -> Candle:
    return Candle(
        instrument="BTC-USD",
        venue=venue,
        interval="1h",
        open_time=open_time,
        open=close,
        high=close,
        low=close,
        close=close,
        volume=1.0 if close is not None else None,
        degraded=degraded,
        degraded_reason="blocked" if degraded else None,
    )


def test_degraded_attempt_never_makes_collector_health_green() -> None:
    connection = _conn()
    now = datetime.now(UTC)
    record_observations(
        connection,
        [_candle(venue="bybit", open_time=now.isoformat(), close=None, degraded=True)],
    )

    health = _collector_health(connection, now)

    assert health["series"] == []
    assert not health["healthy"]


def test_collector_health_separately_flags_an_old_usable_bar() -> None:
    connection = _conn()
    now = datetime.now(UTC)
    old_bar = (now - timedelta(hours=3)).isoformat()
    record_observations(connection, [_candle(venue="bybit", open_time=old_bar, close=100.0)])

    health = _collector_health(connection, now)

    assert not health["series"][0]["stale"]
    assert health["series"][0]["data_stale"]
    assert not health["healthy"]


def test_collector_health_uses_active_configuration_not_retired_history() -> None:
    connection = _conn()
    now = datetime.now(UTC)
    record_observations(
        connection,
        [
            Candle(
                instrument="ETH-USD", venue="binance", interval="1m",
                open_time=(now - timedelta(days=10)).isoformat(),
                open=100.0, high=100.0, low=100.0, close=100.0, volume=1.0,
            )
        ],
        observed_at=(now - timedelta(days=10)).isoformat(),
    )
    record_observations(
        connection,
        [
            Candle(
                instrument="BTC-USD", venue="binance", interval="1m",
                open_time=now.isoformat(),
                open=101.0, high=101.0, low=101.0, close=101.0, volume=1.0,
            )
        ],
        observed_at=now.isoformat(),
    )

    health = _collector_health(
        connection, now, expected_series=(("BTC-USD", "1m"),)
    )

    assert health["healthy"] is True
    assert [(row["instrument"], row["interval"]) for row in health["series"]] == [
        ("BTC-USD", "1m")
    ]


def test_collector_health_marks_a_missing_active_series_unhealthy() -> None:
    health = _collector_health(
        _conn(),
        datetime.now(UTC),
        expected_series=(("BTC-USD", "1m"),),
    )

    assert health["healthy"] is False
    assert health["series"][0]["missing"] is True


def test_latest_price_uses_the_same_repeat_then_venue_tiebreak_as_prediction() -> None:
    connection = _conn()
    stamp = datetime.now(UTC).isoformat()
    coinbase = _candle(venue="coinbase", open_time=stamp, close=101.0)
    kraken = _candle(venue="kraken", open_time=stamp, close=102.0)
    record_observations(connection, [coinbase, kraken])
    record_observations(connection, [coinbase])

    prices = _latest_prices(connection)

    assert prices[0]["close"] == 101.0


def test_paper_return_includes_the_first_entry_cost() -> None:
    connection = _conn()
    run_paper_cycle(
        connection,
        predictor="p",
        instrument="BTC-USD",
        probability_up=0.60,
        price=100.0,
        now_iso="2026-09-05T00:00:00+00:00",
    )

    portfolios = _portfolios(connection)

    assert portfolios[0]["return_pct"] < 0.0
    assert portfolios[0]["risk"] == {"tripped": False, "severity": None, "reason": None}


def test_portfolios_excludes_the_probe_book_by_default() -> None:
    connection = _conn()
    run_paper_cycle(
        connection, predictor="baseline:momentum", instrument="BTC-USD",
        probability_up=0.60, price=100.0, now_iso="2026-09-05T00:00:00+00:00",
    )
    run_paper_cycle(
        connection, predictor="probe", instrument="BTC-USD",
        probability_up=0.60, price=100.0, now_iso="2026-09-05T00:00:00+00:00",
    )

    gated = _portfolios(connection)
    probe_only = _portfolios(connection, only_predictor="probe")

    assert {p["predictor"] for p in gated} == {"baseline:momentum"}
    assert {p["predictor"] for p in probe_only} == {"probe"}


def test_probe_view_shows_the_x10_book_next_to_the_1x_one_and_keeps_both_out_of_the_gated_view() -> None:
    """The 10x book belongs in the probe panel with its leverage visible, and
    nowhere near the gated summary -- it is ungated capital at ten times the
    size, which is the last thing that should move a "what the gated system
    earned" number."""
    connection = _conn()
    for predictor, leverage in (("baseline:momentum", None), ("probe", None), ("probe_x10", 10.0)):
        run_paper_cycle(
            connection, predictor=predictor, instrument="BTC-USD",
            probability_up=0.60, price=100.0, now_iso="2026-09-05T00:00:00+00:00",
            starting_cash=1_000.0, leverage=leverage,
        )

    state = build_dashboard_state(connection)
    probe_view = {p["predictor"]: p for p in state["probe_portfolios"]}

    assert set(probe_view) == {"probe", "probe_x10"}
    assert probe_view["probe"]["leverage"] == 1.0
    assert probe_view["probe_x10"]["leverage"] == 10.0
    # Gated view and gated summary see neither probe book.
    assert {p["predictor"] for p in state["portfolios"]} == {"baseline:momentum"}
    assert state["portfolio_summary"]["total_starting_cash"] == 1_000.0
    # The two probe books are summarized separately, never added together.
    assert state["probe_summary"]["total_starting_cash"] == 1_000.0
    assert state["probe_x10_summary"]["total_starting_cash"] == 1_000.0
    assert "probe_x10" in _PAGE and "Leverage" in _PAGE


def test_portfolio_surfaces_a_tripped_risk_state() -> None:
    connection = _conn()
    initialize_risk(connection)
    run_paper_cycle(
        connection, predictor="p", instrument="BTC-USD", probability_up=0.60,
        price=100.0, now_iso="2026-09-05T00:00:00+00:00",
    )
    connection.execute(
        "INSERT INTO risk_kill_switch (predictor, instrument, tripped, severity, tripped_at, tripped_reason) "
        "VALUES ('p', 'BTC-USD', 1, 'hard', '2026-09-05T01:00:00+00:00', 'total loss exceeded')"
    )
    connection.commit()

    portfolios = _portfolios(connection)

    assert portfolios[0]["risk"]["tripped"] is True
    assert portfolios[0]["risk"]["severity"] == "hard"
    assert portfolios[0]["risk"]["reason"] == "total loss exceeded"


def test_json_safe_neutralizes_every_non_finite_float_python_would_otherwise_emit() -> None:
    """The real bug this guards against: a brand-new predictor with a
    degenerate holdout sample produces a real -inf skill (calibration.py's
    own deliberate design, not a bug), and Python's json.dumps happily emits
    the non-standard -Infinity token for it. A strict client-side JSON.parse
    rejects the entire payload the instant that token appears anywhere in it
    -- this broke the live dashboard for real, not hypothetically."""
    payload = {
        "skill": float("-inf"),
        "also_bad": float("inf"),
        "nan_value": float("nan"),
        "fine": 1.5,
        "nested": {"deep": float("-inf"), "list": [1.0, float("nan"), 3]},
        "untouched": {"degenerate": True, "reason": "not enough evidence"},
    }

    safe = _json_safe(payload)

    assert safe["skill"] is None
    assert safe["also_bad"] is None
    assert safe["nan_value"] is None
    assert safe["fine"] == 1.5
    assert safe["nested"]["deep"] is None
    assert safe["nested"]["list"] == [1.0, None, 3]
    assert safe["untouched"] == {"degenerate": True, "reason": "not enough evidence"}

    # The actual regression check: this must be valid, standard JSON now,
    # parseable by a strict client, not just "doesn't raise in Python."
    reparsed = json.loads(json.dumps(safe))
    assert reparsed["skill"] is None


def test_build_dashboard_state_survives_a_real_degenerate_scoreboard_report() -> None:
    """End-to-end reproduction of the actual outage: one settled call, so the
    holdout sample is degenerate and the real calibration module returns a
    genuine -inf skill score for it -- confirm the whole pipeline (not just
    the sanitizer in isolation) produces standard-JSON-safe output."""
    from andy_trader.dashboard import build_dashboard_state
    from andy_trader.store import Prediction, record_prediction, settle_due_predictions

    connection = _conn()
    record_observations(
        connection,
        [_candle(venue="bybit", open_time="2026-09-05T00:00:00+00:00", close=100.0)],
    )
    record_observations(
        connection,
        [_candle(venue="bybit", open_time="2026-09-05T01:00:00+00:00", close=101.0)],
    )
    record_prediction(
        connection,
        Prediction(
            predictor="model:promoted", instrument="BTC-USD", horizon="1h",
            probability_up=0.9, reference_price=100.0,
            created_at="2026-09-05T00:00:00+00:00", resolves_at="2026-09-05T01:00:00+00:00",
        ),
    )
    settle_due_predictions(connection, now_iso="2026-09-05T01:00:00+00:00")

    state = build_dashboard_state(connection)
    report = state["scoreboard"]["model:promoted"]
    assert report["degenerate"] is True
    # The scoreboard row carries the non-overlapping count the dashboard shows.
    assert report["independent_count"] == 1

    # This must not raise -- the real historical bug was that build_dashboard_state
    # itself was fine; only json.dumps of its output silently produced invalid JSON.
    json.dumps(_json_safe(state))


def test_settlement_quality_reads_back_the_price_moment_each_call_used() -> None:
    """The dashboard shows how settlements were made, so a collector that starts
    delivering late prices or tripping the fallback is visible."""
    from andy_trader.dashboard import _settlement_quality

    connection = _conn()
    now = datetime(2026, 9, 28, 12, 0, tzinfo=UTC)
    notes = [
        ("2026-09-28T10:00:00+00:00", "tv 1h close at 2026-09-28T10:00:00+00:00, price as of 2026-09-28T10:02:00+00:00"),
        ("2026-09-28T10:15:00+00:00", "tv 1h close at 2026-09-28T10:00:00+00:00, price as of 2026-09-28T10:17:00+00:00"),
        ("2026-09-28T10:30:00+00:00", "tv 1h close at 2026-09-28T10:00:00+00:00, price as of 2026-09-28T10:40:00+00:00"),
        ("2026-09-28T09:30:00+00:00", "tv 1h close at 2026-09-28T09:00:00+00:00, price as of "
                                      "2026-09-28T09:20:00+00:00 (latest price before 2026-09-28T09:30:00+00:00; "
                                      "nothing was captured after it)"),
        ("2026-09-28T08:00:00+00:00", "kraken 1h close at 2026-09-28T08:00:00+00:00"),
    ]
    for index, (resolves_at, note) in enumerate(notes):
        connection.execute(
            "INSERT INTO crypto_predictions (predictor, instrument, horizon, probability_up, reference_price, "
            "mode, features_json, created_at, resolves_at, settled_at, settle_price, outcome_up, settle_note) "
            "VALUES ('baseline:x', 'BTC-USD', '1h', 0.5, 100, 'live', '{}', ?, ?, ?, 100, 1, ?)",
            (f"2026-09-28T0{index}:00:00+00:00", resolves_at, "2026-09-28T11:00:00+00:00", note),
        )

    quality = _settlement_quality(connection, now)

    assert quality["settled"] == 5
    assert quality["fallback"] == 1
    assert quality["legacy_notes"] == 1
    assert quality["early"] == 0
    assert quality["median_lag_minutes"] == 2.0
    assert quality["max_lag_minutes"] == 10.0


def test_settlement_quality_survives_naive_timestamps_and_uses_a_true_median() -> None:
    """From Codex's review: a naive resolves_at minus an aware price moment
    raised TypeError and broke the whole dashboard state, and an even number of
    lags reported the upper-middle value instead of the median."""
    from andy_trader.dashboard import _settlement_quality

    connection = _conn()
    rows = [
        ("2026-09-28T10:00:00", "tv 1h close at x, price as of 2026-09-28T10:02:00+00:00"),  # naive resolves_at
        ("2026-09-28T10:15:00+00:00", "tv 1h close at x, price as of 2026-09-28T10:19:00+00:00"),
    ]
    for index, (resolves_at, note) in enumerate(rows):
        connection.execute(
            "INSERT INTO crypto_predictions (predictor, instrument, horizon, probability_up, reference_price, "
            "mode, features_json, created_at, resolves_at, settled_at, settle_price, outcome_up, settle_note) "
            "VALUES ('baseline:x', 'BTC-USD', '1h', 0.5, 100, 'live', '{}', ?, ?, ?, 100, 1, ?)",
            (f"2026-09-28T0{index}:00:00+00:00", resolves_at, "2026-09-28T11:00:00+00:00", note),
        )

    quality = _settlement_quality(connection, datetime(2026, 9, 28, 12, 0, tzinfo=UTC))

    assert quality["median_lag_minutes"] == 3.0  # mean of 2 and 4
    assert quality["max_lag_minutes"] == 4.0


def test_registry_shows_a_demoted_model_as_demoted_not_still_promoted() -> None:
    """The original promotion row is an honest historical fact and must never
    be rewritten -- but the dashboard still needs to show that a later,
    separate fact (demotion) happened, or it would keep displaying a model
    as live-serving after it was actually pulled."""
    from andy_trader.registry import ModelRegistryEntry, record_demotion, record_registry_entry

    connection = _conn()
    entry = ModelRegistryEntry(
        model_id="btc_model_1", trained_at="2026-09-05T00:00:00+00:00",
        instrument="BTC-USD", interval="1h", horizon="1h",
        train_start_time="2026-09-01T00:00:00+00:00", train_end_time="2026-09-04T00:00:00+00:00",
        train_bars=72, holdout_start_time="2026-09-04T00:00:00+00:00",
        holdout_end_time="2026-09-05T00:00:00+00:00", holdout_bars=24,
        hyperparameters={}, holdout_brier=0.24, holdout_brier_reference=0.25,
        holdout_brier_skill=0.05, base_rate_brier_skill=0.0,
        promoted=True, promotion_reason="cleared the gate", weights_path=None,
    )
    record_registry_entry(connection, entry)
    record_demotion(
        connection, model_id="btc_model_1", instrument="BTC-USD", horizon="1h", interval="1h",
        demoted_at="2026-09-06T01:32:29+00:00", live_skill=-0.0796,
        live_call_count=70, base_rate_live_skill=-0.0057,
        reason="live Brier skill -0.079600 no longer beats baseline:base_rate -0.005700",
    )

    rows = _registry(connection)

    assert len(rows) == 1
    assert rows[0]["promoted"] == 1  # the original fact, unchanged
    assert rows[0]["demoted"] is True
    assert rows[0]["live_skill_at_demotion"] == -0.0796
    assert "no longer beats" in rows[0]["demotion_reason"]


def test_registry_shows_an_undemoted_promoted_model_as_still_promoted() -> None:
    from andy_trader.registry import ModelRegistryEntry, record_registry_entry

    connection = _conn()
    entry = ModelRegistryEntry(
        model_id="btc_model_2", trained_at="2026-09-05T00:00:00+00:00",
        instrument="BTC-USD", interval="1h", horizon="1h",
        train_start_time="2026-09-01T00:00:00+00:00", train_end_time="2026-09-04T00:00:00+00:00",
        train_bars=72, holdout_start_time="2026-09-04T00:00:00+00:00",
        holdout_end_time="2026-09-05T00:00:00+00:00", holdout_bars=24,
        hyperparameters={}, holdout_brier=0.24, holdout_brier_reference=0.25,
        holdout_brier_skill=0.05, base_rate_brier_skill=0.0,
        promoted=True, promotion_reason="cleared the gate", weights_path=None,
    )
    record_registry_entry(connection, entry)

    rows = _registry(connection)

    assert rows[0]["demoted"] is False


def _seed_fx(connection, now):
    fx_learner.init_tables(connection)
    fx_orders.init_tables(connection)
    fx_loop.init_tables(connection)
    mt5_demo_sender.init_tables(connection)
    stamp = (now - timedelta(minutes=12)).isoformat()
    connection.executemany("""
        INSERT INTO fx_loop_runs (run_id, started_at, step, ok, detail, finished_at)
        VALUES (?, ?, ?, ?, '', ?)
    """, [("prior", stamp, "collect", 0, stamp)] +
         [("latest", stamp, step, 1, stamp) for step in fx_loop.STEP_ORDER])
    connection.execute("""
        UPDATE fx_loop_runs SET started_at = ?
        WHERE run_id = 'latest' AND step = ?
    """, ((now - timedelta(minutes=11)).isoformat(), fx_loop.STEP_ORDER[0]))
    for ident, pair, side, label, volume, entry, stop, target in (
        (1, "EUR-USD", "long", "trend_ma(fast=5, slow=20)", 0.10, 1.1, 1.09, 1.14),
        (2, "GBP-USD", "short", "breakout(window=55)", 0.05, 1.3, 1.33, 1.25),
        (3, "USD-JPY", "long", "momentum(lookback=20)", 0.02, 150.0, 149.0, 151.0),
    ):
        connection.execute("""
            INSERT INTO fx_order_intents (
                id, source, book_id, slot, action, instrument, label, side, lots, leverage,
                stop_price, target_price, reference_price, created_at, expires_at
            ) VALUES (?, 'fx_learner', 'learner', ?, 'open', ?, ?, ?, 0.5, 100, ?, ?, ?, ?, ?)
        """, (ident, pair, pair, label, side, stop, target, entry, stamp, now.isoformat()))
        connection.execute("""
            INSERT INTO fx_demo_fills
                (intent_id, position_ticket, symbol, side, action, volume, fill_price, retcode, filled_at)
            VALUES (?, ?, ?, ?, 'open', ?, ?, 10009, ?)
        """, (ident, 100 + ident, pair.replace("-", ""), side, volume, entry, stamp))
    connection.execute("""
        INSERT INTO fx_learner_trades
            (intent_id, instrument, label, side, volume, opened_at, closed_at, net_pnl, net_return)
        VALUES (3, 'USD-JPY', 'momentum(lookback=20)', 'long', 0.02, ?, ?, -7.25, -0.01)
    """, (stamp, now.isoformat()))
    connection.executemany("""
        INSERT INTO fx_learner_decisions (decided_at, instrument, action, reason, trade_count)
        VALUES (?, ?, ?, ?, 0)
    """, [(stamp, "EUR-USD", "skip", "below minimum lot"),
          (stamp, "EUR-USD", "hold", "real position matches target"),
          (stamp, "GBP-USD", "flat", "nonpositive best score"),
          (stamp, "USD-JPY", "unexpected_action", "")])
    older = (now - timedelta(hours=2)).isoformat()
    newest = (now - timedelta(hours=1)).isoformat()
    record_observations(connection, [
        replace(_candle(venue="mt5_demo", open_time=older, close=1.105), instrument="EUR-USD"),
        replace(_candle(venue="mt5_demo", open_time=newest, close=1.111), instrument="EUR-USD"),
        replace(_candle(venue="mt5_demo", open_time=newest, close=1.31), instrument="GBP-USD"),
    ])
    mt5_collector.record_spec(connection, "mt5_demo", "EUR-USD", {
        "symbol": "EURUSD", "trade_contract_size": 50_000, "volume_step": 0.01, "volume_min": 0.01,
    }, now)
    connection.commit()


def test_forex_overview_shows_open_finished_and_latest_decisions(tmp_path, monkeypatch) -> None:
    now = datetime(2026, 12, 24, 17, 12, tzinfo=UTC)
    path = tmp_path / "fx_demo.db"
    with closing(_conn(path)) as connection:
        _seed_fx(connection, now)
    monkeypatch.setattr(mt5_collector, "_mt5", lambda: pytest.fail("dashboard contacted MT5"))

    forex = _forex_overview(path, now)

    assert forex["loop"] == "Ran 12 minutes ago, all 8 steps ok (25 Dec 2026, 01:00)."
    trades = {trade["pair"]: trade for trade in forex["open"]}
    assert set(trades) == {"EUR/USD", "GBP/USD"}
    assert trades["EUR/USD"] == {
        "pair": "EUR/USD", "side": "Buy", "lots": 0.10, "opened": "25 Dec 2026, 01:00",
        "strategy": "Moving-average trend (5 and 20 hours)", "stop": 1.09, "target": 1.14,
        "price": 1.111, "price_time": "25 Dec 2026, 00:12", "approx_result": pytest.approx(55),
        "currency": "USD",
    }
    assert trades["GBP/USD"]["side"] == "Sell"
    assert trades["GBP/USD"]["approx_result"] == pytest.approx(-50)
    assert forex["finished"] == [
        {"pair": "USD/JPY", "side": "Buy", "strategy": "Momentum (20 hours)", "lots": 0.02,
         "closed": "25 Dec 2026, 01:12", "result": -7.25},
    ]
    assert forex["finished_total"] == -7.25
    assert forex["decisions"] == [
        {"pair": "EUR/USD", "time": "25 Dec 2026, 01:00", "action": "Keep open",
         "reason": "The demo trade already matches the strategy."},
        {"pair": "GBP/USD", "time": "25 Dec 2026, 01:00", "action": "Stay out",
         "reason": "No strategy had a positive score."},
        {"pair": "USD/JPY", "time": "25 Dec 2026, 01:00", "action": "Unknown decision",
         "reason": "No reason was recorded."},
    ]


def _seed_crypto(connection, now):
    stamp = now.isoformat()
    create_snapshot_table(connection)
    set_baseline(connection, 20.0, stamp)
    for book, price in (("trend40", 110.0), ("acct500", 90.0)):
        execute_paper_trade(connection, predictor=book, instrument="BTC-USD",
                            target_side="long", price=100.0, now_iso=stamp, reason="test entry",
                            starting_cash=1_000.0, fee_bps=0, slippage_bps=0)
        mark_to_market(connection, predictor=book, instrument="BTC-USD", price=price, now_iso=stamp)
    learning_rule._journal(connection, "bond:price_target_no", now, "cut", 234, -4.64, -1)
    learning_rule._journal(connection, "price_target", now, "cut", 75, -8, -4)
    learning_rule._journal(connection, "price_target", now, "normal", 80, 1, 2)
    learning_rule._journal(connection, "copy:alex", now, "would_halve", 8, -2, 2)
    connection.commit()


def test_crypto_overview_uses_zero_point_and_only_cuts_still_in_force() -> None:
    with closing(_conn()) as connection:
        _seed_crypto(connection, datetime(2026, 12, 24, 17, 12, tzinfo=UTC))
        crypto = build_dashboard_state(connection)["crypto_overview"]

    assert crypto["since_zero"] == "+$80.00"
    assert crypto["zero_time"] == "25 Dec 2026, 01:12"
    assert crypto["books"] == [
        {"name": "40-day trend", "profit": "+$100.00", "positions": 1},
        {"name": "Separate $500 test book", "profit": "-$100.00", "positions": 1},
    ]
    assert crypto["decisions"] == [{
        "name": "High-probability bets — Price target: No",
        "time": "25 Dec 2026, 01:12",
        "decision": "Stopped betting: 234 results, average -4.64",
    }]


def test_dashboard_shows_cheap_asks_and_weather_bets() -> None:
    with closing(_conn()) as connection:
        cheap_ask_book.initialize_cheap_ask_book(connection)
        weather.initialize(connection)
        connection.execute("""
            INSERT INTO cheap_ask_decisions (prediction_id, decided_at, ask, decision)
            VALUES (1, '2026-12-25T00:00:00+00:00', 0.50, 'bet')
        """)
        connection.execute("""
            INSERT INTO weather_paper_trades (market_slug, city, side, token_id, opened_at,
                   seconds_after_receipt, shares, cost, fee, settled_at, pnl)
            VALUES ('weather', 'city', 'yes', 'tok', '2026-12-25T00:00:00+00:00',
                    0, 10, 6.0, 0.2, '2026-12-25T01:00:00+00:00', 3.8)
        """)
        connection.commit()
        books = build_dashboard_state(connection)["crypto_overview"]["books"]

    assert {"name": "Cheap asks", "profit": "$0.00", "positions": 1} in books
    assert {"name": "Weather bets", "profit": "+$3.80", "positions": 0} in books


def _request_state(path):
    class Handler(_Handler):
        database_path = path

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        worker.start()
        try:
            with urlopen(f"http://127.0.0.1:{server.server_port}/api/state", timeout=3) as response:
                return json.load(response)
        finally:
            server.shutdown()
            worker.join()


@pytest.mark.parametrize("condition", ["missing", "locked", "empty"])
def test_forex_unavailable_does_not_break_the_dashboard(tmp_path, condition) -> None:
    crypto_path = tmp_path / "crypto_observations.db"
    with closing(_conn(crypto_path)):
        pass
    forex_path = tmp_path / "fx_demo.db"
    messages = {
        "missing": "The forex demo database is missing.",
        "locked": "The forex demo database is locked right now.",
        "empty": "No forex demo trades have been recorded yet.",
    }
    if condition == "missing":
        state = _request_state(crypto_path)
        assert not forex_path.exists()
    else:
        with closing(sqlite3.connect(forex_path)) as connection:
            if condition == "locked":
                connection.execute("BEGIN EXCLUSIVE")
            state = _request_state(crypto_path)

    assert state["forex_overview"]["message"] == messages[condition]
    assert state["crypto_overview"]["books"] == []
    assert state["latest_prices"] == []


def test_forex_waits_for_a_brief_write_lock(tmp_path) -> None:
    path = tmp_path / "fx_demo.db"
    with closing(sqlite3.connect(path, check_same_thread=False)) as writer:
        writer.execute("BEGIN EXCLUSIVE")
        release = Timer(0.05, writer.rollback)
        release.start()
        try:
            forex = _forex_overview(path, datetime.now(UTC))
        finally:
            release.join()

    assert forex["message"] == "No forex demo trades have been recorded yet."


def test_dashboard_never_opens_a_database_for_writing(tmp_path, monkeypatch) -> None:
    crypto_path = tmp_path / "crypto_observations.db"
    forex_path = tmp_path / "fx_demo.db"
    for path in (crypto_path, forex_path):
        with closing(_conn(path)):
            pass
    connect = sqlite3.connect
    opened = []

    def read_only(database, *args, **kwargs):
        opened.append(database)
        assert kwargs.get("uri") and database.endswith("?mode=ro")
        return connect(database, *args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", read_only)
    state = _request_state(crypto_path)

    assert opened == [f"{path.as_uri()}?mode=ro" for path in (crypto_path, forex_path)]
    assert state["forex_overview"]["message"] == "No forex demo trades have been recorded yet."


def test_dashboard_prices_seek_past_old_bars() -> None:
    with closing(_conn()) as connection:
        now = datetime.now(UTC)
        record_observations(connection, (
            _candle(venue="binance", open_time=(now - timedelta(hours=i)).isoformat(), close=100.0)
            for i in range(4_000)
        ), observed_at=(now - timedelta(minutes=5)).isoformat())
        record_observations(connection, [
            _candle(venue="binance", open_time=(now - timedelta(hours=1)).isoformat(), close=100.0),
            _candle(venue="bybit", open_time=(now + timedelta(seconds=1)).isoformat(),
                    close=None, degraded=True),
        ], observed_at=now.isoformat())
        # Abort if SQLite walks the entire series instead of stopping at the newest bars.
        connection.set_progress_handler(lambda: 1, 25_000)
        health = _collector_health(connection, now, expected_series=(("BTC-USD", "1h"),))
        assert health["healthy"]
        assert health["series"][0]["latest_bar_at"] == now.isoformat()
        assert health["series"][0]["last_seen_at"] == now.isoformat()
        assert _latest_prices(connection)[0]["open_time"] == now.isoformat()
        prices = _chart_prices(connection, "BTC-USD")
        assert len(prices) == 200
        assert prices[0]["time"] == (now - timedelta(hours=199)).isoformat()
