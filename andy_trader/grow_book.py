"""Long-term paper mix of stocks, government bonds and gold."""

from datetime import UTC, date, datetime, time, timedelta
from http.client import HTTPException
from itertools import pairwise
import json
from math import isfinite
import sqlite3
from statistics import stdev
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

SYMBOLS = ("SPY", "EFA", "IEF", "GLD")
STARTING_CASH = 10_000.0
COST_RATE = 0.001
HISTORY_DAYS = 120
RETURN_DAYS = 60
NEW_YORK = ZoneInfo("America/New_York")


class PriceError(RuntimeError):
    """The mix cannot be priced from this answer."""


def _yahoo_chart(symbol: str, now: datetime) -> dict:
    url = (
        f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
        f"?period1=0&period2={int(now.timestamp())}&interval=1d&events=div%2Csplit"
    )
    request = Request(url, headers={"User-Agent": "Mozilla/5.0"})
    try:
        with urlopen(request, timeout=60) as response:
            chart = json.load(response)["chart"]
        if chart.get("error"):
            raise PriceError(f"Yahoo request failed for {symbol}: {chart['error']}")
        return chart["result"][0]
    except (OSError, HTTPException) as exc:
        raise PriceError(f"Yahoo request failed for {symbol}: {exc}") from exc
    except (ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
        raise PriceError(f"Yahoo returned no usable chart for {symbol}.") from exc


def _finished_closes(symbol: str, chart: dict, through: date) -> dict[date, float]:
    try:
        stamps = chart["timestamp"]
        closes = chart["indicators"]["adjclose"][0]["adjclose"]
    except (KeyError, IndexError, TypeError) as exc:
        raise PriceError(f"Missing dates or adjusted closes for {symbol}.") from exc
    if not isinstance(stamps, list) or not isinstance(closes, list) or len(stamps) != len(closes):
        raise PriceError(f"Dates and adjusted closes do not match for {symbol}.")

    result = {}
    # Yahoo can repeat the latest session. Keep its last quote, as in the research.
    for stamp, close in zip(reversed(stamps), reversed(closes)):
        try:
            day = datetime.fromtimestamp(stamp, NEW_YORK).date()
        except (TypeError, ValueError, OverflowError, OSError) as exc:
            raise PriceError(f"Invalid trading date for {symbol}.") from exc
        if day > through or day in result:
            continue
        if not isinstance(close, (int, float)) or not isfinite(close) or close <= 0:
            raise PriceError(f"Missing or invalid adjusted close for {symbol} on {day}.")
        result[day] = close
        if len(result) == HISTORY_DAYS:
            break
    return result


def fetch_prices(now: datetime) -> dict[date, dict[str, float]]:
    """Return the last 120 finished sessions, oldest first, or reject the whole set."""
    local = now.astimezone(NEW_YORK)
    through = local.date()
    if local.time() < time(16, 30):
        through -= timedelta(days=1)

    prices = {}
    for symbol in SYMBOLS:
        closes = _finished_closes(symbol, _yahoo_chart(symbol, now), through)
        if len(closes) < HISTORY_DAYS:
            raise PriceError(f"Need {HISTORY_DAYS} finished closes for {symbol}, got {len(closes)}.")
        latest = max(closes)
        if (local.date() - latest).days > 7:
            raise PriceError(f"Latest {symbol} price on {latest} is more than 7 days old.")
        for day, close in closes.items():
            prices.setdefault(day, {})[symbol] = close

    days = sorted(prices)[-HISTORY_DAYS:]
    for day in days:
        for symbol in SYMBOLS:
            if symbol not in prices[day]:
                raise PriceError(f"Missing adjusted close for {symbol} on {day}.")
    return {day: prices[day] for day in days}


def weights(prices: dict[date, dict[str, float]]) -> dict[str, float]:
    """Normalize inverse sample volatility over the last 60 close-to-close returns."""
    days = sorted(prices)[-(RETURN_DAYS + 1):]
    if len(days) < RETURN_DAYS + 1:
        raise PriceError(f"Need {RETURN_DAYS + 1} closes to calculate weights.")
    inverse = {}
    for symbol in SYMBOLS:
        returns = (prices[b][symbol] / prices[a][symbol] - 1 for a, b in pairwise(days))
        volatility = stdev(returns)
        if volatility == 0:
            raise PriceError(f"Cannot calculate a weight for {symbol}: its returns have no variation.")
        inverse[symbol] = 1 / volatility
    total = sum(inverse.values())
    return {symbol: value / total for symbol, value in inverse.items()}


def initialize_grow_book(connection: sqlite3.Connection) -> None:
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS grow_book_days (
            day TEXT NOT NULL PRIMARY KEY,
            worth REAL NOT NULL,
            spy REAL NOT NULL,
            efa REAL NOT NULL,
            ief REAL NOT NULL,
            gld REAL NOT NULL,
            cost REAL NOT NULL
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS grow_book_trades (
            day TEXT NOT NULL,
            name TEXT NOT NULL,
            dollars REAL NOT NULL,
            cost REAL NOT NULL,
            PRIMARY KEY (day, name)
        )
        """
    )


def run_once(connection: sqlite3.Connection, *, now: datetime | None = None) -> None:
    """Open the book at the newest finished close if it has not started yet."""
    prices = fetch_prices(now or datetime.now(UTC))
    day = max(prices).isoformat()
    targets = weights(prices)
    # The fee is charged on invested dollars, not on the starting balance.
    cost = STARTING_CASH * COST_RATE / (1 + COST_RATE)
    worth = STARTING_CASH - cost
    holdings = {name: worth * targets[name] for name in SYMBOLS}

    with connection:
        connection.execute("BEGIN IMMEDIATE")
        initialize_grow_book(connection)
        if connection.execute("SELECT 1 FROM grow_book_days LIMIT 1").fetchone():
            return
        connection.execute(
            "INSERT INTO grow_book_days (day, worth, spy, efa, ief, gld, cost) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (day, worth, *holdings.values(), cost),
        )
        connection.executemany(
            "INSERT INTO grow_book_trades (day, name, dollars, cost) VALUES (?, ?, ?, ?)",
            [(day, name, dollars, abs(dollars) * COST_RATE) for name, dollars in holdings.items()],
        )
