from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
from unittest.mock import Mock
from urllib.parse import parse_qs, urlparse

import pytest

from andy_trader import learning_rule
from andy_trader import copy_book as copy
from andy_trader.complete_set import taker_fee
from andy_trader.copy_bids import load_last_bids, save_last_bids
from andy_trader.store import connect
import run_copy_book as runner


@pytest.fixture(autouse=True)
def copying_is_on(monkeypatch):
    monkeypatch.setattr(copy, "PAUSED", False)

NOW = datetime.fromtimestamp(1300, UTC)


def make_trade(
    tx="0xtx1",
    asset="tok1",
    cid="0xc1",
    price=0.90,
    ts=1000,
    side="BUY",
    trade_type="TRADE",
    title="Will Bitcoin hit 100k?",
    outcome="Yes",
    size=10,
    event_slug=None,
):
    return {
        "type": trade_type,
        "side": side,
        "transaction_hash": tx,
        "token_id": asset,
        "condition_id": cid,
        "price": price,
        "timestamp": ts,
        "title": title,
        "outcome": outcome,
        "size": size,
        "event_slug": event_slug,
    }


def make_book(price=0.90, size=100):
    return {"asks": [{"price": str(price), "size": str(size)}]}


@pytest.fixture
def db(tmp_path):
    connection = connect(tmp_path / "copy_test.db")
    copy.initialize_copy_book(connection)
    yield connection
    connection.close()


@pytest.fixture(autouse=True)
def network(monkeypatch):
    state = {
        "activity": {address: [] for address in copy.WALLETS.values()},
        "holdings": {},
        # (tokens, has_more, next_cursor) answers, served one after the other instead of "holdings".
        "holdings_pages": [],
        "books": {},
        "markets": {},
        "market_requests": [],
    }

    def mock_http(url, timeout):
        parsed = urlparse(url)
        params = parse_qs(parsed.query)
        if parsed.netloc == "data-api.polymarket.com" and parsed.path == "/v2/activity":
            return {
                "data": state["activity"].get(params["user"][0], []),
                "pagination": {"limit": 500, "offset": 0, "has_more": False, "next_cursor": None},
            }
        if parsed.netloc == "data-api.polymarket.com" and parsed.path == "/v2/positions":
            if state["holdings_pages"]:
                tokens, has_more, next_cursor = state["holdings_pages"].pop(0)
                return {
                    "data": [holding(token, 10.0) for token in tokens],
                    "pagination": {"has_more": has_more, "next_cursor": next_cursor},
                }
            return {
                "data": state["holdings"].get(params["user"][0], []),
                "pagination": {"limit": 500, "offset": 0, "has_more": False, "next_cursor": None},
            }
        if url.startswith(copy.CLOB_BOOK_URL):
            tok = params["token_id"][0]
            return state["books"].get(tok, make_book(0.90, 100))
        if url.startswith(copy.GAMMA_MARKETS_URL):
            cid, = params["condition_ids"]
            assert cid, f"Missing condition ID in {url}"
            closed, = params.get("closed", ["false"])
            closed = closed.lower()
            assert closed in {"false", "true", "any"}, f"Invalid closed filter in {url}"
            state["market_requests"].append((cid, closed))
            markets = state["markets"].get(cid, [])
            if closed == "any":
                return markets
            return [market for market in markets if market["closed"] == (closed == "true")]
        raise AssertionError(f"Unexpected url: {url}")

    monkeypatch.setattr("andy_trader.wallet_scout._http_json", mock_http)
    monkeypatch.setattr("andy_trader.wallet_scout.REQUEST_DELAY", 0)
    monkeypatch.setattr(copy, "_http_json", mock_http)
    return state


def positions(db):
    return db.execute("SELECT * FROM copy_book_positions").fetchall()


def test_first_pass_copies_nothing_and_stores_starting_point(db, network):
    assert copy.WALLETS["lpgb"] == "0x1f5f9fa318fbda8350ac143b4df657287df850fa"
    assert copy.WALLETS["bigggggggg"] == "0x511f9c771449162349795d17becf8b37031acbe1"
    assert copy.WALLETS["0x448861155279dbf833d041b963e3ac854599e319"] == "0x448861155279dbf833d041b963e3ac854599e319"
    assert copy.WALLETS["paddaa"] == "0x60a92c8620846d81f5ea17b0564e0d4b7c545a71"
    network["activity"][copy.WALLETS["sharky6999"]] = [
        make_trade(tx="tx1", ts=1000),
        make_trade(tx="tx2", ts=900),
    ]
    network["activity"][copy.WALLETS["dromedaryy"]] = [
        make_trade(tx="tx3", ts=800),
    ]
    network["activity"][copy.WALLETS["lpgb"]] = [
        make_trade(tx="tx4", ts=1100),
        make_trade(tx="tx5", ts=1200),
    ]
    network["activity"][copy.WALLETS["bigggggggg"]] = [
        make_trade(tx="tx6", ts=1300),
    ]
    network["activity"][copy.WALLETS["0x448861155279dbf833d041b963e3ac854599e319"]] = [
        make_trade(tx="tx7", ts=1400),
    ]
    network["activity"][copy.WALLETS["paddaa"]] = [
        make_trade(tx="tx8", ts=1500),
    ]

    errors = copy.run_once(db, now=NOW)
    assert errors == []
    assert positions(db) == []

    cursors = dict(db.execute("SELECT wallet_name, newest_timestamp FROM copy_book_cursor"))
    assert cursors == {
        "sharky6999": 1000, "dromedaryy": 800, "lpgb": 1200, "bigggggggg": 1300,
        "0x448861155279dbf833d041b963e3ac854599e319": 1400, "paddaa": 1500,
    }


def test_parsing_activity_and_no_duplicates(db, network, monkeypatch):
    monkeypatch.setattr(copy, "PAUSED_WALLETS", set())
    # Pass 1: establishes starting point at 1000
    network["activity"][copy.WALLETS["sharky6999"]] = [make_trade(tx="tx0", ts=1000)]
    copy.run_once(db, now=NOW)
    assert positions(db) == []

    # Pass 2: activity has:
    # - a new BUY (ts 1050)
    # - a SELL (ts 1050)
    # - a non-TRADE (ts 1050)
    # - an old trade (ts 1000)
    network["activity"][copy.WALLETS["sharky6999"]] = [
        make_trade(tx="tx_buy", asset="tok1", ts=1050, side="BUY", trade_type="TRADE"),
        make_trade(tx="tx_sell", asset="tok2", ts=1050, side="SELL", trade_type="TRADE"),
        make_trade(tx="tx_transfer", asset="tok3", ts=1050, trade_type="TRANSFER"),
        make_trade(tx="tx_old", asset="tok4", ts=1000, side="BUY", trade_type="TRADE"),
    ]
    copy.run_once(db, now=NOW)

    rows = positions(db)
    assert len(rows) == 1
    assert rows[0]["tx_hash"] == "tx_buy"
    assert rows[0]["token_id"] == "tok1"
    assert rows[0]["condition_id"] == "0xc1"
    seen = {tuple(row) for row in db.execute("SELECT tx_hash, token_id FROM copy_book_seen")}
    assert seen == {("tx_buy", "tok1")}
    # Pass 3: same activity list again; repeated trade must not be copied twice
    copy.run_once(db, now=NOW)
    rows2 = positions(db)
    assert len(rows2) == 1


@pytest.mark.parametrize("delay", [25 * 60, 40 * 60])
def test_trade_freshness_limit(db, network, delay, monkeypatch):
    monkeypatch.setattr(copy, "PAUSED_WALLETS", set())
    with db:
        db.execute(
            "INSERT INTO copy_book_cursor (wallet_name, newest_timestamp) VALUES (?, ?)",
            ("sharky6999", int(NOW.timestamp()) - 10_000),
        )
    network["activity"][copy.WALLETS["sharky6999"]] = [
        make_trade(tx="tx_delay", asset="tok_delay", ts=int(NOW.timestamp()) - delay),
    ]

    errors = copy.run_once(db, now=NOW)

    assert errors == []
    skips = dict(db.execute("SELECT reason, count FROM copy_book_skips WHERE wallet_name='sharky6999'"))
    seen = {tuple(row) for row in db.execute("SELECT tx_hash, token_id FROM copy_book_seen")}
    if delay > copy.MAX_DELAY_SECONDS:
        assert positions(db) == []
        assert skips == {"stale": 1}
        assert seen == {("tx_delay", "tok_delay")}
        assert copy.BOOK_READS == 0
    else:
        row, = positions(db)
        assert row["tx_hash"] == "tx_delay"
        assert row["delay_seconds"] == delay
        assert skips == {}
        assert seen == {("tx_delay", "tok_delay")}


def test_stale_trade_counted_once_across_passes(db, network, monkeypatch):
    monkeypatch.setattr(copy, "PAUSED_WALLETS", set())
    with db:
        db.execute(
            "INSERT INTO copy_book_cursor (wallet_name, newest_timestamp) VALUES (?, ?)",
            ("sharky6999", int(NOW.timestamp()) - 10_000),
        )
    network["activity"][copy.WALLETS["sharky6999"]] = [
        make_trade(tx="tx_stale", asset="tok_stale", ts=int(NOW.timestamp()) - 40 * 60),
    ]

    copy.run_once(db, now=NOW)
    copy.run_once(db, now=NOW)

    skips = dict(db.execute("SELECT reason, count FROM copy_book_skips WHERE wallet_name='sharky6999'"))
    assert skips == {"stale": 1}
    assert positions(db) == []


@pytest.mark.parametrize(("metadata", "expected_fee"), [
    ({"feesEnabled": True, "feeSchedule": {"rate": 0.05}}, 0.45),
    ({"feesEnabled": False, "feeSchedule": {"rate": 0.05}}, 0.0),
    ({"feesEnabled": True, "feeSchedule": {"rate": "unreadable"}}, 0.63),
    (None, 0.63),
], ids=["sports", "fees-off", "unreadable-rate", "request-failed"])
def test_fill_rules_fee_and_delay(db, network, monkeypatch, metadata, expected_fee):
    monkeypatch.setattr(copy, "PAUSED_WALLETS", set())
    # First pass
    network["activity"][copy.WALLETS["sharky6999"]] = [make_trade(tx="tx0", ts=1000)]
    copy.run_once(db, now=NOW)
    assert network["market_requests"] == []

    # Pass 2: fill at 0.90
    trade_ts = int(NOW.timestamp() - 15)  # 15s delay
    network["activity"][copy.WALLETS["sharky6999"]] = [
        make_trade(tx="tx_fill", asset="tok_90", price=0.90, ts=trade_ts)
    ]
    network["books"]["tok_90"] = make_book(price=0.90, size=100)
    if metadata is not None:
        network["markets"]["0xc1"] = [{"conditionId": "0xc1", "closed": False, **metadata}]
    else:
        original_http = copy._http_json

        def fail_gamma(url, timeout):
            if url.startswith(copy.GAMMA_MARKETS_URL):
                raise OSError("Gamma unavailable")
            return original_http(url, timeout)

        monkeypatch.setattr(copy, "_http_json", fail_gamma)

    assert copy.run_once(db, now=NOW) == []
    if metadata is not None:
        assert network["market_requests"] == [("0xc1", "any")]
    rows = positions(db)
    assert len(rows) == 1
    row = rows[0]
    assert row["fill_price"] == pytest.approx(0.90)
    assert row["fee"] == pytest.approx(expected_fee)
    assert row["delay_seconds"] == pytest.approx(15.0)


def test_fill_rules_skips(db, network, monkeypatch):
    monkeypatch.setattr(copy, "PAUSED_WALLETS", set())
    # Pass 1
    network["activity"][copy.WALLETS["sharky6999"]] = [make_trade(tx="tx0", ts=1000)]
    copy.run_once(db, now=NOW)

    # 0.99 fill -> fill_too_high
    network["activity"][copy.WALLETS["sharky6999"]] = [
        make_trade(tx="tx_high", asset="tok_high", ts=1100)
    ]
    network["books"]["tok_high"] = make_book(price=0.99, size=100)
    copy.run_once(db, now=NOW)
    assert positions(db) == []
    skips = dict(db.execute("SELECT reason, count FROM copy_book_skips WHERE wallet_name='sharky6999'").fetchall())
    assert skips.get("fill_too_high") == 1

    # 0.03 fill -> fill_too_low
    network["activity"][copy.WALLETS["sharky6999"]] = [
        make_trade(tx="tx_low", asset="tok_low", ts=1200)
    ]
    network["books"]["tok_low"] = make_book(price=0.03, size=100)
    copy.run_once(db, now=NOW)
    skips = dict(db.execute("SELECT reason, count FROM copy_book_skips WHERE wallet_name='sharky6999'").fetchall())
    assert skips.get("fill_too_low") == 1

    # thin book (< 100 shares) -> thin_book
    network["activity"][copy.WALLETS["sharky6999"]] = [
        make_trade(tx="tx_thin", asset="tok_thin", ts=1300)
    ]
    network["books"]["tok_thin"] = make_book(price=0.90, size=50)
    copy.run_once(db, now=NOW)
    skips = dict(db.execute("SELECT reason, count FROM copy_book_skips WHERE wallet_name='sharky6999'").fetchall())
    assert skips.get("thin_book") == 1
    assert network["market_requests"] == []


def test_61st_open_position_skipped(db, network, monkeypatch):
    monkeypatch.setattr(copy, "PAUSED_WALLETS", set())
    # Insert 60 open positions for sharky6999
    with db:
        for i in range(60):
            db.execute("""
                INSERT INTO copy_book_positions (
                    wallet_name, wallet, tx_hash, token_id, condition_id, title, outcome,
                    their_price, their_timestamp, fill_price, fee, shares, opened_at, delay_seconds
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                "sharky6999", copy.WALLETS["sharky6999"], f"tx_{i}", f"tok_{i}", f"cid_{i}",
                "Question", "Yes", 0.90, 1000 + i, 0.90, 0.63, 100, NOW.isoformat(), 5.0,
            ))
        db.execute(
            "INSERT INTO copy_book_cursor (wallet_name, newest_timestamp) VALUES ('sharky6999', 1100)"
        )

    # Next trade: 61st position
    network["activity"][copy.WALLETS["sharky6999"]] = [
        make_trade(tx="tx_61", asset="tok_61", ts=1200)
    ]
    network["books"]["tok_61"] = make_book(price=0.90, size=100)

    copy.run_once(db, now=NOW)
    count = db.execute("SELECT COUNT(*) FROM copy_book_positions WHERE wallet_name='sharky6999'").fetchone()[0]
    assert count == 60

    skips = dict(db.execute("SELECT reason, count FROM copy_book_skips WHERE wallet_name='sharky6999'").fetchall())
    assert skips.get("max_open") == 1


def test_second_buy_on_same_token_skipped_as_token_cap(db, network, monkeypatch):
    monkeypatch.setattr(copy, "PAUSED_WALLETS", set())
    network["activity"][copy.WALLETS["sharky6999"]] = [make_trade(tx="tx0", ts=1000)]
    copy.run_once(db, now=NOW)

    network["activity"][copy.WALLETS["sharky6999"]] = [make_trade(tx="tx_first", asset="tok1", ts=1050)]
    copy.run_once(db, now=NOW)
    row, = positions(db)
    assert row["tx_hash"] == "tx_first"

    network["activity"][copy.WALLETS["sharky6999"]] = [make_trade(tx="tx_second", asset="tok1", ts=1100)]
    copy.run_once(db, now=NOW)
    assert copy.BOOK_READS == 1  # The open copy's best bid only; the capped trade reads no book.
    copy.run_once(db, now=NOW)

    row, = positions(db)
    assert row["tx_hash"] == "tx_first"
    skips = dict(db.execute("SELECT reason, count FROM copy_book_skips WHERE wallet_name='sharky6999'").fetchall())
    assert skips == {"token_cap": 1}


def test_same_token_for_different_wallet_is_still_copied(db, network, monkeypatch):
    monkeypatch.setattr(copy, "PAUSED_WALLETS", set())
    for wallet_name in ("sharky6999", "dromedaryy"):
        network["activity"][copy.WALLETS[wallet_name]] = [make_trade(tx="tx0", ts=1000)]
    copy.run_once(db, now=NOW)

    network["activity"][copy.WALLETS["sharky6999"]] = [make_trade(tx="tx_sharky", asset="tok1", ts=1050)]
    network["activity"][copy.WALLETS["dromedaryy"]] = [make_trade(tx="tx_dromedaryy", asset="tok1", ts=1060)]
    copy.run_once(db, now=NOW)

    copied = {(row["wallet_name"], row["token_id"]) for row in positions(db)}
    assert copied == {("sharky6999", "tok1"), ("dromedaryy", "tok1")}
    assert db.execute("SELECT COUNT(*) FROM copy_book_skips").fetchone()[0] == 0


def test_second_token_of_same_event_skipped_as_event_cap(db, network, monkeypatch):
    monkeypatch.setattr(copy, "PAUSED_WALLETS", set())
    network["activity"][copy.WALLETS["sharky6999"]] = [make_trade(tx="tx0", ts=1000)]
    copy.run_once(db, now=NOW)

    network["activity"][copy.WALLETS["sharky6999"]] = [
        make_trade(tx="tx_first", asset="tok_spread_1", ts=1050, event_slug="game-1"),
        make_trade(tx="tx_second", asset="tok_spread_2", ts=1100, event_slug="game-1"),
    ]
    copy.run_once(db, now=NOW)

    row, = positions(db)
    assert (row["tx_hash"], row["event_slug"]) == ("tx_first", "game-1")
    skips = dict(db.execute("SELECT reason, count FROM copy_book_skips WHERE wallet_name='sharky6999'").fetchall())
    assert skips == {"event_cap": 1}


def test_same_event_for_different_wallet_is_still_copied(db, network, monkeypatch):
    monkeypatch.setattr(copy, "PAUSED_WALLETS", set())
    for wallet_name in ("sharky6999", "dromedaryy"):
        network["activity"][copy.WALLETS[wallet_name]] = [make_trade(tx="tx0", ts=1000)]
    copy.run_once(db, now=NOW)

    network["activity"][copy.WALLETS["sharky6999"]] = [
        make_trade(tx="tx_sharky", asset="tok1", ts=1050, event_slug="game-1"),
    ]
    network["activity"][copy.WALLETS["dromedaryy"]] = [
        make_trade(tx="tx_dromedaryy", asset="tok2", ts=1060, event_slug="game-1"),
    ]
    copy.run_once(db, now=NOW)

    copied = {(row["wallet_name"], row["token_id"]) for row in positions(db)}
    assert copied == {("sharky6999", "tok1"), ("dromedaryy", "tok2")}
    assert db.execute("SELECT COUNT(*) FROM copy_book_skips").fetchone()[0] == 0


@pytest.mark.parametrize("event_slug", [None, ""])
def test_trades_without_event_slug_are_not_blocked(db, network, monkeypatch, event_slug):
    monkeypatch.setattr(copy, "PAUSED_WALLETS", set())
    network["activity"][copy.WALLETS["sharky6999"]] = [make_trade(tx="tx0", ts=1000)]
    copy.run_once(db, now=NOW)

    network["activity"][copy.WALLETS["sharky6999"]] = [
        make_trade(tx="tx_a", asset="tok_a", ts=1050, event_slug=event_slug),
        make_trade(tx="tx_b", asset="tok_b", ts=1100, event_slug=event_slug),
    ]
    copy.run_once(db, now=NOW)

    assert [(row["token_id"], row["event_slug"]) for row in positions(db)] == [("tok_a", None), ("tok_b", None)]
    assert db.execute("SELECT COUNT(*) FROM copy_book_skips").fetchone()[0] == 0


def test_existing_database_gets_event_slug_column(tmp_path):
    connection = connect(tmp_path / "old.db")
    connection.execute("""
        CREATE TABLE copy_book_positions (
            wallet_name TEXT NOT NULL, wallet TEXT NOT NULL, tx_hash TEXT NOT NULL,
            token_id TEXT NOT NULL, condition_id TEXT NOT NULL, title TEXT NOT NULL,
            outcome TEXT NOT NULL, their_price REAL NOT NULL, their_timestamp INTEGER NOT NULL,
            fill_price REAL NOT NULL, fee REAL NOT NULL, shares REAL NOT NULL,
            opened_at TEXT NOT NULL, delay_seconds REAL NOT NULL,
            settled_at TEXT, win INTEGER, pnl REAL,
            UNIQUE (wallet, tx_hash, token_id)
        )
    """)
    connection.execute(
        "INSERT INTO copy_book_positions VALUES "
        "('sharky6999', 'w', 'tx1', 'tok1', 'c1', 't', 'Yes', 0.5, 1, 0.5, 1.0, 100, 'now', 5, NULL, NULL, NULL)"
    )
    connection.commit()

    copy.initialize_copy_book(connection)
    copy.initialize_copy_book(connection)

    row, = positions(connection)
    assert row["tx_hash"] == "tx1"
    assert row["event_slug"] is None
    connection.close()


def test_settlement_win_and_loss(db, network):
    # Insert two open positions: one buying Yes, one buying No on cid1
    cid = "0xcid_settle"
    with db:
        db.execute("""
            INSERT INTO copy_book_positions (
                wallet_name, wallet, tx_hash, token_id, condition_id, title, outcome,
                their_price, their_timestamp, fill_price, fee, shares, opened_at, delay_seconds
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            "sharky6999", copy.WALLETS["sharky6999"], "tx_win", "tok_y", cid,
            "Will BTC reach 150k?", "Yes", 0.90, 1000, 0.90, 0.63, 100, NOW.isoformat(), 5.0,
        ))
        db.execute("""
            INSERT INTO copy_book_positions (
                wallet_name, wallet, tx_hash, token_id, condition_id, title, outcome,
                their_price, their_timestamp, fill_price, fee, shares, opened_at, delay_seconds
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            "dromedaryy", copy.WALLETS["dromedaryy"], "tx_loss", "tok_n", cid,
            "Will BTC reach 150k?", "No", 0.10, 1000, 0.10, 0.63, 100, NOW.isoformat(), 5.0,
        ))

    # Mock Gamma markets endpoint for cid
    network["markets"][cid] = [{
        "id": "m1",
        "conditionId": cid,
        "closed": True,
        "outcomes": '["Yes", "No"]',
        "outcomePrices": '["1", "0"]',
    }]

    copy.run_once(db, now=NOW)

    rows = {r["tx_hash"]: r for r in positions(db)}
    win_row = rows["tx_win"]
    loss_row = rows["tx_loss"]

    assert win_row["win"] == 1
    # pnl = 100 * (1 - 0.90) - 0.63 = 9.37
    assert win_row["pnl"] == pytest.approx(9.37)
    assert win_row["settled_at"] is not None

    assert loss_row["win"] == 0
    # pnl = 100 * (0 - 0.10) - 0.63 = -10.63
    assert loss_row["pnl"] == pytest.approx(-10.63)
    assert loss_row["settled_at"] is not None


@pytest.mark.parametrize("outcome, win, pnl", [
    ("No", 1, 9.37),
    ("Yes", 0, -90.63),
])
def test_settle_positions_with_resolved_gamma_market(db, network, outcome, win, pnl):
    cid = "0xcid_resolved"
    with db:
        db.execute("""
            INSERT INTO copy_book_positions (
                wallet_name, wallet, tx_hash, token_id, condition_id, title, outcome,
                their_price, their_timestamp, fill_price, fee, shares, opened_at, delay_seconds
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            "sharky6999", copy.WALLETS["sharky6999"], "tx_resolved", "tok1", cid,
            "Will BTC dip to 78k?", outcome, 0.90, 1000, 0.90, 0.63, 100, NOW.isoformat(), 5.0,
        ))
    network["markets"][cid] = [{
        "conditionId": cid,
        "closed": True,
        "umaResolutionStatus": "resolved",
        "outcomes": '["Yes", "No"]',
        "outcomePrices": '["0", "1"]',
    }]
    errors = []

    copy.settle_positions(db, NOW, errors)

    row = positions(db)[0]
    assert errors == []
    assert row["settled_at"] == NOW.isoformat()
    assert row["win"] == win
    assert row["pnl"] == pytest.approx(pnl)


@pytest.mark.parametrize("markets", [
    [],
    [{
        "conditionId": "0xcid_unresolved",
        "closed": False,
        "outcomes": '["Yes", "No"]',
        "outcomePrices": '["0.5", "0.5"]',
    }],
    [{
        "conditionId": "0xcid_unresolved",
        "closed": True,
        "outcomes": '["Yes", "No"]',
        "outcomePrices": '["0.5", "0.5"]',
    }],
], ids=["empty", "open", "closed-tied"])
def test_settle_positions_leaves_unresolved_positions_open(db, network, markets):
    cid = "0xcid_unresolved"
    with db:
        db.execute("""
            INSERT INTO copy_book_positions (
                wallet_name, wallet, tx_hash, token_id, condition_id, title, outcome,
                their_price, their_timestamp, fill_price, fee, shares, opened_at, delay_seconds
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            "sharky6999", copy.WALLETS["sharky6999"], "tx_unresolved", "tok1", cid,
            "Will BTC dip to 78k?", "Yes", 0.90, 1000, 0.90, 0.63, 100, NOW.isoformat(), 5.0,
        ))
    network["markets"][cid] = markets
    errors = []

    copy.settle_positions(db, NOW, errors)

    row = positions(db)[0]
    assert errors == []
    assert row["settled_at"] is None
    assert row["win"] is None
    assert row["pnl"] is None


def test_format_report(db):
    # Add positions and skips
    with db:
        db.execute("""
            INSERT INTO copy_book_positions (
                wallet_name, wallet, tx_hash, token_id, condition_id, title, outcome,
                their_price, their_timestamp, fill_price, fee, shares, opened_at, delay_seconds,
                settled_at, win, pnl
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            "sharky6999", copy.WALLETS["sharky6999"], "tx1", "tok1", "c1",
            "Will BTC reach 100k?", "Yes", 0.90, 1000, 0.90, 0.63, 100, NOW.isoformat(), 5.0,
            NOW.isoformat(), 1, 9.37,
        ))
        db.execute("""
            INSERT INTO copy_book_positions (
                wallet_name, wallet, tx_hash, token_id, condition_id, title, outcome,
                their_price, their_timestamp, fill_price, fee, shares, opened_at, delay_seconds,
                settled_at, win, pnl
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            "sharky6999", copy.WALLETS["sharky6999"], "tx2", "tok2", "c2",
            "Will ETH reach 5k?", "No", 0.90, 1010, 0.90, 0.63, 100, NOW.isoformat(), 7.0,
            NOW.isoformat(), 0, -90.63,
        ))
        copy.record_skip(db, NOW, "sharky6999", "thin_book")
        copy.record_skip(db, NOW, "sharky6999", "stale")
        copy.record_skip(db, NOW, "sharky6999", "token_cap")
        copy.record_skip(db, NOW, "sharky6999", "event_cap")

    rep = copy.format_report(db)
    assert "Copy Book (paper only)" in rep
    assert {line for line in rep.splitlines() if line.startswith("Wallet: ")} == {
        "Wallet: sharky6999", "Wallet: dromedaryy", "Wallet: lpgb", "Wallet: bigggggggg",
        "Wallet: 0x448861155279dbf833d041b963e3ac854599e319", "Wallet: paddaa",
    }
    assert "Open positions: 0" in rep
    assert "Settled positions: 2" in rep
    assert "thin_book: 1" in rep
    assert "stale: 1" in rep
    assert "token_cap: 1" in rep
    assert "event_cap: 1" in rep
    assert "Worst loss: $-90.63" in rep
    assert "Worst loss: $0.00" not in rep
    assert "Worst loss: n/a" in rep
    assert "Median delay_seconds: 6.0s" in rep
    assert "Average price difference (fill - their): +0.0000" in rep
    assert "Bootstrap 95 percent interval for average pnl per position:" in rep
    assert "Verdict: not enough settled positions yet (2 of 100)" in rep
    assert "By strategy slice" in rep


def test_format_report_wallet_row_has_wallet_heading(db):
    rep = copy.format_report(db)
    lines = rep.splitlines()
    wallet_row = lines.index("sharky6999 | 0 | 0 | n/a | n/a | n/a | n/a | n/a | n/a | 0 | n/a")
    assert lines[wallet_row - 1].startswith("Wallet | Settled | Wins |")
    assert lines[lines.index("By strategy slice") + 1].startswith("Slice | Settled | Wins |")


def insert_settled(db, wallet_name, tx, cid, pnl):
    with db:
        db.execute("""
            INSERT INTO copy_book_positions (
                wallet_name, wallet, tx_hash, token_id, condition_id, title, outcome,
                their_price, their_timestamp, fill_price, fee, shares, opened_at, delay_seconds,
                settled_at, win, pnl
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            wallet_name, copy.WALLETS[wallet_name], tx, "tok1", cid,
            "Will BTC reach 100k?", "Yes", 0.50, 1000, 0.50, 0.0, 100, NOW.isoformat(), 5.0,
            NOW.isoformat(), int(pnl > 0), pnl,
        ))


def wallet_row(db, wallet_name):
    lines = copy.format_report(db).splitlines()
    return next(line for line in lines if line.startswith(f"{wallet_name} | ")).split(" | ")


def test_positions_on_same_condition_id_are_one_event(db):
    insert_settled(db, "dromedaryy", "tx1", "c1", 50.0)
    insert_settled(db, "dromedaryy", "tx2", "c1", 50.0)
    insert_settled(db, "dromedaryy", "tx3", "c2", -50.0)
    insert_settled(db, "sharky6999", "tx4", "c3", 7.0)

    assert copy.event_totals(db, "dromedaryy") == [100.0, -50.0]

    low, high = copy.compute_bootstrap_interval([100.0, -50.0])
    row = wallet_row(db, "dromedaryy")
    assert row[1] == "3"
    assert row[9:] == ["2", f"[${low:+.2f}, ${high:+.2f}]"]


def test_wallet_with_one_event_shows_no_event_interval(db):
    insert_settled(db, "dromedaryy", "tx1", "c1", 50.0)
    insert_settled(db, "dromedaryy", "tx2", "c1", -50.0)

    row = wallet_row(db, "dromedaryy")
    assert row[1] == "2"
    assert row[9:] == ["1", "n/a"]


def test_report_has_events_column_after_position_columns(db):
    lines = copy.format_report(db).splitlines()
    header = next(i for i, line in enumerate(lines) if line.startswith("Wallet | "))
    assert lines[header].split(" | ")[1] == "Settled"
    assert lines[header].split(" | ")[9] == "Events"
    assert lines[header + 2] == (
        "Note: Events group positions that settled on the same market, so Events is the honest sample size."
    )


def test_runner_journal_and_lock(db, network, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(runner, "JOURNAL_PATH", tmp_path / ".copy-book.jsonl")
    monkeypatch.setattr(runner, "LOCK_PATH", tmp_path / ".copy-book.lock")
    monkeypatch.setattr(runner, "run_once", lambda conn: copy.run_once(conn, now=NOW))
    path = db.execute("PRAGMA database_list").fetchone()[2]
    assert runner.main(["--database", path, "--report"]) == 0
    captured = capsys.readouterr().out
    assert "Copy Book (paper only)" in captured
    assert "not enough settled positions yet" in captured

    entries = [json.loads(line) for line in runner.JOURNAL_PATH.read_text().splitlines()]
    pass_line = next(entry for entry in entries if entry["event"] == "pass")
    assert "seconds" in pass_line
    assert "book_reads" in pass_line
    assert "requests" in pass_line
    assert not runner.LOCK_PATH.exists()


def test_cursor_advancement_on_transient_order_book_error(db, network, monkeypatch):
    monkeypatch.setattr(copy, "PAUSED_WALLETS", set())
    import urllib.error

    # Pass 1: establishes starting point at 1000
    network["activity"][copy.WALLETS["sharky6999"]] = [make_trade(tx="tx0", ts=1000)]
    copy.run_once(db, now=NOW)

    # Pass 2: activity has trade 1 (ts 1010, tok1) and trade 2 (ts 1020, tok2)
    network["activity"][copy.WALLETS["sharky6999"]] = [
        make_trade(tx="tx1", asset="tok1", ts=1010),
        make_trade(tx="tx2", asset="tok2", ts=1020),
    ]
    network["books"]["tok1"] = make_book(price=0.90, size=100)

    # Monkeypatch _http_json to raise for tok2
    original_http = copy._http_json

    def flaky_http(url, timeout):
        if "tok2" in url:
            raise urllib.error.URLError("temporary network error")
        return original_http(url, timeout)

    monkeypatch.setattr(copy, "_http_json", flaky_http)

    errors = copy.run_once(db, now=NOW)
    assert len(errors) == 1
    assert "temporary network error" in errors[0]["error"]

    # Position for tx1 opened
    rows = positions(db)
    assert len(rows) == 1
    assert rows[0]["tx_hash"] == "tx1"

    # The failed trade is not marked as seen, so it is tried again.
    seen = {tuple(r) for r in db.execute("SELECT tx_hash, token_id FROM copy_book_seen").fetchall()}
    assert seen == {("tx1", "tok1")}

    # Pass 3: network restored, provide book for tok2
    monkeypatch.setattr(copy, "_http_json", original_http)
    network["books"]["tok2"] = make_book(price=0.90, size=100)

    errors2 = copy.run_once(db, now=NOW)
    assert errors2 == []

    # tx2 successfully copied, tx1 not duplicated
    rows2 = positions(db)
    assert len(rows2) == 2
    hashes = {r["tx_hash"] for r in rows2}
    assert hashes == {"tx1", "tx2"}

    seen_after = {tuple(r) for r in db.execute("SELECT tx_hash, token_id FROM copy_book_seen").fetchall()}
    assert seen_after == {("tx1", "tok1"), ("tx2", "tok2")}


def test_late_trade_with_older_timestamp_is_copied(db, network, monkeypatch):
    monkeypatch.setattr(copy, "PAUSED_WALLETS", set())
    network["activity"][copy.WALLETS["sharky6999"]] = [make_trade(tx="tx0", ts=1000)]
    copy.run_once(db, now=NOW)

    # Trade B (ts 1100) is seen first; trade A (ts 1050) only shows up in a later pass.
    network["activity"][copy.WALLETS["sharky6999"]] = [make_trade(tx="tx_b", asset="tok2", ts=1100)]
    copy.run_once(db, now=NOW)
    network["activity"][copy.WALLETS["sharky6999"]] = [
        make_trade(tx="tx_b", asset="tok2", ts=1100),
        make_trade(tx="tx_a", asset="tok1", ts=1050),
    ]
    copy.run_once(db, now=NOW)

    assert {r["tx_hash"] for r in positions(db)} == {"tx_a", "tx_b"}


def test_skipped_trade_is_not_counted_twice(db, network, monkeypatch):
    monkeypatch.setattr(copy, "PAUSED_WALLETS", set())
    network["activity"][copy.WALLETS["sharky6999"]] = [make_trade(tx="tx0", ts=1000)]
    copy.run_once(db, now=NOW)

    network["activity"][copy.WALLETS["sharky6999"]] = [make_trade(tx="tx_hi", asset="tok_hi", ts=1050)]
    network["books"]["tok_hi"] = make_book(price=0.99, size=100)
    copy.run_once(db, now=NOW)
    copy.run_once(db, now=NOW)

    skips = dict(db.execute("SELECT reason, count FROM copy_book_skips WHERE wallet_name='sharky6999'").fetchall())
    assert skips == {"fill_too_high": 1}
    assert positions(db) == []


def test_settlement_requires_exact_condition_id(db, network):
    cid = "0xcid_exact"
    with db:
        db.execute("""
            INSERT INTO copy_book_positions (
                wallet_name, wallet, tx_hash, token_id, condition_id, title, outcome,
                their_price, their_timestamp, fill_price, fee, shares, opened_at, delay_seconds
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            "sharky6999", copy.WALLETS["sharky6999"], "tx_exact", "tok_y", cid,
            "Will BTC reach 150k?", "Yes", 0.90, 1000, 0.90, 0.63, 100, NOW.isoformat(), 5.0,
        ))

    # Single market returned by Gamma, but with a different conditionId
    network["markets"][cid] = [{
        "id": "m_diff",
        "conditionId": "0xunrelated_condition_id",
        "closed": True,
        "outcomes": '["Yes", "No"]',
        "outcomePrices": '["1", "0"]',
    }]

    copy.run_once(db, now=NOW)

    row = db.execute("SELECT settled_at, win FROM copy_book_positions WHERE tx_hash='tx_exact'").fetchone()
    assert row[0] is None
    assert row[1] is None

    # Now with the matching conditionId
    network["markets"][cid] = [{
        "id": "m_match",
        "conditionId": cid,
        "closed": True,
        "outcomes": '["Yes", "No"]',
        "outcomePrices": '["1", "0"]',
    }]

    copy.run_once(db, now=NOW)

    row_settled = db.execute("SELECT settled_at, win FROM copy_book_positions WHERE tx_hash='tx_exact'").fetchone()
    assert row_settled[0] is not None
    assert row_settled[1] == 1


def test_format_report_price_difference(db):
    with db:
        db.execute("""
            INSERT INTO copy_book_positions (
                wallet_name, wallet, tx_hash, token_id, condition_id, title, outcome,
                their_price, their_timestamp, fill_price, fee, shares, opened_at, delay_seconds,
                settled_at, win, pnl
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            "dromedaryy", copy.WALLETS["dromedaryy"], "tx_diff", "tok1", "c1",
            "Will BTC reach 100k?", "Yes", 0.90, 1000, 0.92, 0.63, 100, NOW.isoformat(), 5.0,
            NOW.isoformat(), 1, 7.37,
        ))

    rep = copy.format_report(db)
    assert "Wallet: dromedaryy" in rep
    assert "Average price difference (fill - their): +0.0200" in rep


def test_opened_at_and_delay_capture_after_order_book_read(db, network, monkeypatch):
    monkeypatch.setattr(copy, "PAUSED_WALLETS", set())
    # Establish starting point
    network["activity"][copy.WALLETS["sharky6999"]] = [make_trade(tx="tx0", ts=1000)]
    copy.run_once(db, now=NOW)

    trade_ts = int(NOW.timestamp())  # their_timestamp
    network["activity"][copy.WALLETS["sharky6999"]] = [
        make_trade(tx="tx_time_check", asset="tok_timed", price=0.90, ts=trade_ts)
    ]
    network["books"]["tok_timed"] = make_book(price=0.90, size=100)

    # Time progresses: pass starts at NOW, but order book read finishes 8 seconds later
    fill_time = NOW + timedelta(seconds=8)
    copy.run_once(db, now=NOW, clock=lambda: fill_time)

    rows = positions(db)
    assert len(rows) == 1
    row = rows[0]
    assert row["opened_at"] == fill_time.isoformat()
    assert row["delay_seconds"] == pytest.approx(8.0)


def test_unseen_trades_at_cursor_timestamp_accepted(db, network, monkeypatch):
    monkeypatch.setattr(copy, "PAUSED_WALLETS", set())
    # Pass 1: establishes starting point at 1000
    network["activity"][copy.WALLETS["sharky6999"]] = [make_trade(tx="tx0", ts=1000)]
    copy.run_once(db, now=NOW)

    # Pass 2: activity has trade A at ts 1050
    network["activity"][copy.WALLETS["sharky6999"]] = [
        make_trade(tx="tx_a", asset="tok1", ts=1050)
    ]
    network["books"]["tok1"] = make_book(price=0.90, size=100)
    copy.run_once(db, now=NOW)

    rows = positions(db)
    assert len(rows) == 1
    assert rows[0]["tx_hash"] == "tx_a"

    # Pass 3: activity now includes trade B also at ts 1050
    network["activity"][copy.WALLETS["sharky6999"]] = [
        make_trade(tx="tx_a", asset="tok1", ts=1050),
        make_trade(tx="tx_b", asset="tok2", ts=1050),
    ]
    network["books"]["tok2"] = make_book(price=0.90, size=100)
    copy.run_once(db, now=NOW)

    rows_after = positions(db)
    assert len(rows_after) == 2
    hashes = {r["tx_hash"] for r in rows_after}
    assert hashes == {"tx_a", "tx_b"}

    # Pass 4: repeat pass with same activity; neither trade is copied again
    copy.run_once(db, now=NOW)
    rows_final = positions(db)
    assert len(rows_final) == 2


@pytest.mark.parametrize("resume_delay", [0, copy.MAX_DELAY_SECONDS + 1])
def test_paused_wallet_skips_fresh_buy_and_resumes_without_backfill(
    db, network, monkeypatch, resume_delay,
):
    address = copy.WALLETS["sharky6999"]
    network["activity"][address] = [make_trade(tx="tx_start", ts=1)]
    copy.run_once(db, now=NOW)
    network["activity"][address] = [make_trade(tx="tx_paused", ts=int(NOW.timestamp()))]

    assert copy.run_once(db, now=NOW) == []
    assert positions(db) == []
    assert copy.BOOK_READS == 0

    monkeypatch.setattr(copy, "PAUSED_WALLETS", set())
    resumed_at = NOW + timedelta(seconds=resume_delay)
    network["activity"][address].extend([
        make_trade(tx="tx_stale", asset="tok_stale", ts=int(NOW.timestamp()) - copy.MAX_DELAY_SECONDS - 1),
        make_trade(tx="tx_resumed", asset="tok_resumed", ts=int(resumed_at.timestamp())),
    ])
    assert copy.run_once(db, now=resumed_at) == []
    row, = positions(db)
    assert row["tx_hash"] == "tx_resumed"
    assert row["wallet_name"] == "sharky6999"


def test_paused_wallet_still_settles_and_reports(db, network):
    cid = "0xcid_paused"
    with db:
        db.execute("""
            INSERT INTO copy_book_positions (
                wallet_name, wallet, tx_hash, token_id, condition_id, title, outcome,
                their_price, their_timestamp, fill_price, fee, shares, opened_at, delay_seconds
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            "sharky6999", copy.WALLETS["sharky6999"], "tx_open", "tok_open", cid,
            "Will BTC reach 150k?", "No", 0.90, 1000, 0.90, 0.63, 100, NOW.isoformat(), 5.0,
        ))
    network["markets"][cid] = [{
        "conditionId": cid,
        "closed": True,
        "outcomes": '["Yes", "No"]',
        "outcomePrices": '["0", "1"]',
    }]

    assert copy.run_once(db, now=NOW) == []
    row, = positions(db)
    assert row["settled_at"] == NOW.isoformat()
    assert row["win"] == 1
    assert row["pnl"] == pytest.approx(9.37)
    assert "Wallet: sharky6999\nOpen positions: 0\nSettled positions: 1" in copy.format_report(db)


def test_unpaused_wallet_still_copies(db, network):
    address = copy.WALLETS["dromedaryy"]
    network["activity"][address] = [make_trade(tx="tx_start", ts=1000)]
    copy.run_once(db, now=NOW)
    network["activity"][address] = [make_trade(tx="tx_active", ts=int(NOW.timestamp()))]

    assert copy.run_once(db, now=NOW) == []
    row, = positions(db)
    assert row["wallet_name"] == "dromedaryy"
    assert row["tx_hash"] == "tx_active"
    assert row["fill_price"] == pytest.approx(0.90)


@pytest.mark.parametrize("apply", [True, False])
def test_learning_cut_applies_only_when_enabled(db, network, monkeypatch, apply):
    wallet = "dromedaryy"
    address = copy.WALLETS[wallet]
    for i in range(30):
        insert_settled(db, wallet, f"tx_loss_{i}", f"loss_{i}", -10.0)

    pass_now = NOW + timedelta(seconds=1)
    monkeypatch.setattr(learning_rule, "COPY_JUDGED_FROM", datetime(1970, 1, 1, tzinfo=UTC))
    monkeypatch.setattr(copy, "_utc_now", lambda: pass_now)
    monkeypatch.setattr(learning_rule, "APPLY", apply)
    network["activity"][address] = [make_trade(tx="tx_start", ts=1000)]
    assert copy.run_once(db) == []
    network["activity"][address] = [
        make_trade(tx="tx_new_a", asset="tok_a", cid="new_a", ts=1300),
        make_trade(tx="tx_new_b", asset="tok_b", cid="new_b", ts=1301),
    ]
    evaluate = Mock(wraps=learning_rule.evaluate)
    monkeypatch.setattr(learning_rule, "evaluate", evaluate)

    assert copy.run_once(db) == []
    evaluate.assert_called_once_with(db, f"copy:{wallet}", pass_now)
    assert {tuple(row) for row in db.execute(
        "SELECT wallet_name, tx_hash, token_id FROM copy_book_seen"
    )} == {(wallet, "tx_new_a", "tok_a"), (wallet, "tx_new_b", "tok_b")}
    skips = [tuple(row) for row in db.execute("SELECT wallet_name, reason, count FROM copy_book_skips")]
    opened = {row["tx_hash"] for row in positions(db) if row["settled_at"] is None}
    if apply:
        assert skips == [(wallet, "learning_cut", 2)]
        assert opened == set()
        assert copy.BOOK_READS == 0
    else:
        assert skips == []
        assert opened == {"tx_new_a", "tx_new_b"}


def test_reader_error_for_first_wallet_does_not_stop_the_pass(db, network):
    failing_address = copy.WALLETS["sharky6999"]
    address = copy.WALLETS["dromedaryy"]
    network["activity"][address] = [make_trade(tx="tx_start", ts=1000)]
    copy.run_once(db, now=NOW)
    network["activity"][address] = [make_trade(tx="tx_after_error", ts=int(NOW.timestamp()))]

    class FailingReader(copy.PublicReader):
        def get(self, path, **params):
            if params["user"] == failing_address:
                raise RuntimeError("v2/activity: getaddrinfo failed")
            return super().get(path, **params)

    errors = copy.run_once(db, now=NOW, reader=FailingReader())
    assert errors == [{"wallet_name": "sharky6999", "error": "v2/activity: getaddrinfo failed"}]
    row, = positions(db)
    assert row["wallet_name"] == "dromedaryy"
    assert row["tx_hash"] == "tx_after_error"


def insert_open(db, wallet_name, token_id, fill_price=0.50, fee=1.0):
    with db:
        db.execute("""
            INSERT INTO copy_book_positions (
                wallet_name, wallet, tx_hash, token_id, condition_id, title, outcome,
                their_price, their_timestamp, fill_price, fee, shares, opened_at, delay_seconds
            ) VALUES (?, ?, ?, ?, ?, 'Question', 'Yes', ?, 1000, ?, ?, 100, ?, 5.0)
        """, (
            wallet_name, copy.WALLETS[wallet_name], f"tx_{token_id}", token_id, f"cid_{token_id}",
            fill_price, fill_price, fee, NOW.isoformat(),
        ))


def bid_book(bid, size=100):
    return {"bids": [{"price": str(bid), "size": str(size)}], "asks": []}


def holding(token_id, size):
    return {"token_id": token_id, "current_size": size}


@pytest.mark.parametrize(("price", "ask", "copied"), [
    (0.80, 0.85, True),
    (0.50, 0.55, True),  # exactly five cents, but slightly more in floats
    (0.80, 0.8500001, False),
    (0.80, 0.86, False),
])
def test_fill_more_than_five_cents_above_wallet_price_is_skipped(db, network, price, ask, copied):
    address = copy.WALLETS["dromedaryy"]
    network["activity"][address] = [make_trade(tx="tx_start", ts=1000)]
    copy.run_once(db, now=NOW)
    network["activity"][address] = [make_trade(tx="tx_moved", asset="tok_moved", price=price, ts=1200)]
    network["books"]["tok_moved"] = make_book(price=ask)

    assert copy.run_once(db, now=NOW) == []

    assert [row["tx_hash"] for row in positions(db)] == (["tx_moved"] if copied else [])
    assert dict(db.execute("SELECT reason, count FROM copy_book_skips")) == ({} if copied else {"price_moved": 1})
    assert {tuple(row) for row in db.execute("SELECT tx_hash, token_id FROM copy_book_seen")} == {
        ("tx_moved", "tok_moved"),
    }


@pytest.mark.parametrize("price", [
    "missing", None, 0, "abc", float("nan"), 1.5, True, pytest.param(10**400, id="too_large"),
])
def test_trade_with_a_bad_wallet_price_does_not_stop_the_others(db, network, price):
    address = copy.WALLETS["dromedaryy"]
    network["activity"][address] = [make_trade(tx="tx_start", ts=1000)]
    copy.run_once(db, now=NOW)
    bad_trade = make_trade(tx="tx_bad", asset="tok_bad", price=price, ts=1200)
    if price == "missing":
        del bad_trade["price"]
    network["activity"][address] = [bad_trade, make_trade(tx="tx_good", asset="tok_good", ts=1201)]

    assert copy.run_once(db, now=NOW) == []
    assert copy.run_once(db, now=NOW) == []

    assert [row["tx_hash"] for row in positions(db)] == ["tx_good"]
    assert dict(db.execute("SELECT reason, count FROM copy_book_skips")) == {"bad_price": 1}
    assert "  bad_price: 1" in copy.format_report(db)


def test_copy_the_wallet_no_longer_holds_is_closed_at_best_bid(db, network):
    insert_open(db, "dromedaryy", "tok_kept")
    insert_open(db, "dromedaryy", "tok_left", fill_price=0.50, fee=1.0)
    network["holdings"][copy.WALLETS["dromedaryy"]] = [holding("tok_kept", 50.0), holding("tok_other", 10.0)]
    network["books"]["tok_kept"] = bid_book(0.70)
    network["books"]["tok_left"] = bid_book(0.40)

    assert copy.run_once(db, now=NOW) == []

    rows = {row["token_id"]: row for row in positions(db)}
    kept, left = rows["tok_kept"], rows["tok_left"]
    assert kept["settled_at"] is None
    assert load_last_bids(db) == {"tok_kept": (0.70, NOW.isoformat()), "tok_left": (0.40, NOW.isoformat())}
    assert (left["settled_at"], left["close_reason"], left["win"]) == (NOW.isoformat(), "wallet_left", 0)
    assert left["pnl"] == pytest.approx(100 * (0.40 - 0.50) - 1.0 - float(taker_fee(100, 0.40)))


def test_copy_exit_uses_seven_percent_when_market_rate_was_not_cached(db, network):
    wallet = "dromedaryy"
    address = copy.WALLETS[wallet]
    insert_open(db, wallet, "tok_left")
    network["holdings"][address] = [holding("tok_kept", 50.0)]
    network["books"]["tok_left"] = bid_book(0.40)
    errors = []

    copy.review_open_copies(db, wallet, address, NOW, errors, fee_rates={})

    row, = positions(db)
    assert errors == []
    assert row["close_reason"] == "wallet_left"
    assert row["pnl"] == pytest.approx(-12.68)


def test_copy_exit_uses_three_bid_levels_and_fees(db, network):
    insert_open(db, "dromedaryy", "tok_left")
    network["holdings"][copy.WALLETS["dromedaryy"]] = [holding("tok_kept", 50.0)]
    network["books"]["tok_left"] = {"bids": [
        {"price": "0.30", "size": "70"},
        {"price": "0.80", "size": "20.1"},
        {"price": "0.55", "size": "30.2"},
    ]}
    network["markets"]["cid_tok_left"] = [{
        "conditionId": "cid_tok_left", "closed": False,
        "feesEnabled": True, "feeSchedule": {"rate": 0.05},
    }]

    assert copy.run_once(db, now=NOW) == []
    assert network["market_requests"] == [("cid_tok_left", "any")]

    row, = positions(db)
    fills = [(20.1, 0.80), (30.2, 0.55), (49.7, 0.30)]
    proceeds = sum(size * price for size, price in fills)
    exit_fee = sum(float(taker_fee(size, price, 0.05)) for size, price in fills)
    assert row["pnl"] == pytest.approx(proceeds - 50.0 - 1.0 - exit_fee)
    assert row["fee"] == 1.0
    assert row["close_reason"] == "wallet_left"
    assert load_last_bids(db) == {"tok_left": (0.80, NOW.isoformat())}


def test_copy_exit_with_thin_bids_stays_open_until_the_next_pass(db, network):
    insert_open(db, "dromedaryy", "tok_left")
    network["holdings"][copy.WALLETS["dromedaryy"]] = [holding("tok_kept", 50.0)]
    network["books"]["tok_left"] = bid_book(0.60, size=99.9)

    assert copy.run_once(db, now=NOW) == []
    row, = positions(db)
    assert (row["settled_at"], row["pnl"], row["close_reason"]) == (None, None, None)
    assert load_last_bids(db) == {"tok_left": (0.60, NOW.isoformat())}

    later = NOW + timedelta(minutes=30)
    network["books"]["tok_left"] = bid_book(0.50)
    assert copy.run_once(db, now=later) == []
    row, = positions(db)
    assert (row["settled_at"], row["close_reason"]) == (later.isoformat(), "wallet_left")
    assert row["pnl"] == pytest.approx(-1.0 - float(taker_fee(100, 0.50)))


@pytest.mark.parametrize("lower_size", [60, 70])
def test_copy_exits_for_two_wallets_cannot_share_bid_depth(db, network, lower_size):
    wallets = ("sharky6999", "dromedaryy")
    for wallet in wallets:
        insert_open(db, wallet, "tok_left")
        network["holdings"][copy.WALLETS[wallet]] = [holding("tok_kept", 50.0)]
    network["books"]["tok_left"] = {"bids": [
        {"price": "0.40", "size": str(lower_size)},
        {"price": "0.80", "size": "130"},
    ]}

    assert copy.run_once(db, now=NOW) == []

    rows = {row["wallet_name"]: row for row in positions(db)}
    first, second = (rows[wallet] for wallet in wallets)
    assert first["pnl"] == pytest.approx(80.0 - 50.0 - 1.0 - float(taker_fee(100, 0.80)))
    if lower_size == 60:
        assert (second["settled_at"], second["pnl"]) == (None, None)
    else:
        exit_fee = float(taker_fee(30, 0.80) + taker_fee(70, 0.40))
        assert second["pnl"] == pytest.approx(30 * 0.80 + 70 * 0.40 - 50.0 - 1.0 - exit_fee)
    assert load_last_bids(db) == {"tok_left": (0.80, NOW.isoformat())}


def test_closing_a_copy_the_wallet_left_frees_its_slot(db, network, monkeypatch):
    monkeypatch.setattr(copy, "MAX_OPEN", 2)
    address = copy.WALLETS["dromedaryy"]
    insert_open(db, "dromedaryy", "tok_kept")
    insert_open(db, "dromedaryy", "tok_left")
    network["holdings"][address] = [holding("tok_kept", 50.0)]
    network["books"]["tok_left"] = bid_book(0.40)
    with db:
        db.execute("INSERT INTO copy_book_cursor (wallet_name, newest_timestamp) VALUES ('dromedaryy', 1100)")
    network["activity"][address] = [make_trade(tx="tx_new", asset="tok_new", ts=1200)]

    assert copy.run_once(db, now=NOW) == []

    assert {row["token_id"] for row in positions(db) if row["settled_at"] is None} == {"tok_kept", "tok_new"}


@pytest.mark.parametrize("holdings_read", ["failed", "empty"])
def test_failed_or_empty_holdings_read_closes_nothing(db, network, monkeypatch, holdings_read):
    insert_open(db, "dromedaryy", "tok_left")
    network["books"]["tok_left"] = bid_book(0.40)
    original_http = copy._http_json

    def failing_http(url, timeout):
        if "/v2/positions" in url:
            raise OSError("read timed out")
        return original_http(url, timeout)

    if holdings_read == "failed":
        monkeypatch.setattr(copy, "_http_json", failing_http)
    errors = copy.run_once(db, now=NOW)

    row, = positions(db)
    assert (row["settled_at"], row["pnl"]) == (None, None)
    assert load_last_bids(db)["tok_left"][0] == 0.40
    if holdings_read == "failed":
        assert errors == [{"wallet_name": "dromedaryy", "error": "read timed out"}]
    else:
        assert errors == []


@pytest.mark.parametrize("pages", [
    [(["tok_a"], True, "c1"), (["tok_b"], True, "c1")],  # the cursor repeats
    [(["tok_a"], True, None)],  # more pages, but no way to read them
    [(["tok_a"], True, "c1"), (["tok_a"], False, None)],  # a holding moved between pages
])
def test_incomplete_holdings_pages_close_nothing(db, network, pages):
    insert_open(db, "dromedaryy", "tok_held")
    network["books"]["tok_held"] = bid_book(0.40)
    network["holdings_pages"] = list(pages)

    errors = copy.run_once(db, now=NOW)

    row, = positions(db)
    assert (row["settled_at"], row["pnl"]) == (None, None)
    assert [error["wallet_name"] for error in errors] == ["dromedaryy"]


@pytest.mark.parametrize("damaged", [
    holding(None, 10.0), holding("", 10.0), holding(7, 10.0),
    holding("tok_b", None), holding("tok_b", float("nan")), holding("tok_b", -1.0), holding("tok_b", True),
])
def test_one_damaged_holding_closes_nothing(db, network, damaged):
    insert_open(db, "dromedaryy", "tok_held")
    network["books"]["tok_held"] = bid_book(0.40)
    network["holdings"][copy.WALLETS["dromedaryy"]] = [holding("tok_other", 10.0), damaged]

    errors = copy.run_once(db, now=NOW)

    row, = positions(db)
    assert row["settled_at"] is None
    assert [error["wallet_name"] for error in errors] == ["dromedaryy"]


def test_bids_and_closes_of_a_wallet_are_saved_together(db, network, monkeypatch):
    for token in ("tok_1", "tok_2"):
        insert_open(db, "dromedaryy", token)
        network["books"][token] = bid_book(0.40)
    network["holdings"][copy.WALLETS["dromedaryy"]] = [holding("tok_other", 10.0)]
    original_http = copy._http_json

    def http_outside_transaction(url, timeout):
        assert not db.in_transaction
        assert load_last_bids(db) == {}
        return original_http(url, timeout)

    def failing_close(*args):
        raise RuntimeError("stopped halfway")

    monkeypatch.setattr(copy, "_http_json", http_outside_transaction)
    with monkeypatch.context() as broken:
        broken.setattr(copy, "close_copy", failing_close)
        with pytest.raises(RuntimeError):
            copy.run_once(db, now=NOW)
    assert load_last_bids(db) == {}

    assert copy.run_once(db, now=NOW) == []
    assert set(load_last_bids(db)) == {"tok_1", "tok_2"}
    assert all(row["settled_at"] for row in positions(db))


def test_cut_saved_during_the_book_read_stops_the_copy(db, network, monkeypatch):
    address = copy.WALLETS["dromedaryy"]
    network["activity"][address] = [make_trade(tx="tx_start", ts=1000)]
    copy.run_once(db, now=NOW)
    network["activity"][address] = [make_trade(tx="tx_new", asset="tok_new", ts=1200)]
    original_http = copy._http_json

    def cut_during_book_read(url, timeout):
        if url.startswith(copy.CLOB_BOOK_URL):
            with db:
                learning_rule._journal(db, "copy:dromedaryy", NOW, "cut", 30, -4.0, -4.0)
        return original_http(url, timeout)

    monkeypatch.setattr(copy, "_http_json", cut_during_book_read)
    assert copy.run_once(db, now=NOW) == []

    assert positions(db) == []
    assert dict(db.execute("SELECT reason, count FROM copy_book_skips")) == {"learning_cut": 1}
    assert [row["tx_hash"] for row in db.execute("SELECT tx_hash FROM copy_book_seen")] == ["tx_new"]


def test_order_book_of_another_token_is_not_used(db, network):
    insert_open(db, "dromedaryy", "tok_left")
    network["holdings"][copy.WALLETS["dromedaryy"]] = [holding("tok_other", 10.0)]
    network["books"]["tok_left"] = {"asset_id": "tok_other", **bid_book(0.40)}

    errors = copy.run_once(db, now=NOW)

    row, = positions(db)
    assert row["settled_at"] is None
    assert load_last_bids(db) == {}
    assert [error["token_id"] for error in errors] == ["tok_left"]


def test_every_holdings_page_is_read_before_closing(db, network):
    for token in ("tok_first", "tok_last", "tok_left"):
        insert_open(db, "dromedaryy", token)
        network["books"][token] = bid_book(0.40)
    network["holdings_pages"] = [(["tok_first"], True, "c1"), ([], True, "c2"), (["tok_last"], False, None)]

    assert copy.run_once(db, now=NOW) == []

    assert [row["token_id"] for row in positions(db) if row["settled_at"]] == ["tok_left"]


@pytest.mark.parametrize("level", [
    {"price": "0", "size": "100"},
    {"price": "0.40", "size": "0"},
    {"price": "1.5", "size": "100"},
    {"price": "NaN", "size": "100"},
    {"price": "Infinity", "size": "100"},
    {"price": None, "size": "100"},
    {"price": True, "size": "100"},
    {"price": "0.40"},
    "not a level",
])
def test_damaged_bids_are_not_stored_and_close_nothing(db, network, level):
    insert_open(db, "dromedaryy", "tok_left")
    network["holdings"][copy.WALLETS["dromedaryy"]] = [holding("tok_other", 10.0)]
    network["books"]["tok_left"] = {"bids": [level, {"price": "0.01", "size": "100"}], "asks": []}

    assert copy.run_once(db, now=NOW) == []
    row, = positions(db)
    assert row["settled_at"] is None
    assert load_last_bids(db) == {}

    network["books"]["tok_left"] = bid_book(0.40)
    later = NOW + timedelta(minutes=30)
    assert copy.run_once(db, now=later) == []
    row, = positions(db)
    assert row["settled_at"] == later.isoformat()


def test_newest_bid_read_wins(db):
    save_last_bids(db, {"tok": (0.60, NOW.isoformat())})
    save_last_bids(db, {"tok": (0.40, (NOW - timedelta(seconds=1)).isoformat())})
    assert load_last_bids(db) == {"tok": (0.60, NOW.isoformat())}

    later = (NOW + timedelta(microseconds=1)).isoformat()
    save_last_bids(db, {"tok": (0.50, later)})
    assert load_last_bids(db) == {"tok": (0.50, later)}


def test_positions_hold_no_second_store_of_bids(db):
    columns = {row[1] for row in db.execute("PRAGMA table_info(copy_book_positions)")}
    assert "close_reason" in columns
    assert not {"best_bid", "best_bid_at"} & columns


@pytest.mark.parametrize("unreadable", ["no_bids", "read_fails"])
def test_copy_without_a_readable_bid_is_closed_on_a_later_pass(db, network, monkeypatch, unreadable):
    import urllib.error

    insert_open(db, "dromedaryy", "tok_left")
    # An older stored bid must not be used to close.
    earlier = (NOW - timedelta(minutes=30)).isoformat()
    save_last_bids(db, {"tok_left": (0.90, earlier)})
    db.commit()
    network["holdings"][copy.WALLETS["dromedaryy"]] = [holding("tok_other", 10.0)]
    network["books"]["tok_left"] = {"bids": [], "asks": []}
    original_http = copy._http_json

    def failing_http(url, timeout):
        if url.startswith(copy.CLOB_BOOK_URL) and "tok_left" in url:
            raise urllib.error.URLError("temporary network error")
        return original_http(url, timeout)

    if unreadable == "read_fails":
        monkeypatch.setattr(copy, "_http_json", failing_http)
    errors = copy.run_once(db, now=NOW)

    row, = positions(db)
    assert row["settled_at"] is None
    assert load_last_bids(db) == {"tok_left": (0.90, earlier)}
    assert len(errors) == (1 if unreadable == "read_fails" else 0)

    monkeypatch.setattr(copy, "_http_json", original_http)
    network["books"]["tok_left"] = bid_book(0.40)
    later = NOW + timedelta(minutes=30)
    assert copy.run_once(db, now=later) == []

    row, = positions(db)
    assert (row["settled_at"], row["close_reason"]) == (later.isoformat(), "wallet_left")


def test_paused_book_opens_nothing_and_does_not_copy_the_trade_later(tmp_path, monkeypatch):
    monkeypatch.setattr(copy, "PAUSED", True)
    monkeypatch.setattr(copy, "fetch_book", Mock(side_effect=AssertionError("no order book is needed")))
    now = datetime(2026, 12, 25, 12, tzinfo=UTC)
    trade = {"type": "TRADE", "side": "BUY", "timestamp": int(now.timestamp()) - 60, "transaction_hash": "tx",
             "token_id": "token", "condition_id": "c", "price": 0.5}
    with connect(tmp_path / "c.db") as connection:
        copy.initialize_copy_book(connection)
        connection.execute("INSERT INTO copy_book_cursor VALUES ('dromedaryy', 1)")
        reader = Mock()
        reader.get.return_value = [trade]
        monkeypatch.setattr(copy, "WALLETS", {"dromedaryy": "0x1"})
        copy.copy_wallet_trades(connection, "dromedaryy", "0x1", now, [], reader=reader, fee_rates={})
        assert connection.execute("SELECT count(*) FROM copy_book_positions").fetchone()[0] == 0
        assert connection.execute("SELECT count(*) FROM copy_book_seen").fetchone()[0] == 1
