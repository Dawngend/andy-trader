from datetime import UTC, datetime, timedelta, timezone
import sqlite3

import pytest

from andy_trader import learning_rule as rule

NOW = datetime(2026, 12, 24, 12, tzinfo=UTC)
BEFORE = (NOW - timedelta(days=1)).isoformat()
PRICE_TARGET = "price_target"


@pytest.fixture
def db(tmp_path):
    connection = sqlite3.connect(tmp_path / "paper.db")
    yield connection
    connection.close()


@pytest.fixture
def price_book(db):
    db.execute("""
        CREATE TABLE price_target_book_positions (
            market_id TEXT, event_id TEXT, settled_at TEXT, pnl REAL
        )
    """)
    return db


def add_price_events(db, results):
    start = db.execute("SELECT COUNT(*) FROM price_target_book_positions").fetchone()[0]
    db.executemany("INSERT INTO price_target_book_positions VALUES ('', ?, ?, ?)",
                   ((f"event-{index}", BEFORE, pnl) for index, pnl in enumerate(results, start)))


@pytest.mark.parametrize(("df", "expected"), [(29, 1.311), (200, 1.286)])
def test_t90(df, expected):
    assert rule.t90(df) == pytest.approx(expected, abs=0.002)


@pytest.mark.parametrize(("results", "decision", "average", "upper90"), [
    ([], "normal", None, None),
    ([-4.0], "would_halve", -4.0, None),
    ([-4.0] * 29, "would_halve", -4.0, -4.0),
    ([-4.0] * 30, "cut", -4.0, -4.0),
    ([-2.0] * 29 + [57.0], "would_halve", -1 / 30, (-1 + 1.311 * 59) / 30),
    ([0.0] * 30, "normal", 0.0, 0.0),
    ([3.0] * 30, "normal", 3.0, 3.0),
])
def test_decision_and_statistics(price_book, results, decision, average, upper90):
    add_price_events(price_book, results)

    assert rule.evaluate(price_book, PRICE_TARGET, NOW) == decision
    events, stored_mean, stored_upper90 = price_book.execute(
        "SELECT events, mean, upper90 FROM learning_rule_journal"
    ).fetchone()
    assert events == len(results)
    assert stored_mean == average
    assert stored_upper90 == (None if upper90 is None else pytest.approx(upper90, abs=0.004))


def test_events_group_within_each_key_and_require_every_position_settled(price_book):
    db = price_book
    db.row_factory = sqlite3.Row
    db.executescript("""
        CREATE TABLE bond_book_positions (
            market_id TEXT, event_id TEXT, title TEXT, side TEXT, settled_at TEXT, pnl REAL
        );
        CREATE TABLE copy_book_positions (
            condition_id TEXT, event_slug TEXT, wallet_name TEXT, settled_at TEXT, pnl REAL
        );
    """)
    same_time = NOW.astimezone(timezone(timedelta(hours=-5))).isoformat()
    after = (NOW + timedelta(microseconds=1)).isoformat()
    positions = [
        ("m1", "shared", BEFORE, -7),
        ("m2", "shared", BEFORE, 3),
        ("m3", "", BEFORE, 6),
        ("m3", "", BEFORE, 2),
        ("m4", "", BEFORE, 2),
        ("m5", "open", BEFORE, 100),
        ("m6", "open", None, None),
        ("m7", "no-pnl", BEFORE, None),
        ("m8", "no-time", None, 100),
        ("m9", "at-cutoff", BEFORE, 100),
        ("m10", "at-cutoff", same_time, 100),
        ("m11", "after-cutoff", BEFORE, 100),
        ("m12", "after-cutoff", after, 100),
    ]
    db.executemany("INSERT INTO price_target_book_positions VALUES (?, ?, ?, ?)", positions)
    db.executemany("INSERT INTO bond_book_positions VALUES (?, ?, 'Will BTC reach $100k?', 'No', ?, ?)", positions)
    db.executemany("INSERT INTO copy_book_positions VALUES (?, NULLIF(?, ''), 'alice', ?, ?)", positions)
    db.execute("INSERT INTO bond_book_positions VALUES ('m13', 'shared', 'Will BTC reach $100k?', 'Yes', NULL, NULL)")
    db.execute("INSERT INTO copy_book_positions VALUES ('m13', 'shared', 'bob', NULL, NULL)")

    for key in (PRICE_TARGET, "bond:price_target_no", "copy:alice"):
        assert rule.evaluate(db, key, NOW) == "normal"
        row = db.execute("SELECT events, mean FROM learning_rule_journal WHERE strategy_key = ?", (key,)).fetchone()
        assert tuple(row) == (3, 2.0)


def test_missing_tables_supply_no_events(db):
    for key in ("bond:other", PRICE_TARGET, "copy:alice"):
        assert not rule.is_cut(db, key, None)

    rows = db.execute("""
        SELECT strategy_key, decision, events, mean, upper90 FROM learning_rule_journal ORDER BY id
    """).fetchall()
    assert rows == [
        ("bond:other", "normal", 0, None, None),
        (PRICE_TARGET, "normal", 0, None, None),
        ("copy:alice", "normal", 0, None, None),
    ]


def test_journal_appends_only_on_key_transitions(price_book):
    db = price_book
    assert not rule.is_cut(db, PRICE_TARGET, NOW)
    add_price_events(db, [-4.0])
    assert not rule.is_cut(db, PRICE_TARGET, NOW)
    assert rule.evaluate(db, "copy:alice", NOW) == "normal"
    add_price_events(db, [-4.0] * 28)
    assert not rule.is_cut(db, PRICE_TARGET, NOW)
    add_price_events(db, [-4.0])
    cut_at = NOW + timedelta(minutes=1)
    assert rule.is_cut(db, PRICE_TARGET, cut_at)
    add_price_events(db, [125.0])
    assert not rule.is_cut(db, PRICE_TARGET, cut_at)

    rows = db.execute("""
        SELECT decision, events, applied FROM learning_rule_journal WHERE strategy_key = ? ORDER BY id
    """, (PRICE_TARGET,)).fetchall()
    assert rows == [("normal", 0, 0), ("would_halve", 1, 0), ("cut", 30, 1), ("normal", 31, 0)]
    assert db.execute("""
        SELECT decided_at, reason FROM learning_rule_journal WHERE strategy_key = ? AND decision = 'cut'
    """, (PRICE_TARGET,)).fetchone() == (cut_at.isoformat(), "cut: 30 events, mean -4.00, upper90 -4.00")


@pytest.mark.parametrize(("switch", "disabled"), [("APPLY", False), ("NEVER_CUT", {PRICE_TARGET})])
def test_overrides_still_journal_cut(price_book, monkeypatch, switch, disabled):
    add_price_events(price_book, [-4.0] * 30)

    with monkeypatch.context() as disabled_rule:
        disabled_rule.setattr(rule, switch, disabled)
        assert not rule.is_cut(price_book, PRICE_TARGET, NOW)
    assert rule.is_cut(price_book, PRICE_TARGET, NOW)

    assert price_book.execute("SELECT decision, applied FROM learning_rule_journal").fetchall() == [("cut", 0)]
