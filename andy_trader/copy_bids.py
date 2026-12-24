"""Best bids of open copy positions, shared by the copy book, the learning rule and the profit report."""
from __future__ import annotations

from math import inf
import sqlite3


def read_price(value: object) -> float | None:
    """The price as a number, or None when it is not a number above 0 and at most 1."""
    if isinstance(value, bool):  # float(True) is 1.0, which looks like a real price.
        return None
    try:
        price = float(value)
    except (OverflowError, TypeError, ValueError):
        return None
    return price if 0 < price <= 1 else None


def best_bid(book: dict) -> float | None:
    """The highest bid, or None when there is no bid or any level is damaged.

    One damaged level rejects the whole book, because the levels left could be far below the real bid.
    """
    try:
        levels = [(read_price(level["price"]), float(level["size"])) for level in book.get("bids") or []]
    except (AttributeError, KeyError, OverflowError, TypeError, ValueError):
        return None
    if any(price is None or not 0 < size < inf for price, size in levels):
        return None
    return max((price for price, _ in levels), default=None)


def save_last_bids(connection: sqlite3.Connection, bids: dict[str, tuple[float, str]]) -> None:
    """Store each token's (bid, read time) unless a newer one is already stored. The caller commits."""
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
        [(token_id, bid, read_at) for token_id, (bid, read_at) in bids.items()],
    )


def load_last_bids(connection: sqlite3.Connection) -> dict[str, tuple[float, str]]:
    """Bid and read time of each token. Empty when no pass has stored a bid yet."""
    if connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'copy_book_last_bids'"
    ).fetchone() is None:
        return {}
    rows = connection.execute("SELECT token_id, bid, read_at FROM copy_book_last_bids").fetchall()
    return {row[0]: (float(row[1]), row[2]) for row in rows if read_price(row[1]) is not None}
