"""Tests for the data behind the simple dashboard page."""

from contextlib import closing
from datetime import UTC, datetime, timedelta
from http.server import ThreadingHTTPServer
import json
import sqlite3
from threading import Thread
from urllib.request import urlopen

import pytest

from andy_trader import fx_learner, fx_loop, grow_book, opus_trader, total_pnl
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


def _first_grow_day(connection):
    connection.execute("INSERT INTO grow_book_days VALUES ('2026-11-30', 9990.01, 2000, 3000, 4000, 990.01, 9.99)")
    connection.executemany("INSERT INTO grow_book_trades VALUES ('2026-11-30', ?, ?, ?)", [
        ("SPY", 2000, 2), ("EFA", 3000, 3), ("IEF", 4000, 4), ("GLD", 990.01, .99),
    ])


def test_crypto_subtotals_follow_the_combined_line_without_separate_accounts(paths):
    zero, middle = NOW - timedelta(hours=2), NOW - timedelta(hours=1)
    with closing(sqlite3.connect(paths[0])) as connection:
        total_pnl.set_baseline(connection, total_pnl=-20, recorded_at=zero.isoformat())
        _snapshot(connection, zero, trend40=10, bond_book=-30, TOTAL=-20)
        _snapshot(connection, middle, trend40=60.006, new_strategy=-5.002, bond_book=-40, copy_book=-14.996,
                  acct500=500, TOTAL=0.008)
        _snapshot(connection, NOW, trend40=20, new_strategy=-7, bond_book=-40, price_target_book=-20,
                  copy_book=-15, cheap_ask_book=5, probe=-1, probe_x10=-10, acct500=600, TOTAL=-68)
        grow_book.initialize_grow_book(connection)
        _first_grow_day(connection)
        connection.commit()

    state = home_state(*paths, NOW)
    crypto = state["crypto"]
    assert state["grow"]["total"] == [-9.99]
    assert {part["name"]: part["group"] for part in crypto["parts"]} == {
        "40-day trend": "Still running", "New strategy": "Still running",
        "High-probability bets": "Stopped", "Price-target bets": "Stopped", "Copied bets": "Stopped",
        "Cheap asks": "Stopped", "Prediction test (1×)": "Stopped", "Prediction test (10×)": "Stopped",
    }
    assert crypto["times"] == [stamp.timestamp() for stamp in (zero, middle, NOW)]
    assert crypto["total"] == [0, 20.01, -48]
    assert crypto["subtotals"] == {"Still running": [0, 45.01, 3], "Stopped": [0, -25, -51]}
    assert [round(sum(pair), 2) for pair in zip(*crypto["subtotals"].values())] == crypto["total"]


def test_grow_shows_each_holdings_result_after_fees_and_rebalancing(paths):
    with closing(sqlite3.connect(paths[0])) as connection:
        grow_book.initialize_grow_book(connection)
        _first_grow_day(connection)
        connection.executemany("INSERT INTO grow_book_days VALUES (?, ?, ?, ?, ?, ?, ?)", [
            ("2026-12-01", 10039.01, 1600, 2950, 4010, 1479.01, 1),
            ("2026-12-02", 10019.01, 1580, 2950, 4010, 1479.01, 0),
        ])
        connection.executemany("INSERT INTO grow_book_trades VALUES (?, ?, ?, ?)", [
            ("2026-12-01", "SPY", -500, .50), ("2026-12-01", "GLD", 499, .50),
        ])
        connection.commit()

    grow = home_state(*paths, NOW)["grow"]
    assert grow["times"] == [(datetime(2026, 11, 30, tzinfo=UTC) + timedelta(days=i)).timestamp() for i in range(3)]
    assert grow["total"] == [-9.99, 39.01, 19.01]
    assert {part["name"]: part["values"] for part in grow["parts"]} == {
        "US stocks": [-2, 97.50, 77.50], "World stocks": [-3, -53, -53],
        "Government bonds": [-4, 6, 6], "Gold": [-.99, -11.49, -11.49],
    }


def test_grow_is_separate_from_crypto_profit_report_and_zero_point(paths):
    zero = NOW - timedelta(days=1)
    with closing(sqlite3.connect(paths[0])) as connection:
        connection.row_factory = sqlite3.Row
        total_pnl.set_baseline(connection, total_pnl=-40, recorded_at=zero.isoformat())
        _snapshot(connection, zero, trend40=-40, TOTAL=-40)
        _snapshot(connection, NOW, trend40=-60, TOTAL=-60)
        grow_book.initialize_grow_book(connection)
        connection.commit()
        before = home_state(*paths, NOW)
        assert "Nothing is saved yet" in before["grow"]["message"]
        report = total_pnl.collect_all_groups(connection, read_books=None)

        _first_grow_day(connection)
        connection.commit()
        after = home_state(*paths, NOW)
        assert after["grow"]["total"] == [-9.99]
        assert after["crypto"] == before["crypto"]
        assert after["crypto"]["total"] == [0, -20]
        assert total_pnl.collect_all_groups(connection, read_books=None) == report
        assert total_pnl.get_baseline(connection) == (zero.isoformat(), -40)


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
    assert "Nothing is saved yet" in state["grow"]["message"]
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
            assert set(json.loads(get("/api/home")[1])) == {"now", "forex", "crypto", "grow"}
        finally:
            server.shutdown()
            worker.join()
