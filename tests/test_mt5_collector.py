from collections import namedtuple
from contextlib import closing
from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
import tokenize
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from andy_trader import mt5_collector
from andy_trader.instruments import list_instruments
from andy_trader.store import Candle, connect, record_observations


pytestmark = pytest.mark.usefixtures("mt5_processes")
SERVER_CLOCK = ZoneInfo("America/New_York"), timedelta(hours=7)


class StructuredRow:
    """Numpy-free stand-in for a structured array row indexable only by field name."""

    def __init__(self, data: dict[str, object]):
        self._data = data

    def __getitem__(self, key: str):
        return self._data[key]


def server_epoch(utc_iso: str, offset_hours: float) -> int:
    utc_dt = datetime.fromisoformat(utc_iso).astimezone(UTC)
    return int((utc_dt + timedelta(hours=offset_hours)).timestamp())


def full_symbol_info(symbol: str = "EURUSD", **overrides) -> SimpleNamespace:
    fields = {
        "name": symbol,
        "digits": 5,
        "point": 0.00001,
        "trade_contract_size": 100_000.0,
        "volume_min": 0.01,
        "volume_max": 100.0,
        "volume_step": 0.01,
        "trade_tick_size": 0.00001,
        "trade_tick_value": 1.0,
        "currency_base": "EUR",
        "currency_profit": "USD",
        "currency_margin": "EUR",
        "swap_mode": 1,
        "swap_long": -6.5,
        "swap_short": 1.2,
        "swap_rollover3days": 3,
        "trade_mode": 4,
        "spread": 12,
        "spread_float": True,
        "margin_initial": 0.0,
        "margin_maintenance": 0.0,
        "description": "Euro vs US Dollar",
    }
    fields.update(overrides)
    return SimpleNamespace(**fields)


def make_config(**overrides) -> dict[str, object]:
    config: dict[str, object] = {
        "venue": "mt5_demo",
        "server_timezone": "America/New_York",
        "server_timezone_shift_hours": 7,
        "symbol_map": {"EUR-USD": "EURUSD", "XAU-USD": "XAUUSD"},
        "intervals": ["1h", "1d"],
        "history_days": 7,
    }
    config.update(overrides)
    return config


class FakeMT5:
    ACCOUNT_TRADE_MODE_DEMO = 0
    ACCOUNT_TRADE_MODE_CONTEST = 1
    ACCOUNT_TRADE_MODE_REAL = 2
    TIMEFRAME_H1 = 16385
    TIMEFRAME_D1 = 16408

    def __init__(
        self,
        *,
        init_ok: bool = True,
        account: object = "default",
        specs: dict[str, object] | None = None,
        ticks: dict[str, object] | None = None,
        rates: dict[tuple[str, int], object] | None = None,
        error: tuple[int, str] = (-2, "Terminal error"),
        rates_exc: Exception | None = None,
    ):
        self.init_ok = init_ok
        if account == "default":
            self._account = SimpleNamespace(
                login=123456,
                server="Demo-Server",
                trade_mode=self.ACCOUNT_TRADE_MODE_DEMO,
            )
        else:
            self._account = account
        self._specs = specs if specs is not None else {}
        self._ticks = ticks if ticks is not None else {}
        self._rates = rates if rates is not None else {}
        self._error = error
        self._rates_exc = rates_exc
        self.calls: list[tuple[str, tuple[object, ...]]] = []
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

    def copy_rates_range(self, symbol: str, timeframe: int, start: datetime, end: datetime):
        self.calls.append(("copy_rates_range", (symbol, timeframe, start, end)))
        if self._rates_exc is not None:
            raise self._rates_exc
        return self._rates.get((symbol, timeframe), [])

    def last_error(self):
        self.calls.append(("last_error", ()))
        return self._error


def write_config(tmp_path: Path, config: dict[str, object]) -> Path:
    path = tmp_path / "mt5_config.json"
    path.write_text(json.dumps(config), encoding="utf-8")
    return path


def test_source_has_no_trading_credential_or_network_calls():
    source_path = Path(mt5_collector.__file__)
    non_comment_lines: list[str] = []
    with source_path.open("rb") as handle:
        for tok in tokenize.tokenize(handle.readline):
            if tok.type != tokenize.COMMENT:
                non_comment_lines.append(tok.string)
    code_text = " ".join(non_comment_lines)
    raw_lines = [
        line.split("#", 1)[0]
        for line in source_path.read_text(encoding="utf-8").splitlines()
    ]
    stripped_source = "\n".join(raw_lines)

    for forbidden in (
        "order_send",
        "order_check",
        "order_calc_margin",
        "positions_get",
        "orders_get",
        "login(",
        "urllib",
        "requests",
        "socket",
        "os.environ",
    ):
        assert forbidden not in stripped_source, f"Forbidden token {forbidden!r} in source"
        assert forbidden not in code_text, f"Forbidden token {forbidden!r} in tokens"


@pytest.mark.parametrize(
    "account",
    [
        SimpleNamespace(login=1, server="Live", trade_mode=FakeMT5.ACCOUNT_TRADE_MODE_REAL),
        SimpleNamespace(login=2, server="Contest", trade_mode=FakeMT5.ACCOUNT_TRADE_MODE_CONTEST),
        None,
    ],
)
def test_non_demo_or_missing_account_stops_before_read_or_write(tmp_path, monkeypatch, capsys, account):
    db_path = tmp_path / "safety.db"
    config = make_config()
    config_path = write_config(tmp_path, config)
    now = datetime(2026, 1, 12, 10, 0, tzinfo=UTC)

    with closing(connect(db_path)) as connection:
        existing = Candle("BTC-USD", "bybit", "1h", "2026-01-12T09:00:00+00:00", 1, 2, 0.5, 1.5, 10)
        record_observations(connection, [existing], observed_at=now.isoformat())

    fake = FakeMT5(
        account=account,
        specs={"EURUSD": full_symbol_info("EURUSD")},
        ticks={"EURUSD": SimpleNamespace(time=server_epoch("2026-01-12T10:00:00+00:00", 2))},
    )
    monkeypatch.setattr(mt5_collector, "_mt5", lambda: fake)

    code = mt5_collector.main(["--config", str(config_path), "--db", str(db_path), "--now", now.isoformat()])
    assert code != 0
    assert "only demo accounts are allowed" in capsys.readouterr().out.lower()
    assert fake.shutdown_called == 1
    called_names = [name for name, _ in fake.calls]
    assert called_names == ["initialize", "account_info", "shutdown"]

    with closing(connect(db_path)) as connection:
        obs_count = connection.execute("SELECT COUNT(*) FROM crypto_observations").fetchone()[0]
        assert obs_count == 1
        tables = {
            row[0]
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert "mt5_symbol_specs" not in tables

        with pytest.raises(RuntimeError, match="demo"):
            mt5_collector.check_demo(fake)


@pytest.mark.parametrize(
    ("offset", "server_iso", "expected_utc"),
    [
        (2, "2026-01-12T12:00:00+00:00", datetime(2026, 1, 12, 10, 0, tzinfo=UTC)),
        (3, "2026-07-13T13:00:00+00:00", datetime(2026, 7, 13, 10, 0, tzinfo=UTC)),
        (5.5, "2026-01-12T15:30:00+00:00", datetime(2026, 1, 12, 10, 0, tzinfo=UTC)),
    ],
)
def test_to_utc_offsets(offset, server_iso, expected_utc):
    epoch = int(datetime.fromisoformat(server_iso).timestamp())
    result = mt5_collector.to_utc(epoch, offset)
    assert result == expected_utc
    assert result.tzinfo == UTC


def test_check_server_offset_matches_mismatches_and_skips():
    open_now = datetime(2026, 1, 12, 10, 0, tzinfo=UTC)
    closed_now = datetime(2026, 1, 10, 12, 0, tzinfo=UTC)

    matching = FakeMT5(ticks={"EURUSD": SimpleNamespace(time=server_epoch("2026-01-12T10:00:00+00:00", 2))})
    assert mt5_collector.check_server_offset(matching, "EURUSD", 2, open_now, "fx_ny_close") == 2.0

    gold_matching = FakeMT5(ticks={"XAUUSD": SimpleNamespace(time=server_epoch("2026-01-12T10:00:00+00:00", 2))})
    assert mt5_collector.check_server_offset(gold_matching, "XAUUSD", 2, open_now, "xau_ny_close") == 2.0

    two_hours_off = FakeMT5(ticks={"EURUSD": SimpleNamespace(time=server_epoch("2026-01-12T10:00:00+00:00", 4))})
    with pytest.raises(ValueError, match=r"server_timezone.*4"):
        mt5_collector.check_server_offset(two_hours_off, "EURUSD", 2, open_now, "fx_ny_close")

    half_hour_off = FakeMT5(ticks={"EURUSD": SimpleNamespace(time=server_epoch("2026-01-12T09:58:00+00:00", 5.5))})
    with pytest.raises(ValueError, match=r"server_timezone.*5\.5"):
        mt5_collector.check_server_offset(half_hour_off, "EURUSD", 2, open_now, "fx_ny_close")

    assert mt5_collector.check_server_offset(two_hours_off, "EURUSD", 2, closed_now, "fx_ny_close") is None

    old_tick = FakeMT5(ticks={"EURUSD": SimpleNamespace(time=server_epoch("2026-01-12T09:15:00+00:00", 2))})
    assert mt5_collector.check_server_offset(old_tick, "EURUSD", 2, open_now, "fx_ny_close") is None

    missing_tick = FakeMT5(ticks={})
    assert mt5_collector.check_server_offset(missing_tick, "EURUSD", 2, open_now, "fx_ny_close") is None


def test_read_spec_and_record_spec_history(tmp_path):
    full = full_symbol_info("XAUUSD", digits=2, point=0.01, trade_contract_size=100.0, swap_long=-14.2)
    partial = SimpleNamespace(name="EURUSD.m", digits=5, point=0.00001)
    unnamed = SimpleNamespace(digits=5, point=0.00001)
    fake = FakeMT5(specs={"XAUUSD": full, "EURUSD.m": partial, "GBPUSD": unnamed})

    gold_spec = mt5_collector.read_spec(fake, "XAUUSD")
    assert gold_spec is not None
    assert len(gold_spec) == 22
    assert gold_spec["symbol"] == "XAUUSD"
    assert gold_spec["trade_contract_size"] == 100.0
    assert gold_spec["swap_long"] == -14.2

    partial_spec = mt5_collector.read_spec(fake, "EURUSD.m")
    assert partial_spec is not None
    assert partial_spec["symbol"] == "EURUSD.m"
    assert partial_spec["point"] == 0.00001
    assert partial_spec["swap_long"] is None
    assert partial_spec["description"] is None

    unnamed_spec = mt5_collector.read_spec(fake, "GBPUSD")
    assert unnamed_spec is not None
    assert unnamed_spec["symbol"] == "GBPUSD"

    assert mt5_collector.read_spec(fake, "UNKNOWN") is None

    t1 = datetime(2026, 1, 12, 10, 0, tzinfo=UTC)
    t2 = datetime(2026, 1, 12, 11, 0, tzinfo=UTC)
    t3 = datetime(2026, 1, 12, 12, 0, tzinfo=UTC)
    with closing(connect(tmp_path / "specs.db")) as connection:
        for bad_spec in ({"point": 0.01}, {"symbol": None, "point": 0.01}, {"symbol": "  ", "point": 0.01}):
            with pytest.raises(ValueError, match="symbol"):
                mt5_collector.record_spec(connection, "mt5_demo", "XAU-USD", bad_spec, t1)

        assert mt5_collector.record_spec(connection, "mt5_demo", "XAU-USD", gold_spec, t1) is True
        assert mt5_collector.record_spec(connection, "mt5_demo", "XAU-USD", gold_spec, t2) is False
        changed = dict(gold_spec, swap_long=-16.0)
        assert mt5_collector.record_spec(connection, "mt5_demo", "XAU-USD", changed, t3) is True
        rows = connection.execute(
            "SELECT venue, instrument, symbol, captured_at, spec_json FROM mt5_symbol_specs ORDER BY id"
        ).fetchall()

    assert len(rows) == 2
    assert rows[0]["symbol"] == "XAUUSD"
    assert rows[0]["captured_at"] == t1.isoformat()
    assert json.loads(rows[0]["spec_json"])["swap_long"] == -14.2
    assert rows[1]["symbol"] == "XAUUSD"
    assert rows[1]["captured_at"] == t3.isoformat()
    assert json.loads(rows[1]["spec_json"])["swap_long"] == -16.0


def test_rates_to_candles_math_zero_spread_gold_and_row_types():
    RateTuple = namedtuple("RateTuple", ["time", "open", "high", "low", "close", "tick_volume", "spread", "real_volume"])
    now = datetime(2026, 1, 12, 12, tzinfo=UTC)
    bar_time = server_epoch("2026-01-12T10:00:00+00:00", 2)
    next_time = server_epoch("2026-01-12T11:00:00+00:00", 2)

    eur_rows = [
        {
            "time": bar_time,
            "open": 1.09900,
            "high": 1.10100,
            "low": 1.09850,
            "close": 1.10000,
            "tick_volume": 420,
            "spread": 12,
            "real_volume": 0,
        },
        StructuredRow(
            {
                "time": next_time,
                "open": 1.10000,
                "high": 1.10050,
                "low": 1.09950,
                "close": 1.10020,
                "tick_volume": 300,
                "spread": 0,
                "real_volume": 0,
            }
        ),
    ]
    candles, skipped = mt5_collector.rates_to_candles(
        eur_rows, "EUR-USD", "mt5_demo", "1h", SERVER_CLOCK, 0.00001, "fx_ny_close", now_utc=now
    )
    assert skipped == 0
    assert len(candles) == 2

    first = candles[0]
    expected_ask = 1.10000 + 12 * 0.00001  # 1.10012
    expected_bps = (expected_ask - 1.10000) / ((expected_ask + 1.10000) / 2) * 10_000  # ~1.09084959
    assert first.open_time == "2026-01-12T10:00:00+00:00"
    assert (first.open, first.high, first.low, first.close) == (1.09900, 1.10100, 1.09850, 1.10000)
    assert (first.bid_open, first.bid_high, first.bid_low, first.bid_close) == (1.09900, 1.10100, 1.09850, 1.10000)
    assert first.ask_open is None
    assert first.ask_high is None
    assert first.ask_low is None
    assert first.ask_close == pytest.approx(expected_ask)
    assert first.spread_bps == pytest.approx(expected_bps)
    assert first.spread_bps == pytest.approx(1.09085, abs=1e-4)
    assert first.volume == 420.0

    zero_spread = candles[1]
    assert zero_spread.ask_close == pytest.approx(1.10020)
    assert zero_spread.spread_bps is None

    gold_rows = [
        RateTuple(bar_time, 2648.0, 2652.0, 2647.5, 2650.0, 910, 25, 0),
    ]
    gold_candles, gold_skipped = mt5_collector.rates_to_candles(
        gold_rows, "XAU-USD", "mt5_demo", "1h", SERVER_CLOCK, 0.01, "xau_ny_close", now_utc=now
    )
    assert gold_skipped == 0
    assert len(gold_candles) == 1
    gold = gold_candles[0]
    assert gold.instrument == "XAU-USD"
    assert gold.venue == "mt5_demo"
    assert gold.ask_close == pytest.approx(2650.25)
    assert gold.spread_bps == pytest.approx(0.25 / 2650.125 * 10_000)


def test_closure_handling_for_h1_and_d1():
    now = datetime(2026, 1, 14, tzinfo=UTC)

    def bar(utc_iso: str) -> dict[str, object]:
        return {
            "time": server_epoch(utc_iso, 2),
            "open": 1.1,
            "high": 1.11,
            "low": 1.09,
            "close": 1.105,
            "tick_volume": 50,
            "spread": 10,
            "real_volume": 0,
        }

    # In Jan (EST = UTC-5), NY close is Friday 22:00 UTC and reopen is Sunday 22:00 UTC.
    h1_rows = [
        bar("2026-01-09T21:00:00+00:00"),  # open: ends right at 22:00 UTC
        bar("2026-01-09T21:30:00+00:00"),  # straddles Friday 22:00 UTC close -> skip
        bar("2026-01-10T12:00:00+00:00"),  # Saturday -> skip
        bar("2026-01-11T22:00:00+00:00"),  # Sunday open -> keep
    ]
    h1_candles, h1_skipped = mt5_collector.rates_to_candles(
        h1_rows, "EUR-USD", "mt5_demo", "1h", SERVER_CLOCK, 0.00001, "fx_ny_close", now_utc=now
    )
    assert h1_skipped == 2
    assert [c.open_time for c in h1_candles] == [
        "2026-01-09T21:00:00+00:00",
        "2026-01-11T22:00:00+00:00",
    ]
    assert all(not c.degraded for c in h1_candles)

    d1_rows = [
        bar("2026-01-09T22:00:00+00:00"),  # Saturday 00:00 in UTC+2 server time -> skip
        bar("2026-01-10T00:00:00+00:00"),  # Saturday in UTC -> skip
        bar("2026-01-11T22:00:00+00:00"),  # Monday 00:00 server / Sunday evening UTC -> keep
        bar("2026-01-12T22:00:00+00:00"),  # Tuesday 00:00 server -> keep
    ]
    d1_candles, d1_skipped = mt5_collector.rates_to_candles(
        d1_rows, "EUR-USD", "mt5_demo", "1d", SERVER_CLOCK, 0.00001, "fx_ny_close", now_utc=now
    )
    assert d1_skipped == 2
    assert [c.open_time for c in d1_candles] == [
        "2026-01-11T22:00:00+00:00",
        "2026-01-12T22:00:00+00:00",
    ]
    assert all(not c.degraded for c in d1_candles)

    # Saturday D1 bars are skipped regardless of calendar_id.
    sat_candles, sat_skipped = mt5_collector.rates_to_candles(
        [bar("2026-01-09T22:00:00+00:00")], "BTC-USD", "mt5_demo", "1d", SERVER_CLOCK, 0.01, "24x7", now_utc=now
    )
    assert sat_candles == []
    assert sat_skipped == 1


@pytest.mark.parametrize("empty", [None, []])
def test_collect_retries_empty_rates_for_the_same_range(tmp_path, empty):
    now = datetime(2026, 1, 12, 10, tzinfo=UTC)
    config = make_config(symbol_map={"EUR-USD": "EURUSD"}, intervals=["1h"])
    key = ("EURUSD", FakeMT5.TIMEFRAME_H1)
    fake = FakeMT5(rates={key: empty})

    def wait(seconds):
        fake._rates[key] = [{
            "time": server_epoch("2026-01-12T09:00:00+00:00", 2),
            "open": 1.1, "high": 1.1, "low": 1.1, "close": 1.1, "tick_volume": 100,
        }]

    with closing(connect(tmp_path / "synced.db")) as connection:
        summary = mt5_collector.collect(connection, fake, config, now, sleeper=wait)
        rows = connection.execute("SELECT degraded, close FROM crypto_observations").fetchall()

    ranges = [args for name, args in fake.calls if name == "copy_rates_range"]
    assert len(ranges) == 2 and ranges[0] == ranges[1]
    assert summary[0]["recorded"] == 1 and summary[0]["failed"] == 0
    assert [tuple(row) for row in rows] == [(0, 1.1)]


def test_collect_caps_added_wait_across_all_pairs(tmp_path):
    now = datetime(2026, 1, 12, 10, tzinfo=UTC)
    symbol_map = {inst.instrument: inst.instrument.replace("-", "") for inst in list_instruments()}
    config = make_config(symbol_map=symbol_map)
    waits = []
    with closing(connect(tmp_path / "outage.db")) as connection:
        summary = mt5_collector.collect(connection, FakeMT5(), config, now, sleeper=waits.append)

    assert 0 < sum(waits) < 90
    assert {(row["instrument"], row["interval"]) for row in summary if row["failed"] == 1} == {
        (instrument, interval) for instrument in symbol_map for interval in config["intervals"]
    }


def test_outage_open_records_degraded_and_closed_is_silent(tmp_path, monkeypatch):
    config = make_config(symbol_map={"EUR-USD": "EURUSD"}, intervals=["1h"])
    fake = FakeMT5(
        specs={"EURUSD": full_symbol_info("EURUSD")},
        rates={("EURUSD", FakeMT5.TIMEFRAME_H1): None},
        error=(-6, "No connection"),
    )

    open_now = datetime(2026, 1, 12, 10, 0, tzinfo=UTC)
    waits = []
    with closing(connect(tmp_path / "open_outage.db")) as connection:
        summary = mt5_collector.collect(connection, fake, config, open_now, sleeper=waits.append)
        rows = connection.execute("SELECT * FROM crypto_observations").fetchall()

    assert waits
    assert summary == [{"instrument": "EUR-USD", "interval": "1h", "recorded": 0, "skipped_closed": 0, "failed": 1}]
    assert len(rows) == 1
    assert rows[0]["degraded"] == 1
    assert "No connection" in rows[0]["degraded_reason"]
    assert rows[0]["close"] is None

    closed_now = datetime(2026, 1, 10, 12, 0, tzinfo=UTC)
    closed_db = tmp_path / "closed_outage.db"
    config_path = write_config(tmp_path, config)
    monkeypatch.setattr(mt5_collector, "_mt5", lambda: fake)
    waits.clear()
    monkeypatch.setattr(mt5_collector.time, "sleep", waits.append)
    assert mt5_collector.main(["--config", str(config_path), "--db", str(closed_db), "--now", closed_now.isoformat()]) == 0
    with closing(connect(closed_db)) as connection:
        summary = mt5_collector.collect(connection, fake, config, closed_now)
        rows = connection.execute("SELECT * FROM crypto_observations").fetchall()

    assert summary == [{"instrument": "EUR-USD", "interval": "1h", "recorded": 0, "skipped_closed": 0, "failed": 0}]
    assert rows == []
    assert waits == []


def test_full_collect_idempotence_and_preserves_crypto_and_ecb(tmp_path, monkeypatch, capsys):
    now = datetime(2026, 1, 12, 12, 0, tzinfo=UTC)
    config = make_config(history_days=5)
    config_path = write_config(tmp_path, config)
    db_path = tmp_path / "full.db"

    def bar(utc_iso: str, close: float, spread: int) -> dict[str, object]:
        return {
            "time": server_epoch(utc_iso, 2),
            "open": close - 0.01,
            "high": close + 0.01,
            "low": close - 0.02,
            "close": close,
            "tick_volume": 100,
            "spread": spread,
            "real_volume": 0,
        }

    rates = {
        ("EURUSD", FakeMT5.TIMEFRAME_H1): [
            bar("2026-01-12T10:00:00+00:00", 1.1000, 10),
            bar("2026-01-12T11:00:00+00:00", 1.1010, 12),
            bar("2026-01-10T12:00:00+00:00", 1.1005, 10),  # Saturday -> skipped
        ],
        ("EURUSD", FakeMT5.TIMEFRAME_D1): [
            bar("2026-01-08T22:00:00+00:00", 1.1000, 10),
            bar("2026-01-11T22:00:00+00:00", 1.1010, 12),
        ],
        ("XAUUSD", FakeMT5.TIMEFRAME_H1): [
            bar("2026-01-12T10:00:00+00:00", 2650.0, 25),
            bar("2026-01-12T11:00:00+00:00", 2652.0, 20),
        ],
        ("XAUUSD", FakeMT5.TIMEFRAME_D1): [
            bar("2026-01-08T22:00:00+00:00", 2650.0, 25),
            bar("2026-01-11T22:00:00+00:00", 2652.0, 20),
            bar("2026-01-10T00:00:00+00:00", 2649.0, 20),  # Saturday -> skipped
        ],
    }
    fake = FakeMT5(
        specs={
            "EURUSD": full_symbol_info("EURUSD", digits=5, point=0.00001),
            "XAUUSD": full_symbol_info("XAUUSD", digits=2, point=0.01, trade_contract_size=100.0),
        },
        ticks={"EURUSD": SimpleNamespace(time=server_epoch("2026-01-12T12:00:00+00:00", 2))},
        rates=rates,
    )
    monkeypatch.setattr(mt5_collector, "_mt5", lambda: fake)
    terminal_states = iter([None, SimpleNamespace(connected=False), SimpleNamespace(connected=True)])
    waits = []

    def terminal_info():
        assert not any(name == "account_info" for name, _ in fake.calls)
        return next(terminal_states)

    monkeypatch.setattr(fake, "terminal_info", terminal_info)
    monkeypatch.setattr(mt5_collector.time, "sleep", waits.append)

    with closing(connect(db_path)) as connection:
        crypto = Candle("BTC-USD", "bybit", "1h", "2026-01-12T10:00:00+00:00", 90, 95, 89, 94, 50)
        ecb = Candle("EUR-USD", "ecb", "1d", "2026-01-12T00:00:00+00:00", None, None, None, 1.10, None)
        record_observations(connection, [crypto, ecb], observed_at=now.isoformat())
        before_other = connection.execute(
            "SELECT * FROM crypto_observations WHERE venue IN ('bybit', 'ecb') ORDER BY venue"
        ).fetchall()

    # First run via CLI
    assert mt5_collector.main(["--config", str(config_path), "--db", str(db_path), "--now", now.isoformat()]) == 0
    assert len(waits) == 2 and 0 < sum(waits) < 60
    out = capsys.readouterr().out
    assert "mt5_demo EUR-USD 1h: 2 recorded, 1 skipped closed, 0 failed" in out
    assert "mt5_demo XAU-USD 1d: 1 recorded, 1 skipped closed, 0 failed" in out
    assert [name for name, _ in fake.calls].count("account_info") == 1

    range_calls = [args for name, args in fake.calls if name == "copy_rates_range"]
    assert len(range_calls) == 4
    for _, _, req_start, req_end in range_calls:
        assert req_start.tzinfo is UTC and req_end.tzinfo is UTC
        assert req_end == datetime(2026, 1, 12, 14, 0, tzinfo=UTC)
        assert req_start == datetime(2026, 1, 7, 14, 0, tzinfo=UTC)

    # Rerun adds no duplicate rows or spec rows
    with closing(connect(db_path)) as connection:
        summary = mt5_collector.collect(connection, fake, config, now)
        assert len(summary) == 4
        mt5_rows = connection.execute(
            "SELECT * FROM crypto_observations WHERE venue = 'mt5_demo'"
        ).fetchall()
        spec_rows = connection.execute("SELECT * FROM mt5_symbol_specs").fetchall()
        after_other = connection.execute(
            "SELECT * FROM crypto_observations WHERE venue IN ('bybit', 'ecb') ORDER BY venue"
        ).fetchall()

    assert len(mt5_rows) == 6
    assert all(row["times_seen"] == 2 for row in mt5_rows)
    assert all(row["degraded"] == 0 for row in mt5_rows)
    assert len(spec_rows) == 2
    assert [dict(row) for row in before_other] == [dict(row) for row in after_other]


@pytest.mark.parametrize("mode", ["collect", "backfill"])
def test_history_keeps_correct_utc_across_both_clock_changes(tmp_path, mode):
    config_path = Path(mt5_collector.__file__).resolve().parents[1] / "config" / "mt5_demo.json"
    config = mt5_collector.load_config(config_path)
    config.update(symbol_map={"EUR-USD": "EURUSD"}, history_days=370)
    hourly = [
        ("2026-01-12T10:00:00+00:00", 2),
        ("2026-03-06T21:00:00+00:00", 2),
        ("2026-03-08T21:00:00+00:00", 3),
        ("2026-07-13T10:00:00+00:00", 3),
        ("2026-10-30T20:00:00+00:00", 3),
        ("2026-11-01T22:00:00+00:00", 2),
    ]
    daily = [
        ("2026-01-11T22:00:00+00:00", 2),
        ("2026-03-08T21:00:00+00:00", 3),
        ("2026-11-01T22:00:00+00:00", 2),
    ]
    fake = FakeMT5(rates={
        ("EURUSD", FakeMT5.TIMEFRAME_H1): [
            {"time": server_epoch(stamp, offset), "close": 1.1} for stamp, offset in hourly
        ],
        ("EURUSD", FakeMT5.TIMEFRAME_D1): [
            {"time": server_epoch(stamp, offset), "close": 1.1} for stamp, offset in daily
        ],
    })
    options = (
        {"start_year": 2026, "intervals": ["1h", "1d"], "sleeper": lambda _: None}
        if mode == "backfill" else {}
    )
    run = getattr(mt5_collector, mode)
    now = datetime(2026, 11, 4, 12, tzinfo=UTC)

    with closing(connect(tmp_path / "seasonal.db")) as connection:
        run(connection, fake, config, now, **options)
        _, (_, _, start, end) = next(call for call in fake.calls if call[0] == "copy_rates_range")
        assert end == datetime(2026, 11, 4, 14, tzinfo=UTC)
        if mode == "collect":
            assert start == now - timedelta(days=370) + timedelta(hours=3)

        run(connection, fake, config, now + timedelta(days=1), **options)
        rows = connection.execute(
            "SELECT interval, open_time, times_seen FROM crypto_observations ORDER BY interval, open_time"
        ).fetchall()

    assert [tuple(row) for row in rows] == [
        (interval, stamp, 2)
        for interval, bars in [("1d", daily), ("1h", hourly)]
        for stamp, _ in bars
    ]


@pytest.mark.parametrize(("day", "wall_hours", "utc_hours"), [
    ("2026-03-08", (8, 9, 10), (6, 7)),
    ("2026-11-01", (7, 8, 8, 9), (4, 7)),
])
def test_history_does_not_guess_at_missing_or_repeated_wall_hours(tmp_path, day, wall_hours, utc_hours):
    midnight = datetime.fromisoformat(day).replace(tzinfo=UTC)
    rates = [{"time": midnight.replace(hour=hour).timestamp(), "close": 1.1} for hour in wall_hours]
    fake = FakeMT5(rates={("BTCUSD", FakeMT5.TIMEFRAME_H1): rates})
    config = make_config(symbol_map={"BTC-USD": "BTCUSD"}, intervals=["1h"])
    # A 24h calendar isolates wall-time conversion from the FX weekend filter.
    with closing(connect(tmp_path / "transition.db")) as connection:
        mt5_collector.collect(connection, fake, config, midnight + timedelta(days=1))
        rows = connection.execute("SELECT open_time FROM crypto_observations ORDER BY open_time").fetchall()

    assert [row["open_time"] for row in rows] == [midnight.replace(hour=hour).isoformat() for hour in utc_hours]


@pytest.mark.parametrize("missing_key", [
    "venue", "server_timezone", "server_timezone_shift_hours", "symbol_map", "intervals", "history_days",
])
def test_config_validation_names_missing_key(tmp_path, capsys, missing_key):
    bad = make_config()
    del bad[missing_key]
    with pytest.raises(ValueError, match=missing_key):
        mt5_collector.validate_config(bad)

    path = write_config(tmp_path, bad)
    assert mt5_collector.main(["--config", str(path)]) != 0
    assert missing_key in capsys.readouterr().out


def test_config_validation_rejects_bad_interval():
    with pytest.raises(ValueError, match="4h"):
        mt5_collector.validate_config(make_config(intervals=["1h", "4h"]))


def test_config_validation_rejects_unknown_timezone():
    with pytest.raises(ValueError, match="server_timezone"):
        mt5_collector.validate_config(make_config(server_timezone="Not/A_Zone"))


def test_cli_missing_package_initialize_failure_and_all_failed_exit(tmp_path, monkeypatch, capsys):
    config_path = write_config(tmp_path, make_config(symbol_map={"EUR-USD": "EURUSD"}, intervals=["1h"]))
    db_path = tmp_path / "cli.db"
    now_iso = "2026-01-12T10:00:00+00:00"

    def missing_pkg():
        raise ImportError("No module named 'MetaTrader5'")

    monkeypatch.setattr(mt5_collector, "_mt5", missing_pkg)
    assert mt5_collector.main(["--config", str(config_path), "--db", str(db_path), "--now", now_iso]) != 0
    assert "pip install MetaTrader5" in capsys.readouterr().out

    init_fail = FakeMT5(init_ok=False, error=(-10005, "IPC timeout"))
    monkeypatch.setattr(mt5_collector, "_mt5", lambda: init_fail)
    assert mt5_collector.main(["--config", str(config_path), "--db", str(db_path), "--now", now_iso]) != 0
    assert "IPC timeout" in capsys.readouterr().out

    all_failed = FakeMT5(
        specs={"EURUSD": full_symbol_info("EURUSD")},
        ticks={"EURUSD": SimpleNamespace(time=server_epoch(now_iso, 2))},
        rates={("EURUSD", FakeMT5.TIMEFRAME_H1): []},
        error=(-6, "Disconnected"),
    )
    monkeypatch.setattr(mt5_collector, "_mt5", lambda: all_failed)
    monkeypatch.setattr(mt5_collector.time, "sleep", lambda _: None)
    assert mt5_collector.main(["--config", str(config_path), "--db", str(db_path), "--now", now_iso]) != 0
    assert all_failed.shutdown_called == 1


def test_shutdown_called_even_when_collection_raises(tmp_path, monkeypatch):
    config_path = write_config(tmp_path, make_config(symbol_map={"EUR-USD": "EURUSD"}, intervals=["1h"]))
    db_path = tmp_path / "crash.db"
    now_iso = "2026-01-12T10:00:00+00:00"
    exploding = FakeMT5(
        specs={"EURUSD": full_symbol_info("EURUSD")},
        ticks={"EURUSD": SimpleNamespace(time=server_epoch(now_iso, 2))},
        rates_exc=RuntimeError("terminal crashed"),
    )
    monkeypatch.setattr(mt5_collector, "_mt5", lambda: exploding)

    with pytest.raises(RuntimeError, match="terminal crashed"):
        mt5_collector.main(["--config", str(config_path), "--db", str(db_path), "--now", now_iso])

    assert exploding.shutdown_called == 1
