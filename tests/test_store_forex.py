from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
import sqlite3

import pytest

from andy_trader.registry import initialize_demotions, initialize_registry
from andy_trader.store import (
    Candle,
    Prediction,
    close_price_at,
    connect,
    initialize_database,
    quote_at,
    record_observations,
    record_prediction,
    settle_due_predictions,
    settlement_fallback_grace,
    settlement_grace_elapsed,
)


CRYPTO_CANDLE = Candle(
    "BTC-USD", "kraken", "1h", "2026-09-04T00:00:00+00:00",
    100.0, 110.0, 95.0, 105.0, 12.5,
)
LEGACY_HASH = "0fa41a87d1169ab50f07b2a75d7ddfb3394ecf71d2b3d3fc64924b1a1b5d8149"
QUOTE_FIELDS = {
    "bid_open": 1.1000, "bid_high": 1.1010, "bid_low": 1.0990, "bid_close": 1.1004,
    "ask_open": 1.1002, "ask_high": 1.1012, "ask_low": 1.0992, "ask_close": 1.1006,
    "spread_bps": 1.82,
}
FRIDAY_RESOLUTION = datetime(2026, 12, 18, 21, 55, tzinfo=UTC)
SUNDAY_REOPENED = datetime(2026, 12, 20, 22, 5, tzinfo=UTC)


def test_legacy_observations_upgrade_without_changing_hash_or_row(tmp_path):
    with closing(sqlite3.connect(tmp_path / "legacy.db")) as connection:
        connection.row_factory = sqlite3.Row
        connection.executescript("""
            CREATE TABLE crypto_observations (
                content_hash TEXT PRIMARY KEY,
                instrument TEXT NOT NULL,
                venue TEXT NOT NULL,
                interval TEXT NOT NULL,
                open_time TEXT NOT NULL,
                open REAL,
                high REAL,
                low REAL,
                close REAL,
                volume REAL,
                degraded INTEGER NOT NULL DEFAULT 0,
                degraded_reason TEXT,
                first_seen_at TEXT NOT NULL,
                last_seen_at TEXT NOT NULL,
                times_seen INTEGER NOT NULL DEFAULT 1
            );
        """)
        captured_at = "2026-09-04T01:00:00+00:00"
        connection.execute(
            "INSERT INTO crypto_observations VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (LEGACY_HASH, "BTC-USD", "kraken", "1h", "2026-09-04T00:00:00+00:00",
             100.0, 110.0, 95.0, 105.0, 12.5, 0, None, captured_at, captured_at, 1),
        )
        connection.commit()
        old_row = dict(connection.execute("SELECT * FROM crypto_observations").fetchone())

        initialize_database(connection)
        initialize_database(connection)

        rows = connection.execute("SELECT * FROM crypto_observations").fetchall()
        assert [dict(row) for row in rows] == [old_row | dict.fromkeys(QUOTE_FIELDS)]
        assert record_observations(connection, [CRYPTO_CANDLE], observed_at=captured_at) == (0, 1)
        assert connection.execute("SELECT times_seen FROM crypto_observations").fetchone()[0] == 2


def test_hash_keeps_legacy_digest_and_distinguishes_bid_from_ask():
    assert CRYPTO_CANDLE.content_hash() == LEGACY_HASH
    bid_hash = replace(CRYPTO_CANDLE, bid_close=105.0).content_hash()
    ask_hash = replace(CRYPTO_CANDLE, ask_close=105.0).content_hash()
    assert len({LEGACY_HASH, bid_hash, ask_hash}) == 3


def test_quote_at_matches_close_moments_and_filters_by_venue(tmp_path):
    fx = replace(CRYPTO_CANDLE, instrument="EUR-USD", venue="paper-fx", close=1.1004, **QUOTE_FIELDS)
    next_bar = replace(
        fx, open_time="2026-09-04T01:00:00+00:00", close=1.1007, bid_close=1.1007, ask_close=None,
    )
    later_quote = replace(next_bar, venue="paper-alt", bid_close=1.1007, ask_close=1.1009)
    at = "2026-09-04T01:00:00+00:00"
    with closing(connect(tmp_path / "quotes.db")) as connection:
        record_observations(
            connection, [CRYPTO_CANDLE, fx, next_bar, later_quote],
            observed_at="2026-09-04T03:00:00+00:00",
        )

        stored = connection.execute(
            "SELECT * FROM crypto_observations WHERE content_hash = ?", (fx.content_hash(),),
        ).fetchone()
        assert {field: stored[field] for field in QUOTE_FIELDS} == QUOTE_FIELDS
        close, _ = close_price_at(connection, "EUR-USD", at)
        assert close == fx.close
        assert quote_at(connection, "EUR-USD", None, "1h", at) == pytest.approx((1.1004, 1.1006, 1.1005))
        assert quote_at(connection, "EUR-USD", "paper-alt", "1h", datetime.fromisoformat(at)) == pytest.approx(
            (1.1007, 1.1009, 1.1008)
        )
        assert quote_at(connection, "BTC-USD", None, "1h", at) is None
        assert quote_at(connection, "EUR-USD", "paper-fx", "1h", "2026-09-04T01:30:00+00:00") is None


@pytest.mark.parametrize("interval", ["1m", "1h", "1d"])
def test_24x7_grace_matches_wall_clock_at_boundary(interval):
    deadline = FRIDAY_RESOLUTION + settlement_fallback_grace(interval)
    for step in (-1, 0, 1):
        now = deadline + timedelta(microseconds=step)
        assert settlement_grace_elapsed("24x7", FRIDAY_RESOLUTION, now, interval) == (now > deadline)


def test_fx_grace_pauses_over_the_weekend():
    assert not settlement_grace_elapsed("fx_ny_close", FRIDAY_RESOLUTION, SUNDAY_REOPENED, "1h")
    assert not settlement_grace_elapsed("24x7", FRIDAY_RESOLUTION, SUNDAY_REOPENED, "1h")

    # A 1m bar has a 500-minute grace; the 1h grace is 200 hours.
    assert not settlement_grace_elapsed("fx_ny_close", FRIDAY_RESOLUTION, SUNDAY_REOPENED, "1m")
    assert settlement_grace_elapsed("24x7", FRIDAY_RESOLUTION, SUNDAY_REOPENED, "1m")

    after_wall_grace = FRIDAY_RESOLUTION + timedelta(hours=201)
    assert settlement_grace_elapsed("24x7", FRIDAY_RESOLUTION, after_wall_grace, "1h")
    assert not settlement_grace_elapsed("fx_ny_close", FRIDAY_RESOLUTION, after_wall_grace, "1h")


def test_settlement_uses_registered_calendar_and_defaults_unknown_instruments(tmp_path):
    resolves = FRIDAY_RESOLUTION.isoformat()
    created = FRIDAY_RESOLUTION - timedelta(hours=1)
    with closing(connect(tmp_path / "settlement.db")) as connection:
        for instrument in ("EUR-USD", "XAU-USD", "BTC-USD", "UNLISTED-USD"):
            candle = replace(CRYPTO_CANDLE, instrument=instrument, open_time=created.isoformat())
            record_observations(
                connection, [candle], observed_at=(FRIDAY_RESOLUTION - timedelta(minutes=1)).isoformat(),
            )
            record_prediction(connection, Prediction(
                "paper-model", instrument, "1h", 0.6, 100.0, created.isoformat(), resolves, mode="paper",
            ))

        after_wall_grace = FRIDAY_RESOLUTION + timedelta(hours=202)
        assert settle_due_predictions(connection, now_iso=after_wall_grace.isoformat()) == {
            "due": 4, "settled": 2, "unresolvable": 2,
        }
        settled = connection.execute(
            "SELECT instrument FROM crypto_predictions WHERE settled_at IS NOT NULL",
        )
        assert {row[0] for row in settled} == {"BTC-USD", "UNLISTED-USD"}

        after_open_grace = FRIDAY_RESOLUTION + timedelta(days=18)  # past Christmas and New Year
        assert settle_due_predictions(connection, now_iso=after_open_grace.isoformat()) == {
            "due": 2, "settled": 2, "unresolvable": 0,
        }


def test_legacy_registry_and_demotions_gain_track_defaults(tmp_path):
    with closing(sqlite3.connect(tmp_path / "registry.db")) as connection:
        connection.executescript("""
            CREATE TABLE model_registry (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                model_id TEXT NOT NULL UNIQUE,
                trained_at TEXT NOT NULL,
                instrument TEXT NOT NULL,
                interval TEXT NOT NULL,
                horizon TEXT NOT NULL,
                train_start_time TEXT NOT NULL,
                train_end_time TEXT NOT NULL,
                train_bars INTEGER NOT NULL,
                holdout_start_time TEXT NOT NULL,
                holdout_end_time TEXT NOT NULL,
                holdout_bars INTEGER NOT NULL,
                hyperparameters_json TEXT NOT NULL,
                holdout_brier REAL NOT NULL,
                holdout_brier_reference REAL NOT NULL,
                holdout_brier_skill REAL NOT NULL,
                base_rate_brier_skill REAL NOT NULL,
                promoted INTEGER NOT NULL DEFAULT 0,
                promotion_reason TEXT NOT NULL,
                weights_path TEXT
            );
            CREATE TABLE model_demotions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                model_id TEXT NOT NULL,
                instrument TEXT NOT NULL,
                horizon TEXT NOT NULL,
                interval TEXT NOT NULL,
                demoted_at TEXT NOT NULL,
                live_skill REAL NOT NULL,
                live_call_count INTEGER NOT NULL,
                base_rate_live_skill REAL NOT NULL,
                reason TEXT NOT NULL
            );
            INSERT INTO model_registry VALUES (
                1, 'old-model', '2026-09-04T00:00:00+00:00', 'BTC-USD', '1h', '1h',
                '2026-09-01T00:00:00+00:00', '2026-09-02T00:00:00+00:00', 24,
                '2026-09-02T00:00:00+00:00', '2026-09-03T00:00:00+00:00', 24,
                '{}', 0.2, 0.25, 0.2, 0.0, 1, 'passed', NULL
            );
            INSERT INTO model_demotions VALUES (
                1, 'old-model', 'BTC-USD', '1h', '1h', '2026-09-05T00:00:00+00:00',
                -0.3, 30, 0.0, 'below baseline'
            );
        """)

        for _ in range(2):
            initialize_registry(connection)
            initialize_demotions(connection)

        assert connection.execute("""
            SELECT model_id, holdout_brier, track, metric_name, holdout_metric, baseline_metric
            FROM model_registry
        """).fetchall() == [("old-model", 0.2, "direction", "brier_skill", None, None)]
        assert connection.execute("""
            SELECT model_id, live_skill, track, metric_name, holdout_metric, baseline_metric
            FROM model_demotions
        """).fetchall() == [("old-model", -0.3, "direction", "brier_skill", None, None)]
        assert connection.execute("SELECT * FROM continuous_predictions").fetchall() == []
