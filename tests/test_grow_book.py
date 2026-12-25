from contextlib import closing
from datetime import UTC, datetime, timedelta
from io import BytesIO
import json
import sqlite3
from urllib.error import URLError

import pytest

import run_grow_book
import trade_watch
from andy_trader import grow_book
from andy_trader.store import connect

WINTER = datetime(2026, 1, 14, 21, 30, tzinfo=UTC)
SUMMER = datetime(2026, 7, 15, 20, 30, tzinfo=UTC)


def chart(through, price, history=180):
    days = [through.replace(hour=14) - timedelta(days=i) for i in range(history)]
    stamps = [int(day.timestamp()) for day in reversed(days) if day.weekday() < 5]
    return {
        "timestamp": stamps,
        "indicators": {
            "adjclose": [{"adjclose": [price] * len(stamps)}],
            "quote": [{"close": [999] * len(stamps)}],
        },
    }


def yahoo(monkeypatch, through, history=180):
    charts = {
        name: chart(through, price, history)
        for name, price in zip(("SPY", "EFA", "IEF", "GLD"), (50, 60, 70, 80))
    }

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


@pytest.mark.parametrize("cutoff", [WINTER, SUMMER])
def test_dividend_revision_uses_both_closes_from_the_new_answer(db, monkeypatch, cutoff):
    charts = yahoo(monkeypatch, cutoff)
    for data in charts.values():
        data["indicators"]["adjclose"][0]["adjclose"][-3] *= 1.01
    grow_book.run_once(db, now=cutoff - timedelta(days=1))
    before = saved_book(db)
    opening = before[0][0]

    spy = charts["SPY"]["indicators"]["adjclose"][0]["adjclose"]
    spy[:-1] = [price * 0.97 for price in spy[:-1]]
    spy[-1] = spy[-2] * 1.02
    grow_book.run_once(db, now=cutoff - timedelta(seconds=1))
    assert saved_book(db) == before

    grow_book.run_once(db, now=cutoff)
    (first, today), trades = saved_book(db)
    assert first == opening
    assert trades == before[1]
    assert today["spy"] == pytest.approx(opening["spy"] * 1.02)
    assert today["worth"] == pytest.approx(opening["worth"] + opening["spy"] * 0.02)
    assert today["cost"] == 0


FRIDAY = datetime(2026, 1, 30, 21, 30, tzinfo=UTC)
MONDAY = FRIDAY + timedelta(days=3)


def month_end_prices(monkeypatch):
    charts = yahoo(monkeypatch, MONDAY)
    for name, move in zip(grow_book.SYMBOLS, (0.01, 0.02, 0.04, 0.08)):
        closes = charts[name]["indicators"]["adjclose"][0]["adjclose"]
        closes[-4] *= 1.01
        closes[-2] *= 1 + move
        closes[-1] = closes[-2]
    charts["SPY"]["indicators"]["adjclose"][0]["adjclose"][-1] *= 1.5


@pytest.mark.parametrize("open_on_friday", [False, True])
def test_friday_weights_trade_after_mondays_return_and_pay_both_sides(db, monkeypatch, open_on_friday):
    month_end_prices(monkeypatch)
    if not open_on_friday:
        grow_book.run_once(db, now=FRIDAY - timedelta(days=1))
    grow_book.run_once(db, now=FRIDAY)
    days, trades = saved_book(db)
    friday = days[-1]
    assert len(trades) == 4
    if not open_on_friday:
        assert friday["cost"] == 0
        assert friday["spy"] == pytest.approx(days[0]["spy"] * 1.01)

    target = grow_book.weights(grow_book.fetch_prices(FRIDAY))
    grow_book.run_once(db, now=MONDAY)
    days, trades = saved_book(db)
    monday = days[-1]
    orders = [trade for trade in trades if trade["day"] == "2026-02-02"]
    assert min(t["dollars"] for t in orders) < 0 < max(t["dollars"] for t in orders)
    gross = friday["worth"] + friday["spy"] * 0.5
    assert monday["worth"] + monday["cost"] == pytest.approx(gross)
    assert monday["cost"] == pytest.approx(sum(t["cost"] for t in orders))
    assert sum(t["dollars"] for t in orders) == pytest.approx(-monday["cost"])
    for name in grow_book.SYMBOLS:
        assert monday[name] == pytest.approx(monday["worth"] * target[name])
    for trade in orders:
        name = trade["name"]
        old = friday[name] * (1.5 if name == "SPY" else 1)
        assert trade["dollars"] == pytest.approx(monday[name] - old)
        assert trade["cost"] == pytest.approx(abs(trade["dollars"]) * 0.001)

    grow_book.run_once(db, now=MONDAY + timedelta(hours=1))
    assert saved_book(db) == (days, trades)


def long_history(monkeypatch):
    end = datetime(2026, 8, 5, 21, 30, tzinfo=UTC)
    charts = yahoo(monkeypatch, end, history=400)
    for period, data in enumerate(charts.values(), start=3):
        closes = data["indicators"]["adjclose"][0]["adjclose"]
        closes[:] = [100 + i % period for i in range(len(closes))]
    return end, charts


def test_catching_up_beyond_120_sessions_matches_daily_runs(db, monkeypatch):
    end, _ = long_history(monkeypatch)
    grow_book.run_once(db, now=WINTER)
    grow_book.run_once(db, now=end)
    days, trades = saved_book(db)
    assert len(days) > 120
    assert {row["day"] for row in trades} == {
        "2026-01-14", "2026-02-02", "2026-03-02", "2026-04-01",
        "2026-05-01", "2026-06-01", "2026-07-01", "2026-08-03",
    }
    with closing(sqlite3.connect(":memory:")) as daily:
        daily.row_factory = sqlite3.Row
        for offset in range((end - WINTER).days + 1):
            now = WINTER + timedelta(days=offset)
            if now.weekday() < 5:
                grow_book.run_once(daily, now=now)
        assert saved_book(daily) == (days, trades)


@pytest.mark.parametrize("failure", ["saved day", "short signal", "missing close", "flat signal"])
def test_bad_history_rejects_the_entire_catch_up(db, monkeypatch, failure):
    end, charts = long_history(monkeypatch)
    grow_book.run_once(db, now=WINTER)
    before = saved_book(db)
    data = charts["EFA"]
    stamps = data["timestamp"]
    closes = data["indicators"]["adjclose"][0]["adjclose"]
    saved = stamps.index(int(WINTER.replace(hour=14).timestamp()))
    if failure == "saved day":
        stamps.pop(saved)
        closes.pop(saved)
    elif failure == "short signal":
        del stamps[:saved]
        del closes[:saved]
    elif failure == "missing close":
        closes[-3] = None
    else:
        closes[-70:] = [100] * 70

    with pytest.raises(grow_book.PriceError, match="EFA"):
        grow_book.run_once(db, now=end)
    assert saved_book(db) == before


def test_failed_rebalance_rolls_back_only_its_trading_day(db, monkeypatch):
    month_end_prices(monkeypatch)
    grow_book.run_once(db, now=FRIDAY - timedelta(days=1))
    db.execute(
        """
        CREATE TEMP TRIGGER reject_gold BEFORE INSERT ON grow_book_trades
        WHEN NEW.name = 'GLD'
        BEGIN SELECT RAISE(ABORT, 'gold trade failed'); END
        """
    )
    with pytest.raises(sqlite3.IntegrityError, match="gold trade failed"):
        grow_book.run_once(db, now=MONDAY)
    days, trades = saved_book(db)
    assert [row["day"] for row in days] == ["2026-01-29", "2026-01-30"]
    assert {row["day"] for row in trades} == {"2026-01-29"}


def test_daily_command_reports_saved_current_and_missing_prices(tmp_path, monkeypatch, capsys):
    charts = opening_prices(monkeypatch)
    monkeypatch.setenv("CRYPTO_DB_PATH", str(tmp_path / "mix.db"))
    monkeypatch.setattr(run_grow_book, "run_once", lambda db: grow_book.run_once(db, now=WINTER))
    monkeypatch.setattr(run_grow_book, "JOURNAL_PATH", tmp_path / ".grow-book.jsonl")
    assert run_grow_book.main() == 0
    assert capsys.readouterr().out.splitlines() == ["Long-term mix saved through 2026-01-14, worth $9,990.01."]
    assert run_grow_book.main() == 0
    assert capsys.readouterr().out.splitlines() == ["No new finished trading day since 2026-01-14."]
    charts["GLD"]["indicators"]["adjclose"][0]["adjclose"][-1] = None
    assert run_grow_book.main() == 1
    line, = capsys.readouterr().out.splitlines()
    assert "unchanged" in line and "GLD" in line
    monkeypatch.setattr(trade_watch, "check_disk_space", lambda path: None)
    alert, = trade_watch.health_alerts({}, tmp_path, tmp_path / "mix.db", datetime.now(UTC))
    assert "Long-term mix" in alert["message"] and "GLD" in alert["message"]
