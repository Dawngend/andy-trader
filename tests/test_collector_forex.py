from contextlib import closing
from datetime import datetime
from urllib.parse import parse_qs, urlsplit

import pytest

from andy_trader import collect_forex, store
from andy_trader.collector import FetchSettings
from andy_trader.store import Candle, connect, quote_at, record_observations


RATES = {"USD": 1.1, "JPY": 150.0, "GBP": 0.85}
SYMBOLS = {
    "EURUSDUSDT": "EUR-USD", "GBPUSDUSDT": "GBP-USD",
    "USDJPYUSDT": "USD-JPY", "XAUUSDT": "XAU-USD",
}
FRANKFURTER = "https://api.frankfurter.dev/v1"
ECB_QUERY = "base=EUR&symbols=USD,JPY,GBP,AUD,CAD,CHF,NZD"


def freeze_now(monkeypatch, stamp):
    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return cls.fromisoformat(stamp).astimezone(tz)

    monkeypatch.setattr(collect_forex, "datetime", Clock)


def klines(*stamps):
    return {"retCode": 0, "result": {"list": [
        [str(int(datetime.fromisoformat(stamp).timestamp() * 1000)), "1", "2", "0.5", "1.5", "10"]
        for stamp in stamps
    ]}}


def ticker():
    return {"retCode": 0, "result": {"list": [{"bid1Price": "1.49", "ask1Price": "1.51"}]}}


@pytest.mark.parametrize(("period", "payload"), [
    ("latest", {"date": "2026-01-09", "rates": RATES}),
    ("2026-01-09..2026-01-12", {"rates": {"2026-01-09": RATES}}),
])
def test_ecb_cross_rates_missing_currencies_and_idempotence(tmp_path, monkeypatch, capsys, period, payload):
    def http(url, _settings):
        assert url == f"{FRANKFURTER}/{period}?{ECB_QUERY}"
        return payload

    monkeypatch.setattr(collect_forex, "_http_json", http)
    with closing(connect(tmp_path / "rates.db")) as connection:
        for _ in range(2):
            assert collect_forex.collect_ecb(connection, [period], FetchSettings())
        rows = connection.execute("SELECT * FROM crypto_observations").fetchall()

    assert {row["instrument"]: row["close"] for row in rows} == pytest.approx({
        "EUR-USD": 1.1, "USD-JPY": 150 / 1.1, "GBP-USD": 1.1 / 0.85,
        "EUR-GBP": 0.85, "EUR-JPY": 150.0, "GBP-JPY": 150 / 0.85,
    })
    assert len(rows) == 6
    for row in rows:
        assert (row["interval"], row["venue"], row["open_time"]) == (
            "1d", "ecb", "2026-01-09T00:00:00+00:00",
        )
        assert row["times_seen"] == 2
        assert not row["degraded"]
        assert all(row[column] is None for column in (
            "open", "high", "low", "volume", "bid_close", "ask_close", "spread_bps",
        ))
    assert "ecb AUD-USD: 0 candles recorded, 1 skipped (missing AUD)" in capsys.readouterr().out


def test_bybit_records_open_bars_and_latest_quote_without_touching_crypto(tmp_path, monkeypatch, capsys):
    friday = "2026-01-09T21:00:00+00:00"
    saturday = "2026-01-10T12:00:00+00:00"
    sunday = "2026-01-11T22:00:00+00:00"
    path = tmp_path / "markets.db"
    requests = set()

    def http(url, _settings):
        request = urlsplit(url)
        assert request.netloc == "api.bybit.com"
        params = parse_qs(request.query)
        symbol = params.pop("symbol")[0]
        assert params.pop("category") == ["linear"]
        requests.add((symbol, request.path))
        if request.path == "/v5/market/kline":
            assert params == {"interval": ["60"], "limit": ["200"]}
            return klines(saturday, sunday, friday)
        assert request.path == "/v5/market/tickers"
        return ticker()

    freeze_now(monkeypatch, "2026-01-11T22:30:00+00:00")
    monkeypatch.setattr(store, "utc_now_iso", lambda: "2026-01-11T22:30:00+00:00")
    monkeypatch.setattr(collect_forex, "_http_json", http)
    with closing(connect(path)) as connection:
        record_observations(connection, [Candle("BTC-USD", "bybit", "1h", friday, 90, 110, 85, 100, 5)])
        before = connection.execute("SELECT * FROM crypto_observations").fetchall()
        assert collect_forex.main(["--skip-ecb", "--db", str(path)]) == 0
        after = connection.execute("SELECT * FROM crypto_observations WHERE venue = 'bybit'").fetchall()
        assert before == after
        rows = connection.execute(
            "SELECT * FROM crypto_observations WHERE venue = 'bybit_fx' ORDER BY open_time"
        ).fetchall()
        assert quote_at(connection, "EUR-USD", "bybit_fx", "1h", sunday) == (1.49, 1.51, 1.5)

    assert requests == {
        (symbol, endpoint) for symbol in SYMBOLS for endpoint in ("/v5/market/kline", "/v5/market/tickers")
    }
    assert {row["instrument"] for row in rows} == set(SYMBOLS.values())
    assert len(rows) == 2 * len(SYMBOLS)
    for row in rows:
        assert row["interval"] == "1h"
        assert not row["degraded"]
        assert (row["open"], row["high"], row["low"], row["close"], row["volume"]) == (1, 2, 0.5, 1.5, 10)
        assert all(row[column] is None for column in (
            "bid_open", "bid_high", "bid_low", "ask_open", "ask_high", "ask_low",
        ))
        if row["open_time"] == friday:
            assert row["bid_close"] is row["ask_close"] is row["spread_bps"] is None
        else:
            assert row["open_time"] == sunday
            assert (row["bid_close"], row["ask_close"]) == (1.49, 1.51)
            assert row["spread_bps"] == pytest.approx((1.51 - 1.49) / ((1.49 + 1.51) / 2) * 10_000)
    assert "bybit_fx EUR-USD: 2 candles recorded, 1 skipped for closure" in capsys.readouterr().out


def test_bybit_closed_run_does_not_fetch_or_record(tmp_path, monkeypatch, capsys):
    def http(*_):
        pytest.fail("closed market must not be fetched")

    freeze_now(monkeypatch, "2026-01-09T22:00:00+00:00")
    monkeypatch.setattr(collect_forex, "_http_json", http)
    path = tmp_path / "markets.db"
    assert collect_forex.main(["--skip-ecb", "--db", str(path)]) == 0
    with closing(connect(path)) as connection:
        assert not connection.execute("SELECT * FROM crypto_observations").fetchall()
    assert "bybit_fx XAU-USD: 0 candles recorded, run skipped for closure" in capsys.readouterr().out


@pytest.mark.parametrize("endpoint", ["kline", "tickers"])
@pytest.mark.parametrize("ecb_ok", [True, False])
def test_failed_fetches_record_outages_and_exit_only_if_all_sources_fail(tmp_path, monkeypatch, endpoint, ecb_ok):
    def http(url, _settings):
        if url.startswith(FRANKFURTER):
            assert url == f"{FRANKFURTER}/2026-01-04..2026-01-13?{ECB_QUERY}"
            if ecb_ok:
                return {"rates": {"2026-01-12": RATES}}
            raise ConnectionError("ECB unavailable")
        if urlsplit(url).path.endswith(f"/{endpoint}"):
            raise ConnectionError(f"Bybit {endpoint} unavailable")
        return klines("2026-01-13T10:00:00+00:00")

    freeze_now(monkeypatch, "2026-01-13T10:30:00+00:00")
    monkeypatch.setattr(collect_forex, "_http_json", http)
    path = tmp_path / "markets.db"
    assert collect_forex.main(["--db", str(path)]) == (0 if ecb_ok else 1)
    with closing(connect(path)) as connection:
        bybit = connection.execute("SELECT * FROM crypto_observations WHERE venue = 'bybit_fx'").fetchall()
        ecb = connection.execute("SELECT * FROM crypto_observations WHERE venue = 'ecb'").fetchall()
    assert {row["instrument"] for row in bybit} == set(SYMBOLS.values())
    assert len(bybit) == len(SYMBOLS)
    for row in bybit:
        assert row["degraded"] == 1
        assert row["degraded_reason"] == f"ConnectionError: Bybit {endpoint} unavailable"
        assert row["close"] is row["bid_close"] is row["ask_close"] is None
    if ecb_ok:
        assert any(row["instrument"] == "EUR-USD" and row["close"] == 1.1 for row in ecb)
    else:
        assert ecb and all(row["degraded_reason"] == "ConnectionError: ECB unavailable" for row in ecb)


def test_ecb_backfill_requests_calendar_years(tmp_path, monkeypatch):
    events = []
    periods = ["2024-06-01..2024-12-31", "2025-01-01..2025-12-31", "2026-01-01..2026-02-01"]

    def http(url, _settings):
        events.append(url)
        start = urlsplit(url).path.rsplit("/", 1)[-1].split("..")[0]
        return {"rates": {start: RATES}}

    freeze_now(monkeypatch, "2026-02-01T12:00:00+00:00")
    monkeypatch.setattr(collect_forex, "_http_json", http)
    monkeypatch.setattr(collect_forex, "sleep", events.append)
    path = tmp_path / "markets.db"
    assert collect_forex.main(["--skip-bybit", "--backfill", "2024-06-01", "--db", str(path)]) == 0
    assert events[::2] == [f"{FRANKFURTER}/{period}?{ECB_QUERY}" for period in periods]
    assert events[1::2] == [1.0, 1.0]
    with closing(connect(path)) as connection:
        dates = connection.execute(
            "SELECT open_time FROM crypto_observations WHERE instrument = 'EUR-USD' ORDER BY open_time"
        ).fetchall()
    assert [row["open_time"] for row in dates] == [f"{period[:10]}T00:00:00+00:00" for period in periods]
