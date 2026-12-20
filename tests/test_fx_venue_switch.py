from contextlib import closing
from datetime import UTC, date, datetime

import pytest

from andy_trader import fx_forward
from andy_trader.fx_backtest import load_daily_closes
from andy_trader.store import Candle, connect, record_observations

INSTRUMENT = "EUR-USD"
ECB_BARS = [
    ("2024-01-02T00:00:00+00:00", 1.08),
    ("2024-01-03T00:00:00+00:00", 1.09),
    ("2024-01-04T00:00:00+00:00", 1.10),
]
MT5_BARS = [
    ("2024-01-01T22:00:00+00:00", 1.12),
    ("2024-01-02T22:00:00+00:00", 1.13),
    ("2024-01-03T22:00:00+00:00", 1.15),
]
ECB_EXPECTED = ([date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4)], [1.08, 1.09, 1.10])
MT5_EXPECTED = ([date(2024, 1, 1), date(2024, 1, 2), date(2024, 1, 3)], [1.12, 1.13, 1.15])


@pytest.fixture
def connection(tmp_path):
    with closing(connect(tmp_path / "venue_switch.db")) as db:
        candles = [
            Candle(INSTRUMENT, "ecb", "1d", open_time, None, None, None, close, None)
            for open_time, close in ECB_BARS
        ] + [
            Candle(INSTRUMENT, "mt5_demo", "1d", open_time, None, None, None, close, None)
            for open_time, close in MT5_BARS
        ]
        record_observations(db, candles, observed_at="2024-01-04T23:00:00+00:00")
        yield db


def test_unset_env_uses_ecb(connection, monkeypatch):
    monkeypatch.delenv("FX_PRICE_VENUE", raising=False)
    assert load_daily_closes(connection, INSTRUMENT) == ECB_EXPECTED


def test_empty_env_behaves_like_unset(connection, monkeypatch):
    monkeypatch.setenv("FX_PRICE_VENUE", "")
    assert load_daily_closes(connection, INSTRUMENT) == ECB_EXPECTED


def test_mt5_demo_env_switches_loader_and_log_signals(connection, monkeypatch):
    monkeypatch.setenv("FX_PRICE_VENUE", "mt5_demo")
    assert load_daily_closes(connection, INSTRUMENT) == MT5_EXPECTED

    now = datetime(2024, 1, 5, 17, 0, tzinfo=UTC)
    logged, skipped = fx_forward.log_signals(connection, [INSTRUMENT], now)
    assert logged > 0
    assert skipped == 0

    refs = {
        row["reference_close"]
        for row in connection.execute(
            "SELECT reference_close FROM fx_signals WHERE instrument = ?",
            (INSTRUMENT,),
        )
    }
    assert refs == {MT5_EXPECTED[1][-1]}


def test_explicit_venue_overrides_env(connection, monkeypatch):
    monkeypatch.setenv("FX_PRICE_VENUE", "mt5_demo")
    assert load_daily_closes(connection, INSTRUMENT, venue="ecb") == ECB_EXPECTED


def test_env_is_read_at_call_time(connection, monkeypatch):
    monkeypatch.delenv("FX_PRICE_VENUE", raising=False)
    assert load_daily_closes(connection, INSTRUMENT) == ECB_EXPECTED

    monkeypatch.setenv("FX_PRICE_VENUE", "mt5_demo")
    assert load_daily_closes(connection, INSTRUMENT) == MT5_EXPECTED

    monkeypatch.setenv("FX_PRICE_VENUE", "")
    assert load_daily_closes(connection, INSTRUMENT) == ECB_EXPECTED
