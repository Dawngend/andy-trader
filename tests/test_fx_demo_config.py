from contextlib import closing
from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace

import pytest

from andy_trader import (
    fx_book,
    fx_demo_config,
    fx_orders,
    fx_strategies,
    mt5_collector,
    mt5_demo_sender,
)
from andy_trader.store import Candle, connect, record_observations


START = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)


def _add_hourly_spreads(
    connection: sqlite3.Connection,
    instrument: str,
    venue: str,
    spreads: list[float | None],
    *,
    interval: str = "1h",
) -> None:
    candles = []
    for idx, spread in enumerate(spreads):
        open_time = (START + timedelta(hours=idx)).isoformat()
        candles.append(
            Candle(
                instrument=instrument,
                venue=venue,
                interval=interval,
                open_time=open_time,
                open=1.1,
                high=1.1,
                low=1.1,
                close=1.1,
                volume=10.0,
                bid_close=1.1,
                ask_close=1.1 if spread is None else 1.1 + spread * 1e-4,
                spread_bps=spread,
            )
        )
    record_observations(connection, candles, observed_at=START.isoformat())


def _add_daily_close(
    connection: sqlite3.Connection,
    instrument: str,
    venue: str,
    close: float,
    *,
    day_offset: int = 0,
) -> None:
    open_time = (START + timedelta(days=day_offset)).isoformat()
    candle = Candle(
        instrument=instrument,
        venue=venue,
        interval="1d",
        open_time=open_time,
        open=close,
        high=close,
        low=close,
        close=close,
        volume=100.0,
    )
    record_observations(connection, [candle], observed_at=START.isoformat())


def _add_spec(
    connection: sqlite3.Connection,
    venue: str,
    instrument: str,
    symbol: str,
    *,
    point: float = 0.00001,
    swap_mode: int = 1,
    swap_long: float = -0.7,
    swap_short: float = -1.0,
    when: datetime = START,
) -> None:
    mt5_collector.record_spec(
        connection,
        venue,
        instrument,
        {
            "symbol": symbol,
            "digits": 5,
            "point": point,
            "trade_contract_size": 100_000.0,
            "swap_mode": swap_mode,
            "swap_long": swap_long,
            "swap_short": swap_short,
        },
        when,
    )


def _sample_args(mt5_config_path: Path, kill_switch_path: Path) -> SimpleNamespace:
    return SimpleNamespace(
        mt5_config=mt5_config_path,
        venue="mt5_demo",
        account_currency="USD",
        starting_equity=10_000.0,
        stop_out_fraction=0.5,
        max_lots_per_order=1.0,
        max_leverage=20.0,
        max_orders_per_hour=5,
        exposure_cap_units=2.0,
        max_price_drift_bps=10.0,
        expiry_seconds=300.0,
        daily_loss_cap=250.0,
        blackout_before=30.0,
        blackout_after=30.0,
        blackout_min_impact="high",
        magic=202612,
        deviation_points=20,
        reconcile_after_seconds=60.0,
        kill_switch_path=kill_switch_path,
        gate_cost_bps=2.0,
        gate_min_effective_days=20.0,
        gate_recent_days=5.0,
        flat_margin_budget=500.0,
        flat_leverage=10.0,
        shared_leverage=20.0,
        shared_risk_fraction=0.01,
        stop_vol_multiple=2.0,
        target_vol_multiple=3.0,
        lifecycle_min_settled=30,
        lifecycle_alpha=0.05,
        lifecycle_recent_n=10,
    )


def _cli_flags(
    source_db: Path,
    mt5_config: Path,
    out_path: Path,
    kill_switch: Path,
) -> list[str]:
    return [
        "--source-db", str(source_db),
        "--mt5-config", str(mt5_config),
        "--out", str(out_path),
        "--venue", "mt5_demo",
        "--account-currency", "USD",
        "--starting-equity", "10000",
        "--stop-out-fraction", "0.5",
        "--max-lots-per-order", "1.0",
        "--max-leverage", "20",
        "--max-orders-per-hour", "5",
        "--exposure-cap-units", "2",
        "--max-price-drift-bps", "10",
        "--expiry-seconds", "300",
        "--daily-loss-cap", "250",
        "--blackout-before", "30",
        "--blackout-after", "30",
        "--blackout-min-impact", "high",
        "--magic", "202612",
        "--deviation-points", "20",
        "--reconcile-after-seconds", "60",
        "--kill-switch-path", str(kill_switch),
        "--gate-cost-bps", "2.0",
        "--gate-min-effective-days", "20",
        "--gate-recent-days", "5",
        "--flat-margin-budget", "500",
        "--flat-leverage", "10",
        "--shared-leverage", "20",
        "--shared-risk-fraction", "0.01",
        "--stop-vol-multiple", "2.0",
        "--target-vol-multiple", "3.0",
        "--lifecycle-min-settled", "30",
        "--lifecycle-alpha", "0.05",
        "--lifecycle-recent-n", "10",
    ]


def test_measured_half_spread_bps_median_threshold_and_filters(tmp_path):
    with closing(connect(tmp_path / "spreads.db")) as db:
        # 199 valid rows is below the 200-row minimum, even with nulls, zeros, other venues, and 1d rows.
        _add_hourly_spreads(db, "EUR-USD", "mt5_demo", [1.0 + i * 0.01 for i in range(199)])
        _add_hourly_spreads(db, "EUR-USD", "mt5_demo", [None, 0.0, -1.0], interval="1h")
        _add_hourly_spreads(db, "EUR-USD", "other_venue", [5.0] * 250)
        _add_hourly_spreads(db, "EUR-USD", "mt5_demo", [5.0] * 250, interval="1d")
        assert fx_demo_config.measured_half_spread_bps(db, "EUR-USD", "mt5_demo") is None

        # Exact median by hand: 201 values from 1.0 to 3.0 in steps of 0.01 -> median is 2.0 -> half is 1.0.
        spreads = [1.0 + i * 0.01 for i in range(201)]
        _add_hourly_spreads(db, "GBP-USD", "mt5_demo", spreads)
        _add_hourly_spreads(db, "GBP-USD", "mt5_demo", [None, 0.0])
        _add_hourly_spreads(db, "GBP-USD", "other_venue", [99.0] * 250)
        assert fx_demo_config.measured_half_spread_bps(db, "GBP-USD", "mt5_demo") == pytest.approx(1.0)


def test_swap_bps_per_day_points_credit_modes_and_missing(tmp_path):
    with closing(connect(tmp_path / "swaps.db")) as db:
        _add_daily_close(db, "EUR-USD", "mt5_demo", 1.05000, day_offset=0)
        _add_daily_close(db, "EUR-USD", "mt5_demo", 1.10000, day_offset=1)
        _add_spec(db, "mt5_demo", "EUR-USD", "EURUSD", swap_long=-0.5, swap_short=-0.8, when=START)
        _add_spec(
            db, "mt5_demo", "EUR-USD", "EURUSD",
            point=0.00001, swap_mode=1, swap_long=-0.7, swap_short=-1.0,
            when=START + timedelta(hours=1),
        )

        rates = fx_demo_config.swap_bps_per_day(db, "mt5_demo", "EUR-USD")
        assert rates is not None
        assert rates["long"] == pytest.approx(0.7 * 0.00001 / 1.10000 * 10_000)
        assert rates["short"] == pytest.approx(1.0 * 0.00001 / 1.10000 * 10_000)
        assert rates["long"] > 0 and rates["short"] > 0

        # Positive broker swap (credit) produces negative cost.
        _add_daily_close(db, "USD-JPY", "mt5_demo", 150.0)
        _add_spec(
            db, "mt5_demo", "USD-JPY", "USDJPY",
            point=0.001, swap_mode=1, swap_long=0.6, swap_short=-1.2,
        )
        jpy_rates = fx_demo_config.swap_bps_per_day(db, "mt5_demo", "USD-JPY")
        assert jpy_rates is not None
        assert jpy_rates["long"] == pytest.approx(-0.6 * 0.001 / 150.0 * 10_000)
        assert jpy_rates["long"] < 0
        assert jpy_rates["short"] == pytest.approx(1.2 * 0.001 / 150.0 * 10_000)

        # swap_mode other than 1 returns None.
        _add_daily_close(db, "GBP-USD", "mt5_demo", 1.25)
        _add_spec(db, "mt5_demo", "GBP-USD", "GBPUSD", swap_mode=2)
        assert fx_demo_config.swap_bps_per_day(db, "mt5_demo", "GBP-USD") is None

        # Missing spec returns None.
        _add_daily_close(db, "AUD-USD", "mt5_demo", 0.65)
        assert fx_demo_config.swap_bps_per_day(db, "mt5_demo", "AUD-USD") is None

        # Missing 1d close returns None.
        _add_spec(db, "mt5_demo", "NZD-USD", "NZDUSD", swap_mode=1)
        assert fx_demo_config.swap_bps_per_day(db, "mt5_demo", "NZD-USD") is None


def test_quote_rate():
    assert fx_demo_config.quote_rate("EUR-USD", "USD") == 1.0
    assert fx_demo_config.quote_rate("USD-JPY", "USD") == "inverse_close"
    assert fx_demo_config.quote_rate("EUR-GBP", "USD") is None
    assert fx_demo_config.quote_rate("XAU-USD", "USD") == 1.0


def test_build_config_validates_and_excludes_cross_and_bad_swap_mode(tmp_path):
    mt5_config = tmp_path / "mt5.json"
    mt5_config.write_text(
        json.dumps({
            "venue": "mt5_demo",
            "symbol_map": {
                "EUR-USD": "EURUSD",
                "EUR-GBP": "EURGBP",
                "GBP-USD": "GBPUSD",
            },
        }),
        encoding="utf-8",
    )

    with closing(connect(tmp_path / "source.db")) as db:
        for inst in ("EUR-USD", "EUR-GBP", "GBP-USD"):
            _add_hourly_spreads(db, inst, "mt5_demo", [2.0] * 200)
            _add_daily_close(db, inst, "mt5_demo", 1.1)
        _add_spec(db, "mt5_demo", "EUR-USD", "EURUSD", swap_mode=1, swap_long=-0.7, swap_short=-1.0)
        _add_spec(db, "mt5_demo", "EUR-GBP", "EURGBP", swap_mode=1, swap_long=-0.5, swap_short=-0.5)
        _add_spec(db, "mt5_demo", "GBP-USD", "GBPUSD", swap_mode=2, swap_long=-0.5, swap_short=-0.5)

        config = fx_demo_config.build_config(db, _sample_args(mt5_config, tmp_path / "kill.switch"))

    fx_book.validate_config(config, require_gate=True)
    fx_orders.validate_config(config)
    mt5_demo_sender.validate_config(config)

    assert list(config["assumed_half_spread_bps"]) == ["EUR-USD"]
    assert list(config["swap_bps_per_day"]) == ["EUR-USD"]
    assert list(config["quote_to_account_rate"]) == ["EUR-USD"]
    assert config["instruments"] == ["EUR-USD"]
    assert config["lifecycle"] == {"min_settled": 30, "alpha": 0.05, "recent_n": 10}
    assert "EUR-GBP" in config["excluded"]
    assert "USD" in config["excluded"]["EUR-GBP"]
    assert "GBP-USD" in config["excluded"]
    assert "2" in config["excluded"]["GBP-USD"]

    assert [book["id"] for book in config["books"]] == ["flat_x10", "shared_x20"]
    expected_nulls = [label for label, _ in fx_strategies.expand("seeded_random")]
    assert config["gate"]["null_labels"] == expected_nulls


def test_init_execution_database_copies_only_venue_and_enforces_safety_checks(tmp_path, capsys):
    source_path = tmp_path / "source.db"
    target_path = tmp_path / "exec.db"

    with closing(connect(source_path)) as src:
        _add_hourly_spreads(src, "EUR-USD", "mt5_demo", [2.0] * 3)
        _add_daily_close(src, "EUR-USD", "mt5_demo", 1.1)
        _add_daily_close(src, "EUR-USD", "ecb", 1.09)
        _add_spec(src, "mt5_demo", "EUR-USD", "EURUSD")
        _add_spec(src, "other_venue", "EUR-USD", "EURUSD_OTHER")
        before_obs = src.execute("SELECT COUNT(*) FROM crypto_observations").fetchone()[0]
        before_specs = src.execute("SELECT COUNT(*) FROM mt5_symbol_specs").fetchone()[0]

    counts = fx_demo_config.init_execution_database(source_path, target_path, "mt5_demo")
    out = capsys.readouterr().out
    assert counts == {"1h": 3, "1d": 1}
    assert "1h=3" in out and "1d=1" in out

    with closing(sqlite3.connect(source_path)) as src:
        assert src.execute("SELECT COUNT(*) FROM crypto_observations").fetchone()[0] == before_obs
        assert src.execute("SELECT COUNT(*) FROM mt5_symbol_specs").fetchone()[0] == before_specs

    with closing(sqlite3.connect(target_path)) as dst:
        venues = {
            row[0] for row in dst.execute("SELECT DISTINCT venue FROM crypto_observations").fetchall()
        }
        assert venues == {"mt5_demo"}
        assert dst.execute("SELECT COUNT(*) FROM crypto_observations").fetchone()[0] == 4
        spec_venues = [
            row[0] for row in dst.execute("SELECT venue FROM mt5_symbol_specs").fetchall()
        ]
        assert spec_venues == ["mt5_demo"]
        tables = {
            row[0] for row in dst.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        assert {
            "crypto_observations",
            "instruments",
            "model_registry",
            "continuous_predictions",
            "model_demotions",
            "mt5_symbol_specs",
            "fx_book_state",
            "fx_order_intents",
            "fx_demo_orders",
        } <= tables
        assert dst.execute("SELECT COUNT(*) FROM instruments").fetchone()[0] > 0

    with pytest.raises(FileExistsError):
        fx_demo_config.init_execution_database(source_path, target_path, "mt5_demo")

    fx_demo_config.init_execution_database(source_path, target_path, "mt5_demo", force=True)

    with pytest.raises(ValueError):
        fx_demo_config.init_execution_database(source_path, source_path, "mt5_demo", force=True)


def test_cli_missing_option_validation_failure_and_happy_path(tmp_path, capsys):
    source_path = tmp_path / "source.db"
    mt5_config = tmp_path / "mt5.json"
    out_path = tmp_path / "demo_config.json"
    exec_db = tmp_path / "exec.db"
    kill_switch = tmp_path / "kill.switch"

    mt5_config.write_text(
        json.dumps({"venue": "mt5_demo", "symbol_map": {"EUR-USD": "EURUSD", "EUR-GBP": "EURGBP"}}),
        encoding="utf-8",
    )
    with closing(connect(source_path)) as db:
        _add_hourly_spreads(db, "EUR-USD", "mt5_demo", [2.0] * 200)
        _add_daily_close(db, "EUR-USD", "mt5_demo", 1.1)
        _add_spec(db, "mt5_demo", "EUR-USD", "EURUSD")

    base_flags = _cli_flags(source_path, mt5_config, out_path, kill_switch)

    # Missing required option exits non-zero.
    for missing_flag in ("--magic", "--lifecycle-min-settled", "--lifecycle-alpha", "--lifecycle-recent-n"):
        idx = base_flags.index(missing_flag)
        with pytest.raises(SystemExit) as exc:
            fx_demo_config.main(base_flags[:idx] + base_flags[idx + 2:])
        assert exc.value.code != 0

    # Invalid value fails validation before writing output.
    bad_flags = list(base_flags)
    bad_flags[bad_flags.index("--starting-equity") + 1] = "-100"
    assert fx_demo_config.main(bad_flags) != 0
    assert not out_path.exists()

    # Happy path writes validated config, prints included/excluded, and initializes exec DB.
    capsys.readouterr()
    rc = fx_demo_config.main([*base_flags, "--init-db", str(exec_db)])
    assert rc == 0
    stdout = capsys.readouterr().out
    assert "EUR-USD" in stdout
    assert "Excluded EUR-GBP:" in stdout
    assert out_path.exists()
    assert exec_db.exists()

    written = json.loads(out_path.read_text(encoding="utf-8"))
    assert written["instruments"] == ["EUR-USD"]
    assert written["lifecycle"] == {"min_settled": 30, "alpha": 0.05, "recent_n": 10}
    fx_book.validate_config(written, require_gate=True)
    fx_orders.validate_config(written)
    mt5_demo_sender.validate_config(written)

    # Re-running with existing exec_db without --force exits non-zero.
    assert fx_demo_config.main([*base_flags, "--init-db", str(exec_db)]) != 0
    # With --force succeeds.
    assert fx_demo_config.main([*base_flags, "--init-db", str(exec_db), "--force"]) == 0
