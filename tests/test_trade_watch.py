"""The watch reads a temporary copy of the paper-trading schema."""

from datetime import UTC, datetime, timedelta
import json
import sqlite3
import sys
from types import SimpleNamespace

import pytest

import trade_watch


NOW = datetime(2026, 10, 19, 12, tzinfo=UTC)


@pytest.fixture(autouse=True)
def ample_disk_space(monkeypatch):
    monkeypatch.setattr(trade_watch, "disk_usage", lambda _: SimpleNamespace(free=10_000_000_000))


@pytest.fixture
def watch(tmp_path):
    db_path = tmp_path / "trades.db"
    db = sqlite3.connect(db_path)
    db.executescript("""
        CREATE TABLE paper_trades (id INTEGER PRIMARY KEY, predictor TEXT, instrument TEXT,
            side TEXT, qty REAL, price REAL, fee_cost REAL, executed_at TEXT, cash_after REAL);
        CREATE TABLE paper_portfolio_state (predictor TEXT, instrument TEXT, starting_cash REAL,
            position_qty REAL, entry_at TEXT, stop_price REAL, target_price REAL, leverage REAL);
        CREATE TABLE crypto_observations (instrument TEXT, interval TEXT, open_time TEXT,
            close REAL, degraded INTEGER, first_seen_at TEXT);
        CREATE TABLE llm_decisions (id INTEGER PRIMARY KEY, status TEXT);
        CREATE TABLE risk_events (id INTEGER PRIMARY KEY, event TEXT);
    """)
    db.execute("INSERT INTO crypto_observations VALUES (?, ?, ?, ?, ?, ?)",
               ("BTC-USD", "1m", (NOW - timedelta(minutes=1)).isoformat(), 100, 0, NOW.isoformat()))
    db.execute("INSERT INTO paper_portfolio_state VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
               ("probe", "BTC-USD", 1000, 1, NOW.isoformat(), 90, 110, 1))
    db.commit()
    paths = {"db_path": db_path, "state_path": tmp_path / "state.json",
             "log_path": tmp_path / "watch.jsonl", "alert_path": tmp_path / "alert.md"}
    trade_watch.run_pass(**paths, now=NOW)
    yield db, paths
    db.close()


def add_trade(db, trade_id=123, *, price=100, fee=1, qty=1, side="long", cash_after=900):
    db.execute("INSERT INTO paper_trades VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
               (trade_id, "probe", "BTC-USD", side, qty, price, fee, NOW.isoformat(), cash_after))
    db.commit()


def run(watch, at=NOW, **kwargs):
    db, paths = watch
    return trade_watch.run_pass(**paths, now=at, **kwargs)


def identities(line):
    return [item["identity"] for item in line["problems"]]


def test_clean_trade(watch):
    add_trade(watch[0])
    line = run(watch)
    assert line["trades_reviewed"] == [123]
    assert line["problems"] == []


def test_a_trade_is_compared_with_the_price_of_its_own_time(watch):
    later = NOW + timedelta(minutes=30)
    watch[0].execute("INSERT INTO crypto_observations VALUES ('BTC-USD', '1m', ?, 110, 0, ?)",
                     ((later - timedelta(minutes=1)).isoformat(), later.isoformat()))
    add_trade(watch[0], price=100)
    assert run(watch, later)["problems"] == []


@pytest.mark.parametrize("changes, expected", [
    ({"price": 105}, "price"),
    ({"fee": 0}, "fee"),
    ({"qty": 11, "cash_after": -100}, "value"),
])
def test_bad_trade_values(watch, changes, expected):
    add_trade(watch[0], **changes)
    assert [expected, 123] in identities(run(watch))


def test_grown_book_does_not_alert(watch):
    add_trade(watch[0], qty=12, cash_after=-25)
    calls = []
    assert run(watch, notifier=calls.append)["problems"] == []
    assert calls == []


@pytest.mark.parametrize("side, cash_after", [("long", -560), ("short", 1560)])
def test_oversized_opening_trade_alerts(watch, side, cash_after):
    db = watch[0]
    db.execute("UPDATE paper_portfolio_state SET leverage = 2, position_qty = 0")
    add_trade(db, side=side, qty=10.6, cash_after=cash_after)
    calls = []
    assert identities(run(watch, notifier=calls.append)) == [["value", 123]]
    assert len(calls) == 1


@pytest.mark.parametrize("side", ["long", "flat"])
def test_missing_stake_only_alerts_for_opening_trade(watch, side):
    db = watch[0]
    db.execute("DELETE FROM paper_portfolio_state")
    add_trade(db, side=side, qty=20)
    expected = [["value", 123]] if side == "long" else []
    assert identities(run(watch)) == expected


@pytest.mark.parametrize("stop,target", [(101, 110), (None, 110)])
def test_bad_open_bracket(watch, stop, target):
    db = watch[0]
    db.execute("UPDATE paper_portfolio_state SET stop_price = ?, target_price = ?", (stop, target))
    db.commit()
    add_trade(db)
    assert ["bracket", 123] in identities(run(watch))


def test_closed_position_bracket_not_checkable(watch):
    db = watch[0]
    db.execute("UPDATE paper_portfolio_state SET position_qty = 0, stop_price = NULL")
    db.commit()
    add_trade(db)
    line = run(watch)
    assert ["bracket", 123] not in identities(line)
    assert line["notes"] == [{"trade_id": 123, "note": "bracket not checkable"}]


def test_stale_btc_identity_stays_same(watch):
    first = run(watch, NOW + timedelta(minutes=6))
    second = run(watch, NOW + timedelta(minutes=9))
    assert identities(first) == identities(second) == ["stale_btc_bar"]
    assert watch[1]["alert_path"].read_text().count("Trade watch alert") == 1


def test_new_ai_and_risk_rows(watch):
    db = watch[0]
    db.execute("INSERT INTO llm_decisions VALUES (7, 'error')")
    db.execute("INSERT INTO risk_events VALUES (8, 'halt')")
    db.commit()
    assert identities(run(watch)) == [["ai_status", 7], ["risk_event", 8]]


def test_routine_risk_events_do_not_alert(watch):
    db = watch[0]
    db.execute("INSERT INTO risk_events VALUES (8, 'throttled')")
    db.execute("INSERT INTO risk_events VALUES (9, 'auto_rearmed')")
    db.execute("INSERT INTO risk_events VALUES (10, 'tripped:soft')")
    db.commit()
    assert identities(run(watch)) == [["risk_event", 10]]


def test_trade_ids_are_distinct(watch):
    db = watch[0]
    add_trade(db, 123, fee=0)
    add_trade(db, 124, fee=0)
    found = identities(run(watch))
    assert ["fee", 123] in found and ["fee", 124] in found


def test_crashing_check_does_not_stop_trades(watch, monkeypatch):
    db = watch[0]
    add_trade(db, 123)
    add_trade(db, 124)
    def crash(db, trade):
        raise RuntimeError("broken check")
    monkeypatch.setattr(trade_watch, "check_fee", crash)
    line = run(watch)
    assert line["trades_reviewed"] == [123, 124]
    assert ["check_crashed", "fee", 123] in identities(line)
    assert ["check_crashed", "fee", 124] in identities(line)
    assert json.loads(watch[1]["state_path"].read_text())["last_trade_id"] == 124


def test_first_run_skips_old_rows(tmp_path):
    db = sqlite3.connect(tmp_path / "old.db")
    db.executescript("""
        CREATE TABLE paper_trades (id INTEGER PRIMARY KEY);
        CREATE TABLE llm_decisions (id INTEGER PRIMARY KEY, status TEXT);
        CREATE TABLE risk_events (id INTEGER PRIMARY KEY, event TEXT);
        CREATE TABLE crypto_observations (instrument TEXT, interval TEXT, open_time TEXT,
            degraded INTEGER);
        INSERT INTO paper_trades VALUES (12);
        INSERT INTO llm_decisions VALUES (13, 'error');
        INSERT INTO risk_events VALUES (14, 'halt');
    """)
    db.execute("INSERT INTO crypto_observations VALUES ('BTC-USD', '1m', ?, 0)",
               ((NOW - timedelta(minutes=1)).isoformat(),))
    db.commit()
    db.close()
    line = trade_watch.run_pass(db_path=tmp_path / "old.db", state_path=tmp_path / "state.json",
                                log_path=tmp_path / "log.jsonl", alert_path=tmp_path / "alert.md", now=NOW)
    assert line["trades_reviewed"] == [] and line["problems"] == []
    assert not (tmp_path / "alert.md").exists()


def test_failed_state_save_keeps_old_cursor(watch, monkeypatch):
    db, paths = watch
    add_trade(db)
    before = paths["state_path"].read_text()
    def fail(path, state):
        raise OSError("disk full")
    monkeypatch.setattr(trade_watch, "save_state", fail)
    assert run(watch)["trades_reviewed"] == [123]
    assert paths["state_path"].read_text() == before
    assert run(watch)["trades_reviewed"] == [123]


def test_failed_state_save_skips_phone_alert(watch, monkeypatch, capsys):
    db, paths = watch
    add_trade(db, fee=0)
    def fail(path, state):
        raise OSError("disk full")
    monkeypatch.setattr(trade_watch, "save_state", fail)
    calls = []
    run(watch, notifier=calls.append)
    assert calls == []
    assert "trade watch state save failed" in capsys.readouterr().err


@pytest.mark.parametrize("contents", ["{}", "not json", "[]", "42", '"just a string"'])
def test_incomplete_state_file_starts_fresh_baseline(tmp_path, contents):
    db = sqlite3.connect(tmp_path / "trades.db")
    db.executescript("""
        CREATE TABLE paper_trades (id INTEGER PRIMARY KEY);
        CREATE TABLE llm_decisions (id INTEGER PRIMARY KEY, status TEXT);
        CREATE TABLE risk_events (id INTEGER PRIMARY KEY, event TEXT);
        CREATE TABLE crypto_observations (instrument TEXT, interval TEXT, open_time TEXT,
            degraded INTEGER);
        INSERT INTO paper_trades VALUES (12);
    """)
    db.execute("INSERT INTO crypto_observations VALUES ('BTC-USD', '1m', ?, 0)",
               ((NOW - timedelta(minutes=1)).isoformat(),))
    db.commit()
    db.close()
    paths = {"db_path": tmp_path / "trades.db", "state_path": tmp_path / "state.json",
             "log_path": tmp_path / "log.jsonl", "alert_path": tmp_path / "alert.md"}
    paths["state_path"].write_text(contents, encoding="utf-8")
    line = trade_watch.run_pass(**paths, now=NOW)
    assert line["trades_reviewed"] == []
    assert json.loads(paths["state_path"].read_text())["last_trade_id"] == 12


def test_old_schema_state_file_rebuilds_baseline(tmp_path):
    db = sqlite3.connect(tmp_path / "trades.db")
    db.executescript("""
        CREATE TABLE paper_trades (id INTEGER PRIMARY KEY);
        CREATE TABLE llm_decisions (id INTEGER PRIMARY KEY, status TEXT);
        CREATE TABLE risk_events (id INTEGER PRIMARY KEY, event TEXT);
        CREATE TABLE crypto_observations (instrument TEXT, interval TEXT, open_time TEXT,
            degraded INTEGER);
        INSERT INTO paper_trades VALUES (12);
    """)
    db.execute("INSERT INTO crypto_observations VALUES ('BTC-USD', '1m', ?, 0)",
               ((NOW - timedelta(minutes=1)).isoformat(),))
    db.commit()
    db.close()
    paths = {"db_path": tmp_path / "trades.db", "state_path": tmp_path / "state.json",
             "log_path": tmp_path / "log.jsonl", "alert_path": tmp_path / "alert.md"}
    # Old schema: has last_trade_id but is missing last_ai_id/last_risk_id/open_problems/
    # last_fixer_launch, so the first run_pass call would otherwise KeyError inside review().
    paths["state_path"].write_text(json.dumps({"last_trade_id": 5}), encoding="utf-8")
    line = trade_watch.run_pass(**paths, now=NOW)
    assert line["trades_reviewed"] == []
    assert json.loads(paths["state_path"].read_text())["last_trade_id"] == 12
    recovered = trade_watch.run_pass(**paths, now=NOW + timedelta(minutes=1))
    assert recovered["trades_reviewed"] == [] and recovered["problems"] == []


def test_unreadable_database_still_outputs(tmp_path):
    paths = {"db_path": tmp_path / "missing.db", "state_path": tmp_path / "state.json",
             "log_path": tmp_path / "log.jsonl", "alert_path": tmp_path / "alert.md"}
    calls = []
    line = trade_watch.run_pass(**paths, now=NOW, notifier=calls.append)
    assert identities(line) == ["db_unreadable"]
    assert calls == [[line["problems"][0]["message"]]]
    assert len(paths["log_path"].read_text().splitlines()) == 1
    assert json.loads(paths["state_path"].read_text())["last_trade_id"] is None
    db = sqlite3.connect(paths["db_path"])
    db.executescript("""
        CREATE TABLE paper_trades (id INTEGER PRIMARY KEY);
        CREATE TABLE llm_decisions (id INTEGER PRIMARY KEY, status TEXT);
        CREATE TABLE risk_events (id INTEGER PRIMARY KEY, event TEXT);
        CREATE TABLE crypto_observations (instrument TEXT, interval TEXT, open_time TEXT,
            degraded INTEGER);
        INSERT INTO paper_trades VALUES (12);
        INSERT INTO llm_decisions VALUES (13, 'error');
        INSERT INTO risk_events VALUES (14, 'halt');
    """)
    db.execute("INSERT INTO crypto_observations VALUES ('BTC-USD', '1m', ?, 0)",
               ((NOW - timedelta(minutes=1)).isoformat(),))
    db.commit()
    db.close()
    recovered = trade_watch.run_pass(**paths, now=NOW + timedelta(minutes=1))
    assert recovered["trades_reviewed"] == [] and recovered["problems"] == []
    assert json.loads(paths["state_path"].read_text())["last_trade_id"] == 12


@pytest.fixture
def lock_without_wait(watch, monkeypatch):
    connect = sqlite3.connect

    def connect_now(*args, timeout, **kwargs):
        assert timeout == 30
        return connect(*args, timeout=0, **kwargs)

    monkeypatch.setattr(trade_watch.sqlite3, "connect", connect_now)


def test_single_lock_is_quiet_but_logged(watch, lock_without_wait):
    watch[0].execute("BEGIN EXCLUSIVE")
    calls = []
    line = run(watch, notifier=calls.append)
    assert identities(line) == ["db_locked"]
    paths = watch[1]
    assert json.loads(paths["log_path"].read_text().splitlines()[-1]) == line
    assert "database is locked" in line["problems"][0]["message"]
    assert not paths["alert_path"].exists()
    assert calls == []


def test_consecutive_locks_alert_once(watch, lock_without_wait):
    watch[0].execute("BEGIN EXCLUSIVE")
    calls = []
    run(watch, notifier=calls.append)
    assert calls == []
    run(watch, NOW + timedelta(minutes=2), notifier=calls.append)
    assert len(calls) == 1 and "database is locked" in calls[0][0]
    run(watch, NOW + timedelta(minutes=12), notifier=calls.append)
    assert len(calls) == 1
    lines = watch[1]["log_path"].read_text().splitlines()
    assert [identities(json.loads(line)) for line in lines[1:]] == [["db_locked"]] * 3


def test_good_pass_resets_lock_streak_and_reviews_waiting_trade(watch, lock_without_wait):
    db = watch[0]
    add_trade(db)
    db.execute("BEGIN EXCLUSIVE")
    calls = []
    assert run(watch, notifier=calls.append)["trades_reviewed"] == []
    db.rollback()
    assert run(watch, notifier=calls.append)["trades_reviewed"] == [123]
    db.execute("BEGIN EXCLUSIVE")
    assert identities(run(watch, notifier=calls.append)) == ["db_locked"]
    assert calls == []


def test_recovery_drops_throttled_lock_alert(watch, lock_without_wait):
    db = watch[0]
    add_trade(db, fee=0)
    calls = []
    run(watch, notifier=calls.append)
    db.execute("BEGIN EXCLUSIVE")
    run(watch, NOW + timedelta(minutes=2), notifier=calls.append)
    run(watch, NOW + timedelta(minutes=4), notifier=calls.append)
    assert calls == [["Trade fee is missing or zero"]]
    db.rollback()
    at = NOW + timedelta(minutes=10)
    fresh_bar(db, at)
    assert run(watch, at, notifier=calls.append)["problems"] == []
    assert calls == [["Trade fee is missing or zero"]]


def test_state_without_lock_flag_keeps_trade_cursor(watch):
    db, paths = watch
    add_trade(db, 123)
    run(watch)
    state = json.loads(paths["state_path"].read_text())
    del state["db_locked"]
    paths["state_path"].write_text(json.dumps(state))
    add_trade(db, 124)
    assert run(watch)["trades_reviewed"] == [124]


def test_fixer_rate_limit(watch, monkeypatch):
    launches = []
    monkeypatch.setattr(trade_watch, "launch_fixer", launches.append)
    add_trade(watch[0], 123, fee=0)
    run(watch, fixer="fix things")
    add_trade(watch[0], 124, fee=0)
    run(watch, NOW + timedelta(minutes=2), fixer="fix things")
    assert launches == ["fix things"]


def test_fixer_throttled_identity_is_retried_once_it_clears(watch, monkeypatch):
    launches = []
    monkeypatch.setattr(trade_watch, "launch_fixer", launches.append)
    add_trade(watch[0], 123, fee=0)
    run(watch, NOW + timedelta(minutes=2), fixer="fix things")
    assert launches == ["fix things"]
    # Bar goes stale while still inside the fixer's 10-minute throttle: skipped, not marked seen.
    run(watch, NOW + timedelta(minutes=6), fixer="fix things")
    assert launches == ["fix things"]
    state = json.loads(watch[1]["state_path"].read_text())
    assert "stale_btc_bar" not in state["open_problems"]
    # Throttle clears; the still-stale bar must be retried, not treated as already seen.
    run(watch, NOW + timedelta(minutes=13), fixer="fix things")
    assert launches == ["fix things", "fix things"]


def test_idle_line_waits_ten_minutes(watch):
    paths = watch[1]
    run(watch, NOW + timedelta(minutes=2))
    assert len(paths["log_path"].read_text().splitlines()) == 1
    run(watch, NOW + timedelta(minutes=10))
    assert len(paths["log_path"].read_text().splitlines()) == 2


def test_no_notifier_means_no_call(watch):
    add_trade(watch[0], 123, fee=0)
    run(watch)


def test_notifier_called_once_for_new_problem(watch, monkeypatch):
    calls = []
    monkeypatch.setattr(trade_watch, "send_phone_alert",
                         lambda token, chat_id, messages: calls.append(messages))
    add_trade(watch[0], 123, fee=0)
    run(watch, notifier=lambda messages: calls.append(messages))
    assert len(calls) == 1
    assert "Trade fee is missing or zero" in calls[0][0]


def test_notifier_not_called_for_same_problem(watch):
    calls = []
    add_trade(watch[0], 123, fee=0)
    run(watch, notifier=calls.append)
    run(watch, NOW + timedelta(minutes=1), notifier=calls.append)
    assert len(calls) == 1


def fresh_bar(db, at):
    db.execute("INSERT INTO crypto_observations VALUES (?, ?, ?, ?, ?, ?)",
               ("BTC-USD", "1m", (at - timedelta(seconds=30)).isoformat(), 100, 0, at.isoformat()))
    db.commit()


def test_watch_alerts_on_logged_failures_not_missed_passes(watch, tmp_path, monkeypatch):
    import run_copy_book
    import run_total_pnl
    import run_trend_book

    def locked(_):
        raise sqlite3.OperationalError("database is locked")

    for runner in (run_copy_book, run_trend_book):
        monkeypatch.setattr(runner, "LOCK_PATH", tmp_path / runner.LOCK_PATH.name)
        monkeypatch.setattr(runner, "JOURNAL_PATH", tmp_path / runner.JOURNAL_PATH.name)
        monkeypatch.setattr(runner, "connect", locked)
        assert runner.main(["--database", str(watch[1]["db_path"])]) == 1
    monkeypatch.setattr(run_total_pnl, "ERROR_LOG", tmp_path / run_total_pnl.ERROR_LOG.name)
    monkeypatch.setattr(run_total_pnl, "connect", locked)
    with pytest.raises(sqlite3.OperationalError, match="database is locked"):
        run_total_pnl.main(["--database", str(watch[1]["db_path"])])

    def log(filename, event, at):
        with (tmp_path / filename).open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({
                "at": at.isoformat(), "event": event, "error": "database is locked",
            }) + "\n")

    at = datetime.now(UTC)
    log(".fx-loop-errors.jsonl", "error", at + timedelta(seconds=1))
    calls = []
    fresh_bar(watch[0], at)
    run(watch, at, notifier=calls.append)
    assert len(calls) == 1
    assert [message.split(":")[0] for message in calls[0]] == [
        "Copy book", "Trend book", "Profit report", "Forex loop",
    ]
    assert all("database is locked" in message for message in calls[0])

    later = at + timedelta(hours=1)
    log(".copy-book.jsonl", "error", later)
    fresh_bar(watch[0], later)
    assert run(watch, later, notifier=calls.append)["problems"] == []

    later = at + timedelta(hours=6)
    log(".copy-book.jsonl", "error", later)
    log(".trend-book.jsonl", "pass", later)
    fresh_bar(watch[0], later)
    run(watch, later, notifier=calls.append)
    assert calls[1:] == [["Copy book: database is locked"]]


def test_watch_alerts_on_failed_cycle_and_fast_passes(watch, tmp_path):
    at = datetime.now(UTC)
    (tmp_path / ".cycle-run.jsonl").write_text(
        json.dumps({"at": at.isoformat(), "event": "cycle_failed",
                    "error_type": "OperationalError", "error": "database is locked"}) + "\n" +
        json.dumps({"at": at.isoformat(), "event": "cycle_completed", "degraded": 3}) + "\n",
        encoding="utf-8",
    )
    (tmp_path / ".fast-run.jsonl").write_text(
        json.dumps({"at": at.isoformat(), "event": "fast_pass_failed",
                    "error_type": "OperationalError", "error": "database is locked"}) + "\n" +
        json.dumps({"at": at.isoformat(), "event": "fast_pass"}) + "\n",
        encoding="utf-8",
    )
    fresh_bar(watch[0], at)
    calls = []
    run(watch, at, notifier=calls.append)
    assert calls == [["15-minute cycle: database is locked", "Fast pass: database is locked"]]


def test_watch_reports_a_connection_problem_only_after_three_hours(watch, tmp_path):
    def log(event, at, **details):
        with (tmp_path / ".copy-book.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"at": at.isoformat(), "event": event, **details}) + "\n")

    def pass_at(minutes, *errors):
        at = start + timedelta(minutes=minutes)
        for error in errors:
            log("error", at, error=error)
        log("pass", at, errors=len(errors))
        fresh_bar(watch[0], at)
        run(watch, at, notifier=calls.append)

    start = datetime.now(UTC)
    calls = []
    timeout = ("GET https://gamma-api.polymarket.com/markets?condition_ids=0x3db failed: "
               "URLError: <urlopen error _ssl.c:1064: The handshake operation timed out>")
    for minutes in range(0, 180, 30):
        pass_at(minutes, timeout, timeout)
    pass_at(180)
    for minutes in range(210, 390, 30):
        pass_at(minutes, timeout)
    assert calls == []

    pass_at(390, timeout)
    assert calls == [["Copy book: its data website has not answered for 3 hours. It keeps trying by itself."]]


@pytest.mark.parametrize("error", [
    "database disk image is malformed", "TimeoutExpired: claude timed out after 900 seconds"])
def test_watch_reports_another_error_before_a_later_outage(watch, tmp_path, error):
    at = datetime.now(UTC)
    with (tmp_path / ".copy-book.jsonl").open("a", encoding="utf-8") as handle:
        for hours, text in ((4, "TimeoutError: timed out"), (3, "TimeoutError: timed out"),
                            (2, error), (1, "TimeoutError: timed out"), (0, "TimeoutError: timed out")):
            handle.write(json.dumps({"at": (at - timedelta(hours=hours)).isoformat(),
                                     "event": "error", "error": text}) + "\n")
    fresh_bar(watch[0], at)
    calls = []
    run(watch, at, notifier=calls.append)
    assert calls == [[f"Copy book: {error}"]]


def test_watch_alerts_on_first_claude_timeout(watch, tmp_path):
    at = datetime.now(UTC)
    error = "TimeoutError: Claude did not answer in 45 minutes"
    (tmp_path / ".opus-book.jsonl").write_text(
        json.dumps({"at": at.isoformat(), "event": "error", "error": error}) + "\n", encoding="utf-8")
    fresh_bar(watch[0], at)
    calls = []
    run(watch, at, notifier=calls.append)
    assert calls == [["Opus decisions: TimeoutError: Claude did not answer in 45 minutes"]]


def test_watch_stays_quiet_on_first_network_timeout(watch, tmp_path):
    at = datetime.now(UTC)
    error = "GET https://clob.polymarket.com/book?token_id=1 failed: TimeoutError: timed out"
    (tmp_path / ".copy-book.jsonl").write_text(
        json.dumps({"at": at.isoformat(), "event": "error", "error": error}) + "\n", encoding="utf-8")
    fresh_bar(watch[0], at)
    calls = []
    run(watch, at, notifier=calls.append)
    assert calls == []


def test_watch_low_disk_space_checks_both_drives_with_one_cooldown(watch, tmp_path, monkeypatch):
    system = tmp_path / "system-drive"
    folder = watch[1]["db_path"].resolve().parent
    database = type(folder)(folder.anchor) if folder.drive else folder
    free = {system: 5_000_000_000, database: 5_000_000_000}
    monkeypatch.setattr(trade_watch, "SYSTEM_DRIVE", system)
    monkeypatch.setattr(trade_watch, "disk_usage", lambda path: SimpleNamespace(free=free[path]))
    calls = []
    assert run(watch, notifier=calls.append)["problems"] == []
    free[system] = 0
    free[database] -= 1
    run(watch, notifier=calls.append)
    assert len(calls) == 1 and len(calls[0]) == 1
    assert str(system) in calls[0][0] and str(database) in calls[0][0]

    early = NOW + timedelta(hours=6, seconds=-1)
    fresh_bar(watch[0], early)
    assert run(watch, early, notifier=calls.append)["problems"] == []
    free[system] = 5_000_000_000
    run(watch, NOW + timedelta(hours=6), notifier=calls.append)
    assert len(calls) == 2
    assert str(database) in calls[1][0] and str(system) not in calls[1][0]


def test_notifier_rate_limited_ten_minutes(watch):
    db, paths = watch
    calls = []
    add_trade(db, 123, fee=0)
    run(watch, notifier=calls.append)
    assert len(calls) == 1
    # A second, one-off problem (an AI status row, never re-detected once past) arrives
    # while still inside the throttle window.
    db.execute("INSERT INTO llm_decisions VALUES (7, 'error')")
    db.commit()
    fresh_bar(db, NOW + timedelta(minutes=2))
    run(watch, NOW + timedelta(minutes=2), notifier=calls.append)
    assert len(calls) == 1
    # Once the throttle clears, the queued one-off alert must still be delivered even
    # though nothing new was detected on this pass.
    fresh_bar(db, NOW + timedelta(minutes=10))
    run(watch, NOW + timedelta(minutes=10), notifier=calls.append)
    assert len(calls) == 2
    assert calls[1] == ["AI decision 7 status: error"]


def test_notifier_throttled_identity_is_retried_once_it_clears(watch):
    calls = []
    add_trade(watch[0], 123, fee=0)
    run(watch, NOW + timedelta(minutes=2), notifier=calls.append)
    assert len(calls) == 1
    # Bar goes stale while still inside the notifier's 10-minute throttle: skipped, not marked seen.
    run(watch, NOW + timedelta(minutes=6), notifier=calls.append)
    assert len(calls) == 1
    state = json.loads(watch[1]["state_path"].read_text())
    assert "stale_btc_bar" not in state["open_problems"]
    # Throttle clears; the still-stale bar must be retried, not treated as already seen.
    run(watch, NOW + timedelta(minutes=13), notifier=calls.append)
    assert len(calls) == 2


def test_notifier_returning_false_does_not_mark_delivered(watch):
    add_trade(watch[0], 123, fee=0)
    run(watch, notifier=lambda messages: False)
    state = json.loads(watch[1]["state_path"].read_text())
    assert state["last_notified"] is None
    assert ["fee", 123] not in state["open_problems"]


def test_old_state_file_without_last_notified_still_loads(watch):
    paths = watch[1]
    state = json.loads(paths["state_path"].read_text())
    del state["last_notified"]
    paths["state_path"].write_text(json.dumps(state))
    add_trade(watch[0], 123, fee=0)
    calls = []
    run(watch, notifier=calls.append)
    assert len(calls) == 1


def test_send_phone_alert_swallows_connection_error(capsys):
    result = trade_watch.send_phone_alert("secret-token", "123", ["hello"])
    err = capsys.readouterr().err
    assert result is False
    assert "telegram alert failed" in err
    assert "secret-token" not in err


@pytest.mark.parametrize("env", [
    {},
    {"ANDY_TELEGRAM_TOKEN": "tok"},
    {"ANDY_TELEGRAM_CHAT_ID": "chat"},
])
def test_main_needs_both_env_vars_for_notifier(monkeypatch, env):
    monkeypatch.setattr(sys, "argv", ["trade_watch.py"])
    for key in ("ANDY_TELEGRAM_TOKEN", "ANDY_TELEGRAM_CHAT_ID"):
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(trade_watch, "default_registry_reader", lambda name: None)
    captured = {}
    monkeypatch.setattr(trade_watch, "run_pass",
                         lambda **kwargs: captured.update(kwargs))
    trade_watch.main()
    assert captured["notifier"] is None


def test_main_builds_notifier_when_both_env_vars_set(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["trade_watch.py"])
    monkeypatch.setenv("ANDY_TELEGRAM_TOKEN", "tok")
    monkeypatch.setenv("ANDY_TELEGRAM_CHAT_ID", "chat")
    captured = {}
    monkeypatch.setattr(trade_watch, "run_pass",
                         lambda **kwargs: captured.update(kwargs))
    trade_watch.main()
    assert captured["notifier"] is not None


def test_telegram_settings_from_environment():
    env = {"ANDY_TELEGRAM_TOKEN": "tok", "ANDY_TELEGRAM_CHAT_ID": "chat"}
    assert trade_watch.telegram_settings(environ=env, registry=lambda name: None) == ("tok", "chat")


def test_telegram_settings_falls_back_to_registry(monkeypatch):
    monkeypatch.setattr(trade_watch.sys, "platform", "win32")
    registry_values = {"ANDY_TELEGRAM_TOKEN": "reg-tok", "ANDY_TELEGRAM_CHAT_ID": "reg-chat"}
    env = {"ANDY_TELEGRAM_TOKEN": "tok"}
    settings = trade_watch.telegram_settings(environ=env, registry=registry_values.get)
    assert settings == ("tok", "reg-chat")


def test_telegram_settings_none_when_nowhere_found(monkeypatch):
    monkeypatch.setattr(trade_watch.sys, "platform", "win32")
    assert trade_watch.telegram_settings(environ={}, registry=lambda name: None) == (None, None)


def test_telegram_settings_registry_error_does_not_crash(monkeypatch):
    monkeypatch.setattr(trade_watch.sys, "platform", "win32")
    def raising_registry(name):
        raise OSError("registry unavailable")
    assert trade_watch.telegram_settings(environ={}, registry=raising_registry) == (None, None)


def test_send_phone_alert_posts_form_body(monkeypatch):
    captured = {}

    class FakeResponse:
        def close(self):
            pass

    def fake_urlopen(request, timeout=None):
        captured["url"] = request.full_url
        captured["body"] = request.data
        captured["method"] = request.get_method()
        return FakeResponse()

    monkeypatch.setattr(trade_watch.urllib.request, "urlopen", fake_urlopen)
    assert trade_watch.send_phone_alert("tok123", "chat456", ["line one", "line two"]) is True
    assert captured["url"] == "https://api.telegram.org/bottok123/sendMessage"
    assert captured["method"] == "POST"
    body = captured["body"].decode("utf-8")
    assert "chat_id=chat456" in body
    assert "line+one" in body and "line+two" in body
    assert "disable_notification" not in body


def test_send_phone_alert_can_be_silent(monkeypatch):
    captured = {}

    class FakeResponse:
        def close(self):
            pass

    monkeypatch.setattr(trade_watch.urllib.request, "urlopen",
                        lambda request, timeout=None: captured.update(body=request.data) or FakeResponse())
    assert trade_watch.send_phone_alert("tok", "chat", ["quiet"], silent=True) is True
    assert "disable_web_page_preview=true" in captured["body"].decode("utf-8")
    assert "disable_notification=true" in captured["body"].decode("utf-8")


@pytest.fixture
def notices(tmp_path):
    """Real paper_trades columns, a baseline pass done, and a recording trade notifier."""
    db_path = tmp_path / "trades.db"
    db = sqlite3.connect(db_path)
    db.executescript("""
        CREATE TABLE paper_trades (id INTEGER PRIMARY KEY, predictor TEXT, instrument TEXT, side TEXT,
            qty REAL, price REAL, fee_cost REAL, slippage_cost REAL, cash_after REAL, executed_at TEXT, reason TEXT);
        CREATE TABLE paper_portfolio_state (predictor TEXT, instrument TEXT, starting_cash REAL,
            position_qty REAL, entry_at TEXT, stop_price REAL, target_price REAL, leverage REAL);
        CREATE TABLE crypto_observations (instrument TEXT, interval TEXT, open_time TEXT,
            close REAL, degraded INTEGER, first_seen_at TEXT);
        CREATE TABLE llm_decisions (id INTEGER PRIMARY KEY, status TEXT);
        CREATE TABLE risk_events (id INTEGER PRIMARY KEY, event TEXT);
    """)
    db.executemany("INSERT INTO paper_portfolio_state VALUES (?, ?, 1000, 0, NULL, NULL, NULL, 10)",
                   [("probe_x10", coin) for coin in ("ADA-USD", "BTC-USD", "ETH-USD", "SOL-USD", "XRP-USD",
                                                    "DOGE-USD", "LINK-USD")])
    db.commit()
    paths = {"db_path": db_path, "state_path": tmp_path / "state.json",
             "log_path": tmp_path / "watch.jsonl", "alert_path": tmp_path / "alert.md"}
    sent = []
    trade_notifier = lambda text, silent: sent.append((text, silent))
    trade_watch.run_pass(**paths, now=NOW, trade_notifier=trade_notifier)
    yield db, paths, sent, trade_notifier
    db.close()


def add_row(db, trade_id, side, qty, price, fee, slip, cash, reason="", coin="ADA-USD"):
    db.execute("INSERT INTO paper_trades VALUES (?, 'probe_x10', ?, ?, ?, ?, ?, ?, ?, ?, ?)",
               (trade_id, coin, side, qty, price, fee, slip, cash, NOW.isoformat(), reason))
    db.commit()


def notice_pass(notices, mode="all"):
    db, paths, sent, trade_notifier = notices
    trade_watch.run_pass(**paths, now=NOW, trade_notifier=trade_notifier, trade_mode=mode)


def test_open_lines_are_silent_and_name_side_size_and_costs(notices):
    add_row(notices[0], 1, "long", 39571.59, 0.2165, 8.58, 4.29, -7722.1)
    add_row(notices[0], 2, "short", 0.0105, 81974.0, 0.9, 0.4, 1500, coin="BTC-USD")
    notice_pass(notices)
    assert notices[2] == [
        ("OPEN LONG ADA-USD [probe_x10] 39,572 @ 0.2165, notional $8,567, costs $12.9", True),
        ("OPEN SHORT BTC-USD [probe_x10] 0.0105 @ 81,974.00, notional $861, costs $1.3", True)]


def test_close_line_shows_profit_or_loss_after_costs(notices):
    db = notices[0]
    add_row(db, 427, "flat", 21290.3, 0.2164, 4.61, 2.3, 897.4)
    add_row(db, 433, "short", 41547.1, 0.216, 8.97, 4.49, 9858.1)
    add_row(db, 434, "flat", 41547.1, 0.2163, 8.99, 4.49, 858.0,
            reason="ungated RISK INTERLOCK forced exit: daily loss 5.25% >= limit 5.00%")
    notice_pass(notices)
    assert notices[2][-1] == ("CLOSE ADA-USD [probe_x10] exit 0.2163, P&L -$39.4 (-3.9% of $1,000 start), costs $13.5, "
                              "reason: ungated RISK INTERLOCK forced exit: daily loss 5.25% >= limit 5.00%", False)


def test_first_close_is_measured_from_starting_cash(notices):
    add_row(notices[0], 1, "long", 4000, 0.25, 1, 0.5, 0)
    add_row(notices[0], 2, "flat", 4000, 0.26, 1, 0.5, 1038)
    notice_pass(notices)
    assert "P&L +$38.0 (+3.8% of $1,000 start)" in notices[2][-1][0]


def test_direct_flip_is_named(notices):
    add_row(notices[0], 1, "long", 4000, 0.25, 1, 0.5, 0)
    add_row(notices[0], 2, "short", 4000, 0.26, 1, 0.5, 0)
    notice_pass(notices)
    assert notices[2][-1][0].endswith("flipped from LONG")


def test_more_than_ten_trades_give_one_digest(notices):
    db = notices[0]
    for number, coin in enumerate(("ADA-USD", "BTC-USD", "ETH-USD", "SOL-USD", "XRP-USD", "DOGE-USD")):
        add_row(db, 2 * number + 1, "long", 100, 10, 1, 0.5, 1500, coin=coin)
        add_row(db, 2 * number + 2, "flat", 100, 10, 1, 0.5, 990, coin=coin)
    notice_pass(notices)
    assert notices[2] == [("12 new trades: 6 closes, net P&L -$60.0", False)]


def test_baseline_pass_sends_nothing(tmp_path):
    db_path = tmp_path / "old.db"
    db = sqlite3.connect(db_path)
    db.executescript("""
        CREATE TABLE paper_trades (id INTEGER PRIMARY KEY, predictor TEXT, instrument TEXT, side TEXT,
            qty REAL, price REAL, fee_cost REAL, slippage_cost REAL, cash_after REAL, executed_at TEXT, reason TEXT);
        CREATE TABLE paper_portfolio_state (predictor TEXT, instrument TEXT, starting_cash REAL);
        CREATE TABLE crypto_observations (instrument TEXT, interval TEXT, open_time TEXT,
            close REAL, degraded INTEGER, first_seen_at TEXT);
        CREATE TABLE llm_decisions (id INTEGER PRIMARY KEY, status TEXT);
        CREATE TABLE risk_events (id INTEGER PRIMARY KEY, event TEXT);
        INSERT INTO paper_trades VALUES (7, 'probe', 'ADA-USD', 'long', 1, 1, 0, 0, 0, '', '');
    """)
    db.commit()
    db.close()
    sent = []
    trade_watch.run_pass(db_path=db_path, state_path=tmp_path / "s.json", log_path=tmp_path / "l.jsonl",
                         alert_path=tmp_path / "a.md", now=NOW, trade_notifier=lambda *args: sent.append(args))
    assert sent == []


def test_closes_mode_skips_opens_and_off_sends_nothing(notices):
    db = notices[0]
    add_row(db, 1, "long", 4000, 0.25, 1, 0.5, 0)
    add_row(db, 2, "flat", 4000, 0.26, 1, 0.5, 1038)
    notice_pass(notices, mode="closes")
    assert [text.split()[0] for text, _ in notices[2]] == ["CLOSE"]
    notices[2].clear()
    add_row(db, 3, "long", 4000, 0.25, 1, 0.5, 0)
    notice_pass(notices, mode="off")
    assert notices[2] == []


def test_failed_state_save_sends_no_trade_lines(notices, monkeypatch):
    add_row(notices[0], 1, "long", 4000, 0.25, 1, 0.5, 0)
    monkeypatch.setattr(trade_watch, "save_state", lambda *args: (_ for _ in ()).throw(OSError("disk")))
    notice_pass(notices)
    assert notices[2] == []


def test_crashing_trade_notifier_does_not_stop_the_watch(notices):
    add_row(notices[0], 1, "long", 4000, 0.25, 1, 0.5, 0)
    db, paths, sent, _ = notices

    def broken(text, silent):
        raise RuntimeError("telegram down")

    line = trade_watch.run_pass(**paths, now=NOW, trade_notifier=broken)
    assert line["trades_reviewed"] == [1]


@pytest.mark.parametrize("setting, expect_notifier", [("all", True), ("closes", True), ("off", False)])
def test_main_trade_notices_follow_the_setting(monkeypatch, setting, expect_notifier):
    monkeypatch.setattr(sys, "argv", ["trade_watch.py"])
    monkeypatch.setenv("ANDY_TELEGRAM_TOKEN", "tok")
    monkeypatch.setenv("ANDY_TELEGRAM_CHAT_ID", "chat")
    monkeypatch.setenv("ANDY_TRADE_NOTIFY", setting)
    captured = {}
    monkeypatch.setattr(trade_watch, "run_pass", lambda **kwargs: captured.update(kwargs))
    trade_watch.main()
    assert (captured["trade_notifier"] is not None) is expect_notifier
    assert captured["trade_mode"] == setting


def test_main_without_telegram_settings_has_no_trade_notifier(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["trade_watch.py"])
    for key in ("ANDY_TELEGRAM_TOKEN", "ANDY_TELEGRAM_CHAT_ID", "ANDY_TRADE_NOTIFY"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(trade_watch, "default_registry_reader", lambda name: None)
    captured = {}
    monkeypatch.setattr(trade_watch, "run_pass", lambda **kwargs: captured.update(kwargs))
    trade_watch.main()
    assert captured["trade_notifier"] is None
