from datetime import UTC, datetime, timedelta, timezone
import sqlite3

import pytest

from andy_trader import learning_rule as rule
from andy_trader.copy_bids import save_last_bids

NOW = datetime(2026, 12, 24, 12, tzinfo=UTC)
BEFORE = (NOW - timedelta(days=1)).isoformat()
PRICE_TARGET = "price_target"
JUDGED = rule.COPY_JUDGED_FROM.isoformat()
# Copy positions open at 0.50 with no fee, so an open position is worth 100 * (stored bid - 0.50).
COPY_TABLE = """
    CREATE TABLE copy_book_positions (
        condition_id TEXT, event_slug TEXT, wallet_name TEXT, settled_at TEXT, pnl REAL,
        opened_at TEXT DEFAULT '2026-12-01T00:00:00+00:00',
        shares REAL DEFAULT 100, fill_price REAL DEFAULT 0.5, fee REAL DEFAULT 0, token_id TEXT
    );
"""
COPY_INSERT = "INSERT INTO copy_book_positions (condition_id, event_slug, wallet_name, settled_at, pnl) VALUES"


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
    db.commit()


@pytest.fixture
def copy_book(db):
    db.executescript(COPY_TABLE)
    return db


def add_copies(db, rows):
    """Rows of (event, opened_at, settled_at, pnl, stored bid) for wallet alice, each with its own token."""
    start = db.execute("SELECT COUNT(*) FROM copy_book_positions").fetchone()[0]
    for token, (event, opened_at, settled_at, pnl, bid) in enumerate(rows, start):
        db.execute("""
            INSERT INTO copy_book_positions (condition_id, wallet_name, opened_at, settled_at, pnl, token_id)
            VALUES (?, 'alice', ?, ?, ?, ?)
        """, (event, opened_at, settled_at, pnl, str(token)))
        if bid is not None:
            save_last_bids(db, {str(token): (bid, BEFORE)})
    db.commit()


def last_reason(db, key):
    return db.execute("""
        SELECT reason FROM learning_rule_journal WHERE strategy_key = ? ORDER BY id DESC LIMIT 1
    """, (key,)).fetchone()[0]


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
    """ + COPY_TABLE)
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
    db.executemany(f"{COPY_INSERT} (?, NULLIF(?, ''), 'alice', ?, ?)", positions)
    db.execute("INSERT INTO bond_book_positions VALUES ('m13', 'shared', 'Will BTC reach $100k?', 'Yes', NULL, NULL)")
    db.execute(f"{COPY_INSERT} ('m13', 'shared', 'bob', NULL, NULL)")
    db.commit()

    # A copy without a stored bid is left out on its own, so the settled copy of "open" still counts.
    for key, expected in ((PRICE_TARGET, (3, 2.0)), ("bond:price_target_no", (3, 2.0)), ("copy:alice", (4, 26.5))):
        assert rule.evaluate(db, key, NOW) == "normal"
        row = db.execute("SELECT events, mean FROM learning_rule_journal WHERE strategy_key = ?", (key,)).fetchone()
        assert tuple(row) == expected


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
    add_price_events(db, [125.0] * 40)
    assert rule.is_cut(db, PRICE_TARGET, cut_at)

    rows = db.execute("""
        SELECT decision, events, applied FROM learning_rule_journal WHERE strategy_key = ? ORDER BY id
    """, (PRICE_TARGET,)).fetchall()
    assert rows == [("normal", 0, 0), ("would_halve", 1, 0), ("cut", 30, 1)]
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


@pytest.fixture
def report_path(tmp_path, monkeypatch):
    class ReportClock(datetime):
        next_time = NOW

        @classmethod
        def now(cls, tz):
            now = cls.next_time
            cls.next_time += timedelta(seconds=1)
            return now.astimezone(tz)

    monkeypatch.setenv("CRYPTO_DB_PATH", str(tmp_path / "paper.db"))
    output = tmp_path / "research" / "learning_rule.md"
    monkeypatch.setattr(rule, "DEFAULT_OUTPUT_PATH", output)
    monkeypatch.setattr(rule, "datetime", ReportClock)
    return output


@pytest.mark.parametrize("history_size", [0, 21])
def test_report_discovers_keys_and_persists_current_decisions(price_book, report_path, history_size):
    db = price_book
    db.executescript(COPY_TABLE + """
        CREATE TABLE bond_book_positions (
            market_id TEXT, event_id TEXT, title TEXT, side TEXT, settled_at TEXT, pnl REAL
        );
        INSERT INTO bond_book_positions VALUES
            ('b1', 'e1', 'Will BTC reach $100k?', 'No', NULL, NULL),
            ('b2', 'e1', 'Will BTC reach $100k?', 'Yes', NULL, NULL);
        INSERT INTO copy_book_positions (condition_id, event_slug, wallet_name) VALUES ('c0', '', 'bob');
        INSERT INTO price_target_book_positions VALUES ('p1', '', NULL, NULL);
    """)
    db.execute("UPDATE bond_book_positions SET settled_at = ?, pnl = 2 WHERE side = 'No'", (BEFORE,))
    db.executemany(f"{COPY_INSERT} (?, '', 'alice', ?, -4)",
                   ((f"c{i}", BEFORE) for i in range(1, 31)))
    db.commit()
    for i in range(history_size):
        rule.evaluate(db, f"copy:former-{i}", NOW - timedelta(days=1))

    assert rule.main([]) == 0
    assert rule.main([]) == 0
    current, history = report_path.read_text(encoding="utf-8").split("## Recent journal")
    assert current.strip().splitlines()[-5:] == [
        "| bond:price_target_no | normal | 1 | 2.00 | n/a | 0 | 0 |",
        "| bond:price_target_yes | normal | 0 | n/a | n/a | 0 | 0 |",
        "| copy:alice | cut | 30 | -4.00 | -4.00 | 1 | 0 |",
        "| copy:bob | normal | 0 | n/a | n/a | 0 | 1 |",
        "| price_target | normal | 0 | n/a | n/a | 0 | 0 |",
    ]
    journal = db.execute("""
        SELECT strategy_key, decision, applied, decided_at
        FROM learning_rule_journal WHERE id > ? ORDER BY id
    """, (history_size,)).fetchall()
    assert journal == [
        ("bond:price_target_no", "normal", 0, NOW.isoformat()),
        ("bond:price_target_yes", "normal", 0, NOW.isoformat()),
        ("copy:alice", "cut", 1, NOW.isoformat()),
        ("copy:bob", "normal", 0, NOW.isoformat()),
        (PRICE_TARGET, "normal", 0, NOW.isoformat()),
    ]
    rows = history.splitlines()[4:]
    newest_id = history_size + len(journal)
    assert [int(row.split("|")[1]) for row in rows] == list(range(newest_id, max(0, newest_id - 20), -1))
    assert rows[2].endswith("| copy:alice | cut | 30 | -4.00 | -4.00 | 1 |"
                           " cut: 30 events, mean -4.00, upper90 -4.00 |")


@pytest.mark.parametrize("existing_journal", [False, True])
def test_dry_run_reports_current_decisions_without_writing(price_book, report_path, capsys, existing_journal):
    db = price_book
    if existing_journal:
        rule.evaluate(db, PRICE_TARGET, NOW - timedelta(days=1))
        report_path.parent.mkdir()
        report_path.write_text("previous report\n", encoding="utf-8")
        report_mtime = report_path.stat().st_mtime_ns
    add_price_events(db, [-4.0] * 30)
    database = report_path.parent.parent / "paper.db"
    before = database.read_bytes(), database.stat().st_mtime_ns

    assert rule.main(["--dry-run"]) == 0

    current, history = capsys.readouterr().out.split("## Recent journal")
    assert current.splitlines()[-2] == "| price_target | cut | 30 | -4.00 | -4.00 | 1 | 0 |"
    assert (database.read_bytes(), database.stat().st_mtime_ns) == before
    if existing_journal:
        assert "| price_target | normal | 0 | n/a | n/a | 0 | normal: 0 events |" in history
        assert db.execute("SELECT decision FROM learning_rule_journal").fetchall() == [("normal",)]
        assert report_path.read_text(encoding="utf-8") == "previous report\n"
        assert report_path.stat().st_mtime_ns == report_mtime
    else:
        assert "No journal entries." in history
        assert db.execute("SELECT 1 FROM sqlite_master WHERE name = 'learning_rule_journal'").fetchone() is None
        assert not report_path.parent.exists()


def test_dry_run_does_not_create_missing_database(report_path, tmp_path, capsys):
    assert rule.main(["--dry-run"]) == 1
    assert "unable to open database file" in capsys.readouterr().err
    assert not (tmp_path / "paper.db").exists()
    assert not report_path.parent.exists()


def test_copy_wallet_with_many_open_losers_is_cut(copy_book):
    add_copies(copy_book, [(f"won-{i}", JUDGED, BEFORE, 2.0, None) for i in range(5)])
    add_copies(copy_book, [(f"open-{i}", JUDGED, None, None, 0.20) for i in range(40)])

    assert rule.evaluate(copy_book, "copy:alice", NOW) == "cut"
    assert last_reason(copy_book, "copy:alice") == "cut: 45 events, mean -26.44, upper90 -24.47"


def test_open_copies_without_a_stored_bid_are_left_out_and_counted(copy_book):
    add_copies(copy_book, [(f"won-{i}", JUDGED, BEFORE, 2.0, None) for i in range(5)])
    add_copies(copy_book, [(f"open-{i}", JUDGED, None, None, None) for i in range(40)])

    assert rule.evaluate(copy_book, "copy:alice", NOW) == "normal"
    assert last_reason(copy_book, "copy:alice") == (
        "normal: 5 events, mean 2.00, upper90 2.00, 40 open positions without a stored bid left out"
    )


def test_lucky_match_before_the_event_limit_no_longer_counts(copy_book):
    before_limit = (rule.COPY_JUDGED_FROM - timedelta(seconds=1)).isoformat()
    add_copies(copy_book, [("one-game", before_limit, BEFORE, 2535.84 / 51, None) for _ in range(51)])
    add_copies(copy_book, [(f"loss-{i}", JUDGED, BEFORE, -10.0, None) for i in range(30)])

    assert rule.evaluate(copy_book, "copy:alice", NOW) == "cut"
    assert last_reason(copy_book, "copy:alice") == "cut: 30 events, mean -10.00, upper90 -10.00"


def test_cut_is_decided_only_when_events_cross_a_checkpoint(price_book):
    add_price_events(price_book, [0.0] * 30)
    assert rule.evaluate(price_book, PRICE_TARGET, NOW) == "normal"

    # At 31 events the statistics say cut, but 30 was already decided.
    price_book.execute("UPDATE price_target_book_positions SET pnl = -4")
    add_price_events(price_book, [-4.0])
    assert rule.evaluate(price_book, PRICE_TARGET, NOW) == "would_halve"

    add_price_events(price_book, [-4.0] * 29)
    assert rule.evaluate(price_book, PRICE_TARGET, NOW) == "cut"
    assert last_reason(price_book, PRICE_TARGET) == "cut: 60 events, mean -4.00, upper90 -4.00"


def test_checkpoint_used_before_checkpoints_were_stored_is_not_used_again(price_book):
    add_price_events(price_book, [-1.0] * 29 + [20.0])
    assert rule.evaluate(price_book, PRICE_TARGET, NOW) == "would_halve"
    price_book.execute("DROP TABLE learning_rule_checkpoints")

    price_book.execute("UPDATE price_target_book_positions SET pnl = -4")
    add_price_events(price_book, [-4.0])
    assert rule.evaluate(price_book, PRICE_TARGET, NOW) == "would_halve"

    add_price_events(price_book, [-4.0] * 29)
    assert rule.evaluate(price_book, PRICE_TARGET, NOW) == "cut"


def test_failed_journal_write_does_not_use_up_the_checkpoint(price_book, monkeypatch):
    add_price_events(price_book, [-4.0] * 30)

    def failing_journal(*args):
        raise sqlite3.OperationalError("disk I/O error")

    with monkeypatch.context() as broken:
        broken.setattr(rule, "_journal", failing_journal)
        with pytest.raises(sqlite3.OperationalError):
            rule.evaluate(price_book, PRICE_TARGET, NOW)

    assert rule.evaluate(price_book, PRICE_TARGET, NOW) == "cut"


def test_overlapping_run_waits_and_keeps_the_cut(price_book, tmp_path, monkeypatch):
    add_price_events(price_book, [-4.0] * 30)
    other_run = sqlite3.connect(tmp_path / "paper.db", timeout=0)
    save_journal = rule._journal

    with monkeypatch.context() as overlap:
        def journal_during_other_run(*args):
            overlap.setattr(rule, "_journal", save_journal)
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                rule.evaluate(other_run, PRICE_TARGET, NOW)
            save_journal(*args)

        overlap.setattr(rule, "_journal", journal_during_other_run)
        assert rule.evaluate(price_book, PRICE_TARGET, NOW) == "cut"

    price_book.execute("UPDATE price_target_book_positions SET pnl = 4")
    price_book.commit()
    assert rule.evaluate(other_run, PRICE_TARGET, NOW) == "cut"
    other_run.close()
    assert price_book.execute("SELECT decision FROM learning_rule_journal").fetchall() == [("cut",)]


def test_copy_without_a_bid_does_not_remove_its_event(copy_book):
    add_copies(copy_book, [
        ("game", JUDGED, BEFORE, -30.0, None),
        ("game", JUDGED, None, None, 0.40),
        ("game", JUDGED, None, None, None),
    ])

    assert rule.evaluate(copy_book, "copy:alice", NOW) == "would_halve"
    assert last_reason(copy_book, "copy:alice") == (
        "would_halve: 1 events, mean -40.00, 1 open positions without a stored bid left out"
    )


def test_bid_read_before_the_copy_opened_is_ignored(copy_book):
    after_bid = (NOW - timedelta(hours=23)).isoformat()  # add_copies stores its bids one day before NOW
    add_copies(copy_book, [("won", JUDGED, BEFORE, 2.0, None), ("open", after_bid, None, None, 0.20)])

    assert rule.evaluate(copy_book, "copy:alice", NOW) == "normal"
    assert last_reason(copy_book, "copy:alice") == (
        "normal: 1 events, mean 2.00, 1 open positions without a stored bid left out"
    )


def test_report_shows_the_current_count_of_copies_without_a_bid(copy_book, report_path):
    add_copies(copy_book, [("won", JUDGED, BEFORE, 2.0, None), ("open-1", JUDGED, None, None, None)])
    assert rule.main([]) == 0
    assert "| copy:alice | normal | 1 | 2.00 | n/a | 0 | 1 |" in report_path.read_text(encoding="utf-8")

    add_copies(copy_book, [("open-2", JUDGED, None, None, None)])
    assert rule.main([]) == 0
    assert "| copy:alice | normal | 1 | 2.00 | n/a | 0 | 2 |" in report_path.read_text(encoding="utf-8")


def test_dry_run_without_the_bid_table_treats_open_copies_as_unpriced(copy_book, report_path, capsys):
    add_copies(copy_book, [("won", JUDGED, BEFORE, 2.0, None), ("open", JUDGED, None, None, None)])

    assert rule.main(["--dry-run"]) == 0

    assert "| copy:alice | normal | 1 | 2.00 | n/a | 0 | 1 |" in capsys.readouterr().out
    assert copy_book.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall() == [
        ("copy_book_positions",),
    ]
