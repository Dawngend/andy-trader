from contextlib import closing
from datetime import UTC, datetime, timedelta
from io import BytesIO
import json
import sqlite3
from urllib.error import URLError

import pytest

from andy_trader import grow_book
from andy_trader.store import connect

WINTER = datetime(2026, 1, 14, 21, 30, tzinfo=UTC)
SUMMER = datetime(2026, 7, 15, 20, 30, tzinfo=UTC)


def chart(through, price):
    days = [through.replace(hour=14) - timedelta(days=i) for i in range(180)]
    stamps = [int(day.timestamp()) for day in reversed(days) if day.weekday() < 5]
    return {
        "timestamp": stamps,
        "indicators": {
            "adjclose": [{"adjclose": [price] * len(stamps)}],
            "quote": [{"close": [999] * len(stamps)}],
        },
    }


def yahoo(monkeypatch, through):
    charts = {name: chart(through, price) for name, price in zip(("SPY", "EFA", "IEF", "GLD"), (50, 60, 70, 80))}

    def open_chart(request, timeout):
        symbol = request.full_url.split("?")[0].split("/")[-1]
        answer = {"chart": {"result": [charts[symbol]], "error": None}}
        return BytesIO(json.dumps(answer).encode())

    monkeypatch.setattr(grow_book, "urlopen", open_chart)
    return charts


def test_weights_use_only_the_last_60_returns_and_scale_by_inverse_volatility():
    moves = {"SPY": 0.01, "EFA": 0.02, "IEF": 0.04, "GLD": 0.08}
    day = WINTER.date()
    prices = {day - timedelta(days=1): {name: 10 for name in moves}}
    close = {name: 100 for name in moves}
    prices[day] = close
    for i in range(60):
        sign = 1 if i % 2 == 0 else -1
        close = {name: close[name] * (1 + sign * move) for name, move in moves.items()}
        prices[day + timedelta(days=i + 1)] = close

    weights = grow_book.weights(prices)
    assert weights == pytest.approx({"SPY": 8 / 15, "EFA": 4 / 15, "IEF": 2 / 15, "GLD": 1 / 15})
    assert sum(weights.values()) == pytest.approx(1.0)


@pytest.mark.parametrize("cutoff", [WINTER, SUMMER])
def test_only_finished_adjusted_closes_at_new_york_cutoff(monkeypatch, cutoff):
    yahoo(monkeypatch, cutoff)
    before = grow_book.fetch_prices(cutoff - timedelta(seconds=1))
    assert len(before) >= 120
    assert max(before) == cutoff.date() - timedelta(days=1)

    finished = grow_book.fetch_prices(cutoff)
    assert finished[cutoff.date()] == {"SPY": 50, "EFA": 60, "IEF": 70, "GLD": 80}


def test_missing_adjusted_close_is_ignored_only_while_unfinished(monkeypatch):
    charts = yahoo(monkeypatch, WINTER)
    charts["IEF"]["indicators"]["adjclose"][0]["adjclose"][-1] = None
    assert WINTER.date() not in grow_book.fetch_prices(WINTER - timedelta(minutes=1))
    with pytest.raises(grow_book.PriceError, match="adjusted close for IEF on 2026-01-14"):
        grow_book.fetch_prices(WINTER)


def test_missing_session_cannot_be_replaced_by_an_older_day(monkeypatch):
    efa = yahoo(monkeypatch, WINTER)["EFA"]
    efa["timestamp"].pop(-2)
    efa["indicators"]["adjclose"][0]["adjclose"].pop(-2)
    with pytest.raises(grow_book.PriceError, match="Missing adjusted close for EFA on 2026-01-13"):
        grow_book.fetch_prices(WINTER)


def test_raw_closes_cannot_replace_missing_adjusted_history(monkeypatch):
    charts = yahoo(monkeypatch, WINTER)
    del charts["GLD"]["indicators"]["adjclose"]
    with pytest.raises(grow_book.PriceError, match="adjusted closes for GLD"):
        grow_book.fetch_prices(WINTER)


def test_short_history_is_rejected(monkeypatch):
    spy = yahoo(monkeypatch, WINTER)["SPY"]
    spy["timestamp"] = spy["timestamp"][-119:]
    spy["indicators"]["adjclose"][0]["adjclose"] = [50] * 119
    with pytest.raises(grow_book.PriceError, match="120 finished closes for SPY"):
        grow_book.fetch_prices(WINTER)


def test_seven_days_old_is_allowed_but_eight_is_not(monkeypatch):
    yahoo(monkeypatch, WINTER)
    assert max(grow_book.fetch_prices(WINTER + timedelta(days=7))) == WINTER.date()
    with pytest.raises(grow_book.PriceError, match="SPY.*more than 7 days old"):
        grow_book.fetch_prices(WINTER + timedelta(days=8))


def test_request_failure_names_the_symbol_and_reason(monkeypatch):
    def offline(request, timeout):
        raise URLError("offline")

    monkeypatch.setattr(grow_book, "urlopen", offline)
    with pytest.raises(grow_book.PriceError, match="Yahoo request failed for SPY.*offline"):
        grow_book.fetch_prices(WINTER)


@pytest.fixture
def db(tmp_path):
    with closing(connect(tmp_path / "paper.db")) as connection:
        yield connection


def opening_prices(monkeypatch):
    charts = yahoo(monkeypatch, WINTER)
    # One nonzero return per fund makes their volatilities proportional to these moves.
    for name, move in {"SPY": 0.01, "EFA": 0.02, "IEF": 0.04, "GLD": 0.08}.items():
        closes = charts[name]["indicators"]["adjclose"][0]["adjclose"]
        closes[-2] *= 1 + move
    return charts


def test_first_trade_uses_finished_weights_and_pays_cost_from_cash(monkeypatch, tmp_path):
    opening_prices(monkeypatch)
    path = tmp_path / "paper.db"
    with closing(connect(path)) as db:
        grow_book.run_once(db, now=WINTER - timedelta(seconds=1))

    with closing(connect(path)) as db:
        day, = db.execute("SELECT * FROM grow_book_days")
        trades = db.execute("SELECT * FROM grow_book_trades").fetchall()

    assert day["day"] == "2026-01-13"
    assert day["worth"] == pytest.approx(10_000 / 1.001)
    assert day["cost"] == pytest.approx(10_000 - day["worth"])
    expected = {"SPY": 8 / 15, "EFA": 4 / 15, "IEF": 2 / 15, "GLD": 1 / 15}
    assert {trade["name"] for trade in trades} == set(expected)
    for trade in trades:
        name = trade["name"]
        assert trade["day"] == day["day"]
        assert trade["dollars"] == pytest.approx(day["worth"] * expected[name])
        assert day[name] == trade["dollars"]
        assert trade["cost"] == pytest.approx(trade["dollars"] * 0.001)
    assert sum(t["cost"] for t in trades) == pytest.approx(day["cost"])
    assert sum(t["dollars"] + t["cost"] for t in trades) == pytest.approx(10_000)


def saved_book(db):
    days = db.execute("SELECT * FROM grow_book_days ORDER BY day").fetchall()
    trades = db.execute("SELECT * FROM grow_book_trades ORDER BY day, name").fetchall()
    return days, trades


def test_repeated_initialization_and_same_day_do_not_retrade(db, monkeypatch):
    charts = opening_prices(monkeypatch)
    grow_book.run_once(db, now=WINTER)
    before = saved_book(db)
    charts["SPY"]["indicators"]["adjclose"][0]["adjclose"][-1] *= 1.1
    grow_book.initialize_grow_book(db)
    grow_book.run_once(db, now=WINTER + timedelta(hours=1))
    assert saved_book(db) == before


@pytest.mark.parametrize("failure", ["missing", "stale", "offline"])
def test_price_failure_leaves_saved_book_unchanged(db, monkeypatch, failure):
    charts = opening_prices(monkeypatch)
    grow_book.run_once(db, now=WINTER - timedelta(seconds=1))
    before = saved_book(db)
    now = WINTER
    if failure == "missing":
        charts["GLD"]["indicators"]["adjclose"][0]["adjclose"][-1] = None
    elif failure == "stale":
        now += timedelta(days=8)
    else:
        def offline(request, timeout):
            raise URLError("offline")

        monkeypatch.setattr(grow_book, "urlopen", offline)

    with pytest.raises(grow_book.PriceError):
        grow_book.run_once(db, now=now)
    assert saved_book(db) == before


def test_failed_trade_rolls_back_the_whole_opening_day(db, monkeypatch):
    opening_prices(monkeypatch)
    grow_book.initialize_grow_book(db)
    db.execute(
        """
        CREATE TEMP TRIGGER reject_gold BEFORE INSERT ON grow_book_trades
        WHEN NEW.name = 'GLD'
        BEGIN SELECT RAISE(ABORT, 'gold trade failed'); END
        """
    )
    with pytest.raises(sqlite3.IntegrityError, match="gold trade failed"):
        grow_book.run_once(db, now=WINTER)
    assert saved_book(db) == ([], [])
