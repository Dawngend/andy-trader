import sqlite3
from contextlib import closing
from datetime import UTC, date, datetime, time, timedelta, timezone
from math import sqrt
from statistics import fmean, pstdev

import pytest

from andy_trader import fx_forward, fx_strategies
from andy_trader.instruments import list_instruments
from andy_trader.store import Candle, connect, record_observations

FRIDAY = date(2024, 1, 5)
MONDAY = FRIDAY + timedelta(days=3)
TUESDAY = MONDAY + timedelta(days=1)
LABELS = {label for family in fx_strategies.STRATEGIES for label, _ in fx_strategies.expand(family)}
TREND = "trend_ma(fast=5, slow=20)"
MOMENTUM = "momentum(lookback=20)"


@pytest.fixture
def connection(tmp_path):
    with closing(connect(tmp_path / "forward.db")) as db:
        yield db


def at_close(day):
    return datetime.combine(day, time(17), UTC)


def record_closes(connection, instrument, start, closes):
    candles = [
        Candle(instrument, "ecb", "1d", f"{start + timedelta(days=i)}T00:00:00+00:00",
               None, None, None, close, None)
        for i, close in enumerate(closes)
    ]
    seen_at = at_close(start + timedelta(days=len(closes) - 1)).isoformat()
    record_observations(connection, candles, observed_at=seen_at)


def test_log_all_labels_per_instrument_and_ignore_duplicates(connection):
    end = FRIDAY + timedelta(days=20)
    now = at_close(end)
    series = {"EUR-USD": list(range(100, 121)), "GBP-USD": list(range(120, 99, -1))}
    for instrument, closes in series.items():
        record_closes(connection, instrument, FRIDAY, closes)

    assert fx_forward.log_signals(connection, series, now) == (2 * len(LABELS), 0)
    rows = {(row["instrument"], row["label"]): dict(row)
            for row in connection.execute("SELECT * FROM fx_signals")}
    assert rows.keys() == {(instrument, label) for instrument in series for label in LABELS}
    for (instrument, _), row in rows.items():
        assert row["close_date"] == end.isoformat()
        assert row["reference_close"] == series[instrument][-1]
        assert row["created_at"] == now.isoformat()
        assert row["outcome_date"] is None
    for instrument, closes in series.items():
        assert rows[instrument, TREND]["position"] == fx_strategies.trend_ma(closes, 5, 20)[-1]
        assert rows[instrument, MOMENTUM]["position"] == fx_strategies.momentum(closes, 20)[-1]

    assert fx_forward.log_signals(connection, series, now + timedelta(hours=1)) == (0, 0)
    assert connection.execute("SELECT COUNT(*) FROM fx_signals").fetchone()[0] == len(rows)


def test_later_close_changes_only_the_new_signal(connection):
    instrument = "EUR-USD"
    closes = list(range(100, 121))
    day = FRIDAY + timedelta(days=20)
    record_closes(connection, instrument, FRIDAY, closes)
    fx_forward.log_signals(connection, [instrument], at_close(day))
    before = {row["id"]: dict(row) for row in connection.execute("SELECT * FROM fx_signals")}
    old_momentum = next(row for row in before.values() if row["label"] == MOMENTUM)
    assert old_momentum["position"] == fx_strategies.momentum(closes, 20)[-1] == 1

    next_day = day + timedelta(days=1)
    record_closes(connection, instrument, next_day, [90])
    assert fx_forward.log_signals(connection, [instrument], at_close(next_day)) == (len(LABELS), 0)
    after = {row["id"]: dict(row) for row in connection.execute("SELECT * FROM fx_signals")}
    assert {key: after[key] for key in before} == before
    assert {after[key]["close_date"] for key in after.keys() - before.keys()} == {next_day.isoformat()}
    new_momentum = next(after[key] for key in after.keys() - before.keys()
                        if after[key]["label"] == MOMENTUM)
    assert new_momentum["position"] == fx_strategies.momentum([*closes, 90], 20)[-1] == -1


def test_skip_future_last_close_by_utc_date(connection):
    record_closes(connection, "EUR-USD", FRIDAY, [100])
    record_closes(connection, "EUR-USD", MONDAY, [110])
    record_closes(connection, "GBP-USD", FRIDAY, [120])
    now = datetime.combine(MONDAY, time(0, 30), timezone(timedelta(hours=1)))

    assert fx_forward.log_signals(connection, ["EUR-USD", "GBP-USD"], now) == (len(LABELS), len(LABELS))
    assert [tuple(row) for row in connection.execute(
        "SELECT DISTINCT instrument, close_date, created_at FROM fx_signals"
    )] == [("GBP-USD", FRIDAY.isoformat(), now.astimezone(UTC).isoformat())]


def test_settle_frozen_positions_at_first_close_across_weekend(connection, monkeypatch):
    for instrument in ("EUR-USD", "GBP-USD"):
        record_closes(connection, instrument, FRIDAY, [100])
    fx_forward.log_signals(connection, ["EUR-USD", "GBP-USD"], at_close(FRIDAY))
    assert fx_forward.settle_signals(connection, at_close(FRIDAY)) == 0

    record_closes(connection, "EUR-USD", MONDAY, [110, 125])
    monkeypatch.setattr(fx_strategies, "STRATEGIES", {})
    assert fx_forward.settle_signals(connection, at_close(TUESDAY)) == len(LABELS)
    rows = {row["label"]: row for row in connection.execute(
        "SELECT * FROM fx_signals WHERE instrument = 'EUR-USD'"
    )}
    for label, position, expected in (("buy_and_hold()", 1, 0.10),
                                      ("seeded_random(seed=1)", -1, -0.10),
                                      ("always_flat()", 0, 0.0)):
        row = rows[label]
        assert row["position"] == position
        assert row["reference_close"] == 100
        assert row["outcome_date"] == MONDAY.isoformat()
        assert row["outcome_close"] == 110
        assert row["gross_return"] == pytest.approx(expected)
        assert row["settled_at"] == at_close(TUESDAY).isoformat()
    assert [tuple(row) for row in connection.execute(
        "SELECT DISTINCT outcome_date, outcome_close, gross_return, settled_at "
        "FROM fx_signals WHERE instrument = 'GBP-USD'"
    )] == [(None, None, None, None)]

    later = TUESDAY + timedelta(days=1)
    record_observations(connection, [
        Candle("EUR-USD", "ecb", "1d", f"{MONDAY}T00:00:00+00:00", None, None, None, 112, None),
    ], observed_at=at_close(later).isoformat())
    assert fx_forward.settle_signals(connection, at_close(later)) == 0
    assert {row["label"]: row for row in connection.execute(
        "SELECT * FROM fx_signals WHERE instrument = 'EUR-USD'"
    )} == rows


def test_scoreboard_compounds_costed_returns_and_ranks_defined_sharpe(connection, capsys):
    assert fx_forward.forward_scoreboard(connection, round_trip_cost_bps=100, min_days=3) == []
    cases = {
        "flip": [(TUESDAY, -1, 0.03), (FRIDAY, 1, 0.10), (MONDAY, -1, -0.02)],
        "loss": [(FRIDAY, -1, -0.10), (MONDAY, -1, -0.20), (TUESDAY, -1, 0.0)],
        "short_history": [(FRIDAY, 1, 0.10), (MONDAY, 1, -0.10)],
        "flat": [(day, 0, 0.0) for day in (FRIDAY, MONDAY, TUESDAY)],
    }
    connection.executemany(
        """
        INSERT INTO fx_signals (instrument, label, close_date, position, reference_close, created_at,
                                gross_return, outcome_date, outcome_close, settled_at)
        VALUES ('EUR-USD', ?, ?, ?, 100, ?, ?, ?, ?, ?)
        """,
        ((label, day.isoformat(), position, at_close(day).isoformat(), gross,
          (day + timedelta(days=1)).isoformat(), 100 * (1 + gross * position),
          at_close(day + timedelta(days=1)).isoformat())
         for label, signals in cases.items() for day, position, gross in signals),
    )
    connection.execute(
        """
        INSERT INTO fx_signals (instrument, label, close_date, position, reference_close, created_at)
        VALUES ('EUR-USD', 'flip', '2024-01-10', 1, 100, '2024-01-10T17:00:00+00:00')
        """
    )
    rows = fx_forward.forward_scoreboard(connection, round_trip_cost_bps=100, min_days=3)
    assert [row["label"] for row in rows[:2]] == ["flip", "loss"]
    scores = {row["label"]: row for row in rows}
    net = [0.10 - 0.005, -0.02 - 0.01, 0.03]
    assert scores["flip"] == {
        "instrument": "EUR-USD", "label": "flip", "days": 3, "enough_days": True,
        "net_return": pytest.approx((1 + net[0]) * (1 + net[1]) * (1 + net[2]) - 1),
        "sharpe": pytest.approx(fmean(net) / pstdev(net) * sqrt(252)),
    }
    assert scores["short_history"]["days"] == 2
    assert scores["short_history"]["enough_days"] is False
    assert scores["short_history"]["sharpe"] is None
    assert scores["flat"]["enough_days"] is True
    assert scores["flat"]["net_return"] == 0
    assert scores["flat"]["sharpe"] is None

    fx_forward.print_scoreboard(rows, top=2)
    best, worst = capsys.readouterr().out.split("Worst by Sharpe")
    assert "flip" in best and "loss" in best and "short_history" not in best
    assert "short_history" in worst and "flat" in worst and "flip" not in worst
    assert "Labels with fewer than min_days settled days: 1" in worst


@pytest.mark.parametrize("explicit_db", [True, False])
def test_cli_collects_then_settles_then_logs(tmp_path, monkeypatch, capsys, explicit_db):
    db = tmp_path / "cli.db"
    monkeypatch.setattr(fx_forward, "default_database_path", lambda: db)
    with closing(connect(db)) as db_connection:
        record_closes(db_connection, "EUR-USD", FRIDAY, [100])
        fx_forward.log_signals(db_connection, ["EUR-USD"], at_close(FRIDAY))

    events = []
    settle_signals = fx_forward.settle_signals
    log_signals = fx_forward.log_signals

    def collect(argv):
        events.append("collect")
        expected = ["--skip-bybit", "--db", str(db)] if explicit_db else ["--skip-bybit"]
        assert argv == expected
        with closing(connect(db)) as db_connection:
            record_closes(db_connection, "EUR-USD", MONDAY, [110])
        return 0

    def settle(db_connection, now):
        events.append("settle")
        return settle_signals(db_connection, now)

    def log(db_connection, instruments, now):
        events.append("log")
        expected = ["EUR-USD", "GBP-USD"] if explicit_db else [i.instrument for i in list_instruments("forex")]
        assert instruments == expected
        return log_signals(db_connection, instruments, now)

    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return at_close(MONDAY).astimezone(tz)

    monkeypatch.setattr(fx_forward.collect_forex, "main", collect)
    monkeypatch.setattr(fx_forward, "settle_signals", settle)
    monkeypatch.setattr(fx_forward, "log_signals", log)
    monkeypatch.setattr(fx_forward, "datetime", Clock)
    argv = ["--collect", "--cost-bps", "0"]
    if explicit_db:
        argv += ["--db", str(db), "--instruments", "EUR-USD, GBP-USD", "--min-days", "1"]
    assert fx_forward.main(argv) == 0
    assert events == ["collect", "settle", "log"]
    output = capsys.readouterr().out
    assert f"{len(LABELS)} logged, 0 skipped, {len(LABELS)} settled" in output
    assert ("Best by Sharpe" in output) == explicit_db
    with closing(connect(db)) as db_connection:
        assert [tuple(row) for row in db_connection.execute(
            "SELECT DISTINCT close_date, outcome_date FROM fx_signals ORDER BY close_date"
        )] == [(FRIDAY.isoformat(), MONDAY.isoformat()), (MONDAY.isoformat(), None)]


def test_signal_key_is_unique_in_database(connection):
    record_closes(connection, "EUR-USD", FRIDAY, [100])
    fx_forward.log_signals(connection, ["EUR-USD"], at_close(FRIDAY))
    with pytest.raises(sqlite3.IntegrityError, match="UNIQUE constraint failed"):
        connection.execute(
            """
            INSERT INTO fx_signals (instrument, label, close_date, position, reference_close, created_at)
            VALUES ('EUR-USD', 'always_flat()', ?, 1, 120, ?)
            """,
            (FRIDAY.isoformat(), at_close(MONDAY).isoformat()),
        )
