"""Best bids of open copy positions, shared by the copy book, the learning rule and the profit report."""
from __future__ import annotations

from math import inf
import sqlite3


def valid_price(price: float) -> bool:
    """True for a price between 0 and 1. NaN and infinity fail the comparison."""
    return 0 < price <= 1


def best_bid(book: dict) -> float | None:
    """The highest bid, or None when there is no bid or any level is damaged.

    One damaged level rejects the whole book, because the levels left could be far below the real bid.
    """
    try:
        levels = [(float(level["price"]), float(level["size"])) for level in book.get("bids") or []]
    except (AttributeError, KeyError, TypeError, ValueError):
        return None
    if not all(valid_price(price) and 0 < size < inf for price, size in levels):
        return None
    return max((price for price, _ in levels), default=None)


def save_last_bids(connection: sqlite3.Connection, bids: dict[str, float], read_at: str) -> None:
    """Store each token's bid unless a newer one is already stored."""
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS copy_book_last_bids (
            token_id TEXT PRIMARY KEY,
            bid REAL NOT NULL,
            read_at TEXT NOT NULL
        )
        """
    )
    connection.executemany(
        """
        INSERT INTO copy_book_last_bids (token_id, bid, read_at) VALUES (?, ?, ?)
        ON CONFLICT(token_id) DO UPDATE SET bid = excluded.bid, read_at = excluded.read_at
        WHERE excluded.read_at >= copy_book_last_bids.read_at
        """,
        [(token_id, bid, read_at) for token_id, bid in bids.items()],
    )
    connection.commit()


def load_last_bids(connection: sqlite3.Connection) -> dict[str, tuple[float, str]]:
    """Bid and read time of each token. Empty when no pass has stored a bid yet."""
    if connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'copy_book_last_bids'"
    ).fetchone() is None:
        return {}
    rows = connection.execute("SELECT token_id, bid, read_at FROM copy_book_last_bids").fetchall()
    return {row[0]: (float(row[1]), row[2]) for row in rows if valid_price(row[1])}
