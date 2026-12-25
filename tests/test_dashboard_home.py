"""Tests for the data behind the simple dashboard page."""

from contextlib import closing
from datetime import UTC, datetime, timedelta
from http.server import ThreadingHTTPServer
import json
import sqlite3
from threading import Thread
from urllib.request import urlopen

import pytest

from andy_trader import fx_learner, fx_loop, opus_trader
from andy_trader.dashboard import _Handler
from andy_trader.dashboard_home import home_state
from andy_trader.store import connect
from andy_trader.total_pnl import create_snapshot_table

NOW = datetime(2026, 12, 25, 3, 0, tzinfo=UTC)  # the market is closed for Christmas


@pytest.fixture
def paths(tmp_path):
    crypto, forex = tmp_path / "crypto_observations.db", tmp_path / "fx_demo.db"
    with closing(connect(crypto)) as connection:
        create_snapshot_table(connection)
        connection.commit()
    with closing(connect(forex)) as connection:
        fx_loop._init_all_tables(connection)
        fx_learner.init_tables(connection)
        connection.commit()
    return crypto, forex


def _forex_run(connection, when, balance, equity, trades, estimated=0):
    connection.execute("INSERT INTO fx_account_history VALUES (?, ?, ?, ?)", (when.isoformat(), balance, equity, estimated))
    connection.executemany("INSERT INTO fx_position_history VALUES (?, ?, ?, ?, 0.1, ?)",
                           [(when.isoformat(), ticket, *trade) for ticket, trade in enumerate(trades)])


def test_forex_parts_add_up_to_the_total_at_every_moment(paths):
    with closing(sqlite3.connect(paths[1])) as connection:
        connection.execute("INSERT INTO fx_demo_equity_start VALUES ('2026-12-20', 100000, '2026-12-20T08:00:00+00:00')")
        _forex_run(connection, NOW - timedelta(hours=2), 100_000, 100_150, [("EUR-USD", "short", 200), ("USD-JPY", "long", -50)], 1)
        _forex_run(connection, NOW - timedelta(hours=1), 100_180, 99_980, [("USD-JPY", "long", -200)])
        connection.commit()

    forex = home_state(*paths, NOW)["forex"]

    assert forex["total"] == [150, -20]
    assert {part["name"]: part["values"] for part in forex["parts"]} == {
        "EUR/USD": [200, 0], "USD/JPY": [-50, -200], "Closed trades": [0, 180]}
    assert [sum(part["values"][i] for part in forex["parts"]) for i in (0, 1)] == forex["total"]
    assert (forex["account"], forex["start"]) == (99_980, 100_000)
    assert forex["estimated_until"] == (NOW - timedelta(hours=2)).timestamp()
    assert forex["market_opens"] == datetime(2026, 12, 27, 22, 0, tzinfo=UTC).timestamp()


def test_trades_made_by_hand_get_their_own_row_and_only_open_trades_have_a_direction(paths):
    with closing(sqlite3.connect(paths[1])) as connection:
        _forex_run(connection, NOW - timedelta(hours=1), 100, 105, [("EUR-USD", "short", 5)])
        _forex_run(connection, NOW, 100, 93, [("USD-JPY", "long", 3)])
        connection.commit()
    forex = home_state(*paths, NOW)["forex"]
    assert {part["name"]: part["values"] for part in forex["parts"]} == {
        "EUR/USD": [5, 0], "USD/JPY": [0, 3], "Other trades": [0, -10]}
    assert forex["notes"] == {"USD/JPY": "buy"}


def test_market_opens_is_empty_while_the_market_is_open(paths):
    with closing(sqlite3.connect(paths[1])) as connection:
        _forex_run(connection, NOW, 100, 100, [])
        connection.commit()
    assert home_state(*paths, datetime(2026, 12, 23, 12, 0, tzinfo=UTC))["forex"]["market_opens"] is None


def _snapshot(connection, when, **groups):
    for name, pnl in groups.items():
        value, open_cost = (None, 40.0) if name == "copy_book" and pnl == 90 else (1.0, 0.0)
        connection.execute("""INSERT INTO total_pnl_snapshots (recorded_at, group_name, starting_cash, value, pnl, open_cost)
                              VALUES (?, ?, 100, ?, ?, ?)""", (when.isoformat(), name, value, pnl, open_cost))


def test_crypto_counts_from_the_zero_point_and_explains_the_correction(paths):
    zero, middle, last = (NOW - timedelta(hours=h) for h in (3, 2, 1))
    with closing(sqlite3.connect(paths[0])) as connection:
        connection.execute("INSERT INTO total_pnl_baseline (id, recorded_at, total_pnl) VALUES (1, ?, -40)", (zero.isoformat(),))
        _snapshot(connection, zero - timedelta(hours=1), trend40=999, TOTAL=999)
        _snapshot(connection, zero, trend40=-40, copy_book=0, probe=0, acct500=0, TOTAL=-40)
        _snapshot(connection, middle, trend40=10, copy_book=90, probe=0, acct500=5, TOTAL=100)
        _snapshot(connection, last, trend40=60, copy_book=30, probe=0, acct500=7, TOTAL=90)
        connection.commit()

    crypto = home_state(*paths, NOW)["crypto"]

    assert crypto["total"] == [0, 140, 130]
    assert {part["name"]: part["values"] for part in crypto["parts"]} == {
        "40-day trend": [0, 50, 100], "Copied bets": [0, 90, 30]}
    assert crypto["separate"] == [{"name": "Separate $500 test book", "result": 7}]
    assert crypto["counting_fixed"] == {"time": last.timestamp(), "change": -60}


def test_the_newest_opus_decisions_are_told_in_plain_words(paths):
    with closing(sqlite3.connect(paths[0])) as crypto, closing(sqlite3.connect(paths[1])) as forex:
        crypto.execute("INSERT INTO total_pnl_baseline (id, recorded_at, total_pnl) VALUES (1, ?, 0)", (NOW.isoformat(),))
        _snapshot(crypto, NOW, trend40=0, TOTAL=0)
        _forex_run(forex, NOW, 100, 100, [])
        opus_trader.create_decisions_table(crypto)
        opus_trader.create_decisions_table(forex)
        yesterday, today = NOW - timedelta(days=1), NOW - timedelta(hours=2)
        for connection, name, when, target, reason in (
            (forex, "EUR-USD", yesterday, "long", "old"), (forex, "EUR-USD", today, "short", "The <b>dollar</b> is strong."),
            (forex, "XAU-USD", today, "flat", "Nothing to see."), (crypto, "BTC-USD", today, "long", "Buyers are back."),
        ):
            connection.execute("""
                INSERT INTO opus_decisions (day, instrument, decided_at, model, effort, evidence_hash, target, conviction,
                                            probability_up, reason, proves_wrong)
                VALUES (?, ?, ?, 'm', 'max', '', ?, 0.35, 0.4, ?, 'It turns.')
            """, (when.date().isoformat(), name, when.isoformat(), target, reason))
        crypto.commit()
        forex.commit()

    state = home_state(*paths, NOW)
    shared = {"time": today.timestamp(), "conviction": 0.35, "proves_wrong": "It turns."}
    assert state["forex"]["opus"] == [
        {"name": "EUR/USD", "action": "Sell", "reason": "The <b>dollar</b> is strong.", **shared},
        {"name": "XAU/USD", "action": "Stay out", "reason": "Nothing to see.", **shared},
    ]
    assert state["crypto"]["opus"] == [{"name": "BTC/USD", "action": "Buy", "reason": "Buyers are back.", **shared}]


def test_before_the_first_opus_decision_the_page_has_an_empty_list(paths):
    with closing(sqlite3.connect(paths[0])) as connection:
        connection.execute("INSERT INTO total_pnl_baseline (id, recorded_at, total_pnl) VALUES (1, ?, 0)", (NOW.isoformat(),))
        _snapshot(connection, NOW, trend40=0, TOTAL=0)
        connection.commit()
    assert home_state(*paths, NOW)["crypto"]["opus"] == []


def test_old_moments_are_thinned_and_new_ones_kept(paths):
    with closing(sqlite3.connect(paths[1])) as connection:
        for hour in range(24 * 10):
            _forex_run(connection, NOW - timedelta(hours=hour), 100, 100 + hour, [])
        connection.commit()
    times = home_state(*paths, NOW)["forex"]["times"]
    week_ago = (NOW - timedelta(days=7)).timestamp()
    assert sum(time > week_ago for time in times) == 24 * 7
    assert sum(time <= week_ago for time in times) == 13  # 3 days that start at 03:00 touch 13 blocks of 6 hours
    assert times == sorted(times)


def test_empty_and_missing_databases_give_a_plain_sentence(paths, tmp_path):
    state = home_state(*paths, NOW)
    assert "Nothing is saved yet" in state["forex"]["message"]
    assert "Nothing is saved yet" in state["crypto"]["message"]
    assert home_state(paths[0], tmp_path / "gone.db", NOW)["forex"] == {"message": "Its database is missing."}


def test_server_has_the_simple_page_the_details_page_and_the_font(paths):
    class Handler(_Handler):
        database_path = paths[0]

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        worker.start()
        try:
            def get(path):
                with urlopen(f"http://127.0.0.1:{server.server_port}{path}", timeout=5) as response:
                    return response.headers["Content-Type"], response.read()

            assert b'href="/details"' in get("/")[1]
            assert b"Live Monitor" in get("/details")[1]
            assert get("/figtree.woff2")[0] == "font/woff2"
            assert set(json.loads(get("/api/home")[1])) == {"now", "forex", "crypto"}
        finally:
            server.shutdown()
            worker.join()
