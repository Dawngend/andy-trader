from datetime import UTC, datetime, timedelta
from io import BytesIO
import json
from urllib.error import URLError

import pytest

from andy_trader import grow_book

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
