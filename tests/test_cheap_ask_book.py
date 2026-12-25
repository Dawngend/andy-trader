"""Tests for the cheap ask paper book."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
import sqlite3
from urllib.parse import parse_qs, urlparse

import pytest

from andy_trader import cheap_ask_book, complete_set
from andy_trader.cheap_ask_book import (
    FEE_PER_CONTRACT,
    MAX_ASK,
    SHARES,
    bet_profit,
    contract_profit,
    format_report,
    initialize_cheap_ask_book,
    round_id_from_round_start,
    run_once,
)
from andy_trader.store import initialize_database
import run_cheap_ask_book

NOW = datetime(2026, 10, 25, 12, 10, 0, tzinfo=UTC)
ROUND_START = datetime(2026, 10, 25, 12, 5, 0, tzinfo=UTC)
ROUND_ID = round_id_from_round_start(ROUND_START)
PRED_CREATED = datetime(2026, 10, 25, 12, 8, 0, tzinfo=UTC)


@pytest.fixture
def db() -> sqlite3.Connection:
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    initialize_database(connection)
    initialize_cheap_ask_book(connection)
    yield connection
    connection.close()


@pytest.fixture(autouse=True)
def no_gamma_result(monkeypatch):
    monkeypatch.setattr(complete_set, "_http_json", lambda url, timeout: [])


@pytest.fixture
def unpaused(monkeypatch):
    monkeypatch.setattr(cheap_ask_book, "PAUSED", False)


def gamma_result(up, down):
    return [{"markets": [{"closed": True, "outcomes": ["Up", "Down"], "outcomePrices": [up, down]}]}]


def insert_decision(connection, prediction_id, *, round_id=ROUND_ID, decision="bet", side="up",
                    decided_at=NOW, ask=0.40, win=None, source=None):
    connection.execute(
        """
        INSERT INTO cheap_ask_decisions
            (prediction_id, round_id, decided_at, side, ask, decision, win, settled_at, result_source)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (prediction_id, round_id, decided_at.isoformat(), side, ask, decision, win,
         NOW.isoformat() if win is not None else None, source),
    )


def insert_prediction(
    connection: sqlite3.Connection,
    *,
    prediction_id: int = 1,
    predictor: str = "fast:continuation",
    instrument: str = "BTC-USD",
    probability_up: float = 0.8,
    reference_price: float = 100_000.0,
    created_at: str = PRED_CREATED.isoformat(),
    resolves_at: str = (ROUND_START + timedelta(minutes=5)).isoformat(),
    round_start: str = ROUND_START.isoformat(),
    outcome_up: int | None = None,
    settled_at: str | None = None,
) -> None:
    features_json = json.dumps({"round_start": round_start})
    connection.execute(
        """
        INSERT INTO crypto_predictions (
            id, predictor, instrument, horizon, probability_up, reference_price,
            mode, features_json, created_at, resolves_at, settled_at, outcome_up
        ) VALUES (?, ?, ?, '2m', ?, ?, 'advisory', ?, ?, ?, ?, ?)
        """,
        (
            prediction_id,
            predictor,
            instrument,
            probability_up,
            reference_price,
            features_json,
            created_at,
            resolves_at,
            settled_at,
            outcome_up,
        ),
    )


def insert_observation(
    connection: sqlite3.Connection,
    *,
    round_id: str = ROUND_ID,
    observed_at: str = (PRED_CREATED + timedelta(seconds=2)).isoformat(),
    up_best_ask: float | None = 0.40,
    down_best_ask: float | None = 0.60,
    up_depth: float | None = 50.0,
    down_depth: float | None = 50.0,
) -> None:
    connection.execute(
        """
        INSERT INTO complete_set_observations (
            round_id, observed_at, target_notional,
            up_best_ask, down_best_ask,
            up_best_ask_depth_shares, down_best_ask_depth_shares,
            up_fill_shares, down_fill_shares
        ) VALUES (?, ?, 10.0, ?, ?, ?, ?, 10.0, 10.0)
        """,
        (round_id, observed_at, up_best_ask, down_best_ask, up_depth, down_depth),
    )


@pytest.mark.usefixtures("unpaused")
def test_qualifying_ask_and_depth_gives_bet(db: sqlite3.Connection) -> None:
    """(a) An ask of 0.40 with 50 shares of depth gives bet."""
    insert_prediction(db, prediction_id=1, probability_up=0.8)
    insert_observation(db, up_best_ask=0.40, up_depth=50.0)

    run_once(db, now=NOW)

    row = db.execute("SELECT * FROM cheap_ask_decisions WHERE prediction_id = 1").fetchone()
    assert row is not None
    assert row["decision"] == "bet"
    assert row["ask"] == 0.40
    assert row["depth"] == 50.0
    assert row["side"] == "up"
    assert row["round_id"] == ROUND_ID


@pytest.mark.usefixtures("unpaused")
def test_ask_too_high(db: sqlite3.Connection) -> None:
    """(b) An ask of 0.75 gives ask_too_high."""
    insert_prediction(db, prediction_id=1, probability_up=0.8)
    insert_observation(db, up_best_ask=0.75, up_depth=50.0)

    run_once(db, now=NOW)

    row = db.execute("SELECT * FROM cheap_ask_decisions WHERE prediction_id = 1").fetchone()
    assert row is not None
    assert row["decision"] == "ask_too_high"
    assert row["ask"] == 0.75
    assert row["depth"] == 50.0


@pytest.mark.usefixtures("unpaused")
def test_thin_book(db: sqlite3.Connection) -> None:
    """(c) An ask of 0.40 with 5 shares gives thin_book."""
    insert_prediction(db, prediction_id=1, probability_up=0.8)
    insert_observation(db, up_best_ask=0.40, up_depth=5.0)

    run_once(db, now=NOW)

    row = db.execute("SELECT * FROM cheap_ask_decisions WHERE prediction_id = 1").fetchone()
    assert row is not None
    assert row["decision"] == "thin_book"
    assert row["ask"] == 0.40
    assert row["depth"] == 5.0


@pytest.mark.usefixtures("unpaused")
def test_no_order_book_within_20_seconds_gives_no_book(db: sqlite3.Connection) -> None:
    """(d) A prediction with no order book within 20 seconds gives no_book."""
    insert_prediction(db, prediction_id=1, probability_up=0.8)
    # Observation is 25 seconds later, which is beyond the 20-second threshold.
    late_obs = (PRED_CREATED + timedelta(seconds=25)).isoformat()
    insert_observation(db, observed_at=late_obs, up_best_ask=0.40, up_depth=50.0)

    run_once(db, now=NOW)

    row = db.execute("SELECT * FROM cheap_ask_decisions WHERE prediction_id = 1").fetchone()
    assert row is not None
    assert row["decision"] == "no_book"
    assert row["ask"] is None
    assert row["depth"] is None
    assert row["side"] == "up"


@pytest.mark.usefixtures("unpaused")
def test_down_side_uses_down_ask_and_depth(db: sqlite3.Connection) -> None:
    """(e) The down side uses the down ask and down depth."""
    insert_prediction(db, prediction_id=1, probability_up=0.2)
    insert_observation(
        db,
        up_best_ask=0.85,
        up_depth=100.0,
        down_best_ask=0.35,
        down_depth=25.0,
    )

    run_once(db, now=NOW)

    row = db.execute("SELECT * FROM cheap_ask_decisions WHERE prediction_id = 1").fetchone()
    assert row is not None
    assert row["side"] == "down"
    assert row["ask"] == 0.35
    assert row["depth"] == 25.0
    assert row["decision"] == "bet"


@pytest.mark.usefixtures("unpaused")
def test_prediction_already_decided_is_not_decided_twice(db: sqlite3.Connection) -> None:
    """(f) A prediction already decided is not decided twice."""
    insert_prediction(db, prediction_id=1, probability_up=0.8)
    insert_observation(db, up_best_ask=0.40, up_depth=50.0)

    run_once(db, now=NOW)
    assert db.execute("SELECT COUNT(*) FROM cheap_ask_decisions").fetchone()[0] == 1

    first_row = dict(db.execute("SELECT * FROM cheap_ask_decisions WHERE prediction_id = 1").fetchone())

    # Add a newer observation with a different ask, then run again
    insert_observation(
        db,
        observed_at=(PRED_CREATED + timedelta(seconds=5)).isoformat(),
        up_best_ask=0.99,
        up_depth=100.0,
    )
    run_once(db, now=NOW + timedelta(minutes=1))

    assert db.execute("SELECT COUNT(*) FROM cheap_ask_decisions").fetchone()[0] == 1
    second_row = dict(db.execute("SELECT * FROM cheap_ask_decisions WHERE prediction_id = 1").fetchone())
    assert first_row == second_row


def test_settlement_uses_polymarket_and_rescores_an_old_row(db, monkeypatch):
    db.execute("ALTER TABLE cheap_ask_decisions DROP COLUMN result_source")
    insert_prediction(db, prediction_id=1, outcome_up=1)
    db.executemany(
        """
        INSERT INTO cheap_ask_decisions
            (prediction_id, round_id, decided_at, side, decision, win, settled_at)
        VALUES (?, ?, ?, ?, 'bet', ?, ?)
        """,
        [
            (1, ROUND_ID, PRED_CREATED.isoformat(), "up", None, None),
            (2, ROUND_ID, PRED_CREATED.isoformat(), "down", 0, PRED_CREATED.isoformat()),
        ],
    )
    calls = []

    def fetch(url, timeout):
        assert not db.in_transaction
        parsed = urlparse(url)
        assert parsed.netloc == "gamma-api.polymarket.com"
        assert parsed.path == "/events"
        assert parse_qs(parsed.query) == {"slug": [ROUND_ID], "closed": ["true"]}
        calls.append(url)
        return gamma_result("0", "1")

    monkeypatch.setattr(complete_set, "_http_json", fetch)
    run_once(db, now=NOW)
    run_once(db, now=NOW + timedelta(minutes=1))

    assert len(calls) == 1
    assert list(map(tuple, db.execute(
        "SELECT win, settled_at, result_source FROM cheap_ask_decisions ORDER BY prediction_id"
    ))) == [(0, NOW.isoformat(), "polymarket"), (1, NOW.isoformat(), "polymarket")]


def test_failed_and_unresolved_rounds_stay_open_and_are_retried(db, monkeypatch):
    unresolved, failed, resolved = [
        round_id_from_round_start(ROUND_START - timedelta(minutes=minutes)) for minutes in (0, 5, 10)
    ]
    for row_id, slug in enumerate((unresolved, failed, resolved), 1):
        insert_decision(db, row_id, round_id=slug, decided_at=NOW - timedelta(minutes=row_id))

    def fetch(url, timeout):
        assert not db.in_transaction
        slug = parse_qs(urlparse(url).query)["slug"][0]
        if slug == failed:
            raise complete_set.CompleteSetError("request timed out")
        if slug == unresolved:
            return gamma_result("0.5", "0.5")
        return gamma_result("1", "0")

    monkeypatch.setattr(complete_set, "_http_json", fetch)
    run_once(db, now=NOW)

    assert list(map(tuple, db.execute(
        "SELECT win, settled_at, result_source FROM cheap_ask_decisions ORDER BY prediction_id"
    ))) == [(None, None, None), (None, None, None), (1, NOW.isoformat(), "polymarket")]

    monkeypatch.setattr(complete_set, "_http_json", lambda url, timeout: gamma_result("0", "1"))
    run_once(db, now=NOW + timedelta(minutes=1))
    assert [row[0] for row in db.execute("SELECT win FROM cheap_ask_decisions ORDER BY prediction_id")] == [0, 0, 1]


@pytest.mark.parametrize("bet_count", [38, 41])
def test_result_request_limit_prioritizes_bets_then_newest_rounds(db, monkeypatch, bet_count):
    slugs = [round_id_from_round_start(ROUND_START + timedelta(minutes=5 * i))
             for i in range(bet_count + 3)]
    for i, slug in enumerate(slugs):
        insert_decision(db, i + 1, round_id=slug, decided_at=NOW + timedelta(minutes=i),
                        decision="bet" if i < bet_count else "thin_book")
    insert_decision(db, len(slugs) + 1, round_id=slugs[bet_count - 1], decision="thin_book")
    calls = []

    def fetch(url, timeout):
        calls.append(parse_qs(urlparse(url).query)["slug"][0])
        return gamma_result("1", "0")

    monkeypatch.setattr(complete_set, "_http_json", fetch)
    run_once(db, now=NOW)

    assert calls == (slugs[:bet_count][::-1] + slugs[bet_count:][::-1])[:40]
    assert db.execute(
        "SELECT COUNT(*) FROM cheap_ask_decisions WHERE result_source = 'polymarket'"
    ).fetchone()[0] == 41


def test_paused_pass_scores_old_bets_without_recording_new_decisions(db, monkeypatch):
    insert_prediction(db, prediction_id=1)
    insert_observation(db)
    insert_decision(db, 2)
    monkeypatch.setattr(complete_set, "_http_json", lambda url, timeout: gamma_result("1", "0"))

    run_once(db, now=NOW)

    assert list(map(tuple, db.execute("SELECT prediction_id, win, result_source FROM cheap_ask_decisions"))) == [
        (2, 1, "polymarket"),
    ]


def test_report_profit_calculation(db: sqlite3.Connection) -> None:
    """(h) The report profit for a winning bet at ask 0.40 is 10 * 0.60 - 10 * 0.02."""
    expected_profit = 10 * 0.60 - 10 * 0.02
    calculated = bet_profit(win=1, ask=0.40)
    assert calculated == pytest.approx(expected_profit)
    assert contract_profit(win=1, ask=0.40) == pytest.approx(0.60 - 0.02)

    insert_decision(db, 1, win=1, source="polymarket")
    insert_decision(db, 2, win=0)
    insert_decision(db, 3)
    insert_decision(db, 4, decision="ask_too_high", ask=0.80, win=1, source="polymarket")
    insert_decision(db, 5, decision="ask_too_high", ask=0.90, win=0)

    report_text = format_report(db)
    assert "  bet: 1\n" in report_text
    assert "  ask_too_high: 1\n" in report_text
    assert "Old bets waiting for a Polymarket result: 2" in report_text
    assert "Average profit per contract: +0.5800" in report_text
    assert "Bets so far: 1 of 100 needed for a first verdict" in report_text
    assert "Number of rows: 1\n  Hit rate: 1.000\n  Average ask: 0.800" in report_text


def test_report_ignores_settled_rows_with_no_ask(db: sqlite3.Connection) -> None:
    """A settled ask_too_high row whose ask is missing must not crash the report."""
    insert_decision(db, 1, decision="ask_too_high", ask=None, win=1, source="polymarket")

    report_text = format_report(db)
    assert "ask_too_high: 1" in report_text
    assert "Hit rate: n/a" in report_text
    assert "Average ask: n/a" in report_text


@pytest.mark.parametrize("win, expected_profit", [(1, "+0.5800"), (0, "-0.4200")])
def test_report_single_bet_has_no_half_averages(
    db: sqlite3.Connection, win: int, expected_profit: str,
) -> None:
    db.execute(
        """
        INSERT INTO cheap_ask_decisions
            (prediction_id, decided_at, ask, decision, win, settled_at, result_source)
        VALUES (1, ?, 0.40, 'bet', ?, ?, 'polymarket')
        """,
        (PRED_CREATED.isoformat(), win, NOW.isoformat()),
    )

    report = format_report(db)

    assert "Number of bets: 1" in report
    assert f"Average profit per contract: {expected_profit}" in report
    assert "First half average profit: n/a" in report
    assert "Second half average profit: n/a" in report


@pytest.mark.parametrize("n_bets, expected_second_half", [(2, "-0.5200"), (3, "-0.0700")])
def test_report_half_averages_use_separate_ordered_bets(
    db: sqlite3.Connection, n_bets: int, expected_second_half: str,
) -> None:
    rows = [
        (3, "2026-10-25T12:01:00+00:00", 0.40, 1, NOW.isoformat()),
        (2, "2026-10-25T12:02:00+00:00", 0.50, 0, NOW.isoformat()),
        (1, "2026-10-25T12:03:00+00:00", 0.60, 1, NOW.isoformat()),
    ]
    db.executemany(
        """
        INSERT INTO cheap_ask_decisions
            (prediction_id, decided_at, ask, decision, win, settled_at, result_source)
        VALUES (?, ?, ?, 'bet', ?, ?, 'polymarket')
        """,
        list(reversed(rows[:n_bets])),
    )

    report = format_report(db)

    assert f"Number of bets: {n_bets}" in report
    assert "First half average profit: +0.5800" in report
    assert f"Second half average profit: {expected_second_half}" in report


def test_report_empty_book_shows_not_available(db: sqlite3.Connection) -> None:
    """No settled bets yet must read n/a, never fabricated zeros."""
    report_text = format_report(db)

    assert "Number of bets: 0" in report_text
    assert "Bets so far: 0 of 100 needed for a first verdict" in report_text
    assert "Hit rate: 0.000" not in report_text
    assert "Average ask: 0.000" not in report_text
    assert "Average profit per contract: +0.0000" not in report_text
    assert "95% bootstrap interval: [+0.0000, +0.0000]" not in report_text
    assert report_text.count("Hit rate: n/a") == 2
    assert "Average profit per contract: n/a" in report_text
    assert "95% bootstrap interval: n/a" in report_text
    assert "First half average profit: n/a" in report_text
    assert "Second half average profit: n/a" in report_text


@pytest.mark.usefixtures("unpaused")
def test_running_twice_in_a_row_changes_nothing(db: sqlite3.Connection) -> None:
    """(i) Running twice in a row changes nothing."""
    insert_prediction(db, prediction_id=1, probability_up=0.8, created_at=PRED_CREATED.isoformat(), outcome_up=1)
    insert_prediction(
        db,
        prediction_id=2,
        probability_up=0.2,
        created_at=(PRED_CREATED - timedelta(minutes=1)).isoformat(),
        outcome_up=0,
    )
    insert_observation(db, up_best_ask=0.40, down_best_ask=0.40, up_depth=50.0, down_depth=50.0)

    run_once(db, now=NOW)
    rows_after_first = [
        tuple(r) for r in db.execute("SELECT * FROM cheap_ask_decisions ORDER BY prediction_id").fetchall()
    ]

    run_once(db, now=NOW)
    rows_after_second = [
        tuple(r) for r in db.execute("SELECT * FROM cheap_ask_decisions ORDER BY prediction_id").fetchall()
    ]

    assert rows_after_first == rows_after_second


def test_cli_report(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    db_file = tmp_path / "test_cli.db"
    with sqlite3.connect(db_file) as connection:
        connection.row_factory = sqlite3.Row
        initialize_database(connection)
        initialize_cheap_ask_book(connection)
        insert_decision(connection, 1, win=1, source="polymarket")
        connection.commit()

    monkeypatch.setattr(run_cheap_ask_book, "LOCK_PATH", tmp_path / ".test.lock")
    monkeypatch.setattr(run_cheap_ask_book, "JOURNAL_PATH", tmp_path / ".test.jsonl")

    exit_code = run_cheap_ask_book.main(["--database", str(db_file), "--report"])
    assert exit_code == 0
    captured = capsys.readouterr()
    assert "Cheap Ask Paper Book Report" in captured.out
    assert "Bets so far: 1 of 100 needed for a first verdict" in captured.out


@pytest.mark.usefixtures("unpaused")
def test_candidate_skipped_while_within_book_window_then_decided(db: sqlite3.Connection) -> None:
    """A prediction created recently is not prematurely marked no_book while its 20s window is open."""
    insert_prediction(db, prediction_id=1, probability_up=0.8, created_at=PRED_CREATED.isoformat())

    # Run at now = 5s after created_at with no book yet: should not write any decision
    run_once(db, now=PRED_CREATED + timedelta(seconds=5))
    assert db.execute("SELECT COUNT(*) FROM cheap_ask_decisions").fetchone()[0] == 0

    # Observation arrives 8 seconds after created_at
    insert_observation(
        db,
        observed_at=(PRED_CREATED + timedelta(seconds=8)).isoformat(),
        up_best_ask=0.40,
        up_depth=50.0,
    )

    # Run again at now = 10s: observation is picked up and decision is bet
    run_once(db, now=PRED_CREATED + timedelta(seconds=10))
    row = db.execute("SELECT * FROM cheap_ask_decisions WHERE prediction_id = 1").fetchone()
    assert row is not None
    assert row["decision"] == "bet"


@pytest.mark.usefixtures("unpaused")
def test_candidate_marked_no_book_after_window_closes(db: sqlite3.Connection) -> None:
    """A prediction with no book is marked no_book once the 20s window has expired."""
    insert_prediction(db, prediction_id=1, probability_up=0.8, created_at=PRED_CREATED.isoformat())

    # Run at now = 21s after created_at with no book: window has closed
    run_once(db, now=PRED_CREATED + timedelta(seconds=21))
    row = db.execute("SELECT * FROM cheap_ask_decisions WHERE prediction_id = 1").fetchone()
    assert row is not None
    assert row["decision"] == "no_book"


@pytest.mark.usefixtures("unpaused")
def test_bad_prediction_rows_handled_gracefully(db: sqlite3.Connection) -> None:
    """Corrupted round_start, numeric string round_start, and null probability_up do not crash run_once."""
    # Recreate crypto_predictions with nullable probability_up to test missing probability_up
    db.execute("DROP TABLE crypto_predictions")
    db.execute(
        """
        CREATE TABLE crypto_predictions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            predictor TEXT NOT NULL,
            instrument TEXT NOT NULL,
            horizon TEXT NOT NULL,
            probability_up REAL,
            reference_price REAL NOT NULL,
            mode TEXT NOT NULL,
            features_json TEXT,
            created_at TEXT NOT NULL,
            resolves_at TEXT NOT NULL,
            settled_at TEXT,
            settle_price REAL,
            outcome_up INTEGER,
            settle_note TEXT
        )
        """
    )

    # Row 1: numeric string round_start (e.g. "1761393900")
    insert_prediction(
        db,
        prediction_id=1,
        probability_up=0.8,
        round_start="1761393900",
        created_at=PRED_CREATED.isoformat(),
    )
    insert_observation(
        db,
        round_id="btc-updown-5m-1761393900",
        observed_at=(PRED_CREATED + timedelta(seconds=5)).isoformat(),
        up_best_ask=0.40,
        up_depth=50.0,
    )

    # Row 2: probability_up is NULL
    db.execute(
        """
        INSERT INTO crypto_predictions (
            id, predictor, instrument, horizon, probability_up, reference_price,
            mode, features_json, created_at, resolves_at, settled_at, outcome_up
        ) VALUES (2, 'fast:continuation', 'BTC-USD', '2m', NULL, 100000.0, 'advisory',
                 '{"round_start": "1761393900"}', ?, ?, NULL, NULL)
        """,
        (PRED_CREATED.isoformat(), (PRED_CREATED + timedelta(minutes=5)).isoformat()),
    )

    # Row 3: corrupted round_start string that cannot be parsed
    insert_prediction(
        db,
        prediction_id=3,
        probability_up=0.8,
        round_start="not-a-timestamp",
        created_at=PRED_CREATED.isoformat(),
    )

    # Run once well after window closes
    run_once(db, now=NOW)

    row1 = db.execute("SELECT * FROM cheap_ask_decisions WHERE prediction_id = 1").fetchone()
    assert row1 is not None
    assert row1["round_id"] == "btc-updown-5m-1761393900"
    assert row1["decision"] == "bet"

    row2 = db.execute("SELECT * FROM cheap_ask_decisions WHERE prediction_id = 2").fetchone()
    assert row2 is not None
    assert row2["decision"] == "no_book"

    row3 = db.execute("SELECT * FROM cheap_ask_decisions WHERE prediction_id = 3").fetchone()
    assert row3 is not None
    assert row3["decision"] == "no_book"

    # A prediction with no side must never be scored as a win or a loss.
    db.execute("UPDATE crypto_predictions SET outcome_up = 0 WHERE id = 2")
    run_once(db, now=NOW)
    row2 = db.execute("SELECT * FROM cheap_ask_decisions WHERE prediction_id = 2").fetchone()
    assert row2["win"] is None


def test_cli_report_when_lock_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    lock_file = tmp_path / ".test.lock"
    lock_file.write_text("existing-token")

    monkeypatch.setattr(run_cheap_ask_book, "LOCK_PATH", lock_file)
    monkeypatch.setattr(run_cheap_ask_book, "JOURNAL_PATH", tmp_path / ".test.jsonl")

    exit_code = run_cheap_ask_book.main(["--report"])
    assert exit_code == 0
    captured = capsys.readouterr()
    assert "Book is busy, try again." in captured.out


def test_bootstrap_interval_indices() -> None:
    from andy_trader.cheap_ask_book import compute_bootstrap_interval
    profits = list(range(100))
    low, high = compute_bootstrap_interval(profits, resamples=2000, seed=42)
    assert low < high


def test_no_load_env_file() -> None:
    import inspect
    import run_cheap_ask_book
    source = inspect.getsource(run_cheap_ask_book)
    assert "load_env_file" not in source
