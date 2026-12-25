"""Best bids of open copy positions, shared by the copy book, the learning rule and the profit report."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
import sqlite3

from andy_trader.complete_set import taker_fee

BidLevels = list[tuple[float, Decimal]]


def read_bid_levels(book: dict) -> BidLevels:
    levels = []
    try:
        for level in book.get("bids") or []:
            price = read_price(level["price"])
            size = Decimal(str(level["size"]))
            if price is None or not size.is_finite() or size <= 0:
                return []
            levels.append((price, size))
    except (AttributeError, KeyError, InvalidOperation, TypeError):
        return []
    return levels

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
    return max((price for price, _ in read_bid_levels(book)), default=None)


def walk_bid_book(levels: BidLevels, shares: float, *, fee_rate: float) -> tuple[float, float] | None:
    """Sell into bids sorted low to high. Consume depth only when all shares sell."""
    target = remaining = Decimal(str(shares))
    proceeds = fee = Decimal(0)
    for index in range(len(levels) - 1, -1, -1):
        price, size = levels[index]
        take = min(size, remaining)
        level_price = Decimal(str(price))
        proceeds += take * level_price
        fee += taker_fee(take, level_price, fee_rate)
        remaining -= take
        if remaining == 0:
            del levels[index + 1:]
            if take == size:
                levels.pop()
            else:
                levels[index] = price, size - take
            return float(proceeds / target), float(fee)
    return None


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
