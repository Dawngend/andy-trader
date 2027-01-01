"""Tests for the unattended cycle's fallback and diagnostic journal."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
import sqlite3

from andy_trader.store import Candle, connect, record_observations
import run_cycle


@dataclass(frozen=True)
class _FakeRegistryEntry:
    model_id: str
    promoted: bool
    holdout_brier_skill: float
    base_rate_brier_skill: float
    promotion_reason: str


def test_cycle_falls_back_only_when_the_primary_reference_is_degraded(
    monkeypatch, tmp_path: Path,
) -> None:
    calls: list[tuple[str, ...]] = []
    monkeypatch.delenv("LLM_MODEL", raising=False)

    def fake_collect(*, instruments, intervals, venues, settings):
        del settings
        calls.append(tuple(venues))
        if venues == ("tradingview", "bybit"):
            return [
                Candle(
                    instrument=instruments[0], venue="bybit", interval=intervals[0],
                    open_time=datetime.now(UTC).isoformat(), open=None, high=None,
                    low=None, close=None, volume=None, degraded=True,
                    degraded_reason="untrusted certificate",
                )
            ], [{"venue": "bybit", "instrument": instruments[0],
                 "interval": intervals[0], "reason": "untrusted certificate"}]
        return [
            Candle(
                instrument=instruments[0], venue="coingecko", interval=intervals[0],
                open_time=datetime.now(UTC).replace(minute=0, second=0, microsecond=0).isoformat(),
                open=None, high=None,
                low=None, close=100.0, volume=1.0,
            )
        ], []

    journal = tmp_path / "cycle.jsonl"
    monkeypatch.setattr(run_cycle, "collect", fake_collect)
    monkeypatch.setattr(run_cycle, "CYCLE_LOG_PATH", journal)
    monkeypatch.setattr(run_cycle, "default_database_path", lambda: tmp_path / "c.db")
    monkeypatch.setattr(run_cycle, "load_env_file", lambda _path: None)
    monkeypatch.delenv("CRYPTO_MAX_DATA_AGE_MINUTES", raising=False)

    result = run_cycle.main(
        ["--instruments", "BTC-USD", "--intervals", "1h", "--horizons", "1h",
         "--skip-signals", "--quiet"]
    )

    assert result == 0
    assert calls == [("tradingview", "bybit"), ("coingecko",)]
    entries = [json.loads(line) for line in journal.read_text().splitlines()]
    events = [entry["event"] for entry in entries]
    assert events == [
        "cycle_started", "primary_prices_collected", "fallback_prices_collected",
        "signals_collected",
        "store_updated", "cycle_completed",
    ]
    stored = next(entry for entry in entries if entry["event"] == "store_updated")
    assert stored["predictions"] == 2  # only the minimum-history-one baselines can run
    with connect(tmp_path / "c.db") as connection:
        assert connection.execute("SELECT COUNT(*) FROM llm_decisions").fetchone()[0] == 0
    assert "paper_trade_completed" not in events  # opt-in only; nothing was configured
    run_ids = {entry["run_id"] for entry in entries}
    assert len(run_ids) == 1
    assert None not in run_ids
    elapsed = [entry["elapsed_seconds"] for entry in entries]
    assert elapsed == sorted(elapsed)
    assert all(value >= 0 for value in elapsed)


def _bybit_signal_request(
    monkeypatch, tmp_path: Path, *, bybit_price_ok: bool,
    reason: str = "ConnectionError: URLError: <urlopen error [SSL: CERTIFICATE_VERIFY_FAILED]>",
    extra_args: tuple[str, ...] = (),
) -> tuple[bool | None, dict]:
    """Run one cycle with Bybit in the venue list and report whether its signals were requested."""

    def fake_collect(*, instruments, intervals, venues, settings):
        del settings
        stamp = datetime.now(UTC).replace(minute=0, second=0, microsecond=0).isoformat()
        rows = [Candle(instrument=instruments[0], venue="tradingview", interval=intervals[0],
                       open_time=stamp, open=100.0, high=101.0, low=99.0, close=100.0, volume=1.0)]
        if "bybit" in venues:
            rows.append(Candle(
                instrument=instruments[0], venue="bybit", interval=intervals[0], open_time=stamp,
                open=100.0 if bybit_price_ok else None, high=101.0 if bybit_price_ok else None,
                low=99.0 if bybit_price_ok else None, close=100.0 if bybit_price_ok else None,
                volume=1.0 if bybit_price_ok else None, degraded=not bybit_price_ok,
                degraded_reason=None if bybit_price_ok else reason,
            ))
        return rows, []

    requested: list[bool] = []

    def fake_collect_signals(instruments, *, http, include_bybit):
        del instruments, http
        requested.append(include_bybit)
        return [], []

    journal = tmp_path / "cycle.jsonl"
    monkeypatch.setattr(run_cycle, "collect", fake_collect)
    monkeypatch.setattr(run_cycle, "collect_signals", fake_collect_signals)
    monkeypatch.setattr(run_cycle, "CYCLE_LOG_PATH", journal)
    monkeypatch.setattr(run_cycle, "default_database_path", lambda: tmp_path / "c.db")
    monkeypatch.setattr(run_cycle, "load_env_file", lambda _path: None)

    assert run_cycle.main(
        ["--instruments", "BTC-USD", "--intervals", "1h", "--horizons", "1h",
         "--venues", "tradingview,bybit", "--quiet", *extra_args]
    ) == 0
    entries = [json.loads(line) for line in journal.read_text().splitlines()]
    signals_entry = next(entry for entry in entries if entry["event"] == "signals_collected")
    return (requested[0] if requested else None), signals_entry


def test_bybit_signals_are_skipped_when_the_bybit_host_is_unreachable(monkeypatch, tmp_path: Path) -> None:
    """The hourly re-probe of a blocked Bybit used to log 24 failed prices AND
    24 failed signals: the same blocked host, counted twice."""

    requested, entry = _bybit_signal_request(monkeypatch, tmp_path, bybit_price_ok=False)

    assert requested is False
    assert entry["bybit_enabled"] is True and entry["bybit_signals"] is False


def test_a_non_transport_price_failure_does_not_suppress_bybit_signals(monkeypatch, tmp_path: Path) -> None:
    """From Codex's review: an empty or unsupported price response says nothing
    about the signal endpoints."""

    requested, entry = _bybit_signal_request(
        monkeypatch, tmp_path, bybit_price_ok=False, reason="EmptyResponse: no klines returned"
    )

    assert requested is True
    assert entry["bybit_signals"] is True


def test_bybit_signals_are_still_collected_when_bybit_prices_work(monkeypatch, tmp_path: Path) -> None:
    requested, entry = _bybit_signal_request(monkeypatch, tmp_path, bybit_price_ok=True)

    assert requested is True
    assert entry["bybit_signals"] is True


def test_skip_signals_journals_no_bybit_signal_claim(monkeypatch, tmp_path: Path) -> None:
    """From Codex's review: with --skip-signals nothing was requested, so the
    journal must not say Bybit signals were on."""

    requested, entry = _bybit_signal_request(
        monkeypatch, tmp_path, bybit_price_ok=True, extra_args=("--skip-signals",)
    )

    assert requested is None
    assert entry["bybit_signals"] is None


def _fake_price_collect(*, instruments, intervals, venues, settings):
    del venues, settings
    return [
        Candle(
            instrument=instruments[0], venue="bybit", interval=intervals[0],
            open_time=datetime.now(UTC).replace(minute=0, second=0, microsecond=0).isoformat(),
            open=100.0, high=101.0, low=99.0, close=100.0, volume=1.0,
        )
    ], []


def test_persistently_failing_venue_is_backed_off_then_probed(tmp_path: Path) -> None:
    database = tmp_path / "c.db"
    now = datetime(2026, 9, 27, 12, tzinfo=UTC)
    with connect(database) as connection:
        record_observations(
            connection,
            [
                Candle(
                    instrument="BTC-USD",
                    venue="bybit",
                    interval="1h",
                    open_time="2026-09-24T00:00:00+00:00",
                    open=100.0,
                    high=101.0,
                    low=99.0,
                    close=100.0,
                    volume=1.0,
                ),
                Candle(
                    instrument="BTC-USD",
                    venue="bybit",
                    interval="1h",
                    open_time="2026-09-27T11:45:00+00:00",
                    open=None,
                    high=None,
                    low=None,
                    close=None,
                    volume=None,
                    degraded=True,
                    degraded_reason="blocked",
                ),
            ],
        )
        connection.execute(
            "UPDATE crypto_observations SET last_seen_at = ? WHERE degraded = 0",
            ("2026-09-24T00:00:00+00:00",),
        )
        connection.execute(
            "UPDATE crypto_observations SET last_seen_at = ? WHERE degraded = 1",
            ("2026-09-27T11:45:00+00:00",),
        )
        effective, backed_off = run_cycle._venues_with_probe_backoff(
            connection, ("tradingview", "bybit"), now=now
        )
        retry_effective, retry_backed_off = run_cycle._venues_with_probe_backoff(
            connection, ("bybit",), now=now + timedelta(minutes=61)
        )

    assert effective == ("tradingview",)
    assert backed_off == ("bybit",)
    assert retry_effective == ("bybit",)
    assert retry_backed_off == ()


def test_paper_trade_is_opt_in_and_runs_when_explicitly_configured(monkeypatch, tmp_path: Path) -> None:
    journal = tmp_path / "cycle.jsonl"
    monkeypatch.setattr(run_cycle, "collect", _fake_price_collect)
    monkeypatch.setattr(run_cycle, "CYCLE_LOG_PATH", journal)
    monkeypatch.setattr(run_cycle, "default_database_path", lambda: tmp_path / "c.db")
    monkeypatch.setattr(run_cycle, "load_env_file", lambda _path: None)
    monkeypatch.delenv("CRYPTO_MAX_DATA_AGE_MINUTES", raising=False)
    monkeypatch.delenv("CRYPTO_PAPER_TRADE_PAIRS", raising=False)

    result = run_cycle.main(
        ["--instruments", "BTC-USD", "--intervals", "1h", "--horizons", "1h",
         "--skip-signals", "--quiet", "--paper-trade", "baseline:coin_flip=BTC-USD"]
    )

    assert result == 0
    entries = [json.loads(line) for line in journal.read_text().splitlines()]
    paper_event = next(entry for entry in entries if entry["event"] == "paper_trade_completed")
    # The unattended paper path respects the skill gate. A predictor named in
    # --paper-trade with no settled history has proven nothing yet, so it is
    # refused rather than handed capital: being listed in config is not evidence.
    assert len(paper_event["attempts"]) == 1
    attempt = paper_event["attempts"][0]
    assert attempt["predictor"] == "baseline:coin_flip"
    assert attempt["instrument"] == "BTC-USD"
    assert attempt["traded"] is False
    assert attempt["side"] is None
    assert "skill gate" in attempt["skipped_reason"]


def test_paper_trade_malformed_entry_is_ignored_not_fatal(monkeypatch, tmp_path: Path, capsys) -> None:
    journal = tmp_path / "cycle.jsonl"
    monkeypatch.setattr(run_cycle, "collect", _fake_price_collect)
    monkeypatch.setattr(run_cycle, "CYCLE_LOG_PATH", journal)
    monkeypatch.setattr(run_cycle, "default_database_path", lambda: tmp_path / "c.db")
    monkeypatch.setattr(run_cycle, "load_env_file", lambda _path: None)
    monkeypatch.delenv("CRYPTO_MAX_DATA_AGE_MINUTES", raising=False)
    monkeypatch.delenv("CRYPTO_PAPER_TRADE_PAIRS", raising=False)

    result = run_cycle.main(
        ["--instruments", "BTC-USD", "--intervals", "1h", "--horizons", "1h",
         "--skip-signals", "--quiet", "--paper-trade", "not-a-valid-pair"]
    )

    assert result == 0  # a malformed config entry must never take down the whole cycle
    assert "Ignoring malformed" in capsys.readouterr().err
    entries = [json.loads(line) for line in journal.read_text().splitlines()]
    assert not any(entry["event"] == "paper_trade_completed" for entry in entries)


def _base_env(monkeypatch, tmp_path: Path) -> Path:
    journal = tmp_path / "cycle.jsonl"
    monkeypatch.setattr(run_cycle, "collect", _fake_price_collect)
    monkeypatch.setattr(run_cycle, "CYCLE_LOG_PATH", journal)
    monkeypatch.setattr(run_cycle, "default_database_path", lambda: tmp_path / "c.db")
    monkeypatch.setattr(run_cycle, "load_env_file", lambda _path: None)
    monkeypatch.delenv("CRYPTO_MAX_DATA_AGE_MINUTES", raising=False)
    monkeypatch.delenv("CRYPTO_PAPER_TRADE_PAIRS", raising=False)
    monkeypatch.delenv("CRYPTO_RETRAIN_INSTRUMENTS", raising=False)
    return journal


def test_retraining_is_opt_in_and_only_runs_for_configured_instruments(monkeypatch, tmp_path: Path) -> None:
    journal = _base_env(monkeypatch, tmp_path)
    monkeypatch.setattr(run_cycle, "should_retrain", lambda *a, **k: True)
    monkeypatch.setattr(
        run_cycle, "run_retrain_window",
        lambda conn, *, instrument, **k: _FakeRegistryEntry(
            model_id=f"fake_{instrument}", promoted=True,
            holdout_brier_skill=0.02, base_rate_brier_skill=0.0, promotion_reason="test",
        ),
    )

    result = run_cycle.main(
        ["--instruments", "BTC-USD,ETH-USD", "--intervals", "1h", "--horizons", "1h",
         "--skip-signals", "--quiet", "--retrain-instruments", "BTC-USD"]
    )

    assert result == 0
    entries = [json.loads(line) for line in journal.read_text().splitlines()]
    retrain_event = next(entry for entry in entries if entry["event"] == "retrain_completed")
    # Only BTC-USD was configured to retrain, even though ETH-USD is also scheduled.
    assert [a["instrument"] for a in retrain_event["attempts"]] == ["BTC-USD"]
    assert retrain_event["attempts"][0]["promoted"] is True


def test_retraining_skipped_when_not_due_produces_no_journal_entry(monkeypatch, tmp_path: Path) -> None:
    journal = _base_env(monkeypatch, tmp_path)
    monkeypatch.setattr(run_cycle, "should_retrain", lambda *a, **k: False)
    monkeypatch.setattr(run_cycle, "run_retrain_window", lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not be called")))

    result = run_cycle.main(
        ["--instruments", "BTC-USD", "--intervals", "1h", "--horizons", "1h",
         "--skip-signals", "--quiet", "--retrain-instruments", "BTC-USD"]
    )

    assert result == 0
    entries = [json.loads(line) for line in journal.read_text().splitlines()]
    assert not any(entry["event"] == "retrain_completed" for entry in entries)


def test_a_failed_retrain_does_not_crash_the_cycle(monkeypatch, tmp_path: Path) -> None:
    journal = _base_env(monkeypatch, tmp_path)
    monkeypatch.setattr(run_cycle, "should_retrain", lambda *a, **k: True)

    def _boom(*a, **k):
        raise RuntimeError("not enough history")

    monkeypatch.setattr(run_cycle, "run_retrain_window", _boom)

    result = run_cycle.main(
        ["--instruments", "BTC-USD", "--intervals", "1h", "--horizons", "1h",
         "--skip-signals", "--quiet", "--retrain-instruments", "BTC-USD"]
    )

    assert result == 0  # one bad retrain must never take down the whole cycle
    entries = [json.loads(line) for line in journal.read_text().splitlines()]
    retrain_event = next(entry for entry in entries if entry["event"] == "retrain_completed")
    assert retrain_event["attempts"][0]["error"] == "not enough history"
    # The rest of the cycle still completed normally.
    assert any(entry["event"] == "cycle_completed" for entry in entries)


def test_live_model_scoring_runs_for_every_instrument_with_no_opt_in_needed(monkeypatch, tmp_path: Path) -> None:
    """The actual release mechanism: unlike retraining, this must run for every
    scheduled instrument with zero configuration -- that's what makes a
    promotion self-releasing instead of something a human has to wire up."""
    journal = _base_env(monkeypatch, tmp_path)
    monkeypatch.setattr(
        run_cycle, "predict_with_promoted_model",
        lambda conn, *, instrument, **k: {"predicted": True, "model_id": f"m_{instrument}", "probability_up": 0.6},
    )

    result = run_cycle.main(
        ["--instruments", "BTC-USD,ETH-USD,SOL-USD", "--intervals", "1h", "--horizons", "1h",
         "--skip-signals", "--quiet"]  # deliberately no --retrain-instruments at all
    )

    assert result == 0
    entries = [json.loads(line) for line in journal.read_text().splitlines()]
    live_event = next(entry for entry in entries if entry["event"] == "live_model_predictions")
    assert {a["instrument"] for a in live_event["attempts"]} == {"BTC-USD", "ETH-USD", "SOL-USD"}


def test_live_model_scoring_produces_no_journal_noise_when_nothing_promoted(monkeypatch, tmp_path: Path) -> None:
    journal = _base_env(monkeypatch, tmp_path)
    monkeypatch.setattr(
        run_cycle, "predict_with_promoted_model",
        lambda conn, *, instrument, **k: {"predicted": False, "reason": "no promoted model for this pair yet"},
    )

    result = run_cycle.main(
        ["--instruments", "BTC-USD", "--intervals", "1h", "--horizons", "1h", "--skip-signals", "--quiet"]
    )

    assert result == 0
    entries = [json.loads(line) for line in journal.read_text().splitlines()]
    assert not any(entry["event"] == "live_model_predictions" for entry in entries)


def test_cycle_leaves_probe_trades_and_ai_to_watcher(monkeypatch, tmp_path: Path) -> None:
    from andy_trader import llm_agent, probe_book

    journal = _base_env(monkeypatch, tmp_path)
    def unexpected(*args, **kwargs):
        raise AssertionError("The watcher owns probe trades and model requests")
    monkeypatch.setenv("LLM_MODEL", "configured")
    monkeypatch.setattr(llm_agent, "ask_model", unexpected)
    monkeypatch.setattr(probe_book, "probe_trade_once", unexpected)
    monkeypatch.setattr(probe_book, "probe_x10_trade_once", unexpected)
    result = run_cycle.main(
        ["--instruments", "BTC-USD,ETH-USD", "--intervals", "1h", "--horizons", "1h",
         "--skip-signals", "--quiet"]
    )
    assert result == 0
    entries = [json.loads(line) for line in journal.read_text().splitlines()]
    assert not any(entry["event"] in ("probe_trade_completed", "probe_x10_trade_completed") for entry in entries)


class _FakeCursor:
    def __init__(self, row: dict[str, object] | None) -> None:
        self._row = row

    def fetchone(self) -> dict[str, object] | None:
        return self._row


class _FakeConnection:
    def __init__(self, *, query_error: Exception | None = None) -> None:
        self._query_error = query_error
        self.entered = False
        self.exited = False

    def __enter__(self) -> "_FakeConnection":
        self.entered = True
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        self.exited = True
        return False

    def execute(self, sql: str, params=()):
        del sql, params
        if self._query_error is not None:
            raise self._query_error
        return _FakeCursor({"latest_attempt": None, "latest_success": None})


def _mocked_cycle_env(monkeypatch, tmp_path: Path) -> tuple[Path, Path]:
    journal = tmp_path / "cycle.jsonl"
    db_path = tmp_path / "unused.db"
    monkeypatch.setattr(run_cycle, "CYCLE_LOG_PATH", journal)
    monkeypatch.setattr(run_cycle, "default_database_path", lambda: db_path)
    monkeypatch.setattr(run_cycle, "load_env_file", lambda _path: None)
    for var in (
        "CRYPTO_VENUE_STALE_HOURS",
        "CRYPTO_VENUE_PROBE_INTERVAL_MINUTES",
        "CRYPTO_MAX_DATA_AGE_MINUTES",
        "CRYPTO_PAPER_TRADE_PAIRS",
        "CRYPTO_RETRAIN_INSTRUMENTS",
        "CRYPTO_FAST_INSTRUMENTS",
    ):
        monkeypatch.delenv(var, raising=False)
    return journal, db_path


def test_initial_database_connect_failure_journals_cycle_failed(
    monkeypatch, tmp_path: Path, capsys,
) -> None:
    journal, db_path = _mocked_cycle_env(monkeypatch, tmp_path)
    collect_calls: list[tuple[str, ...]] = []

    def fail_connect(_path):
        raise sqlite3.OperationalError("database is locked")

    def fake_collect(*, instruments, intervals, venues, settings):
        del instruments, intervals, settings
        collect_calls.append(tuple(venues))
        return [], []

    monkeypatch.setattr(run_cycle, "connect", fail_connect)
    monkeypatch.setattr(run_cycle, "collect", fake_collect)
    monkeypatch.setattr(
        run_cycle,
        "collect_signals",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not collect signals")),
    )

    result = run_cycle.main(
        ["--instruments", "BTC-USD", "--intervals", "1h", "--horizons", "1h",
         "--skip-signals", "--quiet"]
    )

    assert result == 1
    assert collect_calls == []
    assert not db_path.exists()
    entries = [json.loads(line) for line in journal.read_text(encoding="utf-8").splitlines()]
    failed = [entry for entry in entries if entry["event"] == "cycle_failed"]
    assert len(failed) == 1
    assert [entry["event"] for entry in entries] == ["cycle_failed"]
    assert isinstance(failed[0]["run_id"], str) and failed[0]["run_id"]
    assert failed[0]["error_type"] == "OperationalError"
    assert failed[0]["error"] == "database is locked"
    assert "CYCLE FAILED OperationalError: database is locked" in capsys.readouterr().err


def test_initial_backoff_query_failure_journals_cycle_failed(
    monkeypatch, tmp_path: Path, capsys,
) -> None:
    journal, db_path = _mocked_cycle_env(monkeypatch, tmp_path)
    collect_calls: list[tuple[str, ...]] = []
    long_message = "database is locked: " + ("x" * 500)
    fake_conn = _FakeConnection(query_error=sqlite3.OperationalError(long_message))

    def fake_collect(*, instruments, intervals, venues, settings):
        del instruments, intervals, settings
        collect_calls.append(tuple(venues))
        return [], []

    monkeypatch.setattr(run_cycle, "connect", lambda _path: fake_conn)
    monkeypatch.setattr(run_cycle, "collect", fake_collect)
    monkeypatch.setattr(
        run_cycle,
        "collect_signals",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not collect signals")),
    )

    result = run_cycle.main(
        ["--instruments", "BTC-USD", "--intervals", "1h", "--horizons", "1h",
         "--skip-signals", "--quiet"]
    )

    assert result == 1
    assert fake_conn.entered and fake_conn.exited
    assert collect_calls == []
    assert not db_path.exists()
    entries = [json.loads(line) for line in journal.read_text(encoding="utf-8").splitlines()]
    failed = [entry for entry in entries if entry["event"] == "cycle_failed"]
    assert len(failed) == 1
    assert [entry["event"] for entry in entries] == ["cycle_failed"]
    assert isinstance(failed[0]["run_id"], str) and failed[0]["run_id"]
    assert failed[0]["error_type"] == "OperationalError"
    assert failed[0]["error"] == long_message[:400]
    assert "CYCLE FAILED OperationalError:" in capsys.readouterr().err


def test_healthy_default_venue_run_preserves_event_sequence_without_real_db(
    monkeypatch, tmp_path: Path,
) -> None:
    journal, db_path = _mocked_cycle_env(monkeypatch, tmp_path)
    collect_calls: list[tuple[str, ...]] = []

    def fake_collect(*, instruments, intervals, venues, settings):
        del settings
        collect_calls.append(tuple(venues))
        stamp = datetime.now(UTC).replace(minute=0, second=0, microsecond=0).isoformat()
        return [
            Candle(
                instrument=instruments[0],
                venue="tradingview",
                interval=intervals[0],
                open_time=stamp,
                open=100.0,
                high=101.0,
                low=99.0,
                close=100.0,
                volume=1.0,
            )
        ], []

    monkeypatch.setattr(run_cycle, "connect", lambda _path: _FakeConnection())
    monkeypatch.setattr(run_cycle, "collect", fake_collect)
    monkeypatch.setattr(
        run_cycle,
        "collect_signals",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not collect signals")),
    )
    monkeypatch.setattr(run_cycle, "initialize_ledger", lambda _conn: None)
    monkeypatch.setattr(run_cycle, "record_observations", lambda _conn, rows: (len(rows), len(rows)))
    monkeypatch.setattr(run_cycle, "predict_once", lambda *a, **k: {"written": 1, "skipped": []})
    monkeypatch.setattr(run_cycle, "settle_due_predictions", lambda *a, **k: {"due": 0, "settled": 0})
    monkeypatch.setattr(
        run_cycle, "check_live_performance_and_demote", lambda *a, **k: {"demoted": False}
    )
    monkeypatch.setattr(
        run_cycle, "predict_with_promoted_model", lambda *a, **k: {"predicted": False}
    )

    result = run_cycle.main(
        ["--instruments", "BTC-USD", "--intervals", "1h", "--horizons", "1h",
         "--skip-signals", "--quiet"]
    )

    assert result == 0
    assert collect_calls == [("tradingview", "bybit")]
    assert not db_path.exists()
    entries = [json.loads(line) for line in journal.read_text(encoding="utf-8").splitlines()]
    assert [entry["event"] for entry in entries] == [
        "cycle_started",
        "primary_prices_collected",
        "signals_collected",
        "store_updated",
        "cycle_completed",
    ]
    run_ids = {entry["run_id"] for entry in entries}
    assert len(run_ids) == 1
    run_id = next(iter(run_ids))
    assert isinstance(run_id, str) and run_id
