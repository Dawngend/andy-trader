"""Bybit perpetual funding for paper books."""

from andy_trader.learning_rule import _table_exists
from andy_trader.signals import FUNDING_RATE, initialize_signals


def initialize_funding(connection):
    initialize_signals(connection)
    columns = {row[1] for row in connection.execute("PRAGMA table_info(paper_funding)")}
    if "recorded_at" in columns:
        return
    with connection:
        if not connection.in_transaction:
            connection.execute("BEGIN IMMEDIATE")
        columns = {row[1] for row in connection.execute("PRAGMA table_info(paper_funding)")}
        if columns:
            if "recorded_at" not in columns:
                connection.execute("ALTER TABLE paper_funding ADD COLUMN recorded_at TEXT")
            return
        connection.execute("""
            CREATE TABLE paper_funding (
                book TEXT NOT NULL, instrument TEXT NOT NULL, funding_time TEXT NOT NULL,
                rate REAL NOT NULL, quantity REAL NOT NULL, price REAL NOT NULL, amount REAL NOT NULL, recorded_at TEXT,
                PRIMARY KEY (book, instrument, funding_time)
            )
        """)
        if _table_exists(connection, "opus_funding"):
            connection.execute("""
                INSERT INTO paper_funding (book, instrument, funding_time, rate, quantity, price, amount)
                SELECT 'opus', instrument, funding_time, rate, quantity, price, amount FROM opus_funding
            """)


def funding_rates(connection, coin, start, now):
    """Rate by funding time. Positive means a long pays a short."""
    return dict(connection.execute("""
        SELECT observed_time, value FROM crypto_signals
        WHERE signal = ? AND source = 'bybit' AND instrument = ? AND degraded = 0 AND value IS NOT NULL
          AND observed_time > ? AND observed_time <= ? AND first_seen_at <= ? ORDER BY observed_time, last_seen_at
    """, (FUNDING_RATE, coin, start, now, now)))


def _funding_price(connection, coin, funding_time, now):
    row = connection.execute("""
        SELECT open FROM crypto_observations
        WHERE instrument = ? AND venue = 'bybit' AND interval = '1h' AND degraded = 0 AND open > 0
          AND open_time = ? AND first_seen_at <= ? ORDER BY first_seen_at LIMIT 1
    """, (coin, funding_time, now)).fetchone()
    return row[0] if row is not None else None


def charge_funding(connection, book, coin, now):
    """Pay or receive every funding time once, using the signed quantity then held."""
    trades = iter(connection.execute("""
        SELECT executed_at, side, qty FROM paper_trades WHERE predictor = ? AND instrument = ?
        ORDER BY executed_at, id
    """, (book, coin)).fetchall())
    trade = next(trades, None)
    if trade is None:
        return
    following = next(trades, None)
    charged = {row[0] for row in connection.execute(
        "SELECT funding_time FROM paper_funding WHERE book = ? AND instrument = ?", (book, coin)
    )}
    for funding_time, rate in funding_rates(connection, coin, trade[0], now).items():
        while following is not None and following[0] <= funding_time:
            trade, following = following, next(trades, None)
        _, side, held = trade
        if side == "flat" or funding_time in charged:
            continue
        price = _funding_price(connection, coin, funding_time, now)
        if price is None:
            continue  # A later pass can charge it once the exact hour is stored.
        quantity = held if side == "long" else -held
        amount = -quantity * price * rate
        with connection:
            inserted = connection.execute("""
                INSERT INTO paper_funding (book, instrument, funding_time, rate, quantity, price, amount, recorded_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (book, instrument, funding_time) DO NOTHING
            """, (book, coin, funding_time, rate, quantity, price, amount, now)).rowcount
            if inserted:
                connection.execute("""
                    UPDATE paper_portfolio_state SET cash = cash + ? WHERE predictor = ? AND instrument = ?
                """, (amount, book, coin))
