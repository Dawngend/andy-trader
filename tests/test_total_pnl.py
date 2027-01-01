"""Tests for Total Paper P&L Report across all books."""
from datetime import UTC, datetime, timedelta
from pathlib import Path
import pytest

from andy_trader import acct500_copy, cheap_ask_book, weather
from andy_trader.store import connect
from andy_trader.total_pnl import (
    GroupResult,
    _table_exists,
    collect_all_groups,
    collect_crypto_portfolios,
    collect_complete_set,
    collect_polymarket_books,
    collect_total,
    compute_return_pct,
    compute_pnl_changes,
    create_snapshot_table,
    ensure_baseline,
    format_pnl_change_line,
    format_report,
    format_table,
    format_zero_point_section,
    get_baseline,
    record_snapshot,
    set_baseline,
)
import run_total_pnl as runner

NOW = datetime(2026, 10, 28, 12, 0, 0, tzinfo=UTC)


def setup_test_database(conn):
    """Set up a database with fake rows across groups, including a missing group

    and a portfolio pair with no equity row yet.
    """
    # 1. Crypto paper portfolios: paper_portfolio_state and paper_equity_curve
    conn.execute(
        """
        CREATE TABLE paper_portfolio_state (
            predictor TEXT NOT NULL,
            instrument TEXT NOT NULL,
            starting_cash REAL NOT NULL,
            cash REAL NOT NULL,
            position_qty REAL NOT NULL,
            avg_entry_price REAL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (predictor, instrument)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE paper_equity_curve (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            predictor TEXT NOT NULL,
            instrument TEXT NOT NULL,
            cash REAL NOT NULL,
            position_qty REAL NOT NULL,
            mark_price REAL NOT NULL,
            position_value REAL NOT NULL,
            equity REAL NOT NULL,
            recorded_at TEXT NOT NULL
        )
        """
    )

    # probe has two instruments: BTC-USD (has equity curve) and ETH-USD (no equity curve yet)
    conn.execute(
        "INSERT INTO paper_portfolio_state VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("probe", "BTC-USD", 1000.0, 950.0, 0.05, 1000.0, NOW.isoformat()),
    )
    conn.execute(
        "INSERT INTO paper_portfolio_state VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("probe", "ETH-USD", 1000.0, 1000.0, 0.0, None, NOW.isoformat()),
    )
    # latest equity for probe BTC-USD: 1100.0 (+100 gain)
    conn.execute(
        "INSERT INTO paper_equity_curve (predictor, instrument, cash, position_qty, mark_price, position_value, equity, recorded_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        ("probe", "BTC-USD", 950.0, 0.05, 3000.0, 150.0, 1100.0, (NOW - timedelta(minutes=10)).isoformat()),
    )

    # trend40 has one instrument: BTC-USD (has equity curve: 450.0, -50 loss)
    conn.execute(
        "INSERT INTO paper_portfolio_state VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("trend40", "BTC-USD", 500.0, 500.0, 0.0, None, NOW.isoformat()),
    )
    conn.execute(
        "INSERT INTO paper_equity_curve (predictor, instrument, cash, position_qty, mark_price, position_value, equity, recorded_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        ("trend40", "BTC-USD", 450.0, 0.0, 0.0, 0.0, 450.0, (NOW - timedelta(minutes=5)).isoformat()),
    )

    # 2. Complete set: complete_set_paper_account and complete_set_paper_trades
    conn.execute(
        """
        CREATE TABLE complete_set_paper_account (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            cash REAL NOT NULL,
            starting_cash REAL NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE complete_set_paper_trades (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            round_id TEXT NOT NULL,
            opened_at TEXT NOT NULL,
            total_debit REAL NOT NULL,
            settled_at TEXT,
            pnl REAL
        )
        """
    )
    # Starting cash 200, current cash 180 (30 held in open trade, 20 spent on settled trade which paid 30)
    conn.execute(
        "INSERT INTO complete_set_paper_account VALUES (1, 180.0, 200.0, ?)",
        (NOW.isoformat(),),
    )
    # 1 open trade holding 30.0 cash
    conn.execute(
        "INSERT INTO complete_set_paper_trades (round_id, opened_at, total_debit, settled_at, pnl) "
        "VALUES ('r_open', ?, 30.0, NULL, NULL)",
        ((NOW - timedelta(minutes=15)).isoformat(),),
    )
    # 1 settled trade (+10.0 pnl)
    conn.execute(
        "INSERT INTO complete_set_paper_trades (round_id, opened_at, total_debit, settled_at, pnl) "
        "VALUES ('r_settled', ?, 20.0, ?, 10.0)",
        ((NOW - timedelta(hours=1)).isoformat(), (NOW - timedelta(minutes=30)).isoformat()),
    )

    # 3. Polymarket paper books:
    # bond_book exists: 1 settled (+15.0 pnl), 1 open (fill_price=0.90, shares=10, fee=1.0 -> open_cost 10.0)
    conn.execute(
        """
        CREATE TABLE bond_book_positions (
            market_id TEXT NOT NULL, event_id TEXT NOT NULL, title TEXT NOT NULL,
            side TEXT NOT NULL, entry_band TEXT NOT NULL, fill_price REAL NOT NULL,
            fee REAL NOT NULL, shares REAL NOT NULL, opened_at TEXT NOT NULL,
            ends_at TEXT NOT NULL, settled_at TEXT, win INTEGER, pnl REAL
        )
        """
    )
    conn.execute(
        "INSERT INTO bond_book_positions VALUES ('m1', 'e1', 'T1', 'Yes', 'b', 0.90, 1.0, 10, ?, ?, ?, 1, 15.0)",
        (NOW.isoformat(), NOW.isoformat(), (NOW - timedelta(hours=2)).isoformat()),
    )
    conn.execute(
        "INSERT INTO bond_book_positions VALUES ('m2', 'e2', 'T2', 'No', 'b', 0.90, 1.0, 10, ?, ?, NULL, NULL, NULL)",
        ((NOW - timedelta(minutes=20)).isoformat(), NOW.isoformat()),
    )

    # copy_book exists: 1 settled (-5.0 pnl), 0 open
    conn.execute(
        """
        CREATE TABLE copy_book_positions (
            wallet_name TEXT NOT NULL, wallet TEXT NOT NULL, tx_hash TEXT NOT NULL,
            token_id TEXT NOT NULL, condition_id TEXT NOT NULL, title TEXT NOT NULL,
            outcome TEXT NOT NULL, their_price REAL NOT NULL, their_timestamp INTEGER NOT NULL,
            fill_price REAL NOT NULL, fee REAL NOT NULL, shares REAL NOT NULL,
            opened_at TEXT NOT NULL, delay_seconds REAL NOT NULL, settled_at TEXT, win INTEGER, pnl REAL
        )
        """
    )
    conn.execute(
        "INSERT INTO copy_book_positions VALUES ('w1', '0x1', '0xtx', 'tok', 'c1', 'T3', 'Yes', 0.8, 100, 0.8, 0.5, 10, ?, 2.0, ?, 0, -5.0)",
        (NOW.isoformat(), (NOW - timedelta(hours=1)).isoformat()),
    )

    # Note: price_target_book_positions is intentionally omitted (missing group)
    conn.commit()


def test_group_sums_and_total_row(tmp_path):
    db_path = tmp_path / "test_total_pnl.db"
    with connect(db_path) as conn:
        setup_test_database(conn)
        groups = collect_all_groups(conn)

    by_name = {g.name: g for g in groups}

    # Verify probe: BTC-USD marked at 1100.0, ETH-USD counted at starting cash (1000.0) -> value 2100.0
    probe = by_name["probe"]
    assert probe.starting_cash == 2000.0
    assert probe.value == 2100.0
    assert probe.pnl == 100.0
    assert probe.open_cost == 0.0
    assert "no equity row yet" in probe.note
    assert "ETH-USD" in probe.note
    assert probe.newest_time is not None

    # Verify trend40: BTC-USD marked at 450.0 -> value 450.0, starting 500.0 -> pnl -50.0
    trend40 = by_name["trend40"]
    assert trend40.starting_cash == 500.0
    assert trend40.value == 450.0
    assert trend40.pnl == -50.0
    assert trend40.open_cost == 0.0
    assert trend40.note == "funding included"

    # Verify complete_set: cash 180 + open_cost 30 -> value 210.0, starting 200.0 -> pnl +10.0
    cs = by_name["complete_set"]
    assert cs.starting_cash == 200.0
    assert cs.value == 210.0
    assert cs.pnl == 10.0
    assert cs.open_cost == 30.0
    assert cs.settled_count == 1
    assert cs.open_count == 1

    # Verify bond_book: starting_cash and value are None; settled pnl = 15.0, open_cost = 0.90*10 + 1.0 = 10.0
    bb = by_name["bond_book"]
    assert bb.starting_cash is None
    assert bb.value is None
    assert bb.pnl == 15.0
    assert bb.open_cost == 10.0
    assert bb.settled_count == 1
    assert bb.open_count == 1

    # Verify copy_book: settled pnl = -5.0, open_cost = 0.0
    cb = by_name["copy_book"]
    assert cb.starting_cash is None
    assert cb.value == 0.0
    assert cb.note == "settled -$5.00, open $0.00 at best bid; one copy per bet"
    assert cb.pnl == -5.0
    assert cb.open_cost == 0.0
    assert cb.settled_count == 1
    assert cb.open_count == 0

    # Verify missing price_target_book: zeros and "no table yet"
    pt = by_name["price_target_book"]
    assert pt.starting_cash is None
    assert pt.value is None
    assert pt.pnl == 0.0
    assert pt.open_cost == 0.0
    assert pt.settled_count == 0
    assert pt.open_count == 0
    assert pt.note == "no table yet"
    assert {"cheap_ask_book", "weather_book"}.isdisjoint(by_name)

    # Verify TOTAL row:
    # Groups with starting cash: probe (2000), trend40 (500), complete_set (200) -> 2700.0
    # Total pnl across ALL groups: 100 (probe) - 50 (trend40) + 10 (cs) + 15 (bb) - 5 (cb) + 0 (pt) = 70.0
    # Total value: starting cash + total pnl = 2700.0 + 70.0 = 2770.0
    # Total open cost: 30 (cs) + 10 (bb) = 40.0
    total = by_name["TOTAL"]
    assert total.starting_cash == 2700.0
    assert total.value == 2770.0
    assert total.pnl == 70.0
    assert total.open_cost == 40.0
    assert total.settled_count == 3
    assert total.open_count == 2


def test_report_includes_both_trend_books_with_separate_pnl(tmp_path):
    with connect(tmp_path / "trend_books.db") as conn:
        setup_test_database(conn)
        conn.execute(
            "INSERT INTO paper_portfolio_state VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("trend_vote", "BTC-USD", 1000.0, 1125.0, 0.0, None, NOW.isoformat()),
        )
        conn.execute(
            "INSERT INTO paper_equity_curve "
            "(predictor, instrument, cash, position_qty, mark_price, position_value, equity, recorded_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("trend_vote", "BTC-USD", 1125.0, 0.0, 100.0, 0.0, 1125.0, NOW.isoformat()),
        )
        conn.commit()
        groups = collect_all_groups(conn)
        by_name = {group.name: group for group in groups}
        assert by_name["trend40"].pnl == -50.0
        assert by_name["trend_vote"].starting_cash == 1000.0
        assert by_name["trend_vote"].value == 1125.0
        assert by_name["trend_vote"].pnl == 125.0
        assert by_name["TOTAL"].pnl == 195.0
        report = format_report(conn, groups=groups, recorded_at=NOW.isoformat(), current_time=NOW)
        rows = [line for line in report.splitlines() if line.startswith("| trend")]
        assert len(rows) == 2
        assert rows[0].startswith("| trend40 |")
        assert rows[1].startswith("| trend_vote |")
        assert "$450.00" in rows[0] and "-$50.00" in rows[0]
        assert "$1,125.00" in rows[1] and "+$125.00" in rows[1]


def test_report_keeps_last_mark_for_paused_probe_book(tmp_path):
    last_mark = (NOW - timedelta(days=30)).isoformat()
    with connect(tmp_path / "paused_probe.db") as conn:
        setup_test_database(conn)
        conn.execute(
            "INSERT INTO paper_portfolio_state VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("probe_x10", "BTC-USD", 1000.0, 925.0, 0.0, None, last_mark),
        )
        conn.execute(
            "INSERT INTO paper_equity_curve "
            "(predictor, instrument, cash, position_qty, mark_price, position_value, equity, recorded_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("probe_x10", "BTC-USD", 925.0, 0.0, 100.0, 0.0, 925.0, last_mark),
        )
        conn.commit()
        groups = collect_all_groups(conn)
        report = format_report(conn, groups=groups, recorded_at=NOW.isoformat(), current_time=NOW)
        row = next(line for line in report.splitlines() if line.startswith("| probe_x10 |"))
        assert f"| $925.00 | -$75.00 |" in row
        assert last_mark in row


def test_account_book_has_own_row_and_leaves_total_unchanged(tmp_path):
    with connect(tmp_path / "acct500.db") as conn:
        setup_test_database(conn)
        old_total = next(g for g in collect_all_groups(conn) if g.name == "TOTAL")
        for coin in ("BTC", "ETH", "SOL", "XRP", "DOGE", "ADA", "AVAX", "LINK"):
            conn.execute(
                "INSERT INTO paper_portfolio_state VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("acct500", f"{coin}-USD", 62.5, 65.0, 0.0, None, NOW.isoformat()),
            )
            conn.execute(
                "INSERT INTO paper_equity_curve "
                "(predictor, instrument, cash, position_qty, mark_price, position_value, equity, recorded_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                ("acct500", f"{coin}-USD", 65.0, 0.0, 100.0, 0.0, 65.0, NOW.isoformat()),
            )
        conn.commit()
        groups = collect_all_groups(conn)
        account = next(g for g in groups if g.name == "acct500")
        assert account.starting_cash == 500.0
        assert account.pnl == 20.0
        assert account.note == "separate 500 dollar test account; funding included"

        total = next(g for g in groups if g.name == "TOTAL")
        assert total == old_total
        assert "acct500" not in total.note

        report = format_report(conn, groups=groups, recorded_at=NOW.isoformat(), current_time=NOW)
        names = [line.split("|")[1].strip() for line in report.splitlines() if line.startswith("| ")]
        assert names.index("trend40") < names.index("acct500")


def test_percent_return_covers_the_same_books_as_the_total_pnl(tmp_path):
    db_path = tmp_path / "test_ret_pct.db"
    with connect(db_path) as conn:
        setup_test_database(conn)
        groups = collect_all_groups(conn)

    # TOTAL P&L covers every counted book: 100 - 50 + 10 + 15 - 5 + 0 = 70.0
    # Base: starting cash 2000 + 500 + 200 = 2700.0, no open copy positions
    # Expected return = (70.0 / 2700.0) * 100 = 2.5926...%
    ret_pct = compute_return_pct(groups)
    assert ret_pct == pytest.approx(70.0 / 2700.0 * 100)

    total = next(g for g in groups if g.name == "TOTAL")
    assert "+2.59% on base $2,700.00" in total.note
    for name in ("probe", "trend40", "complete_set", "bond_book", "price_target_book", "copy_book"):
        assert name in total.note


def test_three_hour_change_from_two_stored_snapshots(tmp_path):
    db_path = tmp_path / "test_history.db"
    with connect(db_path) as conn:
        setup_test_database(conn)
        create_snapshot_table(conn)

        # Snapshot 1 recorded 3 hours ago: total pnl was 50.0
        t1 = (NOW - timedelta(hours=3)).isoformat()
        conn.execute(
            """
            INSERT INTO total_pnl_snapshots
                (recorded_at, group_name, starting_cash, value, pnl, open_cost)
            VALUES (?, 'TOTAL', 2700.0, 2750.0, 50.0, 40.0)
            """,
            (t1,),
        )

        # Snapshot 2 recorded now: total pnl is 70.0
        t2 = NOW.isoformat()
        conn.execute(
            """
            INSERT INTO total_pnl_snapshots
                (recorded_at, group_name, starting_cash, value, pnl, open_cost)
            VALUES (?, 'TOTAL', 2700.0, 2760.0, 70.0, 40.0)
            """,
            (t2,),
        )
        conn.commit()

        changes = compute_pnl_changes(conn, current_pnl=70.0, current_time=NOW)

    # 3-hour change: 70.0 - 50.0 = 20.0
    assert changes["3h"] == pytest.approx(20.0)
    # The 3-hour-old snapshot is also at or before the 30m cutoff
    assert changes["30m"] == pytest.approx(20.0)
    # 24 hours has no snapshot at or before its cutoff
    assert changes["24h"] is None

    line = format_pnl_change_line(changes)
    assert "last 30 minutes: +$20.00" in line
    assert "last 3 hours: +$20.00" in line
    assert "last 24 hours: not enough history" in line


@pytest.mark.parametrize("previous_pnl", [50.0, -50.0])
def test_report_without_current_total_does_not_invent_a_change(tmp_path, previous_pnl):
    with connect(tmp_path / "missing_total.db") as conn:
        create_snapshot_table(conn)
        snapshot_time = (NOW - timedelta(hours=24)).isoformat()
        conn.execute(
            "INSERT INTO total_pnl_snapshots VALUES (?, 'TOTAL', 100.0, ?, ?, 0.0)",
            (snapshot_time, 100.0 + previous_pnl, previous_pnl),
        )

        report = format_report(conn, groups=[], recorded_at=NOW.isoformat(), current_time=NOW)

        change_line = next(line for line in report.splitlines() if line.startswith("Change in total pnl:"))
        assert change_line == "Change in total pnl: not available (current total P&L is missing)"
        assert f"| {snapshot_time} |" in report


def test_report_with_zero_current_total_still_calculates_changes(tmp_path):
    with connect(tmp_path / "zero_total.db") as conn:
        create_snapshot_table(conn)
        conn.execute(
            "INSERT INTO total_pnl_snapshots VALUES (?, 'TOTAL', 100.0, 150.0, 50.0, 0.0)",
            ((NOW - timedelta(hours=24)).isoformat(),),
        )
        total = GroupResult(name="TOTAL", starting_cash=100.0, value=100.0, pnl=0.0, open_cost=0.0)

        report = format_report(conn, groups=[total], recorded_at=NOW.isoformat(), current_time=NOW)

        assert "last 30 minutes: -$50.00" in report
        assert "last 3 hours: -$50.00" in report
        assert "last 24 hours: -$50.00" in report
        assert "current total P&L is missing" not in report


def test_change_uses_nearest_snapshot_at_or_before_cutoff(tmp_path):
    db_path = tmp_path / "test_lookbacks.db"
    with connect(db_path) as conn:
        create_snapshot_table(conn)

        # 1. Snapshot only 15 minutes ago (newer than 30m, 3h, 24h cutoffs)
        t_15m = (NOW - timedelta(minutes=15)).isoformat()
        conn.execute(
            "INSERT INTO total_pnl_snapshots VALUES (?, 'TOTAL', 100.0, 110.0, 10.0, 0.0)",
            (t_15m,),
        )
        conn.commit()

        # All windows should report not enough history because 15m is newer than all cutoffs
        changes = compute_pnl_changes(conn, current_pnl=100.0, current_time=NOW)
        assert changes["30m"] is None
        assert changes["3h"] is None
        assert changes["24h"] is None

        # 2. Add snapshot 45 minutes ago (pnl = 30.0)
        t_45m = (NOW - timedelta(minutes=45)).isoformat()
        conn.execute(
            "INSERT INTO total_pnl_snapshots VALUES (?, 'TOTAL', 100.0, 130.0, 30.0, 0.0)",
            (t_45m,),
        )
        # 3. Add snapshot 4 hours ago (pnl = 20.0)
        t_4h = (NOW - timedelta(hours=4)).isoformat()
        conn.execute(
            "INSERT INTO total_pnl_snapshots VALUES (?, 'TOTAL', 100.0, 120.0, 20.0, 0.0)",
            (t_4h,),
        )
        # 4. Add snapshot 30 hours ago (pnl = 10.0)
        t_30h = (NOW - timedelta(hours=30)).isoformat()
        conn.execute(
            "INSERT INTO total_pnl_snapshots VALUES (?, 'TOTAL', 100.0, 110.0, 10.0, 0.0)",
            (t_30h,),
        )
        conn.commit()

        changes = compute_pnl_changes(conn, current_pnl=100.0, current_time=NOW)
        # 30m uses 45m snapshot (nearest at or before 30m cutoff): 100 - 30 = 70
        assert changes["30m"] == pytest.approx(70.0)
        # 3h uses 4h snapshot (nearest at or before 3h cutoff): 100 - 20 = 80
        assert changes["3h"] == pytest.approx(80.0)
        # 24h uses 30h snapshot (nearest at or before 24h cutoff): 100 - 10 = 90
        assert changes["24h"] == pytest.approx(90.0)


def test_missing_paper_equity_curve_shows_no_table_yet(tmp_path):
    db_path = tmp_path / "test_missing_equity.db"
    with connect(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE paper_portfolio_state (
                predictor TEXT NOT NULL,
                instrument TEXT NOT NULL,
                starting_cash REAL NOT NULL,
                cash REAL NOT NULL,
                position_qty REAL NOT NULL,
                avg_entry_price REAL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (predictor, instrument)
            )
            """
        )
        conn.execute(
            "INSERT INTO paper_portfolio_state VALUES ('probe', 'BTC-USD', 1000.0, 1000.0, 0.0, NULL, ?)",
            (NOW.isoformat(),),
        )
        conn.commit()

        # paper_equity_curve is not created
        results = collect_crypto_portfolios(conn)

    assert len(results) == 1
    probe = results[0]
    assert probe.name == "probe"
    assert probe.starting_cash == 1000.0
    assert probe.value == 1000.0
    assert probe.pnl == 0.0
    assert "no table yet" in probe.note
    assert "paper_equity_curve" in probe.note


def test_second_run_appends_without_touching_first(tmp_path):
    db_path = tmp_path / "test_append.db"
    with connect(db_path) as conn:
        setup_test_database(conn)
        groups = collect_all_groups(conn)

        t1 = (NOW - timedelta(minutes=5)).isoformat()
        record_snapshot(conn, groups, recorded_at=t1)

        cur = conn.execute("SELECT COUNT(*) FROM total_pnl_snapshots")
        count_first = cur.fetchone()[0]
        assert count_first > 0

        # Run 2 at NOW
        t2 = NOW.isoformat()
        record_snapshot(conn, groups, recorded_at=t2)

        cur = conn.execute("SELECT COUNT(*) FROM total_pnl_snapshots")
        count_second = cur.fetchone()[0]
        assert count_second == 2 * count_first

        # Ensure first snapshot rows are intact
        cur = conn.execute("SELECT COUNT(*) FROM total_pnl_snapshots WHERE recorded_at = ?", (t1,))
        assert cur.fetchone()[0] == count_first

        cur = conn.execute("SELECT COUNT(*) FROM total_pnl_snapshots WHERE recorded_at = ?", (t2,))
        assert cur.fetchone()[0] == count_first


def test_missing_all_tables_returns_zeros_and_no_table_yet(tmp_path):
    db_path = tmp_path / "empty.db"
    with connect(db_path) as conn:
        groups = collect_all_groups(conn)

    by_name = {g.name: g for g in groups}
    assert "crypto_portfolios" in by_name
    assert by_name["crypto_portfolios"].note == "no table yet"
    assert by_name["crypto_portfolios"].pnl == 0.0

    assert "complete_set" in by_name
    assert by_name["complete_set"].note == "no table yet"

    assert "bond_book" in by_name
    assert by_name["bond_book"].note == "no table yet"

    total = by_name["TOTAL"]
    assert total.pnl == 0.0


def test_complete_set_missing_trades_table_shows_zeros_and_no_table_yet(tmp_path):
    db_path = tmp_path / "missing_trades.db"
    with connect(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE complete_set_paper_account (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                cash REAL NOT NULL,
                starting_cash REAL NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            "INSERT INTO complete_set_paper_account VALUES (1, 150.0, 200.0, ?)",
            (NOW.isoformat(),),
        )
        conn.commit()

        res = collect_complete_set(conn)

    assert res.name == "complete_set"
    assert res.starting_cash == 0.0
    assert res.value == 0.0
    assert res.pnl == 0.0
    assert res.open_cost == 0.0
    assert res.settled_count == 0
    assert res.open_count == 0
    assert res.note == "no table yet"


def test_runner_main_writes_report_and_prints(tmp_path, capsys):
    db_path = tmp_path / "runner_test.db"
    with connect(db_path) as conn:
        setup_test_database(conn)

    out_file = tmp_path / "research" / "total_pnl.md"
    ret = runner.main(["--database", str(db_path), "--output", str(out_file)])
    assert ret == 0

    captured = capsys.readouterr().out
    assert "| Group | Starting Cash | Value | P&L |" in captured
    assert "TOTAL" in captured

    assert out_file.exists()
    content = out_file.read_text(encoding="utf-8")
    assert content.startswith("# Total Paper P&L Report")
    assert "Change in total pnl:" in content
    assert "Recent Total P&L History (last 24 snapshots)" in content
    assert "TOTAL" in content


def test_zero_point_baseline_lifecycle(tmp_path):
    db_path = tmp_path / "baseline_test.db"
    out_file = tmp_path / "research" / "total_pnl.md"
    with connect(db_path) as conn:
        setup_test_database(conn)

    # 1. First run stores baseline and section shows 0.00 and 0.00 percent
    ret = runner.main(["--database", str(db_path), "--output", str(out_file)])
    assert ret == 0

    content1 = out_file.read_text(encoding="utf-8")
    assert "### Since the zero point" in content1
    assert "Base: $2,700.00" in content1
    assert "+$0.00" in content1
    assert "+0.00%" in content1
    assert "This is a reporting number only and does not limit what the books trade." in content1

    with connect(db_path) as conn:
        baseline1 = get_baseline(conn)
        assert baseline1 is not None
        assert baseline1[1] == 70.0  # Initial TOTAL P&L from setup_test_database

    # 2. Second run does not overwrite the baseline
    ret = runner.main(["--database", str(db_path), "--output", str(out_file)])
    assert ret == 0
    with connect(db_path) as conn:
        baseline2 = get_baseline(conn)
        assert baseline2 == baseline1

    # 3. Later run with a changed TOTAL shows the difference and the right percent of the base
    with connect(db_path) as conn:
        # Increase equity for trend40 BTC-USD by 50 (from 450 to 500, so trend40 pnl becomes 0, total pnl becomes 120.0)
        conn.execute(
            "INSERT INTO paper_equity_curve (predictor, instrument, cash, position_qty, mark_price, position_value, equity, recorded_at) "
            "VALUES ('trend40', 'BTC-USD', 500.0, 0.0, 0.0, 0.0, 500.0, ?)",
            ((NOW + timedelta(hours=1)).isoformat(),),
        )
        conn.commit()

    ret = runner.main(["--database", str(db_path), "--output", str(out_file)])
    assert ret == 0

    with connect(db_path) as conn:
        baseline_after_change = get_baseline(conn)
        # Baseline is still the original 70.0
        assert baseline_after_change == baseline1

    content2 = out_file.read_text(encoding="utf-8")
    # Total P&L is now 120.0. Difference from baseline (70.0) is +$50.00.
    # 50.0 / 2,700.0 = 1.85%
    assert "+$50.00" in content2
    assert "+1.85%" in content2
    assert baseline1[0] in content2

    # 4. --reset-baseline replaces the baseline with current TOTAL P&L and time
    ret = runner.main(["--database", str(db_path), "--output", str(out_file), "--reset-baseline"])
    assert ret == 0

    with connect(db_path) as conn:
        baseline_reset = get_baseline(conn)
        assert baseline_reset is not None
        assert baseline_reset[1] == 120.0  # Reset to current total P&L

    content3 = out_file.read_text(encoding="utf-8")
    assert "+$0.00" in content3
    assert "+0.00%" in content3


def test_zero_point_no_data_shows_not_available_and_stores_nothing(tmp_path, monkeypatch):
    db_path = tmp_path / "no_data.db"
    out_file = tmp_path / "research" / "total_pnl.md"

    # When TOTAL row cannot be computed (no groups returned)
    monkeypatch.setattr("run_total_pnl.collect_all_groups", lambda conn: [])

    ret = runner.main(["--database", str(db_path), "--output", str(out_file)])
    assert ret == 0

    content = out_file.read_text(encoding="utf-8")
    assert "### Since the zero point" in content
    assert "not available" in content

    with connect(db_path) as conn:
        assert get_baseline(conn) is None

    # Also verify --reset-baseline with no data does not store anything
    ret2 = runner.main(["--database", str(db_path), "--output", str(out_file), "--reset-baseline"])
    assert ret2 == 0
    content2 = out_file.read_text(encoding="utf-8")
    assert "### Since the zero point" in content2
    assert "not available" in content2

    with connect(db_path) as conn:
        assert get_baseline(conn) is None

    # Direct format_report without TOTAL group
    with connect(db_path) as conn:
        report = format_report(conn, groups=[], recorded_at="2026-10-29T00:00:00")
        assert "### Since the zero point\n\nnot available" in report
        assert get_baseline(conn) is None


def add_open_copy_position(conn, token, fill_price, shares, fee):
    conn.execute(
        "INSERT INTO copy_book_positions VALUES "
        "('w1', '0x1', ?, ?, 'c1', 'T', 'Yes', ?, 100, ?, ?, ?, ?, 2.0, NULL, NULL, NULL)",
        (token, token, fill_price, fill_price, fee, shares, NOW.isoformat()),
    )
    conn.commit()


def books_with_bids(bids):
    return lambda token_ids: [
        {"asset_id": token, "bids": [{"price": str(bids[token]), "size": "10"}], "asks": []}
        for token in token_ids
        if token in bids
    ]


def test_open_copy_loss_lowers_the_total(tmp_path):
    with connect(tmp_path / "open_loss.db") as conn:
        setup_test_database(conn)
        add_open_copy_position(conn, "open1", 0.5, 200, 0.0)  # cost 100
        groups = collect_all_groups(conn, books_with_bids({"open1": 0.45}))  # worth 90 at best bid

    by_name = {g.name: g for g in groups}
    copy = by_name["copy_book"]
    assert copy.open_cost == 100.0
    assert copy.value == pytest.approx(90.0)
    assert copy.pnl == pytest.approx(-15.0)
    assert copy.note == "settled -$5.00, open -$10.00 at best bid; one copy per bet"
    # 70.0 with the open position at cost, minus the 10.0 open loss
    assert by_name["TOTAL"].pnl == pytest.approx(60.0)


def test_total_counts_first_copy_per_wallet_and_token(tmp_path):
    with connect(tmp_path / "repeats.db") as conn:
        setup_test_database(conn)
        stamp = NOW.isoformat()
        conn.executemany("""
            INSERT INTO copy_book_positions VALUES
            (?, ?, ?, ?, 'c1', 'T', 'Yes', 0.5, 100, ?, 1.0, ?, ?, 2.0, ?, NULL, ?)
        """, [
            ("w1", "0x1", "tx2", "tok", 0.5, 100, stamp, stamp, 80.0),
            ("w1", "0x1", "tx3", "tok", 0.5, 100, stamp, None, None),
            ("w1", "0x1", "tx4", "open", 0.5, 100, stamp, None, None),
            ("w1", "0x1", "tx5", "open", 0.8, 200, stamp, None, None),
            ("w1", "0x1", "tx6", "open", 0.8, 200, stamp, stamp, 90.0),
            ("w2", "0x2", "tx7", "open", 0.7, 100, stamp, None, None),
            ("w2", "0x2", "tx8", "tok", 0.5, 100, stamp, stamp, 7.0),
        ])
        conn.commit()
        groups = {g.name: g for g in collect_all_groups(conn, books_with_bids({"open": 0.6, "tok": 0.9}))}
        assert conn.execute("SELECT COUNT(*) FROM copy_book_positions").fetchone()[0] == 8

    copy = groups["copy_book"]
    assert (copy.settled_count, copy.open_count) == (2, 2)
    assert copy.open_cost == pytest.approx(122.0)
    assert copy.value == pytest.approx(120.0)
    assert copy.pnl == pytest.approx(0.0)  # -5 + 7 settled, -2 open
    assert groups["TOTAL"].pnl == pytest.approx(75.0)


def test_total_includes_cheap_asks_and_weather_with_waiting_bets_at_cost(tmp_path):
    with connect(tmp_path / "new_books.db") as conn:
        setup_test_database(conn)
        cheap_ask_book.initialize_cheap_ask_book(conn)
        weather.initialize(conn)
        stamp = NOW.isoformat()
        conn.executemany("""
            INSERT INTO cheap_ask_decisions (prediction_id, decided_at, ask, decision, win, settled_at, result_source)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, [
            (1, stamp, 0.40, "bet", 1, stamp, "polymarket"),
            (2, stamp, 0.60, "bet", 0, stamp, "polymarket"),
            (3, stamp, 0.30, "bet", None, None, None),
            (4, stamp, 0.50, "bet", 1, stamp, "local"),
            (5, stamp, 0.20, "thin_book", 1, stamp, "polymarket"),
            (6, stamp, 0.70, "bet", None, stamp, "polymarket"),
            (7, stamp, 0.80, "bet", 1, None, "local"),
        ])
        conn.executemany("""
            INSERT INTO weather_paper_trades (market_slug, city, side, token_id, opened_at,
                   seconds_after_receipt, shares, cost, fee, settled_at, pnl)
            VALUES (?, 'city', 'yes', 'tok', ?, 0, 10, 6.0, 0.2, ?, ?)
        """, [("settled", stamp, stamp, 3.8), ("waiting", stamp, None, None)])
        conn.commit()
        groups = {g.name: g for g in collect_all_groups(conn)}

    cheap = groups["cheap_ask_book"]
    assert cheap.pnl == pytest.approx(-0.4)
    assert cheap.value == cheap.open_cost == pytest.approx(3.2)
    assert (cheap.settled_count, cheap.open_count) == (2, 1)
    weather_bets = groups["weather_book"]
    assert weather_bets.pnl == pytest.approx(3.8)
    assert weather_bets.value == weather_bets.open_cost == pytest.approx(6.2)
    assert (weather_bets.settled_count, weather_bets.open_count) == (1, 1)
    total = groups["TOTAL"]
    assert total.pnl == pytest.approx(73.4)
    assert total.open_cost == pytest.approx(49.4)
    assert (total.settled_count, total.open_count) == (6, 4)


def test_unreadable_price_keeps_last_known_bid_and_is_counted(tmp_path):
    with connect(tmp_path / "unreadable.db") as conn:
        setup_test_database(conn)
        add_open_copy_position(conn, "seen", 0.5, 200, 0.0)  # cost 100, bid 0.45 read once
        add_open_copy_position(conn, "never", 0.5, 100, 1.0)  # cost 51, never priced
        collect_all_groups(conn, books_with_bids({"seen": 0.45}))
        read_at = conn.execute("SELECT read_at FROM copy_book_last_bids WHERE token_id = 'seen'").fetchone()[0]

        def broken(token_ids):
            raise OSError("timed out")

        copy = next(g for g in collect_all_groups(conn, broken) if g.name == "copy_book")

    assert copy.value == pytest.approx(90.0 + 51.0)
    assert copy.pnl == pytest.approx(-5.0 - 10.0)
    assert f"2 of 2 open not priced now: 1 at last known bid (oldest {read_at}), 1 at cost" in copy.note
    assert "book read failed: OSError" in copy.note


def test_damaged_bid_keeps_the_last_known_bid_of_that_position_only(tmp_path):
    with connect(tmp_path / "damaged.db") as conn:
        setup_test_database(conn)
        add_open_copy_position(conn, "good", 0.5, 200, 0.0)
        add_open_copy_position(conn, "damaged", 0.5, 200, 0.0)
        collect_all_groups(conn, books_with_bids({"good": 0.45, "damaged": 0.45}))
        copy = next(g for g in collect_all_groups(conn, books_with_bids({"good": 0.40, "damaged": 0}))
                    if g.name == "copy_book")

    assert copy.value == pytest.approx(80.0 + 90.0)
    assert "1 of 2 open not priced now: 1 at last known bid" in copy.note
    assert "book read failed" not in copy.note


def test_read_only_page_uses_the_stored_bids(tmp_path):
    with connect(tmp_path / "page.db") as conn:
        setup_test_database(conn)
        add_open_copy_position(conn, "seen", 0.5, 200, 0.0)  # cost 100, worth 90
        collect_all_groups(conn, books_with_bids({"seen": 0.45}))
        conn.commit()
        conn.execute("PRAGMA query_only = ON")
        copy = next(g for g in collect_all_groups(conn, None) if g.name == "copy_book")

    assert copy.value == pytest.approx(90.0)


def test_book_of_another_token_is_ignored(tmp_path):
    with connect(tmp_path / "other_token.db") as conn:
        setup_test_database(conn)
        add_open_copy_position(conn, "open1", 0.5, 200, 0.0)
        both_books = books_with_bids({"open1": 0.45, "other": 0.9})
        groups = collect_all_groups(conn, lambda token_ids: both_books([*token_ids, "other"]))
        stored = [row[0] for row in conn.execute("SELECT token_id FROM copy_book_last_bids")]

    assert next(g for g in groups if g.name == "copy_book").value == pytest.approx(90.0)
    assert stored == ["open1"]


def test_copy_closed_while_the_totals_are_read_is_counted_once(tmp_path):
    path = tmp_path / "closing.db"
    with connect(path) as conn:
        setup_test_database(conn)
        conn.execute("PRAGMA journal_mode = WAL")  # lets the copy book write while the report reads
        add_open_copy_position(conn, "closing", 0.5, 200, 0.0)  # cost 100
        copy_book = connect(path)

        def close_after_settled_totals(statement):
            if "MAX(opened_at)" in statement and "copy_book_positions" in statement:
                with copy_book:
                    copy_book.execute("UPDATE copy_book_positions SET settled_at = ?, pnl = -10 "
                                      "WHERE token_id = 'closing'", (NOW.isoformat(),))

        conn.set_trace_callback(close_after_settled_totals)
        copy = next(g for g in collect_all_groups(conn, books_with_bids({"closing": 0.45}))
                    if g.name == "copy_book")
        conn.set_trace_callback(None)
        closed = copy_book.execute("SELECT COUNT(*) FROM copy_book_positions WHERE pnl = -10").fetchone()[0]
        copy_book.close()

    assert closed == 1
    assert (copy.settled_count, copy.open_count) == (1, 1)
    assert copy.pnl == pytest.approx(-5.0 - 10.0)


def test_copy_account_has_own_row_outside_the_total(tmp_path):
    with connect(tmp_path / "copy_account.db") as conn:
        setup_test_database(conn)
        old_total = next(g for g in collect_all_groups(conn) if g.name == "TOTAL")
        acct500_copy.record_snapshot(conn, acct500_copy.Account(cash=20.0, open_value=240.0), now=NOW)
        groups = collect_all_groups(conn)
        report = format_report(conn, groups=groups, recorded_at=NOW.isoformat(), current_time=NOW)

    by_name = {g.name: g for g in groups}
    account = by_name["acct500_copy_v2"]
    assert account.starting_cash == 500.0
    assert account.value == 260.0
    assert account.pnl == -240.0
    assert account.newest_time == NOW.isoformat()
    assert by_name["TOTAL"] == old_total
    assert any(line.startswith("| acct500_copy_v2 | $500.00 | $260.00 | -$240.00 |") for line in report.splitlines())


def test_total_and_zero_point_percentages_share_one_base(tmp_path):
    with connect(tmp_path / "base.db") as conn:
        setup_test_database(conn)
        add_open_copy_position(conn, "open1", 0.5, 200, 0.0)
        create_snapshot_table(conn)
        set_baseline(conn, 4.0, "2026-10-28T00:00:00+00:00")
        groups = collect_all_groups(conn, books_with_bids({"open1": 0.45}))
        report = format_report(conn, groups=groups, recorded_at=NOW.isoformat(), current_time=NOW)

    # Counted P&L: probe +100, trend40 -50, complete_set +10, bond_book +15,
    # copy_book -5 settled and -10 open (cost 100, worth 90) = +60.
    # Base: starting cash 2000 + 500 + 200 = 2700, plus open copy cost 100 = 2800.
    # TOTAL: 60 / 2800 = 2.14%. Zero point: (60 - 4) / 2800 = 56 / 2800 = 2.00%.
    total = next(g for g in groups if g.name == "TOTAL")
    assert "Return: +2.14% on base $2,800.00" in total.note
    assert (
        "Base: $2,800.00 (starting cash of the counted books $2,700.00 + cost of open copy positions $100.00)"
        in report
    )
    assert "Result since zero point: +$56.00 (+2.00%)" in report
    assert "counted open copy positions at cost" not in report


def test_zero_point_without_open_copy_value_says_so_once(tmp_path):
    zero_point = "2026-10-28T00:00:00+00:00"
    with connect(tmp_path / "old_zero_point.db") as conn:
        setup_test_database(conn)
        add_open_copy_position(conn, "open1", 0.5, 200, 0.0)
        create_snapshot_table(conn)
        # Written before open copy positions were valued: no value, open positions at cost.
        conn.execute(
            "INSERT INTO total_pnl_snapshots VALUES (?, 'copy_book', NULL, NULL, -5.0, 100.0)",
            (zero_point,),
        )
        set_baseline(conn, 4.0, zero_point)
        groups = collect_all_groups(conn, books_with_bids({"open1": 0.45}))
        report = format_report(conn, groups=groups, recorded_at=NOW.isoformat(), current_time=NOW)

    assert report.count("counted open copy positions at cost") == 1
    assert "Result since zero point: +$56.00 (+2.00%)" in report


def test_total_value_matches_starting_cash_plus_total_pnl():
    groups = [
        GroupResult(
            name="trend40",
            starting_cash=10000.00,
            value=10500.00,
            pnl=500.00,
            open_cost=0.0,
        ),
        GroupResult(
            name="copy_book",
            starting_cash=None,
            value=811.80,
            pnl=-235.43,
            open_cost=1047.23,
        ),
        GroupResult(
            name="bond_book",
            starting_cash=None,
            value=None,
            pnl=-125.88,
            open_cost=0.0,
        ),
    ]

    total = collect_total(groups)

    assert total.starting_cash == pytest.approx(10000.00)
    assert total.pnl == pytest.approx(138.69)
    assert total.value == pytest.approx(10138.69)

    no_starting_cash = collect_total(groups[1:])
    assert no_starting_cash.starting_cash is None
    assert no_starting_cash.value is None
