from contextlib import closing
from datetime import UTC, datetime, timedelta
import json
import os
from pathlib import Path
import sqlite3
from types import SimpleNamespace

import pytest

from andy_trader import (
    fx_calendar,
    fx_loop,
    fx_strategies,
    mt5_collector,
    mt5_demo_sender,
)
from andy_trader.store import Candle, connect, record_observations


pytestmark = pytest.mark.usefixtures("mt5_processes")


# Wednesday midday UTC (forex market open).
OPEN_NOW = datetime(2026, 6, 3, 12, 0, tzinfo=UTC)
# Saturday midday UTC (forex market closed).
CLOSED_NOW = datetime(2026, 6, 6, 12, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _isolate_price_venue():
    previous = os.environ.pop("FX_PRICE_VENUE", None)
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop("FX_PRICE_VENUE", None)
        else:
            os.environ["FX_PRICE_VENUE"] = previous


@pytest.fixture(autouse=True)
def _isolate_error_log(tmp_path, monkeypatch):
    monkeypatch.setattr(fx_loop, "ERROR_LOG", tmp_path / fx_loop.ERROR_LOG.name)


@pytest.fixture(autouse=True)
def _no_news_download(monkeypatch):
    monkeypatch.setattr(fx_loop.fx_calendar, "collect", lambda connection, now: {"error": "offline"})


class FakeMT5:
    ACCOUNT_TRADE_MODE_DEMO = 0
    ACCOUNT_TRADE_MODE_REAL = 2
    TIMEFRAME_H1 = 16385
    TIMEFRAME_D1 = 16408
    TRADE_ACTION_DEAL = 1
    ORDER_TYPE_BUY = 0
    ORDER_TYPE_SELL = 1
    ORDER_TIME_GTC = 0
    ORDER_FILLING_FOK = 0
    ORDER_FILLING_IOC = 1
    ORDER_FILLING_RETURN = 2
    TRADE_RETCODE_DONE = 10009
    TRADE_RETCODE_DONE_PARTIAL = 10010

    def __init__(
        self,
        *,
        trade_mode: int = 0,
        rates_by_tf: dict[int, list[dict]] | None = None,
        equity: float = 10_000.0,
    ):
        self.trade_mode = trade_mode
        self.rates_by_tf = rates_by_tf or {}
        self.equity = equity
        self.initialized = 0
        self.shutdown_calls = 0
        self.order_send_calls = 0

    def initialize(self, *, timeout: int) -> bool:
        self.initialized += 1
        return True

    def terminal_info(self):
        return SimpleNamespace(connected=True)

    def shutdown(self) -> None:
        self.shutdown_calls += 1

    def last_error(self) -> tuple[int, str]:
        return (-1, "fake error")

    def account_info(self):
        return SimpleNamespace(
            trade_mode=self.trade_mode,
            login=123456,
            server="DemoServer",
            balance=self.equity,
            equity=self.equity,
            leverage=50,
        )

    def symbol_select(self, symbol: str, enable: bool = True) -> bool:
        return True

    def symbol_info_tick(self, symbol: str):
        return None

    def symbol_info(self, symbol: str):
        return SimpleNamespace(
            name=symbol,
            digits=5,
            point=0.00001,
            trade_contract_size=100_000.0,
            volume_min=0.01,
            volume_max=10.0,
            volume_step=0.01,
            filling_mode=1,
            swap_mode=1,
            swap_long=-0.7,
            swap_short=-1.0,
        )

    def copy_rates_range(self, symbol: str, timeframe: int, start, end):
        return self.rates_by_tf.get(timeframe, [])

    def history_deals_get(self, *args, **kwargs):
        return ()

    def positions_get(self, *args, **kwargs):
        return ()

    def order_send(self, request):
        self.order_send_calls += 1
        raise AssertionError("unexpected order_send in test")


def _sample_mt5_config() -> dict[str, object]:
    return {
        "venue": "mt5_demo",
        "server_timezone": "UTC",
        "server_timezone_shift_hours": 0,
        "symbol_map": {"EUR-USD": "EURUSD"},
        "intervals": ["1h", "1d"],
        "history_days": 5,
    }


def _sample_config(tmp_path: Path) -> dict[str, object]:
    null_labels = [label for label, _ in fx_strategies.expand("seeded_random")]
    return {
        "venue": "mt5_demo",
        "symbol_map": {"EUR-USD": "EURUSD"},
        "instruments": ["EUR-USD"],
        "account_currency": "USD",
        "starting_equity": 10_000.0,
        "stop_out_fraction": 0.5,
        "assumed_half_spread_bps": {"EUR-USD": 1.0},
        "swap_bps_per_day": {"EUR-USD": {"long": 0.06, "short": 0.09}},
        "quote_to_account_rate": {"EUR-USD": 1.0},
        "excluded": {},
        "books": [
            {
                "id": "flat_x10",
                "mode": "flat",
                "leverage": 10.0,
                "margin_budget_per_slot": 500.0,
            },
            {
                "id": "shared_x20",
                "mode": "shared",
                "leverage": 20.0,
                "risk_fraction": 0.01,
                "stop_vol_multiple": 2.0,
                "target_vol_multiple": 3.0,
            },
        ],
        "blackout_minutes_before": 30.0,
        "blackout_minutes_after": 30.0,
        "blackout_min_impact": "high",
        "exposure_cap_units": 2.0,
        "kill_switch_path": str(tmp_path / "kill.switch"),
        "max_lots_per_order": 1.0,
        "max_leverage": 20.0,
        "max_orders_per_hour": 12,
        "max_price_drift_bps": 10.0,
        "expiry_seconds": 300.0,
        "magic": 202612,
        "deviation_points": 20,
        "daily_loss_cap": 250.0,
        "reconcile_after_seconds": 60.0,
        "gate": {
            "round_trip_cost_bps": 2.0,
            "min_effective_days": 20.0,
            "recent_days": 5.0,
            "null_labels": null_labels,
        },
        "lifecycle": {
            "min_settled": 30,
            "alpha": 0.05,
            "recent_n": 10,
        },
    }


def _learner_config():
    path = Path(__file__).resolve().parents[1] / "config" / "fx_demo.json"
    settings = json.loads(path.read_text(encoding="utf-8"))["learner"]
    settings.pop("decided_by", None)  # these tests are about the strategies, not about Opus
    # The made-up prices move so much that the live risk would size orders under the smallest lot.
    return {**settings, "risk_fraction": 0.005}


def _write_configs_and_db(tmp_path: Path, config: dict[str, object] | None = None):
    cfg = _sample_config(tmp_path) if config is None else config
    mt5_cfg = _sample_mt5_config()
    cfg_path = tmp_path / "demo_config.json"
    mt5_path = tmp_path / "mt5_config.json"
    db_path = tmp_path / "exec.db"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    mt5_path.write_text(json.dumps(mt5_cfg), encoding="utf-8")
    with closing(connect(db_path)) as conn:
        fx_loop.init_tables(conn)
        conn.commit()
    return cfg_path, mt5_path, db_path, cfg, mt5_cfg


def _seed_daily_bars(connection: sqlite3.Connection, instrument: str, venue: str, days: int = 35):
    start = OPEN_NOW - timedelta(days=days + 10)
    candles = []
    day = start
    price = 1.1000
    while len(candles) < days:
        if day.weekday() < 5:
            price *= 1.0005 if len(candles) % 2 == 0 else 0.9997
            candles.append(
                Candle(
                    instrument=instrument,
                    venue=venue,
                    interval="1d",
                    open_time=day.replace(hour=0, minute=0, second=0, microsecond=0).isoformat(),
                    open=price,
                    high=price * 1.001,
                    low=price * 0.999,
                    close=price,
                    volume=100.0,
                )
            )
        day += timedelta(days=1)
    record_observations(connection, candles, observed_at=OPEN_NOW.isoformat())


def _recording_steps(order: list[str], *, overrides: dict | None = None) -> dict:
    overrides = overrides or {}
    steps = {}
    for name in fx_loop.STEP_ORDER:
        if name in overrides:
            steps[name] = overrides[name]
        else:
            def _make(step_name: str):
                def _fn(ctx):
                    order.append(step_name)
                    return f"{step_name} ok"
                return _fn
            steps[name] = _make(name)
    return steps


def test_step_order_and_audit_rows(tmp_path):
    _, _, db_path, cfg, mt5_cfg = _write_configs_and_db(tmp_path)
    order: list[str] = []
    steps = _recording_steps(order)

    with closing(connect(db_path)) as conn:
        results = fx_loop.run_loop(conn, cfg, mt5_cfg, OPEN_NOW, steps=steps)
        rows = conn.execute(
            "SELECT run_id, step, ok, detail, started_at, finished_at FROM fx_loop_runs ORDER BY id"
        ).fetchall()

    expected = ["collect", "signals", "volatility", "gate", "book", "learner", "intents", "sender"]
    assert order == expected
    assert [r.step for r in results] == expected
    assert all(r.ok and not r.fatal for r in results)
    assert len(rows) == len(expected)
    assert [row[1] for row in rows] == expected
    assert all(row[2] == 1 for row in rows)
    assert len({row[0] for row in rows}) == 1


@pytest.mark.parametrize("failing_step", ["collect", "signals", "gate", "book", "intents"])
def test_prerequisite_failure_runs_readonly_steps_and_skips_sender(tmp_path, failing_step):
    cfg_path, mt5_path, db_path, cfg, _ = _write_configs_and_db(tmp_path)
    order: list[str] = []
    sender_called = []

    def fail_step(ctx):
        order.append(failing_step)
        raise RuntimeError(f"{failing_step} boom")

    def fake_sender(ctx):
        sender_called.append(True)
        return "sent"

    steps = _recording_steps(order, overrides={failing_step: fail_step, "sender": fake_sender})

    rc = fx_loop.main(
        [
            "--config", str(cfg_path),
            "--mt5-config", str(mt5_path),
            "--db", str(db_path),
            "--now", OPEN_NOW.isoformat(),
            "--lock-stale-seconds", "3600",
        ],
        steps=steps,
    )
    assert rc == 0
    assert sender_called == []
    assert order == ["collect", "signals", "volatility", "gate", "book", "learner", "intents"]

    with closing(sqlite3.connect(db_path)) as conn:
        rows = conn.execute("SELECT step, ok, detail FROM fx_loop_runs ORDER BY id").fetchall()
    by_step = {step: (ok, detail) for step, ok, detail in rows}
    assert by_step[failing_step][0] == 0
    assert f"{failing_step} boom" in by_step[failing_step][1]
    assert by_step["sender"][0] == 0
    assert by_step["sender"][1] == f"skipped: {failing_step}"


def test_volatility_failure_does_not_skip_sender(tmp_path):
    cfg_path, mt5_path, db_path, _, _ = _write_configs_and_db(tmp_path)
    order: list[str] = []

    def fail_vol(ctx):
        order.append("volatility")
        raise RuntimeError("vol boom")

    steps = _recording_steps(order, overrides={"volatility": fail_vol})
    rc = fx_loop.main(
        [
            "--config", str(cfg_path),
            "--mt5-config", str(mt5_path),
            "--db", str(db_path),
            "--now", OPEN_NOW.isoformat(),
            "--lock-stale-seconds", "3600",
        ],
        steps=steps,
    )
    assert rc == 0
    assert order == list(fx_loop.STEP_ORDER)

    with closing(sqlite3.connect(db_path)) as conn:
        by_step = dict(conn.execute("SELECT step, ok FROM fx_loop_runs").fetchall())
    assert by_step["volatility"] == 0
    assert by_step["sender"] == 1


def test_learner_failure_is_audited_without_blocking_sender(tmp_path, monkeypatch):
    _, _, db_path, cfg, mt5_cfg = _write_configs_and_db(tmp_path)
    cfg["learner"] = _learner_config()
    mt5_cfg.update(server_timezone="America/New_York", server_timezone_shift_hours=7)

    def fail(connection, config, now, server_utc_offset_hours):
        raise RuntimeError(f"unavailable at broker offset {server_utc_offset_hours}")

    monkeypatch.setattr(fx_loop.fx_learner, "run_once", fail)
    order = []
    steps = _recording_steps(order)
    del steps["learner"]
    with closing(connect(db_path)) as conn:
        fx_loop.run_loop(conn, cfg, mt5_cfg, OPEN_NOW, steps=steps)
        row = conn.execute(
            "SELECT ok, detail FROM fx_loop_runs WHERE step = 'learner'"
        ).fetchone()
        assert tuple(row) == (0, "unavailable at broker offset 3.0")
    assert order[-2:] == ["intents", "sender"]


def test_non_demo_account_at_learner_stops_before_intents_and_sender(tmp_path, monkeypatch):
    _, _, db_path, cfg, mt5_cfg = _write_configs_and_db(tmp_path)
    cfg["learner"] = _learner_config()
    real_account = FakeMT5(trade_mode=FakeMT5.ACCOUNT_TRADE_MODE_REAL)
    monkeypatch.setattr(mt5_collector, "_mt5", lambda: real_account)
    steps = _recording_steps([])
    del steps["learner"]
    with closing(connect(db_path)) as conn:
        fx_loop._init_all_tables(conn)
        results = fx_loop.run_loop(conn, cfg, mt5_cfg, OPEN_NOW, steps=steps)
    assert results[-1].step == "learner" and results[-1].fatal
    assert "demo" in results[-1].detail.lower()
    assert real_account.shutdown_calls == 1


@pytest.mark.parametrize(
    ("running", "reason"),
    [(False, "MT5 is closed"), (True, "MT5 did not connect within 60 seconds")],
)
def test_unavailable_terminal_skips_price_dependent_steps(
    tmp_path, monkeypatch, capsys, mt5_processes, running, reason,
):
    cfg = _sample_config(tmp_path)
    cfg["learner"] = _learner_config()
    cfg_path, mt5_path, db_path, _, _ = _write_configs_and_db(tmp_path, cfg)
    if not running:
        mt5_processes.stdout = b"INFO: No tasks are running which match the specified criteria."
    fake = FakeMT5()
    monkeypatch.setattr(mt5_collector, "_mt5", lambda: fake)
    monkeypatch.setattr(fake, "terminal_info", lambda: SimpleNamespace(connected=False))
    waits = []
    monkeypatch.setattr(mt5_collector, "time", SimpleNamespace(
        monotonic=lambda: sum(waits), sleep=waits.append,
    ))

    rc = fx_loop.main([
        "--config", str(cfg_path), "--mt5-config", str(mt5_path),
        "--db", str(db_path), "--now", OPEN_NOW.isoformat(),
        "--lock-stale-seconds", "3600",
    ])

    assert rc == 0
    assert fake.initialized == fake.shutdown_calls == int(running)
    assert sum(waits) == (60 if running else 0)
    assert fake.order_send_calls == 0
    assert f"collect: skipped ({reason})" in capsys.readouterr().out
    with closing(connect(db_path)) as conn:
        rows = conn.execute("SELECT step, ok, detail FROM fx_loop_runs ORDER BY id").fetchall()
        assert not conn.execute("SELECT 1 FROM crypto_observations").fetchall()
    assert [step for step, _, _ in rows] == list(fx_loop.STEP_ORDER)
    assert [step for step, ok, _ in rows if ok] == ["signals", "volatility", "gate"]
    assert all(detail == f"skipped: {reason}" for _, ok, detail in rows if not ok)


def test_failed_download_blocks_only_new_trades_on_that_traded_pair(tmp_path, monkeypatch):
    _, _, db_path, cfg, mt5_cfg = _write_configs_and_db(tmp_path)
    cfg["instruments"] = ["EUR-USD", "GBP-USD"]
    mt5_cfg["symbol_map"] = {"EUR-USD": "EURUSD", "GBP-USD": "GBPUSD", "EUR-JPY": "EURJPY"}
    monkeypatch.setenv("FX_PRICE_VENUE", cfg["venue"])
    bar = {"time": (OPEN_NOW - timedelta(hours=2)).timestamp(), "open": 1.1, "high": 1.1, "low": 1.1,
           "close": 1.1, "tick_volume": 10, "spread": 1}

    class PartlyFailingMT5(FakeMT5):
        def copy_rates_range(self, symbol, timeframe, start, end):
            return [] if symbol in ("GBPUSD", "EURJPY") else [bar]

    fake_mt5 = PartlyFailingMT5()
    monkeypatch.setattr(mt5_collector, "_mt5", lambda: fake_mt5)
    monkeypatch.setattr(mt5_collector.time, "sleep", lambda _: None)

    def add_intents_then_run_real_step(ctx):
        conn = ctx["connection"]
        for instrument, action, price in (("GBP-USD", "open", 1.25), ("GBP-USD", "close", 1.25),
                                          ("EUR-USD", "open", 1.1)):
            conn.execute(
                """
                INSERT INTO fx_order_intents (
                    source, book_id, slot, action, instrument, label, side, lots,
                    leverage, stop_price, target_price, reference_price, created_at, expires_at
                ) VALUES ('fx_learner', 'learner', ?, ?, ?, 'momentum(lookback=20)', 'long', 0.1,
                          10.0, NULL, NULL, ?, ?, ?)
                """,
                (f"{action}|{instrument}", action, instrument, price, OPEN_NOW.isoformat(),
                 (OPEN_NOW + timedelta(minutes=5)).isoformat()),
            )
        return fx_loop._step_intents(ctx)

    sender_calls = []
    steps = _recording_steps([], overrides={
        "intents": add_intents_then_run_real_step,
        "sender": lambda ctx: sender_calls.append(True),
    })
    del steps["collect"]

    with closing(connect(db_path)) as conn:
        fx_loop._init_all_tables(conn)
        prior_day = (OPEN_NOW - timedelta(days=1)).replace(hour=0).isoformat()
        record_observations(conn, [
            Candle("EUR-USD", "mt5_demo", "1d", prior_day, 1.1, 1.1, 1.1, 1.1, 1.0),
            Candle("GBP-USD", "mt5_demo", "1d", prior_day, 1.25, 1.25, 1.25, 1.25, 1.0),
        ], observed_at=OPEN_NOW.isoformat())
        results = fx_loop.run_loop(conn, cfg, mt5_cfg, OPEN_NOW, steps=steps)
        decisions = {
            slot: (decision, reasons)
            for slot, decision, reasons in conn.execute(
                """SELECT i.slot, d.decision, d.reasons FROM fx_order_decisions d
                   JOIN fx_order_intents i ON i.id = d.intent_id"""
            )
        }

    # EUR-JPY is collected but not traded, so its failure does not count.
    assert results[0].step == "collect" and results[0].ok
    assert results[0].detail.endswith("new_trades_blocked=GBP-USD")
    assert sender_calls == [True]
    assert decisions == {
        "open|GBP-USD": ("rejected", "price download failed for GBP-USD"),
        "close|GBP-USD": ("would_send", ""),
        "open|EUR-USD": ("would_send", ""),
    }


def test_clock_mismatch_blocks_bars_and_opens_but_allows_closes(tmp_path, monkeypatch, capsys):
    now = datetime(2027, 3, 14, 22, tzinfo=UTC)
    cfg = _sample_config(tmp_path)
    cfg["books"] = cfg["books"][:1]
    cfg["learner"] = _learner_config()
    cfg_path, mt5_path, db_path, _, mt5_cfg = _write_configs_and_db(tmp_path, cfg)
    mt5_cfg.update(server_timezone="America/New_York", server_timezone_shift_hours=7)
    mt5_path.write_text(json.dumps(mt5_cfg), encoding="utf-8")
    monkeypatch.setenv("FX_PRICE_VENUE", cfg["venue"])

    ticks = []
    fake = FakeMT5()

    def tick(symbol):
        ticks.append(symbol)
        return SimpleNamespace(time=(now + timedelta(hours=2, seconds=-5)).timestamp())

    monkeypatch.setattr(fake, "symbol_info_tick", tick)
    monkeypatch.setattr(fake, "copy_rates_range", lambda *_: pytest.fail("requested bars with a wrong clock"))
    monkeypatch.setattr(mt5_collector, "_mt5", lambda: fake)
    sent = []
    monkeypatch.setattr(mt5_demo_sender, "send_one",
                        lambda conn, mt5, intent, config, now: sent.append(intent["action"]))
    label = "momentum(lookback=20)"
    pick = SimpleNamespace(label=label, score=1.0, trade_count=30, target=1, close=1.1, daily_move=0.01)
    monkeypatch.setattr(fx_loop.fx_learner, "_pick", lambda *_: pick)

    with closing(connect(db_path)) as conn:
        fx_loop._init_all_tables(conn)
        fx_loop.fx_forward.settle_signals(conn, now)
        prior_close = "2027-03-12T00:00:00+00:00"
        record_observations(conn, [
            Candle("EUR-USD", "mt5_demo", "1d", prior_close, 1.1, 1.1, 1.1, 1.1, 1.0),
        ], observed_at=now.isoformat())
        conn.execute("""
            INSERT INTO fx_signals (instrument, label, close_date, position, reference_close, created_at)
            VALUES ('EUR-USD', ?, '2027-03-12', 1, 1.1, ?)
        """, (label, now.isoformat()))
        before = now - timedelta(minutes=1)
        fx_loop.fx_book.run_cycle(conn, cfg, before, [label], instruments=cfg["instruments"],
                                  calendar_check=lambda *_: True)
        assert fx_loop.fx_orders.create_intents(conn, "flat_x10", before, expiry_seconds=300) == 1
        with conn:
            conn.execute("""
                INSERT INTO fx_order_decisions (intent_id, checked_at, decision, reasons)
                SELECT id, created_at, 'would_send', '' FROM fx_order_intents
            """)
            conn.execute("UPDATE fx_signals SET position = -1")

    assert fx_loop.main([
        "--config", str(cfg_path), "--mt5-config", str(mt5_path), "--db", str(db_path),
        "--now", now.isoformat(), "--lock-stale-seconds", "3600",
    ], steps={
        "signals": lambda ctx: None,
        "volatility": lambda ctx: None,
        "gate": lambda ctx: ctx.update(eligible=[label]),
    }) == 0
    assert ticks == ["EURUSD"]
    assert sent == ["close"]
    assert capsys.readouterr().out.count("Check server_timezone") == 1
    error_line, = fx_loop.ERROR_LOG.read_text(encoding="utf-8").splitlines()
    assert "configured 3h, observed 2h" in json.loads(error_line)["error"]
    assert json.loads(mt5_path.read_text(encoding="utf-8")) == mt5_cfg
    with closing(sqlite3.connect(db_path)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM crypto_observations").fetchone() == (1,)
        assert conn.execute("SELECT side, closed FROM fx_book_positions").fetchall() == [("long", 1)]
        assert conn.execute("SELECT action, reason FROM fx_learner_decisions").fetchall() == [
            ("skip", "broker clock mismatch"),
        ]


def test_non_demo_account_at_collect_stops_run_and_exits_nonzero(tmp_path, monkeypatch):
    cfg_path, mt5_path, db_path, _, _ = _write_configs_and_db(tmp_path)
    fake_mt5 = FakeMT5(trade_mode=FakeMT5.ACCOUNT_TRADE_MODE_REAL)
    monkeypatch.setattr(mt5_collector, "_mt5", lambda: fake_mt5)

    later_steps_called = []
    steps = {
        name: (lambda n: (lambda ctx: later_steps_called.append(n)))(name)
        for name in fx_loop.STEP_ORDER
        if name != "collect"
    }

    rc = fx_loop.main(
        [
            "--config", str(cfg_path),
            "--mt5-config", str(mt5_path),
            "--db", str(db_path),
            "--now", OPEN_NOW.isoformat(),
            "--lock-stale-seconds", "3600",
        ],
        steps=steps,
    )
    assert rc == 1
    assert fake_mt5.shutdown_calls == 1
    assert later_steps_called == []

    with closing(sqlite3.connect(db_path)) as conn:
        rows = conn.execute("SELECT step, ok, detail FROM fx_loop_runs ORDER BY id").fetchall()
    assert len(rows) == 1
    assert rows[0][0] == "collect"
    assert rows[0][1] == 0
    assert "demo" in rows[0][2].lower()


@pytest.mark.parametrize("exc_cls", [RuntimeError, mt5_demo_sender.DemoAccountError])
def test_sender_exception_is_recorded_and_exits_nonzero(tmp_path, exc_cls):
    cfg_path, mt5_path, db_path, _, _ = _write_configs_and_db(tmp_path)
    order: list[str] = []

    def exploding_sender(ctx):
        order.append("sender")
        raise exc_cls("sender failed")

    steps = _recording_steps(order, overrides={"sender": exploding_sender})
    rc = fx_loop.main(
        [
            "--config", str(cfg_path),
            "--mt5-config", str(mt5_path),
            "--db", str(db_path),
            "--now", OPEN_NOW.isoformat(),
            "--lock-stale-seconds", "3600",
        ],
        steps=steps,
    )
    assert rc == 1
    assert order == list(fx_loop.STEP_ORDER)

    with closing(sqlite3.connect(db_path)) as conn:
        row = conn.execute(
            "SELECT ok, detail FROM fx_loop_runs WHERE step = 'sender'"
        ).fetchone()
    assert row == (0, "sender failed")


def test_clean_run_exits_zero_and_sets_price_venue_before_steps(tmp_path, capsys):
    cfg_path, mt5_path, db_path, _, _ = _write_configs_and_db(tmp_path)
    seen_venues: list[str | None] = []
    order: list[str] = []

    def check_venue(ctx):
        order.append("signals")
        seen_venues.append(os.environ.get("FX_PRICE_VENUE"))
        return "signals ok"

    steps = _recording_steps(order, overrides={"signals": check_venue})
    rc = fx_loop.main(
        [
            "--config", str(cfg_path),
            "--mt5-config", str(mt5_path),
            "--db", str(db_path),
            "--now", OPEN_NOW.isoformat(),
            "--lock-stale-seconds", "3600",
        ],
        steps=steps,
    )
    assert rc == 0
    assert seen_venues == ["mt5_demo"]
    out = capsys.readouterr().out
    assert "collect: ok" in out
    assert "sender: ok" in out
    assert "8/8 steps ok" in out


def test_main_refuses_missing_database_and_invalid_config(tmp_path, capsys):
    cfg_path, mt5_path, db_path, cfg, _ = _write_configs_and_db(tmp_path)
    missing_db = tmp_path / "does_not_exist.db"

    rc = fx_loop.main([
        "--config", str(cfg_path),
        "--mt5-config", str(mt5_path),
        "--db", str(missing_db),
        "--now", OPEN_NOW.isoformat(),
        "--lock-stale-seconds", "3600",
    ])
    assert rc == 1
    assert not missing_db.exists()
    assert "does not exist" in capsys.readouterr().err.lower()

    for missing_key in ("magic", "lifecycle", "instruments"):
        bad_cfg = dict(cfg)
        bad_cfg.pop(missing_key)
        bad_path = tmp_path / f"bad_{missing_key}.json"
        bad_path.write_text(json.dumps(bad_cfg), encoding="utf-8")

        rc = fx_loop.main([
            "--config", str(bad_path),
            "--mt5-config", str(mt5_path),
            "--db", str(db_path),
            "--now", OPEN_NOW.isoformat(),
            "--lock-stale-seconds", "3600",
        ])
        assert rc == 1
        err = capsys.readouterr().err
        assert missing_key in err


def test_invalid_present_learner_config_fails_at_startup(tmp_path, capsys):
    cfg = _sample_config(tmp_path)
    cfg["learner"] = {**_learner_config(), "half_life_bars": 0}
    cfg_path, mt5_path, db_path, _, _ = _write_configs_and_db(tmp_path, cfg)
    rc = fx_loop.main([
        "--config", str(cfg_path), "--mt5-config", str(mt5_path),
        "--db", str(db_path), "--now", OPEN_NOW.isoformat(), "--lock-stale-seconds", "3600",
    ])
    assert rc == 1
    assert "Invalid config:" in capsys.readouterr().err
    with closing(connect(db_path)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM fx_loop_runs").fetchone()[0] == 0


def test_lock_fresh_skips_stale_replaces_and_releases_on_exception(tmp_path, monkeypatch, capsys):
    cfg_path, mt5_path, db_path, _, _ = _write_configs_and_db(tmp_path)
    lock_path = Path(f"{db_path}.lock")

    # Fresh lock makes a second run skip with exit 0 and zero steps.
    assert fx_loop.acquire_lock(lock_path, OPEN_NOW, stale_after_seconds=3600) is True
    called = []
    steps = _recording_steps(called)
    rc = fx_loop.main(
        [
            "--config", str(cfg_path),
            "--mt5-config", str(mt5_path),
            "--db", str(db_path),
            "--now", (OPEN_NOW + timedelta(minutes=10)).isoformat(),
            "--lock-stale-seconds", "3600",
        ],
        steps=steps,
    )
    assert rc == 0
    assert called == []
    assert "skipped" in capsys.readouterr().out.lower()
    assert lock_path.exists()

    # Stale lock is replaced and released cleanly after the run.
    rc = fx_loop.main(
        [
            "--config", str(cfg_path),
            "--mt5-config", str(mt5_path),
            "--db", str(db_path),
            "--now", (OPEN_NOW + timedelta(hours=2)).isoformat(),
            "--lock-stale-seconds", "3600",
        ],
        steps=steps,
    )
    assert rc == 0
    assert called == list(fx_loop.STEP_ORDER)
    assert not lock_path.exists()

    # Lock is released even when a step raises (including fatal sender error).
    def boom(ctx):
        raise RuntimeError("boom")

    rc = fx_loop.main(
        [
            "--config", str(cfg_path),
            "--mt5-config", str(mt5_path),
            "--db", str(db_path),
            "--now", (OPEN_NOW + timedelta(hours=3)).isoformat(),
            "--lock-stale-seconds", "3600",
        ],
        steps=_recording_steps([], overrides={"sender": boom}),
    )
    assert rc == 1
    assert not lock_path.exists()

    # Lock is also released if run_loop itself raises an unhandled error.
    monkeypatch.setattr(fx_loop, "run_loop", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("crash")))
    with pytest.raises(RuntimeError, match="crash"):
        fx_loop.main([
            "--config", str(cfg_path),
            "--mt5-config", str(mt5_path),
            "--db", str(db_path),
            "--now", (OPEN_NOW + timedelta(hours=4)).isoformat(),
            "--lock-stale-seconds", "3600",
        ])
    assert not lock_path.exists()


def test_empty_eligible_still_runs_book_and_calls_sender(tmp_path, monkeypatch):
    cfg_path, mt5_path, db_path, _, _ = _write_configs_and_db(tmp_path)

    with closing(connect(db_path)) as conn:
        _seed_daily_bars(conn, "EUR-USD", "mt5_demo", days=35)

    # Closed market returns empty rates without failing collect; all real steps run end-to-end.
    fake_mt5 = FakeMT5(trade_mode=FakeMT5.ACCOUNT_TRADE_MODE_DEMO, rates_by_tf={})
    monkeypatch.setattr(mt5_collector, "_mt5", lambda: fake_mt5)

    sender_invocations = []
    real_run_once = mt5_demo_sender.run_once

    def spy_run_once(connection, config, now, server_utc_offset_hours):
        sender_invocations.append(now)
        return real_run_once(connection, config, now, server_utc_offset_hours)

    monkeypatch.setattr(mt5_demo_sender, "run_once", spy_run_once)

    rc = fx_loop.main([
        "--config", str(cfg_path),
        "--mt5-config", str(mt5_path),
        "--db", str(db_path),
        "--now", CLOSED_NOW.isoformat(),
        "--lock-stale-seconds", "3600",
    ])
    assert rc == 0
    assert len(sender_invocations) == 1
    assert fake_mt5.order_send_calls == 0

    with closing(sqlite3.connect(db_path)) as conn:
        rows = conn.execute("SELECT step, ok, detail FROM fx_loop_runs ORDER BY id").fetchall()
        book_logs = conn.execute("SELECT action, reason FROM fx_book_log").fetchall()

    assert [step for step, _, _ in rows] == list(fx_loop.STEP_ORDER)
    assert all(ok == 1 for _, ok, _ in rows)
    by_step = {step: detail for step, _, detail in rows}
    assert by_step["gate"].startswith("eligible=0/")
    assert by_step["learner"] == "off"
    assert any(action == "blocked" and "no eligible label" in reason for action, reason in book_logs)


@pytest.mark.parametrize("skip_first_sender", [False, True])
def test_full_loop_fills_latest_learner_open_with_empty_gate(tmp_path, monkeypatch, skip_first_sender):
    _, _, db_path, cfg, mt5_cfg = _write_configs_and_db(tmp_path)
    cfg["learner"] = _learner_config()
    if skip_first_sender:
        instruments = ["EUR-USD", "GBP-USD", "USD-JPY", "AUD-USD", "USD-CAD", "USD-CHF", "NZD-USD", "XAU-USD"]
        cfg.update(
            instruments=instruments,
            symbol_map={pair: pair.replace("-", "") for pair in instruments},
            quote_to_account_rate=dict.fromkeys(instruments, 1.0),
            assumed_half_spread_bps=dict.fromkeys(instruments, 1.0),
            swap_bps_per_day={pair: {"long": 0.0, "short": 0.0} for pair in instruments},
            exposure_cap_units=10.0,
        )
        mt5_cfg["symbol_map"] = cfg["symbol_map"]
    mt5_cfg["history_days"] = 20
    monkeypatch.setenv("FX_PRICE_VENUE", cfg["venue"])

    hourly = []
    price = 1.1
    for hours_ago in range(480, 0, -1):
        start = OPEN_NOW - timedelta(hours=hours_ago)
        opening = price
        price *= 1.0003 if hours_ago % 2 else 1.0001
        hourly.append({
            "time": start.timestamp(), "open": opening, "low": opening, "high": price,
            "close": price, "tick_volume": 100, "spread": 1,
        })
    daily = [{**hourly[-1], "time": (OPEN_NOW - timedelta(days=1)).replace(hour=0).timestamp()}]

    class FillingMT5(FakeMT5):
        reverse_nzd = False

        def copy_rates_range(self, symbol, timeframe, start, end):
            if self.reverse_nzd and symbol == "NZDUSD" and timeframe == self.TIMEFRAME_H1:
                return [
                    {**bar, "open": 3 - bar["open"], "close": 3 - bar["close"],
                     "high": 3 - bar["low"], "low": 3 - bar["high"]}
                    for bar in hourly
                ]
            return super().copy_rates_range(symbol, timeframe, start, end)

        def symbol_info_tick(self, symbol):
            bid = 3 - price if self.reverse_nzd and symbol == "NZDUSD" else price
            return SimpleNamespace(bid=bid, ask=bid + 0.00001)

        def order_check(self, request):
            return SimpleNamespace(retcode=0)

        def order_send(self, request):
            self.order_send_calls += 1
            return SimpleNamespace(
                retcode=self.TRADE_RETCODE_DONE, order=101, deal=102,
                price=request["price"], volume=request["volume"],
            )

    fake = FillingMT5(rates_by_tf={FakeMT5.TIMEFRAME_H1: hourly, FakeMT5.TIMEFRAME_D1: daily})
    monkeypatch.setattr(mt5_collector, "_mt5", lambda: fake)
    with closing(connect(db_path)) as conn:
        fx_loop._init_all_tables(conn)
        now = OPEN_NOW
        if skip_first_sender:
            results = fx_loop.run_loop(
                conn, cfg, mt5_cfg, now,
                steps={"signals": lambda ctx: (False, "price request failed")},
            )
            assert results[-1].detail == "skipped: signals"
            assert fake.order_send_calls == 0
            approved = conn.execute("""
                SELECT i.instrument, i.side FROM fx_order_intents i
                JOIN fx_order_decisions d ON d.intent_id = i.id
                WHERE i.source = 'fx_learner' AND d.decision = 'would_send'
            """).fetchall()
            assert sorted(map(tuple, approved)) == sorted((pair, "long") for pair in instruments)
            fake.reverse_nzd = True
            now += timedelta(minutes=1)
        results = fx_loop.run_loop(conn, cfg, mt5_cfg, now)
        assert all(r.ok for r in results), results
        assert next(r.detail for r in results if r.step == "gate").startswith("eligible=0/")
        fills = conn.execute(
            """SELECT i.source, i.book_id, f.action, f.side, f.symbol, i.created_at
               FROM fx_demo_fills f JOIN fx_order_intents i ON i.id = f.intent_id"""
        ).fetchall()
    assert sorted(map(tuple, fills)) == sorted(
        ("fx_learner", "learner", "open",
         "short" if pair == "NZD-USD" else "long", symbol, now.isoformat())
        for pair, symbol in cfg["symbol_map"].items()
    )
    assert fake.order_send_calls == len(cfg["instruments"])


def test_fx_loop_source_never_touches_broker_order_or_position_apis():
    source = Path(fx_loop.__file__).read_text(encoding="utf-8")
    for forbidden in ("order_send", "MetaTrader5", "orders_get", "positions_get"):
        assert forbidden not in source, f"fx_loop.py must not contain {forbidden!r}"


def test_missing_news_calendar_is_named_in_the_intents_log_line(tmp_path):
    _, _, db_path, cfg, _ = _write_configs_and_db(tmp_path)
    with closing(connect(db_path)) as conn:
        fx_loop._init_all_tables(conn)
        context = {"connection": conn, "config": cfg, "now": OPEN_NOW, "failed_pairs": []}
        assert fx_loop._step_intents(context) == (
            "created=0 would_send=0 rejected=0 news calendar not updated: offline news calendar missing")


def test_loop_fills_the_news_calendar_and_survives_a_broken_feed(tmp_path, monkeypatch):
    _, _, db_path, cfg, _ = _write_configs_and_db(tmp_path)
    event = {"title": "Rate Decision", "country": "USD", "impact": "High", "date": OPEN_NOW.isoformat()}
    with closing(connect(db_path)) as conn:
        fx_loop._init_all_tables(conn)
        context = {"connection": conn, "config": cfg, "now": OPEN_NOW, "failed_pairs": []}
        monkeypatch.setattr(fx_loop.fx_calendar, "collect", lambda connection, now: {
            "inserted": fx_calendar.record_events(connection, fx_calendar.parse_events([event])[0], now)[0]})
        assert fx_loop._step_intents(context) == "created=0 would_send=0 rejected=0"
        assert fx_calendar.instrument_blackout(
            conn, "EUR-USD", OPEN_NOW, minutes_before=30, minutes_after=15, min_impact="high")

        def broken(connection, now):
            raise ValueError("not JSON")

        monkeypatch.setattr(fx_loop.fx_calendar, "collect", broken)
        assert fx_loop._step_intents(context).endswith("news calendar not updated: ValueError")
