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


def _finished_closes(
    symbol: str, chart: dict, through: date, last_day: date | None
) -> dict[date, float]:
    try:
        stamps = chart["timestamp"]
        closes = chart["indicators"]["adjclose"][0]["adjclose"]
    except (KeyError, IndexError, TypeError) as exc:
        raise PriceError(f"Missing dates or adjusted closes for {symbol}.") from exc
    if not isinstance(stamps, list) or not isinstance(closes, list) or len(stamps) != len(closes):
        raise PriceError(f"Dates and adjusted closes do not match for {symbol}.")

    result = {}
    needed = HISTORY_DAYS
    newer = None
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
        # Each month boundary needs 60 returns ending on the older close.
        if last_day and day >= last_day and newer and day.month != newer.month:
            needed = max(needed, len(result) + RETURN_DAYS)
        newer = day
        if len(result) >= needed and (last_day is None or day <= last_day):
            break
    if last_day and last_day not in result:
        raise PriceError(f"Missing adjusted close for {symbol} on the last saved day, {last_day}.")
    if len(result) < needed:
        raise PriceError(f"Need {needed} finished closes for {symbol}, got {len(result)}.")
    return result


def fetch_prices(now: datetime, last_day: date | None = None) -> dict[date, dict[str, float]]:
    """Keep at least 120 finished sessions and enough history for every missed signal."""
    local = now.astimezone(NEW_YORK)
    through = local.date()
    if local.time() < time(16, 30):
        through -= timedelta(days=1)

    prices = {}
    for symbol in SYMBOLS:
        closes = _finished_closes(symbol, _yahoo_chart(symbol, now), through, last_day)
        latest = max(closes)
        if (local.date() - latest).days > 7:
            raise PriceError(f"Latest {symbol} price on {latest} is more than 7 days old.")
        for day, close in closes.items():
            prices.setdefault(day, {})[symbol] = close

    days = sorted(prices)
    for day in reversed(days):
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


def _monthly_targets(prices, days, start):
    targets = {}
    for i in range(start, len(days)):
        if days[i - 1].month != days[i].month:
            window = days[i - RETURN_DAYS - 1:i]
            targets[days[i]] = weights({day: prices[day] for day in window})
    return targets


def _rebalance(holdings, gross, targets):
    # Fees reduce the dollars available to invest. Each pass shrinks the
    # remaining fee error by at least 1,000, down to rounding in six passes.
    net = gross
    for _ in range(6):
        turnover = sum(abs(net * targets[name] - holdings[name]) for name in SYMBOLS)
        net = gross - COST_RATE * turnover
    updated = {name: net * targets[name] for name in SYMBOLS}
    trades = {name: updated[name] - holdings[name] for name in SYMBOLS}
    return updated, trades


def _save_day(connection, previous, day, holdings, trades):
    cost = sum(abs(dollars) * COST_RATE for dollars in trades.values())

    with connection:
        connection.execute("BEGIN IMMEDIATE")
        if previous is None:
            initialize_grow_book(connection)
        # Another run may have advanced the book while Yahoo was responding.
        latest = connection.execute("SELECT MAX(day) FROM grow_book_days").fetchone()[0]
        if latest != (previous.isoformat() if previous else None):
            return False
        connection.execute(
            "INSERT INTO grow_book_days (day, worth, spy, efa, ief, gld, cost) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (day.isoformat(), sum(holdings.values()), *holdings.values(), cost),
        )
        if trades:
            connection.executemany(
                "INSERT INTO grow_book_trades (day, name, dollars, cost) VALUES (?, ?, ?, ?)",
                ((day.isoformat(), name, dollars, abs(dollars) * COST_RATE)
                 for name, dollars in trades.items() if dollars),
            )
    return True


def _latest_holdings(connection):
    if not connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'grow_book_days'"
    ).fetchone():
        return None
    return connection.execute(
        "SELECT day, spy, efa, ief, gld FROM grow_book_days ORDER BY day DESC LIMIT 1"
    ).fetchone()


def run_once(connection: sqlite3.Connection, *, now: datetime | None = None) -> str:
    """Validate every signal before saving any of the missed trading days."""
    saved = _latest_holdings(connection)
    previous = date.fromisoformat(saved[0]) if saved else None
    prices = fetch_prices(now or datetime.now(UTC), previous)
    days = list(prices)
    if previous == days[-1]:
        return f"No new finished trading day since {previous}."

    if saved:
        holdings = dict(zip(SYMBOLS, saved[1:]))
        start = days.index(previous) + 1
        targets = _monthly_targets(prices, days, start)
    else:
        holdings = dict.fromkeys(SYMBOLS, 0.0)
        start = len(days) - 1
        targets = {days[-1]: weights(prices)}

    for day in days[start:]:
        if previous:
            for name in SYMBOLS:
                holdings[name] *= prices[day][name] / prices[previous][name]
        trades = {}
        if day in targets:
            gross = sum(holdings.values()) if previous else STARTING_CASH
            holdings, trades = _rebalance(holdings, gross, targets[day])
        if not _save_day(connection, previous, day, holdings, trades):
            return "Another run updated the long-term mix."
        previous = day

    return f"Long-term mix saved through {previous}, worth ${sum(holdings.values()):,.2f}."
