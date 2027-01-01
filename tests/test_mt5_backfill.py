from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

import pytest

from andy_trader import mt5_collector
from andy_trader.store import connect
from tests.test_mt5_collector import (
    FakeMT5,
    full_symbol_info,
    make_config,
    server_epoch,
    write_config,
)


class RangeFakeMT5(FakeMT5):
    """Fake MT5 that returns per-year rates and rejects spans over one calendar year."""

    def __init__(
        self,
        *,
        rates_by_year: dict[tuple[str, int, int], object] | None = None,
        **kwargs,
    ):
        super().__init__(**kwargs)
        self._rates_by_year = rates_by_year if rates_by_year is not None else {}

    def copy_rates_range(self, symbol: str, timeframe: int, start: datetime, end: datetime):
        self.calls.append(("copy_rates_range", (symbol, timeframe, start, end)))
        if self._rates_exc is not None:
            raise self._rates_exc
        if start.tzinfo is not UTC or end.tzinfo is not UTC:
            self._error = (-2, "Terminal: Invalid params")
            return None
        if start.year != end.year or (end - start) > timedelta(days=366):
            self._error = (-2, "Terminal: Invalid params")
            return None
        return self._rates_by_year.get((symbol, timeframe, start.year), [])


def _first_monday(year: int) -> str:
    day = date(year, 1, 1)
    day += timedelta(days=(7 - day.weekday()) % 7)
    return f"{day.isoformat()}T00:00:00+00:00"


def _bar(utc_iso: str, close: float = 1.10, spread: int = 10, offset_hours: float = 2) -> dict[str, object]:
    return {
        "time": server_epoch(utc_iso, offset_hours),
        "open": close - 0.01,
        "high": close + 0.01,
        "low": close - 0.02,
        "close": close,
        "tick_volume": 100,
        "spread": spread,
        "real_volume": 0,
    }


def test_year_chunks_splits_calendar_years_through_end():
    chunks = mt5_collector.year_chunks(2023, datetime(2026, 3, 10))
    assert chunks == [
        (datetime(2023, 1, 1, tzinfo=UTC), datetime(2023, 12, 31, 23, 59, 59, tzinfo=UTC)),
        (datetime(2024, 1, 1, tzinfo=UTC), datetime(2024, 12, 31, 23, 59, 59, tzinfo=UTC)),
        (datetime(2025, 1, 1, tzinfo=UTC), datetime(2025, 12, 31, 23, 59, 59, tzinfo=UTC)),
        (datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 3, 10, tzinfo=UTC)),
    ]
    assert all(start.tzinfo is UTC and end.tzinfo is UTC for start, end in chunks)

    single = mt5_collector.year_chunks(2026, datetime(2026, 3, 10, 14, 30))
    assert single == [(datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 3, 10, 14, 30, tzinfo=UTC))]

    with pytest.raises(ValueError, match="start_year"):
        mt5_collector.year_chunks(2027, datetime(2026, 3, 10))


def test_backfill_chunks_are_at_most_one_year_and_sleeps_between_requests(tmp_path):
    config = make_config(symbol_map={"EUR-USD": "EURUSD"}, intervals=["1d"])
    now = datetime(2026, 3, 10, 12, 0, tzinfo=UTC)
    rates_by_year = {
        ("EURUSD", FakeMT5.TIMEFRAME_D1, 2023): [_bar("2023-01-03T00:00:00+00:00")],
        ("EURUSD", FakeMT5.TIMEFRAME_D1, 2024): [_bar("2024-02-29T00:00:00+00:00")],
        ("EURUSD", FakeMT5.TIMEFRAME_D1, 2025): [_bar("2025-01-02T00:00:00+00:00")],
        ("EURUSD", FakeMT5.TIMEFRAME_D1, 2026): [_bar("2026-03-09T00:00:00+00:00", offset_hours=3)],
    }
    fake = RangeFakeMT5(
        specs={"EURUSD": full_symbol_info("EURUSD")},
        rates_by_year=rates_by_year,
    )
    sleeps: list[float] = []

    with closing(connect(tmp_path / "yearly.db")) as connection:
        summary = mt5_collector.backfill(
            connection,
            fake,
            config,
            now,
            start_year=2023,
            intervals=["1d"],
            sleeper=sleeps.append,
        )

    assert summary == [
        {
            "instrument": "EUR-USD",
            "interval": "1d",
            "year_range": "2023-2026",
            "recorded": 4,
            "skipped_closed": 0,
            "failed": 0,
            "first_bar_date": "2023-01-03",
        }
    ]
    assert sleeps == [0.2, 0.2, 0.2]
    range_calls = [args for name, args in fake.calls if name == "copy_rates_range"]
    assert len(range_calls) == 4
    for _, _, start, end in range_calls:
        assert start.year == end.year
        assert (end - start) <= timedelta(days=366)
    assert [(start, end) for _, _, start, end in range_calls] == [
        (datetime(2023, 1, 1, tzinfo=UTC), datetime(2023, 12, 31, 23, 59, 59, tzinfo=UTC)),
        (datetime(2024, 1, 1, tzinfo=UTC), datetime(2024, 12, 31, 23, 59, 59, tzinfo=UTC)),
        (datetime(2025, 1, 1, tzinfo=UTC), datetime(2025, 12, 31, 23, 59, 59, tzinfo=UTC)),
        (datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 3, 10, 15, tzinfo=UTC)),
    ]


def test_backfill_skips_pre_history_records_gap_and_is_idempotent(tmp_path):
    config = make_config(symbol_map={"EUR-USD": "EURUSD"}, intervals=["1d"])
    now1 = datetime(2022, 6, 15, 12, 0, tzinfo=UTC)
    now2 = datetime(2022, 6, 16, 12, 0, tzinfo=UTC)
    rates_by_year = {
        ("EURUSD", FakeMT5.TIMEFRAME_D1, 2018): None,
        ("EURUSD", FakeMT5.TIMEFRAME_D1, 2019): [],
        ("EURUSD", FakeMT5.TIMEFRAME_D1, 2020): [_bar("2020-01-06T00:00:00+00:00", 1.11)],
        ("EURUSD", FakeMT5.TIMEFRAME_D1, 2021): None,
        ("EURUSD", FakeMT5.TIMEFRAME_D1, 2022): [_bar("2022-01-04T00:00:00+00:00", 1.13)],
    }
    fake = RangeFakeMT5(
        specs={"EURUSD": full_symbol_info("EURUSD")},
        rates_by_year=rates_by_year,
        error=(-6, "Missing history"),
    )

    db_path = tmp_path / "gap.db"
    with closing(connect(db_path)) as connection:
        summary1 = mt5_collector.backfill(
            connection,
            fake,
            config,
            now1,
            start_year=2018,
            intervals=["1d"],
            sleeper=lambda _: None,
        )
        rows_after_first = connection.execute(
            "SELECT * FROM crypto_observations ORDER BY open_time"
        ).fetchall()

        summary2 = mt5_collector.backfill(
            connection,
            fake,
            config,
            now2,
            start_year=2018,
            intervals=["1d"],
            sleeper=lambda _: None,
        )
        rows_after_second = connection.execute(
            "SELECT * FROM crypto_observations ORDER BY open_time"
        ).fetchall()
        spec_rows = connection.execute("SELECT * FROM mt5_symbol_specs").fetchall()

    assert summary1 == [
        {
            "instrument": "EUR-USD",
            "interval": "1d",
            "year_range": "2018-2022",
            "recorded": 2,
            "skipped_closed": 0,
            "failed": 1,
            "first_bar_date": "2020-01-06",
        }
    ]
    assert summary2 == summary1
    assert len(rows_after_first) == 3
    assert len(rows_after_second) == 3
    assert len(spec_rows) == 1

    ok_rows = [row for row in rows_after_second if row["degraded"] == 0]
    gap_rows = [row for row in rows_after_second if row["degraded"] == 1]
    assert len(ok_rows) == 2
    assert len(gap_rows) == 1
    assert gap_rows[0]["close"] is None
    assert "Missing history" in gap_rows[0]["degraded_reason"]
    assert all(row["times_seen"] == 2 for row in rows_after_second)


def test_backfill_skips_closed_market_bars_like_collect(tmp_path):
    config = make_config(symbol_map={"EUR-USD": "EURUSD"}, intervals=["1h", "1d"])
    now = datetime(2026, 1, 13, 12, 0, tzinfo=UTC)
    rates_by_year = {
        ("EURUSD", FakeMT5.TIMEFRAME_H1, 2026): [
            _bar("2026-01-09T21:00:00+00:00"),  # open
            _bar("2026-01-09T21:30:00+00:00"),  # straddles Friday 22:00 close -> skip
            _bar("2026-01-10T12:00:00+00:00"),  # Saturday -> skip
            _bar("2026-01-11T22:00:00+00:00"),  # Sunday open
        ],
        ("EURUSD", FakeMT5.TIMEFRAME_D1, 2026): [
            _bar("2026-01-09T22:00:00+00:00"),  # Saturday 00:00 server -> skip
            _bar("2026-01-11T22:00:00+00:00"),  # Monday 00:00 server -> keep
        ],
    }
    fake = RangeFakeMT5(
        specs={"EURUSD": full_symbol_info("EURUSD")},
        rates_by_year=rates_by_year,
    )

    with closing(connect(tmp_path / "closed.db")) as connection:
        summary = mt5_collector.backfill(
            connection,
            fake,
            config,
            now,
            start_year=2026,
            intervals=["1h", "1d"],
            sleeper=lambda _: None,
        )
        rows = connection.execute(
            "SELECT interval, open_time FROM crypto_observations ORDER BY interval, open_time"
        ).fetchall()

    assert summary == [
        {
            "instrument": "EUR-USD",
            "interval": "1h",
            "year_range": "2026-2026",
            "recorded": 2,
            "skipped_closed": 2,
            "failed": 0,
            "first_bar_date": "2026-01-09",
        },
        {
            "instrument": "EUR-USD",
            "interval": "1d",
            "year_range": "2026-2026",
            "recorded": 1,
            "skipped_closed": 1,
            "failed": 0,
            "first_bar_date": "2026-01-11",
        },
    ]
    assert [(row["interval"], row["open_time"]) for row in rows] == [
        ("1d", "2026-01-11T22:00:00+00:00"),
        ("1h", "2026-01-09T21:00:00+00:00"),
        ("1h", "2026-01-11T22:00:00+00:00"),
    ]


@pytest.mark.parametrize("mode", ["collect", "backfill"])
@pytest.mark.parametrize(
    ("interval", "timeframe", "duration"),
    [
        ("1h", FakeMT5.TIMEFRAME_H1, timedelta(hours=1)),
        ("1d", FakeMT5.TIMEFRAME_D1, timedelta(days=1)),
    ],
)
def test_stores_bar_only_after_it_finishes(tmp_path, mode, interval, timeframe, duration):
    bar_start = datetime(2026, 1, 13, 22, tzinfo=UTC)
    config = make_config(symbol_map={"EUR-USD": "EURUSD"}, intervals=[interval])
    fake = FakeMT5(rates={("EURUSD", timeframe): [_bar(bar_start.isoformat())]})
    if mode == "backfill":
        run = mt5_collector.backfill
        options = {"start_year": 2026, "intervals": [interval]}
    else:
        run = mt5_collector.collect
        options = {}

    bar_end = bar_start + duration
    with closing(connect(tmp_path / "forming.db")) as connection:
        forming, = run(connection, fake, config, bar_end - timedelta(seconds=1), **options)
        assert forming["recorded"] == forming["skipped_closed"] == forming["failed"] == 0
        assert connection.execute("SELECT open_time FROM crypto_observations").fetchall() == []

        finished, = run(connection, fake, config, bar_end, **options)
        rows = connection.execute("SELECT open_time FROM crypto_observations").fetchall()

    assert finished["recorded"] == 1
    assert finished["skipped_closed"] == finished["failed"] == 0
    assert [row["open_time"] for row in rows] == [bar_start.isoformat()]


def test_backfill_rejects_unconfigured_intervals(tmp_path):
    config = make_config(symbol_map={"EUR-USD": "EURUSD"}, intervals=["1d"])
    fake = RangeFakeMT5(specs={"EURUSD": full_symbol_info("EURUSD")})
    now = datetime(2026, 1, 12, 12, 0, tzinfo=UTC)

    with closing(connect(tmp_path / "bad_interval.db")) as connection:
        with pytest.raises(ValueError, match="1h"):
            mt5_collector.backfill(
                connection,
                fake,
                config,
                now,
                start_year=2025,
                intervals=["1h"],
                sleeper=lambda _: None,
            )


def test_cli_backfill_year_validation_and_run(tmp_path, monkeypatch, capsys, mt5_processes):
    now = datetime(2026, 1, 12, 12, 0, tzinfo=UTC)
    config = make_config(symbol_map={"EUR-USD": "EURUSD"}, intervals=["1d"])
    config_path = write_config(tmp_path, config)
    db_path = tmp_path / "cli_backfill.db"

    for bad_year in ("1800", "3000", "abc", "2005.5"):
        code = mt5_collector.main(
            [
                "--config",
                str(config_path),
                "--db",
                str(db_path),
                "--now",
                now.isoformat(),
                "--backfill-from",
                bad_year,
            ]
        )
        assert code != 0
        assert "backfill-from" in capsys.readouterr().out.lower()

    assert (
        mt5_collector.main(
            [
                "--config",
                str(config_path),
                "--db",
                str(db_path),
                "--now",
                now.isoformat(),
                "--backfill-from",
                "2025",
                "--backfill-intervals",
                "1h",
            ]
        )
        != 0
    )
    assert "backfill-intervals" in capsys.readouterr().out.lower()

    fake = RangeFakeMT5(
        specs={"EURUSD": full_symbol_info("EURUSD")},
        ticks={"EURUSD": SimpleNamespace(time=server_epoch(now.isoformat(), 2))},
        rates_by_year={
            ("EURUSD", FakeMT5.TIMEFRAME_D1, year): [_bar(_first_monday(year))]
            for year in range(2005, 2027)
        },
    )
    monkeypatch.setattr(mt5_collector, "_mt5", lambda: fake)
    monkeypatch.setattr(mt5_collector.time, "sleep", lambda _: None)

    code = mt5_collector.main(
        [
            "--config",
            str(config_path),
            "--db",
            str(db_path),
            "--now",
            now.isoformat(),
            "--backfill-from",
            "2005",
        ]
    )
    out = capsys.readouterr().out
    assert code == 0
    assert "mt5_demo EUR-USD 1d (2005-2026):" in out
    assert "first bar 2005-01-03" in out


def test_cli_backfill_non_demo_stops_before_reading(tmp_path, monkeypatch, capsys, mt5_processes):
    now = datetime(2026, 1, 12, 12, 0, tzinfo=UTC)
    config = make_config(symbol_map={"EUR-USD": "EURUSD"}, intervals=["1d"])
    config_path = write_config(tmp_path, config)
    db_path = tmp_path / "non_demo.db"

    real_account = SimpleNamespace(
        login=999,
        server="Live-Server",
        trade_mode=FakeMT5.ACCOUNT_TRADE_MODE_REAL,
    )
    fake = RangeFakeMT5(
        account=real_account,
        specs={"EURUSD": full_symbol_info("EURUSD")},
        ticks={"EURUSD": SimpleNamespace(time=server_epoch(now.isoformat(), 2))},
        rates_by_year={
            ("EURUSD", FakeMT5.TIMEFRAME_D1, 2025): [_bar("2025-01-02T00:00:00+00:00")],
        },
    )
    monkeypatch.setattr(mt5_collector, "_mt5", lambda: fake)

    code = mt5_collector.main(
        [
            "--config",
            str(config_path),
            "--db",
            str(db_path),
            "--now",
            now.isoformat(),
            "--backfill-from",
            "2025",
        ]
    )
    assert code != 0
    assert "only demo accounts are allowed" in capsys.readouterr().out.lower()
    assert [name for name, _ in fake.calls] == ["initialize", "account_info", "shutdown"]
    assert not db_path.exists()
