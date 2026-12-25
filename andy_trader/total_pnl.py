"""Total Paper P&L Report Across All Books, including trend40 and trend_vote.

The acct500 and acct500_copy_v2 books are separate 500 dollar test accounts:
each gets its own row but is left out of the TOTAL row, like the paper test
trend40_nostop.

Open copy book positions are valued at the current best bid, so the copy
book's P&L is its settled P&L plus the open P&L at the bid.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import sqlite3
from typing import Callable

from andy_trader import acct500_copy
from andy_trader.bond_book import DATA_ERRORS
from andy_trader.cheap_ask_book import bet_profit
from andy_trader.complete_set import CLOB_BOOKS_URL, _http_json_post
from andy_trader.copy_bids import best_bid, load_last_bids, save_last_bids
from andy_trader.opus_trader import BOOK as OPUS_BOOK
from andy_trader.trend_book import ACCOUNT_BOOK, BOOK_STARTING_CASH, NO_DAILY_STOP_BOOK

COPY_BOOK = "copy_book"
POLYMARKET_BOOKS = [
    ("bond_book", "bond_book_positions"),
    ("price_target_book", "price_target_book_positions"),
    (COPY_BOOK, "copy_book_positions"),
]
SEPARATE_ACCOUNTS = (ACCOUNT_BOOK, acct500_copy.ACCOUNT_NAME, NO_DAILY_STOP_BOOK)
# The report runs every 30 minutes: all open copy books are read in one request that gives up quickly.
BOOK_TIMEOUT_SECONDS = 5


@dataclass
class GroupResult:
    name: str
    starting_cash: float | None
    value: float | None
    pnl: float
    open_cost: float | None
    settled_count: int | None = None
    open_count: int | None = None
    newest_time: str | None = None
    note: str = ""


def _table_exists(connection: sqlite3.Connection, table_name: str) -> bool:
    cursor = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table_name,),
    )
    return cursor.fetchone() is not None


def _counts_toward_total(group: GroupResult) -> bool:
    return group.name != "TOTAL" and group.name not in SEPARATE_ACCOUNTS


def create_snapshot_table(connection: sqlite3.Connection) -> None:
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS total_pnl_snapshots (
            recorded_at TEXT NOT NULL,
            group_name TEXT NOT NULL,
            starting_cash REAL,
            value REAL,
            pnl REAL NOT NULL,
            open_cost REAL
        )
        """
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS total_pnl_snapshots_lookup "
        "ON total_pnl_snapshots(recorded_at, group_name)"
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS total_pnl_baseline (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            recorded_at TEXT,
            total_pnl REAL
        )
        """
    )
    connection.commit()


def get_baseline(connection: sqlite3.Connection) -> tuple[str, float] | None:
    try:
        row = connection.execute(
            "SELECT recorded_at, total_pnl FROM total_pnl_baseline WHERE id = 1"
        ).fetchone()
    except sqlite3.OperationalError:
        return None
    if row is None or row[0] is None or row[1] is None:
        return None
    return (str(row[0]), float(row[1]))


def set_baseline(
    connection: sqlite3.Connection,
    total_pnl: float,
    recorded_at: str,
) -> None:
    connection.execute(
        """
        INSERT OR REPLACE INTO total_pnl_baseline (id, recorded_at, total_pnl)
        VALUES (1, ?, ?)
        """,
        (recorded_at, total_pnl),
    )
    connection.commit()


def ensure_baseline(
    connection: sqlite3.Connection,
    total_pnl: float,
    recorded_at: str,
) -> tuple[str, float]:
    baseline = get_baseline(connection)
    if baseline is None:
        set_baseline(connection, total_pnl, recorded_at)
        return (recorded_at, total_pnl)
    return baseline


def collect_crypto_portfolios(connection: sqlite3.Connection) -> list[GroupResult]:
    if not _table_exists(connection, "paper_portfolio_state"):
        return [
            GroupResult(
                name="crypto_portfolios",
                starting_cash=0.0,
                value=0.0,
                pnl=0.0,
                open_cost=0.0,
                settled_count=None,
                open_count=None,
                newest_time=None,
                note="no table yet",
            )
        ]

    has_equity = _table_exists(connection, "paper_equity_curve")
    cursor = connection.execute(
        "SELECT DISTINCT predictor FROM paper_portfolio_state ORDER BY predictor"
    )
    predictors = [row[0] for row in cursor.fetchall()]
    # Show separate test accounts after the other crypto books.
    predictors.sort(key=lambda predictor: predictor in SEPARATE_ACCOUNTS)
    if not predictors:
        return []

    results: list[GroupResult] = []
    for predictor in predictors:
        rows = connection.execute(
            "SELECT instrument, starting_cash FROM paper_portfolio_state WHERE predictor = ?",
            (predictor,),
        ).fetchall()

        starting_cash = sum(float(r[1]) for r in rows)
        value = 0.0
        missing: list[str] = []
        newest_equity_time: str | None = None

        for r in rows:
            instr = r[0]
            instr_start = float(r[1])
            eq_row = None
            if has_equity:
                eq_row = connection.execute(
                    """
                    SELECT equity, recorded_at
                    FROM paper_equity_curve
                    WHERE predictor = ? AND instrument = ?
                    ORDER BY recorded_at DESC, id DESC
                    LIMIT 1
                    """,
                    (predictor, instr),
                ).fetchone()

            if eq_row is not None:
                value += float(eq_row[0])
                rec_at = eq_row[1]
                if newest_equity_time is None or rec_at > newest_equity_time:
                    newest_equity_time = rec_at
            else:
                value += instr_start
                missing.append(instr)

        pnl = value - starting_cash
        note = ""
        if not has_equity:
            note = "no table yet (paper_equity_curve)"
        elif missing:
            if len(missing) == len(rows):
                note = "no equity row yet"
            else:
                note = f"no equity row yet: {', '.join(missing)}"
        if predictor == ACCOUNT_BOOK:
            note = "separate 500 dollar test account" + (f"; {note}" if note else "")
        elif predictor == NO_DAILY_STOP_BOOK:
            started_at = connection.execute(
                "SELECT claimed_at FROM trend_rebalance_claims WHERE day = ?", (NO_DAILY_STOP_BOOK,)
            ).fetchone()[0]
            note = f"separate paper test; started {started_at[:10]} UTC" + (f"; {note}" if note else "")
        elif predictor == OPUS_BOOK:
            note = "Opus decisions, funding included" + (f"; {note}" if note else "")
        if predictor in BOOK_STARTING_CASH:
            note = f"{note}; funding included" if note else "funding included"

        results.append(
            GroupResult(
                name=predictor,
                starting_cash=starting_cash,
                value=value,
                pnl=pnl,
                open_cost=0.0,
                settled_count=None,
                open_count=None,
                newest_time=newest_equity_time,
                note=note,
            )
        )
    return results


def collect_complete_set(connection: sqlite3.Connection) -> GroupResult:
    if not _table_exists(connection, "complete_set_paper_account") or not _table_exists(
        connection, "complete_set_paper_trades"
    ):
        return GroupResult(
            name="complete_set",
            starting_cash=0.0,
            value=0.0,
            pnl=0.0,
            open_cost=0.0,
            settled_count=0,
            open_count=0,
            newest_time=None,
            note="no table yet",
        )

    row = connection.execute(
        "SELECT cash, starting_cash, updated_at FROM complete_set_paper_account WHERE id = 1"
    ).fetchone()
    if row is None:
        return GroupResult(
            name="complete_set",
            starting_cash=0.0,
            value=0.0,
            pnl=0.0,
            open_cost=0.0,
            settled_count=0,
            open_count=0,
            newest_time=None,
            note="empty account",
        )

    cash = float(row[0])
    starting_cash = float(row[1])
    updated_at = row[2]

    open_cost = 0.0
    open_count = 0
    settled_count = 0
    newest_time = updated_at

    if _table_exists(connection, "complete_set_paper_trades"):
        open_res = connection.execute(
            "SELECT COUNT(*), SUM(total_debit) FROM complete_set_paper_trades WHERE settled_at IS NULL"
        ).fetchone()
        if open_res:
            open_count = int(open_res[0])
            open_cost = float(open_res[1] or 0.0)

        settled_res = connection.execute(
            "SELECT COUNT(*), MAX(settled_at) FROM complete_set_paper_trades WHERE settled_at IS NOT NULL"
        ).fetchone()
        if settled_res:
            settled_count = int(settled_res[0])
            if settled_res[1] and (newest_time is None or settled_res[1] > newest_time):
                newest_time = settled_res[1]

        trade_open_res = connection.execute(
            "SELECT MAX(opened_at) FROM complete_set_paper_trades"
        ).fetchone()
        if trade_open_res and trade_open_res[0] and (newest_time is None or trade_open_res[0] > newest_time):
            newest_time = trade_open_res[0]

    value = cash + open_cost
    pnl = value - starting_cash

    note = ""
    if open_count > 0:
        note = f"{open_count} open trades holding cash"

    return GroupResult(
        name="complete_set",
        starting_cash=starting_cash,
        value=value,
        pnl=pnl,
        open_cost=open_cost,
        settled_count=settled_count,
        open_count=open_count,
        newest_time=newest_time,
        note=note,
    )


def fetch_books(token_ids: list[str]) -> list[dict]:
    """Read every order book in one request. Tokens without a book are left out of the answer."""
    return _http_json_post(
        CLOB_BOOKS_URL, [{"token_id": token_id} for token_id in token_ids], BOOK_TIMEOUT_SECONDS
    )


def read_best_bids(
    token_ids: list[str],
    read_books: Callable[[list[str]], list[dict]],
) -> tuple[dict[str, float], str]:
    """Return the best bid of each token that has one, and a note when the read failed."""
    try:
        bids = {book["asset_id"]: best_bid(book) for book in read_books(token_ids) if book["asset_id"] in token_ids}
    except DATA_ERRORS as exc:
        return {}, f"book read failed: {type(exc).__name__}"
    return {token_id: bid for token_id, bid in bids.items() if bid is not None}, ""


def unpriced_note(open_count: int, last_known_times: list[str], at_cost: int) -> str:
    parts = []
    if last_known_times:
        parts.append(f"{len(last_known_times)} at last known bid (oldest {min(last_known_times)})")
    if at_cost:
        parts.append(f"{at_cost} at cost")
    return f"{len(last_known_times) + at_cost} of {open_count} open not priced now: " + ", ".join(parts)


def value_open_copy_positions(
    connection: sqlite3.Connection,
    rows: list[tuple[str, float, float]],
    read_books: Callable[[list[str]], list[dict]] | None,
) -> tuple[float, str]:
    """Value open copy positions, given as (token, shares, cost), at the best bid.

    A position without a bid now keeps its last known bid, or its cost when it never had one:
    a missing price is never counted as zero or as profit.
    """
    bids, read_note = {}, ""
    if rows and read_books:
        bids, read_note = read_best_bids(sorted({row[0] for row in rows}), read_books)
    if bids:
        read_at = datetime.now(UTC).isoformat()
        with connection:
            save_last_bids(connection, {token_id: (bid, read_at) for token_id, bid in bids.items()})
    last_bids = load_last_bids(connection)

    open_value = 0.0
    last_known_times: list[str] = []
    at_cost = 0
    for token_id, shares, cost in rows:
        if token_id in bids:
            open_value += bids[token_id] * shares
        elif token_id in last_bids:
            bid, read_at = last_bids[token_id]
            open_value += bid * shares
            last_known_times.append(read_at)
        else:
            open_value += cost
            at_cost += 1

    notes = []
    if last_known_times or at_cost:
        notes.append(unpriced_note(len(rows), last_known_times, at_cost))
    if read_note:
        notes.append(read_note)
    return open_value, "; ".join(notes)


def collect_polymarket_books(
    connection: sqlite3.Connection,
    read_books: Callable[[list[str]], list[dict]] | None = fetch_books,
) -> list[GroupResult]:
    results: list[GroupResult] = []
    for book_name, table_name in POLYMARKET_BOOKS:
        if not _table_exists(connection, table_name):
            results.append(
                GroupResult(
                    name=book_name,
                    starting_cash=None,
                    value=None,
                    pnl=0.0,
                    open_cost=0.0,
                    settled_count=0,
                    open_count=0,
                    newest_time=None,
                    note="no table yet",
                )
            )
            continue

        first_copy_only = ""
        if book_name == COPY_BOOK:
            first_copy_only = (
                " AND rowid IN (SELECT MIN(rowid) FROM copy_book_positions GROUP BY wallet_name, token_id)"
            )
        open_copies = []
        # One snapshot, so a copy closing meanwhile is counted once. Prices are fetched after it.
        with connection:
            connection.execute("BEGIN")
            settled_res = connection.execute(
                f"SELECT COUNT(*), SUM(pnl), MAX(settled_at) FROM {table_name} WHERE settled_at IS NOT NULL"
                + first_copy_only
            ).fetchone()
            open_res = connection.execute(
                f"SELECT COUNT(*), SUM(fill_price * shares + fee), MAX(opened_at) FROM {table_name} WHERE settled_at IS NULL"
                + first_copy_only
            ).fetchone()
            if book_name == COPY_BOOK:
                open_copies = connection.execute(
                    f"SELECT token_id, shares, fill_price * shares + fee FROM {table_name} WHERE settled_at IS NULL"
                    + first_copy_only
                ).fetchall()

        settled_count = int(settled_res[0]) if settled_res else 0
        pnl = float(settled_res[1] or 0.0) if settled_res else 0.0
        max_settled_at = settled_res[2] if settled_res else None

        open_count = int(open_res[0]) if open_res else 0
        open_cost = float(open_res[1] or 0.0) if open_res else 0.0
        max_opened_at = open_res[2] if open_res else None

        newest_time = max_settled_at
        if max_opened_at and (newest_time is None or max_opened_at > newest_time):
            newest_time = max_opened_at

        value = None
        note = ""
        if book_name == COPY_BOOK:
            value, price_note = value_open_copy_positions(connection, open_copies, read_books)
            open_pnl = value - open_cost
            note = (
                f"settled {format_money(pnl, show_sign=True)}, "
                f"open {format_money(open_pnl, show_sign=True)} at best bid; one copy per bet"
            )
            if price_note:
                note += f"; {price_note}"
            pnl += open_pnl

        results.append(
            GroupResult(
                name=book_name,
                starting_cash=None,
                value=value,
                pnl=pnl,
                open_cost=open_cost,
                settled_count=settled_count,
                open_count=open_count,
                newest_time=newest_time,
                note=note,
            )
        )
    return results


def _collect_cheap_asks(connection: sqlite3.Connection) -> GroupResult:
    pnl = open_cost = 0.0
    settled_count = open_count = 0
    newest_time = None
    for ask, win, source, decided_at, settled_at in connection.execute("""
        SELECT ask, win, result_source, decided_at, settled_at
        FROM cheap_ask_decisions WHERE decision = 'bet'
    """):
        if source == "polymarket" and win is not None:
            pnl += bet_profit(win, ask)
            settled_count += 1
            stamp = settled_at
        elif settled_at is None and win is None:
            open_cost -= bet_profit(0, ask)
            open_count += 1
            stamp = decided_at
        else:
            continue
        if stamp is not None and (newest_time is None or stamp > newest_time):
            newest_time = stamp
    return GroupResult(
        name="cheap_ask_book", starting_cash=None, value=open_cost, pnl=pnl,
        open_cost=open_cost, settled_count=settled_count, open_count=open_count,
        newest_time=newest_time,
    )


def _collect_weather_bets(connection: sqlite3.Connection) -> GroupResult:
    settled, opened, pnl, open_cost, newest_time = connection.execute("""
        SELECT COUNT(settled_at), COUNT(*) - COUNT(settled_at),
               COALESCE(SUM(CASE WHEN settled_at IS NOT NULL THEN pnl END), 0.0),
               COALESCE(SUM(CASE WHEN settled_at IS NULL THEN cost + fee END), 0.0),
               MAX(COALESCE(settled_at, opened_at))
        FROM weather_paper_trades
    """).fetchone()
    return GroupResult(
        name="weather_book", starting_cash=None, value=open_cost, pnl=pnl,
        open_cost=open_cost, settled_count=settled, open_count=opened, newest_time=newest_time,
    )


def collect_copy_account(connection: sqlite3.Connection) -> GroupResult:
    """The 500 dollar copy account from its latest snapshot, which run_copy_book.py writes."""
    note = "separate 500 dollar copy test account"
    row = None
    if _table_exists(connection, acct500_copy.EQUITY_TABLE):
        row = connection.execute(
            "SELECT recorded_at, open_value, equity, open_positions, settled_positions, note "
            f"FROM {acct500_copy.EQUITY_TABLE} ORDER BY recorded_at DESC LIMIT 1"
        ).fetchone()
    if row is None:
        return GroupResult(
            name=acct500_copy.ACCOUNT_NAME,
            starting_cash=acct500_copy.STARTING_CASH,
            value=None,
            pnl=0.0,
            open_cost=None,
            note=f"{note}; no snapshot yet",
        )

    recorded_at, open_value, equity, open_count, settled_count, snapshot_note = row
    note += f"; open value {format_money(open_value)}"
    if snapshot_note:
        note += f"; {snapshot_note}"
    return GroupResult(
        name=acct500_copy.ACCOUNT_NAME,
        starting_cash=acct500_copy.STARTING_CASH,
        value=equity,
        pnl=equity - acct500_copy.STARTING_CASH,
        open_cost=None,
        settled_count=settled_count,
        open_count=open_count,
        newest_time=recorded_at,
        note=note,
    )


def counted_groups(groups: list[GroupResult]) -> list[GroupResult]:
    return [g for g in groups if _counts_toward_total(g)]


def return_base(groups: list[GroupResult]) -> tuple[float, float]:
    """Starting cash of the counted books and cost of the open copy positions.

    Their sum is the base of every percentage, and it covers the same books as the TOTAL P&L.
    """
    counted = counted_groups(groups)
    starting_cash = sum(g.starting_cash or 0.0 for g in counted)
    open_copy_cost = sum(g.open_cost or 0.0 for g in counted if g.name == COPY_BOOK)
    return starting_cash, open_copy_cost


def describe_base(groups: list[GroupResult]) -> str:
    starting_cash, open_copy_cost = return_base(groups)
    return (
        f"{format_money(starting_cash + open_copy_cost)} (starting cash of the counted books "
        f"{format_money(starting_cash)} + cost of open copy positions {format_money(open_copy_cost)})"
    )


def compute_return_pct(groups: list[GroupResult]) -> float | None:
    base = sum(return_base(groups))
    if not base:
        return None
    return sum(g.pnl for g in counted_groups(groups)) / base * 100.0


def collect_total(groups: list[GroupResult]) -> GroupResult:
    individual_groups = counted_groups(groups)
    covered = [
        g
        for g in individual_groups
        if g.starting_cash is not None and g.starting_cash > 0
    ]
    total_start = sum(g.starting_cash for g in covered) if covered else None

    val_groups = [g for g in individual_groups if g.value is not None]
    total_val = sum(g.value for g in val_groups) if val_groups else None

    total_pnl = sum(g.pnl for g in individual_groups)
    total_open_cost = sum(g.open_cost for g in individual_groups)

    settled_counts = [
        g.settled_count for g in individual_groups if g.settled_count is not None
    ]
    total_settled = sum(settled_counts) if settled_counts else None

    open_counts = [
        g.open_count for g in individual_groups if g.open_count is not None
    ]
    total_open = sum(open_counts) if open_counts else None

    ret_pct = compute_return_pct(individual_groups)
    if ret_pct is None:
        note = "No base for a return yet"
    else:
        counted_names = ", ".join(g.name for g in individual_groups)
        note = (
            f"Return: {ret_pct:+.2f}% on base {describe_base(individual_groups)}; "
            f"counted books: {counted_names}"
        )

    return GroupResult(
        name="TOTAL",
        starting_cash=total_start,
        value=total_val,
        pnl=total_pnl,
        open_cost=total_open_cost,
        settled_count=total_settled,
        open_count=total_open,
        newest_time=None,
        note=note,
    )


def collect_all_groups(
    connection: sqlite3.Connection,
    read_books: Callable[[list[str]], list[dict]] | None = fetch_books,
) -> list[GroupResult]:
    groups: list[GroupResult] = []
    groups.extend(collect_crypto_portfolios(connection))
    groups.append(collect_complete_set(connection))
    groups.extend(collect_polymarket_books(connection, read_books))
    if _table_exists(connection, "cheap_ask_decisions"):
        groups.append(_collect_cheap_asks(connection))
    if _table_exists(connection, "weather_paper_trades"):
        groups.append(_collect_weather_bets(connection))
    groups.append(collect_copy_account(connection))
    groups.append(collect_total(groups))
    return groups


def record_snapshot(
    connection: sqlite3.Connection,
    groups: list[GroupResult],
    recorded_at: str | None = None,
) -> str:
    create_snapshot_table(connection)
    if recorded_at is None:
        recorded_at = datetime.now(UTC).isoformat()

    for g in groups:
        connection.execute(
            """
            INSERT INTO total_pnl_snapshots
                (recorded_at, group_name, starting_cash, value, pnl, open_cost)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (recorded_at, g.name, g.starting_cash, g.value, g.pnl, g.open_cost),
        )
    connection.commit()
    return recorded_at


def compute_pnl_changes(
    connection: sqlite3.Connection,
    current_pnl: float,
    current_time: datetime | None = None,
) -> dict[str, float | None]:
    if not _table_exists(connection, "total_pnl_snapshots"):
        return {"30m": None, "3h": None, "24h": None}

    now = current_time or datetime.now(UTC)
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)

    windows = {
        "30m": timedelta(minutes=30),
        "3h": timedelta(hours=3),
        "24h": timedelta(hours=24),
    }

    rows = connection.execute(
        """
        SELECT recorded_at, pnl
        FROM total_pnl_snapshots
        WHERE group_name = 'TOTAL'
        ORDER BY recorded_at DESC
        """
    ).fetchall()

    snapshots: list[tuple[datetime, float]] = []
    for r in rows:
        try:
            dt = datetime.fromisoformat(r[0])
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            snapshots.append((dt, float(r[1])))
        except Exception:
            continue

    results: dict[str, float | None] = {}
    for key, delta in windows.items():
        cutoff = now - delta
        candidates = [s for s in snapshots if s[0] <= cutoff]
        if candidates:
            nearest = max(candidates, key=lambda s: s[0])
            results[key] = current_pnl - nearest[1]
        else:
            results[key] = None

    return results


def format_money(val: float | None, show_sign: bool = False) -> str:
    if val is None:
        return "-"
    if show_sign:
        sign = "+" if val > 0 else ("-" if val < 0 else "")
        return f"{sign}${abs(val):,.2f}"
    return f"${val:,.2f}"


def format_count(val: int | None) -> str:
    if val is None:
        return "-"
    return str(val)


def format_pnl_change_line(changes: dict[str, float | None]) -> str:
    parts = []
    labels = [("30m", "last 30 minutes"), ("3h", "last 3 hours"), ("24h", "last 24 hours")]
    for key, label in labels:
        val = changes.get(key)
        if val is None:
            parts.append(f"{label}: not enough history")
        else:
            parts.append(f"{label}: {format_money(val, show_sign=True)}")
    return "Change in total pnl: " + " | ".join(parts)


def fetch_recent_totals(
    connection: sqlite3.Connection,
    limit: int = 24,
) -> list[tuple[str, float]]:
    if not _table_exists(connection, "total_pnl_snapshots"):
        return []
    rows = connection.execute(
        """
        SELECT recorded_at, pnl
        FROM total_pnl_snapshots
        WHERE group_name = 'TOTAL'
        ORDER BY recorded_at DESC
        LIMIT ?
        """,
        (limit,),
    ).fetchall()
    return [(r[0], float(r[1])) for r in rows]


def snapshot_holds_copy_at_cost(connection: sqlite3.Connection, recorded_at: str) -> bool:
    """True when that snapshot counted open copy positions at cost: it stored no open value for them."""
    row = connection.execute(
        "SELECT value, open_cost FROM total_pnl_snapshots WHERE recorded_at = ? AND group_name = ?",
        (recorded_at, COPY_BOOK),
    ).fetchone()
    return row is not None and row[0] is None and (row[1] or 0.0) > 0


def format_zero_point_section(
    baseline_time: str | None,
    total_pnl: float | None,
    baseline_pnl: float | None,
    groups: list[GroupResult],
    baseline_at_cost: bool,
) -> str:
    if baseline_time is None or total_pnl is None or baseline_pnl is None:
        return "### Since the zero point\n\nnot available"
    diff = total_pnl - baseline_pnl
    base = sum(return_base(groups))
    pct = f" ({diff / base * 100.0:+.2f}%)" if base else ""
    diff_sign = "+" if diff >= 0 else "-"
    diff_str = f"{diff_sign}${abs(diff):,.2f}"
    lines = [
        "### Since the zero point",
        "",
        f"Zero point: {baseline_time}",
        f"Base: {describe_base(groups)}",
        f"Result since zero point: {diff_str}{pct}",
    ]
    if baseline_at_cost:
        lines.append(
            "Note: the zero point snapshot counted open copy positions at cost, not at best bid, "
            "so this result also includes the switch between the two methods."
        )
    lines += ["", "This is a reporting number only and does not limit what the books trade."]
    return "\n".join(lines)


def format_table(groups: list[GroupResult]) -> str:
    header = (
        "| Group | Starting Cash | Value | P&L | Open Cost (at cost) | "
        "Settled | Open | Newest Equity / Trade | Notes |"
    )
    separator = "|---|---|---|---|---|---|---|---|---|"
    lines = [header, separator]
    for g in groups:
        time_str = g.newest_time if g.newest_time else "-"
        lines.append(
            f"| {g.name} | {format_money(g.starting_cash)} | {format_money(g.value)} | "
            f"{format_money(g.pnl, show_sign=True)} | {format_money(g.open_cost)} | "
            f"{format_count(g.settled_count)} | {format_count(g.open_count)} | "
            f"{time_str} | {g.note} |"
        )
    return "\n".join(lines)


def format_report(
    connection: sqlite3.Connection,
    groups: list[GroupResult],
    recorded_at: str,
    current_time: datetime | None = None,
) -> str:
    table_str = format_table(groups)

    total_group = next((g for g in groups if g.name == "TOTAL"), None)
    total_pnl = total_group.pnl if total_group is not None else None

    baseline = get_baseline(connection) if total_pnl is not None else None
    if baseline is None or total_pnl is None:
        zero_point_section = format_zero_point_section(None, None, None, groups, False)
    else:
        baseline_time, baseline_pnl = baseline
        zero_point_section = format_zero_point_section(
            baseline_time,
            total_pnl,
            baseline_pnl,
            groups,
            snapshot_holds_copy_at_cost(connection, baseline_time),
        )

    if total_pnl is None:
        change_line = "Change in total pnl: not available (current total P&L is missing)"
    else:
        changes = compute_pnl_changes(connection, total_pnl, current_time)
        change_line = format_pnl_change_line(changes)

    recent_totals = fetch_recent_totals(connection, limit=24)
    history_lines = [
        "### Recent Total P&L History (last 24 snapshots)",
        "",
        "| Time | Total P&L |",
        "|---|---|",
    ]
    for rec_at, pnl_val in recent_totals:
        history_lines.append(f"| {rec_at} | {format_money(pnl_val, show_sign=True)} |")

    report_parts = [
        "# Total Paper P&L Report",
        "",
        f"Recorded at: {recorded_at}",
        "",
        table_str,
        "",
        zero_point_section,
        "",
        change_line,
        "",
        "\n".join(history_lines),
        "",
    ]
    return "\n".join(report_parts)
