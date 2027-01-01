from contextlib import closing
from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

from andy_trader import fx_book, fx_orders, mt5_collector, mt5_demo_sender
from andy_trader.store import Candle, connect, record_observations


pytestmark = pytest.mark.usefixtures("mt5_processes")


NOW = datetime(2026, 2, 10, 14, 0, tzinfo=UTC)  # 09:00 America/New_York
LABEL = "momentum(lookback=20)"
NULL_LABEL = "seeded_random(seed=0)"


def make_config(tmp_path: Path, **overrides) -> dict:
    config = {
        "venue": "mt5_demo",
        "symbol_map": {"EUR-USD": "EURUSD", "XAU-USD": "XAUUSD"},
        "magic": 202612,
        "deviation_points": 20,
        "daily_loss_cap": 250.0,
        "reconcile_after_seconds": 60,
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
        "gate": {
            "round_trip_cost_bps": 2.0,
            "min_effective_days": 10,
            "recent_days": 5,
            "null_labels": [NULL_LABEL],
        },
    }
    config.update(overrides)
    return config


def make_spec(symbol: str = "EURUSD", **overrides) -> SimpleNamespace:
    fields = {
        "name": symbol,
        "volume_min": 0.01,
        "volume_max": 10.0,
        "volume_step": 0.01,
        "filling_mode": 3,  # FOK | IOC
    }
    fields.update(overrides)
    return SimpleNamespace(**fields)


def write_mt5_config(tmp_path: Path) -> Path:
    path = tmp_path / "mt5.json"
    path.write_text(json.dumps({
        "venue": "mt5_demo",
        "server_timezone": "America/New_York",
        "server_timezone_shift_hours": 7,
        "symbol_map": {"EUR-USD": "EURUSD"},
        "intervals": ["1h"],
        "history_days": 5,
    }), encoding="utf-8")
    return path


class FakeMT5:
    ACCOUNT_TRADE_MODE_DEMO = 0
    ACCOUNT_TRADE_MODE_CONTEST = 1
    ACCOUNT_TRADE_MODE_REAL = 2

    TRADE_ACTION_DEAL = 1
    ORDER_TYPE_BUY = 0
    ORDER_TYPE_SELL = 1
    ORDER_TIME_GTC = 0

    SYMBOL_FILLING_FOK = 1
    SYMBOL_FILLING_IOC = 2
    SYMBOL_TRADE_EXECUTION_EXCHANGE = 3

    ORDER_FILLING_FOK = 0
    ORDER_FILLING_IOC = 1
    ORDER_FILLING_RETURN = 2

    TRADE_RETCODE_DONE = 10009
    TRADE_RETCODE_DONE_PARTIAL = 10010
    TRADE_RETCODE_REJECT = 10006
    TRADE_RETCODE_TIMEOUT = 10012
    TRADE_RETCODE_NO_MONEY = 10019

    def __init__(
        self,
        *,
        init_ok: bool = True,
        account: object = "default",
        specs: dict[str, object] | None = None,
        ticks: dict[str, object] | None = None,
        positions: list[object] | None = None,
        deals: list[object] | None = None,
        check_result: object = "default",
        on_check=None,
        send_result: object = "default",
        send_exc: Exception | None = None,
        on_send=None,
        reconcile_exc: Exception | None = None,
    ):
        self.init_ok = init_ok
        if account == "default":
            self._account = SimpleNamespace(
                login=123456,
                server="Demo-Server",
                trade_mode=self.ACCOUNT_TRADE_MODE_DEMO,
                equity=10_000.0,
            )
        else:
            self._account = account
        self._specs = specs if specs is not None else {"EURUSD": make_spec("EURUSD")}
        self._ticks = (
            ticks
            if ticks is not None
            else {"EURUSD": SimpleNamespace(bid=1.09995, ask=1.10005)}
        )
        self._positions = list(positions) if positions is not None else []
        self._deals = list(deals) if deals is not None else []
        self._check_result = (
            SimpleNamespace(retcode=0, comment="Done")
            if check_result == "default"
            else check_result
        )
        self._on_check = on_check
        self._send_result = send_result
        self._send_exc = send_exc
        self._on_send = on_send
        self._reconcile_exc = reconcile_exc
        self._next_ticket = 5000
        self.calls: list[tuple[str, tuple[object, ...]]] = []
        self.sent_requests: list[dict] = []
        self.shutdown_called = 0

    def initialize(self, *, timeout: int) -> bool:
        self.calls.append(("initialize", ()))
        return self.init_ok

    def terminal_info(self):
        return SimpleNamespace(connected=True)

    def shutdown(self) -> None:
        self.calls.append(("shutdown", ()))
        self.shutdown_called += 1

    def account_info(self):
        self.calls.append(("account_info", ()))
        return self._account

    def symbol_select(self, symbol: str, enable: bool = True) -> bool:
        self.calls.append(("symbol_select", (symbol, enable)))
        return True

    def symbol_info(self, symbol: str):
        self.calls.append(("symbol_info", (symbol,)))
        return self._specs.get(symbol)

    def symbol_info_tick(self, symbol: str):
        self.calls.append(("symbol_info_tick", (symbol,)))
        return self._ticks.get(symbol)

    def positions_get(self, symbol: str | None = None):
        self.calls.append(("positions_get", (symbol,)))
        if self._reconcile_exc is not None:
            raise self._reconcile_exc
        if symbol is None:
            return list(self._positions)
        return [p for p in self._positions if getattr(p, "symbol", None) == symbol]

    def history_deals_get(self, *args, **kwargs):
        self.calls.append(("history_deals_get", (args, kwargs)))
        if "ticket" in kwargs:
            return [d for d in self._deals if getattr(d, "ticket", None) == kwargs["ticket"]]
        return list(self._deals)

    def order_check(self, request: dict):
        self.calls.append(("order_check", (dict(request),)))
        if self._on_check is not None:
            self._on_check(self, request)
        return self._check_result

    def order_send(self, request: dict):
        self.calls.append(("order_send", (dict(request),)))
        self.sent_requests.append(dict(request))
        if self._send_exc is not None:
            raise self._send_exc
        if self._on_send is not None:
            self._on_send(self, request)
        if self._send_result != "default":
            return self._send_result
        self._next_ticket += 1
        ticket = self._next_ticket
        return SimpleNamespace(
            retcode=self.TRADE_RETCODE_DONE,
            order=ticket,
            deal=ticket + 1000,
            volume=request["volume"],
            price=request["price"],
            comment="Request executed",
        )

    def last_error(self):
        self.calls.append(("last_error", ()))
        return (-1, "fake error")


@pytest.fixture
def db(tmp_path):
    with closing(connect(tmp_path / "sender.db")) as connection:
        fx_orders.init_tables(connection)
        mt5_demo_sender.init_tables(connection)
        yield connection


def add_intent(
    connection,
    *,
    source: str = "fx_book",
    book_id: str = "flat_x10",
    slot: str = f"{LABEL}|EUR-USD",
    action: str = "open",
    instrument: str = "EUR-USD",
    side: str = "long",
    lots: float = 0.10,
    stop_price: float | None = 1.0900,
    target_price: float | None = 1.1200,
    reference_price: float = 1.10000,
    created_at: datetime = NOW,
    expires_at: datetime | None = None,
    decision: str | None = "would_send",
    reasons: str = "",
) -> dict:
    exp = expires_at if expires_at is not None else created_at + timedelta(seconds=300)
    with connection:
        cur = connection.execute(
            """
            INSERT INTO fx_order_intents (
                source, book_id, slot, action, instrument, label, side, lots,
                leverage, stop_price, target_price, reference_price, created_at, expires_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 10.0, ?, ?, ?, ?, ?)
            """,
            (
                source, book_id, slot, action, instrument, LABEL, side, lots,
                stop_price, target_price, reference_price,
                created_at.isoformat(), exp.isoformat(),
            ),
        )
        intent_id = int(cur.lastrowid)
        if decision is not None:
            connection.execute(
                """
                INSERT INTO fx_order_decisions (intent_id, checked_at, decision, reasons, price_checked)
                VALUES (?, ?, ?, ?, ?)
                """,
                (intent_id, created_at.isoformat(), decision, reasons, reference_price),
            )
    row = connection.execute(
        "SELECT * FROM fx_order_intents WHERE id = ?",
        (intent_id,),
    )
    cols = [col[0] for col in row.description]
    return dict(zip(cols, row.fetchone()))


def add_held_position(connection, fake, cfg, slot: str, ticket: int = 7001) -> dict:
    """Record a filled open with a live broker position and return a close intent for it."""
    opened = add_intent(connection, slot=slot, created_at=NOW - timedelta(hours=1))
    filled_at = (NOW - timedelta(hours=1)).isoformat()
    with connection:
        connection.execute(
            """
            INSERT INTO fx_demo_orders (intent_id, status, created_at, updated_at, symbol, volume)
            VALUES (?, 'filled', ?, ?, 'EURUSD', 0.1)
            """,
            (opened["id"], filled_at, filled_at),
        )
        connection.execute(
            """
            INSERT INTO fx_demo_fills (
                intent_id, order_ticket, deal_ticket, position_ticket, symbol, side, action,
                volume, requested_price, fill_price, slippage_bps, retcode, comment, filled_at
            ) VALUES (?, ?, ?, ?, 'EURUSD', 'long', 'open', 0.1, 1.1, 1.1, 0.0, 10009, ?, ?)
            """,
            (opened["id"], ticket, ticket + 1, ticket, f"fxi{opened['id']}", filled_at),
        )
    fake._positions.append(SimpleNamespace(
        ticket=ticket, symbol="EURUSD", magic=cfg["magic"], comment=f"fxi{opened['id']}", volume=0.10,
    ))
    return add_intent(connection, slot=slot, action="close", stop_price=None, target_price=None)


def test_closed_terminal_leaves_approved_intent_unsent(db, tmp_path, monkeypatch, mt5_processes):
    cfg = make_config(tmp_path)
    add_intent(db)
    mt5_processes.stdout = b'"terminal64.exe.bak","42","Console","1","123 K"'
    fake = FakeMT5()
    monkeypatch.setattr(mt5_collector, "_mt5", lambda: fake)

    with pytest.raises(RuntimeError, match="MT5 is closed"):
        mt5_demo_sender.run_once(db, cfg, NOW, 0)

    assert not any(name == "initialize" for name, _ in fake.calls)
    assert fake.sent_requests == []
    assert db.execute("SELECT 1 FROM fx_demo_orders").fetchone() is None


@pytest.mark.parametrize(
    "account",
    [
        SimpleNamespace(login=1, server="Live", trade_mode=FakeMT5.ACCOUNT_TRADE_MODE_REAL, equity=10_000.0),
        SimpleNamespace(login=2, server="Contest", trade_mode=FakeMT5.ACCOUNT_TRADE_MODE_CONTEST, equity=10_000.0),
        None,
    ],
)
def test_rule1_non_demo_or_missing_account_at_startup_blocks_and_exits_nonzero(
    tmp_path, monkeypatch, capsys, account,
):
    db_path = tmp_path / "rule1.db"
    cfg = make_config(tmp_path)
    cfg_path = tmp_path / "cfg.json"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")

    with closing(connect(db_path)) as conn:
        fx_orders.init_tables(conn)
        mt5_demo_sender.init_tables(conn)
        intent = add_intent(conn)

    fake = FakeMT5(account=account)
    monkeypatch.setattr(mt5_collector, "_mt5", lambda: fake)

    code = mt5_demo_sender.main([
        "--config", str(cfg_path), "--mt5-config", str(write_mt5_config(tmp_path)),
        "--db", str(db_path), "--now", NOW.isoformat(),
    ])
    assert code != 0
    assert "demo" in capsys.readouterr().err.lower()
    assert fake.sent_requests == []
    assert fake.shutdown_called == 1

    with closing(connect(db_path)) as conn:
        rows = conn.execute("SELECT intent_id, status, note FROM fx_demo_orders").fetchall()
        assert len(rows) == 1
        assert rows[0][0] == intent["id"]
        assert rows[0][1] == "blocked"
        assert "demo" in rows[0][2].lower()


def test_rule1_account_flips_to_real_between_two_intents(db, tmp_path, monkeypatch):
    cfg = make_config(tmp_path)
    first = add_intent(db, slot="s1|EUR-USD", created_at=NOW - timedelta(seconds=20))
    second = add_intent(db, slot="s2|EUR-USD", created_at=NOW - timedelta(seconds=10))

    def flip_to_real(fake_mt5, _request):
        fake_mt5._account = SimpleNamespace(
            login=999,
            server="Live-Server",
            trade_mode=FakeMT5.ACCOUNT_TRADE_MODE_REAL,
            equity=10_000.0,
        )

    fake = FakeMT5(on_send=flip_to_real)
    monkeypatch.setattr(mt5_collector, "_mt5", lambda: fake)

    with pytest.raises(mt5_demo_sender.DemoAccountError):
        mt5_demo_sender.run_once(db, cfg, NOW, 0)

    assert len(fake.sent_requests) == 1
    assert fake.sent_requests[0]["comment"] == f"fxi{first['id']}"
    assert fake.shutdown_called == 1

    rows = dict(db.execute("SELECT intent_id, status FROM fx_demo_orders").fetchall())
    assert rows == {first["id"]: "filled", second["id"]: "blocked"}


def test_rule2_kill_switch_blocks_and_is_never_deleted(db, tmp_path, monkeypatch):
    cfg = make_config(tmp_path)
    kill_path = Path(cfg["kill_switch_path"])
    kill_path.write_text("manual stop\n", encoding="utf-8")
    intent = add_intent(db)

    fake = FakeMT5()
    monkeypatch.setattr(mt5_collector, "_mt5", lambda: fake)

    counts = mt5_demo_sender.run_once(db, cfg, NOW, 0)
    assert counts == {"filled": 0, "failed": 0, "rejected_at_send": 0, "blocked": 1}
    assert fake.sent_requests == []
    assert kill_path.exists()
    assert kill_path.read_text(encoding="utf-8") == "manual stop\n"

    row = db.execute("SELECT status, note FROM fx_demo_orders WHERE intent_id = ?", (intent["id"],)).fetchone()
    assert row[0] == "blocked"
    assert "kill switch" in row[1].lower()


def test_rule3_equity_start_ny_rollover_and_exact_daily_loss_cap(db, tmp_path, monkeypatch):
    cfg = make_config(tmp_path, daily_loss_cap=250.0)
    kill_path = Path(cfg["kill_switch_path"])

    # 2026-02-10 21:59 UTC == 16:59 America/New_York (EST, UTC-5) -> trading day 2026-02-10.
    before_rollover = datetime(2026, 2, 10, 21, 59, tzinfo=UTC)
    # 2026-02-10 22:00 UTC == 17:00 America/New_York -> new trading day 2026-02-11.
    after_rollover = datetime(2026, 2, 10, 22, 0, tzinfo=UTC)

    fake = FakeMT5(
        account=SimpleNamespace(
            trade_mode=FakeMT5.ACCOUNT_TRADE_MODE_DEMO, equity=10_000.0,
        )
    )
    monkeypatch.setattr(mt5_collector, "_mt5", lambda: fake)

    # First run on 2026-02-10 records equity_start = 10000.0.
    mt5_demo_sender.run_once(db, cfg, before_rollover - timedelta(hours=1), 0)
    assert [tuple(r) for r in db.execute("SELECT day, equity FROM fx_demo_equity_start").fetchall()] == [
        ("2026-02-10", 10_000.0)
    ]

    # One unit under cap: loss = 10000 - 9751 = 249 < 250 -> order IS sent, equity_start unchanged.
    fake._account.equity = 9_751.0
    under = add_intent(db, slot="s1|EUR-USD", created_at=before_rollover)
    counts_under = mt5_demo_sender.run_once(db, cfg, before_rollover, 0)
    assert counts_under["filled"] == 1
    assert len(fake.sent_requests) == 1
    assert not kill_path.exists()
    assert db.execute("SELECT equity FROM fx_demo_equity_start WHERE day = '2026-02-10'").fetchone()[0] == 10_000.0

    # Exactly at cap: loss = 10000 - 9750 = 250 >= 250 -> trips, creates kill switch, sends nothing.
    fake._account.equity = 9_750.0
    at_cap = add_intent(db, slot="s2|EUR-USD", created_at=before_rollover)
    counts_cap = mt5_demo_sender.run_once(db, cfg, before_rollover, 0)
    assert counts_cap["blocked"] == 1
    assert len(fake.sent_requests) == 1
    assert kill_path.exists()
    text = kill_path.read_text(encoding="utf-8")
    assert "daily loss cap" in text.lower()
    assert before_rollover.isoformat() in text

    # A subsequent run never deletes the kill switch even after NY rollover.
    after_intent = add_intent(db, slot="s3|EUR-USD", created_at=after_rollover)
    counts_still_killed = mt5_demo_sender.run_once(db, cfg, after_rollover, 0)
    assert counts_still_killed["blocked"] == 1
    assert kill_path.exists()

    # Crossing 17:00 America/New_York recorded a new trading day row (2026-02-11) at 9750.0.
    days = [tuple(r) for r in db.execute("SELECT day, equity FROM fx_demo_equity_start ORDER BY day").fetchall()]
    assert days == [("2026-02-10", 10_000.0), ("2026-02-11", 9_750.0)]
    assert db.execute("SELECT status FROM fx_demo_orders WHERE intent_id = ?", (under["id"],)).fetchone()[0] == "filled"
    assert db.execute("SELECT status FROM fx_demo_orders WHERE intent_id = ?", (at_cap["id"],)).fetchone()[0] == "blocked"
    assert db.execute("SELECT status FROM fx_demo_orders WHERE intent_id = ?", (after_intent["id"],)).fetchone()[0] == "blocked"


def test_rule4_authorization_expiry_ordering_and_source_grep(db, tmp_path, monkeypatch):
    cfg = make_config(tmp_path)

    # 1. No decision row -> must not be sent.
    add_intent(db, slot="no_dec|EUR-USD", decision=None)
    # 2. Rejected decision -> must not be sent.
    add_intent(db, slot="rej|EUR-USD", decision="rejected", reasons="gate rejected")
    # 3. Expired would_send -> must not be sent.
    add_intent(
        db,
        slot="exp|EUR-USD",
        created_at=NOW - timedelta(seconds=600),
        expires_at=NOW - timedelta(seconds=1),
        decision="would_send",
    )
    # 4. Already in fx_demo_orders -> must not be sent.
    already = add_intent(db, slot="done|EUR-USD", created_at=NOW - timedelta(seconds=100))
    with db:
        db.execute(
            """
            INSERT INTO fx_demo_orders (intent_id, status, created_at, updated_at, symbol, volume, note)
            VALUES (?, 'filled', ?, ?, 'EURUSD', 0.1, 'earlier')
            """,
            (already["id"], NOW.isoformat(), NOW.isoformat()),
        )

    # 5. Open intent that was filled earlier so the close intent has a matching demo position.
    prev_open = add_intent(db, slot="close_slot|EUR-USD", created_at=NOW - timedelta(hours=1))
    with db:
        db.execute(
            """
            INSERT INTO fx_demo_orders (intent_id, status, created_at, updated_at, symbol, volume, note)
            VALUES (?, 'filled', ?, ?, 'EURUSD', 0.1, 'opened')
            """,
            (prev_open["id"], (NOW - timedelta(hours=1)).isoformat(), (NOW - timedelta(hours=1)).isoformat()),
        )
        db.execute(
            """
            INSERT INTO fx_demo_fills (
                intent_id, order_ticket, deal_ticket, position_ticket, symbol, side, action,
                volume, requested_price, fill_price, slippage_bps, retcode, comment, filled_at
            ) VALUES (?, 7001, 8001, 7001, 'EURUSD', 'long', 'open', 0.1, 1.1, 1.1, 0.0, 10009, ?, ?)
            """,
            (prev_open["id"], f"fxi{prev_open['id']}", (NOW - timedelta(hours=1)).isoformat()),
        )

    # 6. Qualifying intents: an older open, a newer open, and a newer close.
    open_old = add_intent(db, slot="open_old|EUR-USD", action="open", created_at=NOW - timedelta(seconds=50))
    open_new = add_intent(db, slot="open_new|EUR-USD", action="open", created_at=NOW - timedelta(seconds=20))
    close_new = add_intent(db, slot="close_slot|EUR-USD", action="close", created_at=NOW - timedelta(seconds=10))

    fake = FakeMT5(
        positions=[
            SimpleNamespace(
                ticket=7001,
                symbol="EURUSD",
                magic=cfg["magic"],
                comment=f"fxi{prev_open['id']}",
                volume=0.10,
            )
        ]
    )
    monkeypatch.setattr(mt5_collector, "_mt5", lambda: fake)

    counts = mt5_demo_sender.run_once(db, cfg, NOW, 0)
    assert counts == {"filled": 3, "failed": 0, "rejected_at_send": 0, "blocked": 0}
    # Close goes first, then opens oldest-first.
    assert [req["comment"] for req in fake.sent_requests] == [
        f"fxi{close_new['id']}",
        f"fxi{open_old['id']}",
        f"fxi{open_new['id']}",
    ]

    # Source grep: order_send( may appear ONLY in andy_trader/mt5_demo_sender.py.
    pkg_dir = Path(mt5_demo_sender.__file__).resolve().parent
    matches = [
        path.name
        for path in sorted(pkg_dir.glob("*.py"))
        if "order_send(" in path.read_text(encoding="utf-8")
    ]
    assert matches == ["mt5_demo_sender.py"]


def test_rule6_volume_rounding_caps_and_unmapped_symbol(db, tmp_path, monkeypatch):
    cfg = make_config(tmp_path, max_lots_per_order=0.50)

    # 0.037 with step 0.01 rounds DOWN to 0.03 and fills.
    rounded = add_intent(db, slot="s1|EUR-USD", lots=0.037)
    # 0.29 with step 0.01 must stay 0.29 (guard against binary float floor bug).
    exact_float = add_intent(db, slot="s2|EUR-USD", lots=0.29)
    # 0.009 rounds down to 0.0 < volume_min 0.01 -> rejected_at_send.
    too_small = add_intent(db, slot="s3|EUR-USD", lots=0.009)
    # 0.51 > max_lots_per_order 0.50 -> rejected_at_send.
    too_big = add_intent(db, slot="s4|EUR-USD", lots=0.51)
    # Unmapped instrument -> rejected_at_send.
    unmapped = add_intent(db, slot="s5|GBP-USD", instrument="GBP-USD", lots=0.10)

    fake = FakeMT5(
        specs={"EURUSD": make_spec("EURUSD", volume_min=0.01, volume_max=0.40, volume_step=0.01)}
    )
    # 0.45 <= max_lots_per_order 0.50 but > symbol volume_max 0.40 -> rejected_at_send.
    over_sym_max = add_intent(db, slot="s6|EUR-USD", lots=0.45)

    monkeypatch.setattr(mt5_collector, "_mt5", lambda: fake)
    counts = mt5_demo_sender.run_once(db, cfg, NOW, 0)
    assert counts == {"filled": 2, "failed": 0, "rejected_at_send": 4, "blocked": 0}
    assert [(req["comment"], req["volume"]) for req in fake.sent_requests] == [
        (f"fxi{rounded['id']}", 0.03),
        (f"fxi{exact_float['id']}", 0.29),
    ]

    statuses = dict(db.execute("SELECT intent_id, status FROM fx_demo_orders").fetchall())
    assert statuses[too_small["id"]] == "rejected_at_send"
    assert statuses[too_big["id"]] == "rejected_at_send"
    assert statuses[unmapped["id"]] == "rejected_at_send"
    assert statuses[over_sym_max["id"]] == "rejected_at_send"


def test_build_request_open_close_filling_modes_and_missing_position(db, tmp_path):
    cfg = make_config(tmp_path)
    fake = FakeMT5(ticks={"EURUSD": SimpleNamespace(bid=1.09990, ask=1.10010)})

    # Long open -> BUY with sl, tp, magic, deviation, GTC, FOK, and comment fxi<id>.
    open_intent = add_intent(
        db,
        slot="b|EUR-USD",
        action="open",
        side="long",
        lots=0.15,
        stop_price=1.0950,
        target_price=1.1150,
    )
    req = mt5_demo_sender.build_request(fake, open_intent, "EURUSD", make_spec("EURUSD", filling_mode=3), cfg, db)
    assert req == {
        "action": FakeMT5.TRADE_ACTION_DEAL,
        "symbol": "EURUSD",
        "volume": 0.15,
        "type": FakeMT5.ORDER_TYPE_BUY,
        "price": 1.10010,
        "sl": 1.0950,
        "tp": 1.1150,
        "deviation": 20,
        "magic": 202612,
        "comment": f"fxi{open_intent['id']}",
        "type_time": FakeMT5.ORDER_TIME_GTC,
        "type_filling": FakeMT5.ORDER_FILLING_FOK,
    }

    # Filling mode: IOC when FOK unsupported, RETURN on exchange execution, reject when none or BOC bit 4.
    req_ioc = mt5_demo_sender.build_request(fake, open_intent, "EURUSD", make_spec("EURUSD", filling_mode=2), cfg, db)
    assert req_ioc["type_filling"] == FakeMT5.ORDER_FILLING_IOC
    req_ret = mt5_demo_sender.build_request(
        fake,
        open_intent,
        "EURUSD",
        make_spec("EURUSD", filling_mode=0, trade_exemode=FakeMT5.SYMBOL_TRADE_EXECUTION_EXCHANGE),
        cfg,
        db,
    )
    assert req_ret["type_filling"] == FakeMT5.ORDER_FILLING_RETURN
    with pytest.raises(mt5_demo_sender.RejectAtSendError, match="filling_mode"):
        mt5_demo_sender.build_request(fake, open_intent, "EURUSD", make_spec("EURUSD", filling_mode=0), cfg, db)
    with pytest.raises(mt5_demo_sender.RejectAtSendError, match="filling_mode"):
        mt5_demo_sender.build_request(fake, open_intent, "EURUSD", make_spec("EURUSD", filling_mode=4), cfg, db)

    # Short open filled -> short close requires magic + ticket + open-intent comment together.
    short_open = add_intent(db, slot="short_slot|EUR-USD", action="open", side="short", lots=0.20)
    with db:
        db.execute(
            """
            INSERT INTO fx_demo_fills (
                intent_id, order_ticket, deal_ticket, position_ticket, symbol, side, action,
                volume, requested_price, fill_price, slippage_bps, retcode, comment, filled_at
            ) VALUES (?, 9001, 9002, 9001, 'EURUSD', 'short', 'open', 0.20, 1.10, 1.10, 0.0, 10009, ?, ?)
            """,
            (short_open["id"], f"fxi{short_open['id']}", NOW.isoformat()),
        )
    short_close = add_intent(
        db, slot="short_slot|EUR-USD", action="close", side="short", lots=0.20,
        stop_price=None, target_price=None,
    )
    # Wrong ticket or wrong comment alone must NOT match.
    fake._positions = [
        SimpleNamespace(ticket=9999, symbol="EURUSD", magic=cfg["magic"], comment=f"fxi{short_open['id']}", volume=0.20),
        SimpleNamespace(ticket=9001, symbol="EURUSD", magic=cfg["magic"], comment="other", volume=0.20),
        SimpleNamespace(ticket=9001, symbol="EURUSD", magic=111111, comment=f"fxi{short_open['id']}", volume=0.20),
    ]
    with pytest.raises(mt5_demo_sender.NoMatchingPositionError, match="no matching demo position"):
        mt5_demo_sender.build_request(fake, short_close, "EURUSD", make_spec("EURUSD"), cfg, db)

    fake._positions.append(
        SimpleNamespace(ticket=9001, symbol="EURUSD", magic=cfg["magic"], comment=f"fxi{short_open['id']}", volume=0.18),
    )
    close_req = mt5_demo_sender.build_request(
        fake, short_close, "EURUSD", make_spec("EURUSD"), cfg, db,
    )
    assert close_req["type"] == FakeMT5.ORDER_TYPE_BUY
    assert close_req["position"] == 9001
    assert close_req["volume"] == 0.18
    assert close_req["comment"] == f"fxi{short_close['id']}"
    assert "sl" not in close_req and "tp" not in close_req

    # No matching position raises NoMatchingPositionError; send_one records failed without sending.
    fake._positions = []
    with pytest.raises(mt5_demo_sender.NoMatchingPositionError, match="no matching demo position"):
        mt5_demo_sender.build_request(fake, short_close, "EURUSD", make_spec("EURUSD"), cfg, db)
    status = mt5_demo_sender.send_one(db, fake, short_close, cfg, NOW)
    assert status == "failed"
    assert fake.sent_requests == []
    row = db.execute("SELECT status, note FROM fx_demo_orders WHERE intent_id = ?", (short_close["id"],)).fetchone()
    assert tuple(row) == ("failed", "no matching demo position")


def test_send_one_fill_slippage_non_done_exception_and_order_check_failure(db, tmp_path):
    cfg = make_config(tmp_path)

    # 1. Success: reference 1.10000, fill 1.10011 -> exactly 1.0 bps slippage.
    ok_intent = add_intent(db, slot="ok|EUR-USD", reference_price=1.10000)
    fake_ok = FakeMT5(
        send_result=SimpleNamespace(
            retcode=FakeMT5.TRADE_RETCODE_DONE,
            order=5101,
            deal=6101,
            volume=0.10,
            price=1.10011,
            comment="filled ok",
        )
    )
    assert mt5_demo_sender.send_one(db, fake_ok, ok_intent, cfg, NOW) == "filled"
    order_row = db.execute(
        "SELECT status, retcode FROM fx_demo_orders WHERE intent_id = ?", (ok_intent["id"],)
    ).fetchone()
    assert tuple(order_row) == ("filled", FakeMT5.TRADE_RETCODE_DONE)
    fill_row = db.execute(
        "SELECT order_ticket, deal_ticket, position_ticket, fill_price, slippage_bps, retcode FROM fx_demo_fills WHERE intent_id = ?",
        (ok_intent["id"],),
    ).fetchone()
    assert fill_row[:3] == (5101, 6101, 5101)
    assert fill_row[3] == pytest.approx(1.10011)
    assert fill_row[4] == pytest.approx(1.0)
    assert fill_row[5] == FakeMT5.TRADE_RETCODE_DONE

    # 2. Partial fill also records fill and sets filled.
    partial_intent = add_intent(db, slot="partial|EUR-USD", reference_price=1.10000)
    fake_partial = FakeMT5(
        send_result=SimpleNamespace(
            retcode=FakeMT5.TRADE_RETCODE_DONE_PARTIAL,
            order=5102,
            deal=6102,
            volume=0.05,
            price=1.10000,
            comment="partial",
        )
    )
    assert mt5_demo_sender.send_one(db, fake_partial, partial_intent, cfg, NOW) == "filled"
    assert db.execute("SELECT volume FROM fx_demo_fills WHERE intent_id = ?", (partial_intent["id"],)).fetchone()[0] == 0.05

    # 3. Non-done retcode records failed with retcode and writes no fill.
    reject_intent = add_intent(db, slot="rej|EUR-USD")
    fake_rej = FakeMT5(
        send_result=SimpleNamespace(retcode=FakeMT5.TRADE_RETCODE_REJECT, comment="rejected by broker")
    )
    assert mt5_demo_sender.send_one(db, fake_rej, reject_intent, cfg, NOW) == "failed"
    rej_row = db.execute(
        "SELECT status, retcode, note FROM fx_demo_orders WHERE intent_id = ?", (reject_intent["id"],)
    ).fetchone()
    assert rej_row[0] == "failed"
    assert rej_row[1] == FakeMT5.TRADE_RETCODE_REJECT
    assert "rejected by broker" in rej_row[2]
    assert db.execute("SELECT 1 FROM fx_demo_fills WHERE intent_id = ?", (reject_intent["id"],)).fetchone() is None

    # 4. Exception from order_send: the order may have filled, so it stays sending for reconcile.
    exc_intent = add_intent(db, slot="exc|EUR-USD")
    fake_exc = FakeMT5(send_exc=RuntimeError("ipc disconnect"))
    assert mt5_demo_sender.send_one(db, fake_exc, exc_intent, cfg, NOW) == "sending"
    exc_row = db.execute(
        "SELECT status, note FROM fx_demo_orders WHERE intent_id = ?", (exc_intent["id"],)
    ).fetchone()
    assert exc_row[0] == "sending"
    assert "ipc disconnect" in exc_row[1]

    # 5. order_check failure records rejected_at_send and never calls order_send.
    check_intent = add_intent(db, slot="chk|EUR-USD")
    fake_chk = FakeMT5(
        check_result=SimpleNamespace(retcode=FakeMT5.TRADE_RETCODE_NO_MONEY, comment="no money")
    )
    assert mt5_demo_sender.send_one(db, fake_chk, check_intent, cfg, NOW) == "rejected_at_send"
    assert fake_chk.sent_requests == []
    chk_row = db.execute(
        "SELECT status, retcode, note FROM fx_demo_orders WHERE intent_id = ?", (check_intent["id"],)
    ).fetchone()
    assert chk_row[0] == "rejected_at_send"
    assert chk_row[1] == FakeMT5.TRADE_RETCODE_NO_MONEY
    assert "no money" in chk_row[2]


def test_idempotence_and_crash_reconciliation(db, tmp_path, monkeypatch):
    cfg = make_config(tmp_path, reconcile_after_seconds=60)
    intent = add_intent(db, slot="idem|EUR-USD")
    fake = FakeMT5()
    monkeypatch.setattr(mt5_collector, "_mt5", lambda: fake)

    first = mt5_demo_sender.run_once(db, cfg, NOW, 0)
    second = mt5_demo_sender.run_once(db, cfg, NOW + timedelta(seconds=5), 0)
    assert first == {"filled": 1, "failed": 0, "rejected_at_send": 0, "blocked": 0}
    assert second == {"filled": 0, "failed": 0, "rejected_at_send": 0, "blocked": 0}
    assert len(fake.sent_requests) == 1

    # Leftover sending rows: one young (untouched), one found in deals, one found in positions, one missing.
    young = add_intent(db, slot="young|EUR-USD")
    in_deals = add_intent(db, slot="deals|EUR-USD", reference_price=1.10000)
    in_pos = add_intent(db, slot="pos|EUR-USD", reference_price=1.10000)
    missing = add_intent(db, slot="miss|EUR-USD")
    old_ts = (NOW - timedelta(seconds=120)).isoformat()
    young_ts = (NOW - timedelta(seconds=30)).isoformat()
    with db:
        db.executemany(
            """
            INSERT INTO fx_demo_orders (intent_id, status, created_at, updated_at, symbol, volume)
            VALUES (?, 'sending', ?, ?, 'EURUSD', 0.10)
            """,
            [
                (young["id"], young_ts, young_ts),
                (in_deals["id"], old_ts, old_ts),
                (in_pos["id"], old_ts, old_ts),
                (missing["id"], old_ts, old_ts),
            ],
        )

    fake_rec = FakeMT5(
        deals=[
            SimpleNamespace(
                ticket=8101,
                order=7101,
                position_id=7101,
                symbol="EURUSD",
                volume=0.10,
                price=1.10011,
                comment=f"fxi{in_deals['id']}",
            )
        ],
        positions=[
            SimpleNamespace(
                ticket=7202,
                identifier=7202,
                symbol="EURUSD",
                volume=0.10,
                price_open=1.10022,
                comment=f"fxi{in_pos['id']}",
            )
        ],
    )
    monkeypatch.setattr(mt5_collector, "_mt5", lambda: fake_rec)

    rec_counts = mt5_demo_sender.run_once(db, cfg, NOW, 0)
    assert rec_counts == {"filled": 2, "failed": 1, "rejected_at_send": 0, "blocked": 0}
    assert fake_rec.sent_requests == []

    statuses = dict(db.execute("SELECT intent_id, status FROM fx_demo_orders").fetchall())
    assert statuses[young["id"]] == "sending"
    assert statuses[in_deals["id"]] == "filled"
    assert statuses[in_pos["id"]] == "filled"
    assert statuses[missing["id"]] == "failed"

    miss_note = db.execute("SELECT note FROM fx_demo_orders WHERE intent_id = ?", (missing["id"],)).fetchone()[0]
    assert miss_note == "no trace of the order after a crash; not retried"

    deal_fill = db.execute(
        "SELECT fill_price, slippage_bps FROM fx_demo_fills WHERE intent_id = ?", (in_deals["id"],)
    ).fetchone()
    assert deal_fill[0] == pytest.approx(1.10011)
    assert deal_fill[1] == pytest.approx(1.0)


def test_shutdown_always_called_including_on_exception_and_init_failure(db, tmp_path, monkeypatch):
    cfg = make_config(tmp_path)

    # initialize() failure must still call shutdown().
    fake_init_fail = FakeMT5(init_ok=False)
    monkeypatch.setattr(mt5_collector, "_mt5", lambda: fake_init_fail)
    with pytest.raises(RuntimeError, match="initialize failed"):
        mt5_demo_sender.run_once(db, cfg, NOW, 0)
    assert fake_init_fail.shutdown_called == 1

    # Create an old sending row so reconcile triggers positions_get -> raises.
    crashed = add_intent(db, slot="crash|EUR-USD")
    old_ts = (NOW - timedelta(seconds=120)).isoformat()
    with db:
        db.execute(
            """
            INSERT INTO fx_demo_orders (intent_id, status, created_at, updated_at, symbol, volume)
            VALUES (?, 'sending', ?, ?, 'EURUSD', 0.10)
            """,
            (crashed["id"], old_ts, old_ts),
        )

    fake = FakeMT5(reconcile_exc=RuntimeError("terminal crashed"))
    monkeypatch.setattr(mt5_collector, "_mt5", lambda: fake)

    with pytest.raises(RuntimeError, match="terminal crashed"):
        mt5_demo_sender.run_once(db, cfg, NOW, 0)
    assert fake.shutdown_called == 1


@pytest.mark.parametrize(
    ("sent_volume", "sent_price", "missing"),
    [(0.10, 0.0, "price"), (0.0, 1.10011, "volume")],
)
def test_confirmed_send_with_missing_fill_details_stays_sending_until_reconcile(
    db, tmp_path, sent_volume, sent_price, missing,
):
    cfg = make_config(tmp_path, reconcile_after_seconds=600)
    intent = add_intent(db, slot=f"no{missing}|EUR-USD")
    fake = FakeMT5(
        send_result=SimpleNamespace(
            retcode=FakeMT5.TRADE_RETCODE_DONE,
            order=5201,
            deal=6201,
            volume=sent_volume,
            price=sent_price,
            comment=f"done without {missing}",
        ),
        deals=[],
    )

    # order_send confirms the order but its fill details are not available yet -> stays sending, no fill row.
    assert mt5_demo_sender.send_one(db, fake, intent, cfg, NOW) == "sending"
    status, note = db.execute(
        "SELECT status, note FROM fx_demo_orders WHERE intent_id = ?", (intent["id"],)
    ).fetchone()
    assert status == "sending"
    assert f"fill {missing} missing" in note
    assert db.execute("SELECT 1 FROM fx_demo_fills WHERE intent_id = ?", (intent["id"],)).fetchone() is None

    # The deal shows up later; reconcile records it without sending again.
    fake._deals = [
        SimpleNamespace(
            ticket=6201, order=5201, position_id=5201,
            symbol="EURUSD", volume=0.10, price=1.10011, comment=f"fxi{intent['id']}",
        )
    ]
    later = NOW + timedelta(seconds=601)
    assert mt5_demo_sender.reconcile(db, fake, cfg, later, 0) == {"filled": 1, "failed": 0}

    fills = db.execute(
        "SELECT position_ticket, volume, fill_price FROM fx_demo_fills WHERE intent_id = ?", (intent["id"],)
    ).fetchall()
    assert len(fills) == 1
    assert fills[0][0] == 5201
    assert fills[0][1] == pytest.approx(0.10)
    assert fills[0][2] == pytest.approx(1.10011)
    assert db.execute("SELECT status FROM fx_demo_orders WHERE intent_id = ?", (intent["id"],)).fetchone()[0] == "filled"
    assert [name for name, _ in fake.calls].count("order_send") == 1


def test_never_invents_fill_price_or_volume_in_reconcile(db, tmp_path):
    cfg = make_config(tmp_path, reconcile_after_seconds=60)

    # reconcile finds deal/position with invalid price or volume -> failed, no fill row.
    bad_deal = add_intent(db, slot="bdeal|EUR-USD")
    bad_pos = add_intent(db, slot="bpos|EUR-USD")
    old_ts = (NOW - timedelta(seconds=120)).isoformat()
    with db:
        db.executemany(
            """
            INSERT INTO fx_demo_orders (intent_id, status, created_at, updated_at, symbol, volume)
            VALUES (?, 'sending', ?, ?, 'EURUSD', 0.10)
            """,
            [(bad_deal["id"], old_ts, old_ts), (bad_pos["id"], old_ts, old_ts)],
        )
    fake_bad_rec = FakeMT5(
        deals=[
            SimpleNamespace(
                ticket=8301, order=7301, position_id=7301,
                symbol="EURUSD", volume=0.0, price=1.1001, comment=f"fxi{bad_deal['id']}",
            )
        ],
        positions=[
            SimpleNamespace(
                ticket=7302, identifier=7302,
                symbol="EURUSD", volume=0.10, price_open=None, comment=f"fxi{bad_pos['id']}",
            )
        ],
    )
    rec_counts = mt5_demo_sender.reconcile(db, fake_bad_rec, cfg, NOW, 0)
    assert rec_counts == {"filled": 0, "failed": 2}
    for intent_item in (bad_deal, bad_pos):
        status = db.execute("SELECT status FROM fx_demo_orders WHERE intent_id = ?", (intent_item["id"],)).fetchone()[0]
        assert status == "failed"
        assert db.execute("SELECT 1 FROM fx_demo_fills WHERE intent_id = ?", (intent_item["id"],)).fetchone() is None


def test_reconcile_waits_when_positions_are_unavailable(db, tmp_path, monkeypatch):
    cfg = make_config(tmp_path, reconcile_after_seconds=60)
    intent = add_intent(db, slot="nopos|EUR-USD")
    old_ts = (NOW - timedelta(seconds=120)).isoformat()
    with db:
        db.execute(
            """
            INSERT INTO fx_demo_orders (intent_id, status, created_at, updated_at, symbol, volume)
            VALUES (?, 'sending', ?, ?, 'EURUSD', 0.10)
            """,
            (intent["id"], old_ts, old_ts),
        )

    fake = FakeMT5(deals=[])
    monkeypatch.setattr(fake, "positions_get", lambda symbol=None: None)

    assert mt5_demo_sender.reconcile(db, fake, cfg, NOW, 0) == {"filled": 0, "failed": 0}
    status = db.execute("SELECT status FROM fx_demo_orders WHERE intent_id = ?", (intent["id"],)).fetchone()[0]
    assert status == "sending"
    assert db.execute("SELECT 1 FROM fx_demo_fills WHERE intent_id = ?", (intent["id"],)).fetchone() is None

    fake2 = FakeMT5(
        positions=[
            SimpleNamespace(
                ticket=7202,
                identifier=7202,
                symbol="EURUSD",
                volume=0.10,
                price_open=1.10022,
                comment=f"fxi{intent['id']}",
            )
        ]
    )

    assert mt5_demo_sender.reconcile(db, fake2, cfg, NOW + timedelta(seconds=60), 0) == {"filled": 1, "failed": 0}
    fill = db.execute(
        "SELECT position_ticket, fill_price FROM fx_demo_fills WHERE intent_id = ?",
        (intent["id"],),
    ).fetchone()
    assert fill[0] == 7202
    assert fill[1] == pytest.approx(1.10022)
    status = db.execute("SELECT status FROM fx_demo_orders WHERE intent_id = ?", (intent["id"],)).fetchone()[0]
    assert status == "filled"
    assert not any(name == "order_send" for name, _ in fake2.calls)


def test_send_one_rechecks_demo_and_kill_switch_right_before_order_send_and_skips_unauthorized(db, tmp_path):
    cfg = make_config(tmp_path)

    # 1. Unauthorized intent on real account writes no blocked row.
    unauth = add_intent(db, slot="unauth|EUR-USD", decision="rejected", reasons="not allowed")
    fake_real = FakeMT5(
        account=SimpleNamespace(trade_mode=FakeMT5.ACCOUNT_TRADE_MODE_REAL, equity=10_000.0)
    )
    assert mt5_demo_sender.send_one(db, fake_real, unauth, cfg, NOW) is None
    assert db.execute("SELECT 1 FROM fx_demo_orders WHERE intent_id = ?", (unauth["id"],)).fetchone() is None

    # 2. Account flips to real during order_check -> order_send is never called, sending row becomes blocked.
    flip_intent = add_intent(db, slot="flip_chk|EUR-USD")

    def flip_during_check(fake_mt5, _request):
        fake_mt5._account = SimpleNamespace(trade_mode=FakeMT5.ACCOUNT_TRADE_MODE_REAL, equity=10_000.0)

    fake_flip = FakeMT5(on_check=flip_during_check)
    with pytest.raises(mt5_demo_sender.DemoAccountError):
        mt5_demo_sender.send_one(db, fake_flip, flip_intent, cfg, NOW)
    assert fake_flip.sent_requests == []
    assert db.execute("SELECT status FROM fx_demo_orders WHERE intent_id = ?", (flip_intent["id"],)).fetchone()[0] == "blocked"

    # 3. Kill switch appears during order_check -> order_send is never called, sending row becomes blocked.
    kill_intent = add_intent(db, slot="kill_chk|EUR-USD")
    kill_path = Path(cfg["kill_switch_path"])

    def create_kill_during_check(_fake_mt5, _request):
        kill_path.write_text("stop now\n", encoding="utf-8")

    fake_kill = FakeMT5(on_check=create_kill_during_check)
    assert mt5_demo_sender.send_one(db, fake_kill, kill_intent, cfg, NOW) == "blocked"
    assert fake_kill.sent_requests == []
    assert db.execute("SELECT status FROM fx_demo_orders WHERE intent_id = ?", (kill_intent["id"],)).fetchone()[0] == "blocked"


@pytest.mark.parametrize(
    "missing_key",
    [
        "venue",
        "symbol_map",
        "magic",
        "deviation_points",
        "daily_loss_cap",
        "reconcile_after_seconds",
        "kill_switch_path",
        "max_lots_per_order",
        "max_leverage",
        "expiry_seconds",
        "gate",
    ],
)
def test_validate_config_names_each_missing_key(tmp_path, missing_key):
    cfg = make_config(tmp_path)
    del cfg[missing_key]
    with pytest.raises(ValueError, match=missing_key):
        mt5_demo_sender.validate_config(cfg)


def test_validate_config_rejects_bad_types_and_credentials(tmp_path):
    for bad_cred in ("login", "password", "server"):
        cfg = make_config(tmp_path, **{bad_cred: "secret"})
        with pytest.raises(ValueError, match=bad_cred):
            mt5_demo_sender.validate_config(cfg)

    with pytest.raises(ValueError, match="magic"):
        mt5_demo_sender.validate_config(make_config(tmp_path, magic=True))
    with pytest.raises(ValueError, match="deviation_points"):
        mt5_demo_sender.validate_config(make_config(tmp_path, deviation_points=0))
    with pytest.raises(ValueError, match="daily_loss_cap"):
        mt5_demo_sender.validate_config(make_config(tmp_path, daily_loss_cap=-10))
    with pytest.raises(ValueError, match="reconcile_after_seconds"):
        mt5_demo_sender.validate_config(make_config(tmp_path, reconcile_after_seconds=0))


def test_cli_exits_nonzero_on_bad_config_and_prints_counts_and_fills_on_success(
    tmp_path, monkeypatch, capsys,
):
    bad_cfg = tmp_path / "bad.json"
    bad_cfg.write_text(json.dumps({"venue": "mt5_demo"}), encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, "-m", "andy_trader.mt5_demo_sender", "--config", str(bad_cfg), "--mt5-config", "missing.json"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode != 0
    assert "invalid config" in proc.stderr.lower()

    # Happy-path CLI run via main() with fake MT5.
    db_path = tmp_path / "cli.db"
    cfg = make_config(tmp_path)
    cfg_path = tmp_path / "ok.json"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    with closing(connect(db_path)) as conn:
        fx_orders.init_tables(conn)
        mt5_demo_sender.init_tables(conn)
        add_intent(conn, reference_price=1.10000, lots=0.037)

    fake = FakeMT5(
        send_result=SimpleNamespace(
            retcode=FakeMT5.TRADE_RETCODE_DONE,
            order=5501,
            deal=6501,
            volume=0.03,
            price=1.10011,
            comment="ok",
        )
    )
    monkeypatch.setattr(mt5_collector, "_mt5", lambda: fake)

    code = mt5_demo_sender.main([
        "--config", str(cfg_path), "--mt5-config", str(write_mt5_config(tmp_path)),
        "--db", str(db_path), "--now", NOW.isoformat(),
    ])
    assert code == 0
    out = capsys.readouterr().out.strip().splitlines()
    assert out[:4] == ["filled: 1", "failed: 0", "rejected_at_send: 0", "blocked: 0"]
    assert len(out) == 5
    assert "EURUSD" in out[4]
    assert "long" in out[4]
    assert "0.03" in out[4]
    assert "1.10011" in out[4]
    assert "1.00 bps" in out[4]


def test_kill_switch_and_loss_cap_block_new_trades_but_never_a_close(db, tmp_path, monkeypatch):
    cfg = make_config(tmp_path, daily_loss_cap=250.0)
    fake = FakeMT5()
    monkeypatch.setattr(mt5_collector, "_mt5", lambda: fake)
    mt5_demo_sender.run_once(db, cfg, NOW - timedelta(hours=1), 0)

    close = add_held_position(db, fake, cfg, "held|EUR-USD")
    new_open = add_intent(db, slot="new|EUR-USD")
    fake._account.equity = 9_700.0
    counts = mt5_demo_sender.run_once(db, cfg, NOW, 0)

    assert counts == {"filled": 1, "failed": 0, "rejected_at_send": 0, "blocked": 1}
    assert [(req["comment"], req["position"]) for req in fake.sent_requests] == [(f"fxi{close['id']}", 7001)]
    assert Path(cfg["kill_switch_path"]).exists()
    statuses = dict(db.execute("SELECT intent_id, status FROM fx_demo_orders").fetchall())
    assert statuses[close["id"]] == "filled"
    assert statuses[new_open["id"]] == "blocked"


def test_loss_cap_is_checked_on_a_run_with_nothing_to_send(db, tmp_path, monkeypatch):
    cfg = make_config(tmp_path, daily_loss_cap=250.0)
    fake = FakeMT5()
    monkeypatch.setattr(mt5_collector, "_mt5", lambda: fake)
    mt5_demo_sender.run_once(db, cfg, NOW - timedelta(hours=1), 0)

    fake._account.equity = 9_700.0
    mt5_demo_sender.run_once(db, cfg, NOW, 0)

    text = Path(cfg["kill_switch_path"]).read_text(encoding="utf-8")
    assert text.startswith(f"{NOW.isoformat()} daily loss cap tripped")
    assert fake.sent_requests == []


def test_weekend_gap_loss_counts_against_the_new_day(db, tmp_path, monkeypatch):
    cfg = make_config(tmp_path, daily_loss_cap=250.0)
    fake = FakeMT5()
    monkeypatch.setattr(mt5_collector, "_mt5", lambda: fake)
    friday = datetime(2026, 2, 13, 21, 0, tzinfo=UTC)  # 16:00 New York, last run before the close
    reopen = datetime(2026, 2, 15, 22, 10, tzinfo=UTC)  # 17:10 New York, trading day 2026-02-16
    mt5_demo_sender.run_once(db, cfg, friday, 0)

    fake._account.equity = 9_700.0  # gapped down over the weekend
    new_open = add_intent(db, created_at=reopen)
    counts = mt5_demo_sender.run_once(db, cfg, reopen, 0)

    start = db.execute("SELECT equity FROM fx_demo_equity_start WHERE day = '2026-02-16'").fetchone()[0]
    assert start == 10_000.0
    assert counts["blocked"] == 1 and fake.sent_requests == []
    assert Path(cfg["kill_switch_path"]).exists()
    assert db.execute("SELECT status FROM fx_demo_orders WHERE intent_id = ?", (new_open["id"],)).fetchone()[0] == "blocked"


@pytest.mark.parametrize(
    "send_result",
    [None, SimpleNamespace(retcode=FakeMT5.TRADE_RETCODE_TIMEOUT, comment="Request timeout")],
    ids=["no_reply", "timeout"],
)
def test_lost_broker_reply_stays_sending_and_is_reconciled_without_resend(db, tmp_path, monkeypatch, send_result):
    cfg = make_config(tmp_path, reconcile_after_seconds=600)
    fake = FakeMT5(send_result=send_result)
    monkeypatch.setattr(mt5_collector, "_mt5", lambda: fake)
    intent = add_intent(db)

    counts = mt5_demo_sender.run_once(db, cfg, NOW, 2)
    assert counts == {"filled": 0, "failed": 0, "rejected_at_send": 0, "blocked": 0}
    assert db.execute("SELECT status FROM fx_demo_orders WHERE intent_id = ?", (intent["id"],)).fetchone()[0] == "sending"

    # The order did fill at the broker; its deal carries the order comment.
    fake._deals = [SimpleNamespace(
        ticket=8101, order=7101, position_id=7101, symbol="EURUSD", volume=0.10, price=1.10011,
        comment=f"fxi{intent['id']}",
    )]
    later = NOW + timedelta(hours=1)
    counts = mt5_demo_sender.run_once(db, cfg, later, 2)

    assert counts["filled"] == 1
    assert len(fake.sent_requests) == 1
    windows = [args[0] for name, args in fake.calls if name == "history_deals_get" and args[0]]
    server_now = later + timedelta(hours=2)
    assert windows == [(server_now - timedelta(days=1), server_now)]
    fill = db.execute("SELECT position_ticket, fill_price FROM fx_demo_fills WHERE intent_id = ?", (intent["id"],)).fetchone()
    assert tuple(fill) == (7101, 1.10011)


def test_wide_spread_refuses_a_new_trade_but_not_a_close(db, tmp_path, monkeypatch):
    cfg = make_config(tmp_path)
    usual = [
        Candle("EUR-USD", "mt5_demo", "1h", f"2026-02-09T{hour:02d}:00:00+00:00",
               1.1, 1.1, 1.1, 1.1, 1.0, spread_bps=1.0)
        for hour in range(10)
    ]
    record_observations(db, usual, observed_at=NOW.isoformat())
    # Live spread 1.10020 - 1.09980 is about 3.6 bps, more than 3 x the usual 1 bps.
    fake = FakeMT5(ticks={"EURUSD": SimpleNamespace(bid=1.09980, ask=1.10020)})
    monkeypatch.setattr(mt5_collector, "_mt5", lambda: fake)
    close = add_held_position(db, fake, cfg, "held|EUR-USD")
    new_open = add_intent(db, slot="new|EUR-USD")

    counts = mt5_demo_sender.run_once(db, cfg, NOW, 0)

    assert counts == {"filled": 1, "failed": 0, "rejected_at_send": 1, "blocked": 0}
    assert [req["comment"] for req in fake.sent_requests] == [f"fxi{close['id']}"]
    status, note = db.execute("SELECT status, note FROM fx_demo_orders WHERE intent_id = ?", (new_open["id"],)).fetchone()
    assert status == "rejected_at_send"
    assert "spread too wide" in note


def test_non_demo_account_refuses_both_opens_and_closes(db, tmp_path, monkeypatch):
    cfg = make_config(tmp_path)
    fake = FakeMT5(account=SimpleNamespace(trade_mode=FakeMT5.ACCOUNT_TRADE_MODE_REAL, equity=10_000.0))
    monkeypatch.setattr(mt5_collector, "_mt5", lambda: fake)
    close = add_held_position(db, fake, cfg, "held|EUR-USD")
    new_open = add_intent(db, slot="new|EUR-USD")

    with pytest.raises(mt5_demo_sender.DemoAccountError):
        mt5_demo_sender.run_once(db, cfg, NOW, 0)
    # A close handed straight to send_one is refused too.
    later = NOW + timedelta(seconds=1)
    late_close = add_intent(
        db, slot="held|EUR-USD", action="close", stop_price=None, target_price=None, created_at=later,
    )
    with pytest.raises(mt5_demo_sender.DemoAccountError):
        mt5_demo_sender.send_one(db, fake, late_close, cfg, later)

    assert fake.sent_requests == []
    statuses = dict(db.execute("SELECT intent_id, status FROM fx_demo_orders").fetchall())
    assert [statuses[i["id"]] for i in (close, new_open, late_close)] == ["blocked"] * 3


def test_drift_from_the_reference_refuses_a_new_trade_but_not_a_close(db, tmp_path, monkeypatch):
    cfg = make_config(tmp_path)  # max_price_drift_bps = 10
    fake = FakeMT5()  # live ask 1.10005
    monkeypatch.setattr(mt5_collector, "_mt5", lambda: fake)
    close = add_held_position(db, fake, cfg, "held|EUR-USD")
    with db:
        db.execute("UPDATE fx_order_intents SET reference_price = 1.0 WHERE id = ?", (close["id"],))
    far = add_intent(db, slot="far|EUR-USD", reference_price=1.0978)  # about 20 bps away
    near = add_intent(db, slot="near|EUR-USD", reference_price=1.0999)

    counts = mt5_demo_sender.run_once(db, cfg, NOW, 0)

    assert counts == {"filled": 2, "failed": 0, "rejected_at_send": 1, "blocked": 0}
    status, note = db.execute("SELECT status, note FROM fx_demo_orders WHERE intent_id = ?", (far["id"],)).fetchone()
    assert status == "rejected_at_send"
    assert note.startswith("price drift 20.50 bps exceeds max_price_drift_bps 10")
    slippage, = db.execute("SELECT slippage_bps FROM fx_demo_fills WHERE intent_id = ?", (near["id"],)).fetchone()
    assert slippage == pytest.approx((1.10005 - 1.0999) / 1.0999 * 10_000)


def _insert_book_position(
    connection,
    *,
    book_id: str = "flat_x10",
    slot: str = f"{LABEL}|EUR-USD",
    entry_time: datetime = NOW,
    lots: float = 0.10,
    closed: int = 0,
) -> int:
    stamp = entry_time.isoformat()
    with connection:
        cur = connection.execute(
            """
            INSERT INTO fx_book_positions (
                book_id, slot, instrument, label, side, lots, entry_price, entry_time,
                leverage, margin, stop_price, target_price, contract_size, pip_size,
                base_to_account_rate_at_entry, accrued_swap, swap_charged_through, closed
            ) VALUES (?, ?, 'EUR-USD', ?, 'long', ?, 1.10000, ?, 10.0, 1100.0, 1.0900, 1.1200,
                      100000.0, 0.0001, 1.1, 0.0, ?, ?)
            """,
            (book_id, slot, LABEL, lots, stamp, stamp, closed),
        )
    return int(cur.lastrowid)


def _close_book_position(
    connection,
    position_id: int,
    *,
    book_id: str = "flat_x10",
    slot: str = f"{LABEL}|EUR-USD",
    entry_time: datetime = NOW,
    exit_time: datetime,
    lots: float = 0.10,
) -> None:
    with connection:
        connection.execute("UPDATE fx_book_positions SET closed = 1 WHERE id = ?", (position_id,))
        connection.execute(
            """
            INSERT INTO fx_book_trades (
                book_id, slot, instrument, label, side, lots, entry_price, entry_time,
                exit_price, exit_time, exit_reason, gross_pnl, swap, net_pnl,
                assumed_half_spread_bps
            ) VALUES (?, ?, 'EUR-USD', ?, 'long', ?, 1.10000, ?, 1.10050, ?, 'signal', 5.0, 0.0, 5.0, 1.0)
            """,
            (book_id, slot, LABEL, lots, entry_time.isoformat(), exit_time.isoformat()),
        )


def test_closed_book_position_blocks_old_opening_but_allows_reused_slot(db, tmp_path, monkeypatch):
    cfg = make_config(tmp_path)
    fx_book.init_tables(db)
    slot = f"{LABEL}|EUR-USD"
    opened_at = NOW  # 14:00 UTC
    closed_at = NOW + timedelta(minutes=5)  # 14:05 UTC
    check_at = NOW + timedelta(minutes=6)  # 14:06 UTC
    reopened_at = NOW + timedelta(minutes=10)  # 14:10 UTC

    old_pos_id = _insert_book_position(db, slot=slot, entry_time=opened_at, lots=0.10, closed=0)
    old_open = add_intent(
        db,
        slot=slot,
        action="open",
        instrument="EUR-USD",
        lots=0.10,
        created_at=opened_at,
        expires_at=opened_at + timedelta(hours=1),  # 15:00 UTC
    )
    _close_book_position(db, old_pos_id, slot=slot, entry_time=opened_at, exit_time=closed_at, lots=0.10)

    fake = FakeMT5()
    monkeypatch.setattr(mt5_collector, "_mt5", lambda: fake)

    counts = mt5_demo_sender.run_once(db, cfg, check_at, 0)
    assert counts == {"filled": 0, "failed": 0, "rejected_at_send": 0, "blocked": 0}
    assert mt5_demo_sender.send_one(db, fake, old_open, cfg, check_at) is None
    assert fake.sent_requests == []
    assert db.execute("SELECT COUNT(*) FROM fx_demo_fills WHERE action = 'open'").fetchone()[0] == 0
    assert db.execute("SELECT 1 FROM fx_demo_orders WHERE intent_id = ?", (old_open["id"],)).fetchone() is None

    _insert_book_position(db, slot=slot, entry_time=reopened_at, lots=0.10, closed=0)
    new_open = add_intent(
        db,
        slot=slot,
        action="open",
        instrument="EUR-USD",
        lots=0.10,
        created_at=reopened_at,
        expires_at=reopened_at + timedelta(hours=1),
    )

    reopen_counts = mt5_demo_sender.run_once(db, cfg, reopened_at + timedelta(minutes=1), 0)
    assert reopen_counts == {"filled": 1, "failed": 0, "rejected_at_send": 0, "blocked": 0}
    assert [req["comment"] for req in fake.sent_requests] == [f"fxi{new_open['id']}"]
    open_fills = [row[0] for row in db.execute("SELECT intent_id FROM fx_demo_fills WHERE action = 'open'").fetchall()]
    assert open_fills == [new_open["id"]]
    assert db.execute("SELECT 1 FROM fx_demo_orders WHERE intent_id = ?", (old_open["id"],)).fetchone() is None

    repeat_counts = mt5_demo_sender.run_once(db, cfg, reopened_at + timedelta(minutes=2), 0)
    assert repeat_counts == {"filled": 0, "failed": 0, "rejected_at_send": 0, "blocked": 0}
    assert len(fake.sent_requests) == 1


def test_closed_book_check_only_rejects_matching_book_opening(db, tmp_path, monkeypatch):
    cfg = make_config(tmp_path)
    fx_book.init_tables(db)
    slot = f"{LABEL}|EUR-USD"

    _insert_book_position(db, book_id="flat_x10", slot=slot, entry_time=NOW, closed=1)
    stale_open = add_intent(db, book_id="flat_x10", slot=slot, created_at=NOW, expires_at=NOW + timedelta(hours=1))
    other_book_open = add_intent(
        db, book_id="shared_x20", slot=slot, created_at=NOW, expires_at=NOW + timedelta(hours=1),
    )
    learner_open = add_intent(
        db, source="fx_learner", book_id="flat_x10", slot=slot, created_at=NOW, expires_at=NOW + timedelta(hours=1),
    )

    fake = FakeMT5()
    close_intent = add_held_position(db, fake, cfg, slot=slot)
    monkeypatch.setattr(mt5_collector, "_mt5", lambda: fake)

    counts = mt5_demo_sender.run_once(db, cfg, NOW + timedelta(minutes=1), 0)
    assert counts == {"filled": 3, "failed": 0, "rejected_at_send": 0, "blocked": 0}
    assert [req["comment"] for req in fake.sent_requests] == [
        f"fxi{close_intent['id']}",
        f"fxi{other_book_open['id']}",
        f"fxi{learner_open['id']}",
    ]
    assert db.execute("SELECT 1 FROM fx_demo_orders WHERE intent_id = ?", (stale_open["id"],)).fetchone() is None
