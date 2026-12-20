"""Model pricing and cash settlement for paper European FX options."""

import sqlite3
from dataclasses import dataclass, field
from datetime import datetime
from math import erfc, exp, isfinite, log, sqrt
from statistics import NormalDist

from andy_trader.instruments import get_instrument
from andy_trader.market_calendar import trading_age_minutes


TRADING_DAYS = 252
NORMAL = NormalDist()
SQRT_2 = sqrt(2)


@dataclass(frozen=True)
class PaperOptionQuote:
    option_type: str
    strike: float
    expiry: datetime
    quoted_at: datetime
    spot_bid: float
    spot_ask: float
    spot_mid: float
    r_domestic: float
    r_foreign: float
    time_to_expiry_years: float
    model_iv: float
    bid_iv: float
    ask_iv: float
    theoretical_price: float
    bid_price: float
    ask_price: float
    delta: float
    vega: float
    model_priced: bool = field(default=True, init=False)


def _validate_model(option_type, spot, strike, t_years, vol, r_domestic, r_foreign):
    if option_type not in ("call", "put"):
        raise ValueError("option_type must be call or put")
    if not all(value > 0 and isfinite(value) for value in (spot, strike, vol)):
        raise ValueError("spot, strike and volatility must be positive and finite")
    if not (t_years >= 0 and isfinite(t_years)):
        raise ValueError("time to expiry must be nonnegative and finite")
    if not (isfinite(r_domestic) and isfinite(r_foreign)):
        raise ValueError("interest rates must be finite")


def _d1(spot, strike, t_years, vol, r_domestic, r_foreign, period_vol):
    return (log(spot / strike) + (r_domestic - r_foreign + vol**2 / 2) * t_years) / period_vol


def _cdf(x):
    return erfc(-x / SQRT_2) / 2


def garman_kohlhagen(option_type, spot, strike, t_years, vol, r_domestic, r_foreign):
    """Return the model premium in quote currency per unit of base currency."""
    _validate_model(option_type, spot, strike, t_years, vol, r_domestic, r_foreign)
    if t_years == 0:
        return settle_intrinsic(option_type, strike, spot)
    period_vol = vol * sqrt(t_years)
    d1 = _d1(spot, strike, t_years, vol, r_domestic, r_foreign, period_vol)
    d2 = d1 - period_vol
    discounted_spot = spot * exp(-r_foreign * t_years)
    discounted_strike = strike * exp(-r_domestic * t_years)
    if option_type == "call":
        return discounted_spot * _cdf(d1) - discounted_strike * _cdf(d2)
    return discounted_strike * _cdf(-d2) - discounted_spot * _cdf(-d1)


def greeks(option_type, spot, strike, t_years, vol, r_domestic, r_foreign):
    """Return spot delta and vega per 1.00 volatility, using limiting values at expiry."""
    _validate_model(option_type, spot, strike, t_years, vol, r_domestic, r_foreign)
    if t_years == 0:
        delta = 0.5 if spot == strike else float(spot > strike)
        return {"delta": delta if option_type == "call" else delta - 1, "vega": 0.0}
    root_time = sqrt(t_years)
    d1 = _d1(spot, strike, t_years, vol, r_domestic, r_foreign, vol * root_time)
    discount = exp(-r_foreign * t_years)
    delta = _cdf(d1) if option_type == "call" else -_cdf(-d1)
    return {"delta": discount * delta, "vega": spot * discount * NORMAL.pdf(d1) * root_time}


def trading_years(calendar_id: str, now: datetime, expiry: datetime) -> float:
    return trading_age_minutes(calendar_id, now, expiry) / (TRADING_DAYS * 24 * 60)


def annual_vol_from_daily_variance(daily_variance: float) -> float:
    return sqrt(daily_variance * TRADING_DAYS)


def price_paper_option(option_type, strike, spot_bid, spot_ask, now, expiry, calendar_id,
                       daily_variance_forecast, r_domestic, r_foreign, vol_markup) -> PaperOptionQuote:
    """Return a model price, not a market quote. Buying pays the ask; selling receives the bid."""
    if not 0 <= vol_markup < 1:
        raise ValueError("vol_markup must be in [0, 1)")
    if not (0 < spot_bid <= spot_ask and isfinite(spot_ask)):
        raise ValueError("spot requires 0 < bid <= ask with a finite ask")
    if expiry < now:
        raise ValueError("expiry must not precede the quote time")
    spot_mid = spot_bid + (spot_ask - spot_bid) / 2
    years = trading_years(calendar_id, now, expiry)
    model_iv = annual_vol_from_daily_variance(daily_variance_forecast)
    bid_iv = model_iv * (1 - vol_markup)
    ask_iv = model_iv * (1 + vol_markup)
    theoretical = garman_kohlhagen(option_type, spot_mid, strike, years, model_iv, r_domestic, r_foreign)
    bid = ask = theoretical
    if vol_markup and years:
        bid = garman_kohlhagen(option_type, spot_mid, strike, years, bid_iv, r_domestic, r_foreign)
        ask = garman_kohlhagen(option_type, spot_mid, strike, years, ask_iv, r_domestic, r_foreign)
    sensitivities = greeks(option_type, spot_mid, strike, years, model_iv, r_domestic, r_foreign)
    return PaperOptionQuote(
        option_type, strike, expiry, now, spot_bid, spot_ask, spot_mid, r_domestic, r_foreign,
        years, model_iv, bid_iv, ask_iv, theoretical, bid, ask, sensitivities["delta"], sensitivities["vega"],
    )


def settle_intrinsic(option_type, strike, spot_at_expiry):
    """Cash-settle the expiry fixing in quote currency per unit of base currency."""
    if option_type == "call":
        return max(spot_at_expiry - strike, 0.0)
    if option_type == "put":
        return max(strike - spot_at_expiry, 0.0)
    raise ValueError("option_type must be call or put")


_QUOTES_TABLE = """
CREATE TABLE IF NOT EXISTS paper_option_quotes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    underlying TEXT NOT NULL,
    option_type TEXT NOT NULL,
    strike REAL NOT NULL,
    expiry TEXT NOT NULL,
    quoted_at TEXT NOT NULL,
    spot_bid REAL NOT NULL,
    spot_ask REAL NOT NULL,
    spot_mid REAL NOT NULL,
    r_domestic REAL NOT NULL,
    r_foreign REAL NOT NULL,
    time_to_expiry_years REAL NOT NULL,
    model_iv REAL NOT NULL,
    bid_iv REAL NOT NULL,
    ask_iv REAL NOT NULL,
    theoretical_price REAL NOT NULL,
    bid_price REAL NOT NULL,
    ask_price REAL NOT NULL,
    delta REAL NOT NULL,
    vega REAL NOT NULL,
    model_priced INTEGER NOT NULL,
    rate_source TEXT NOT NULL,
    vol_source TEXT NOT NULL
)
"""


_POSITIONS_TABLE = """
CREATE TABLE IF NOT EXISTS paper_option_positions (
    id INTEGER PRIMARY KEY,
    book TEXT NOT NULL,
    underlying TEXT NOT NULL,
    option_type TEXT NOT NULL,
    side TEXT NOT NULL,
    strike REAL NOT NULL,
    expiry TEXT NOT NULL,
    contracts REAL NOT NULL,
    entry_price REAL NOT NULL,
    entry_iv REAL NOT NULL,
    opened_at TEXT NOT NULL,
    settled_at TEXT,
    settle_spot REAL,
    payout REAL,
    pnl REAL
)
"""


def record_quote(connection: sqlite3.Connection, underlying: str, quote: PaperOptionQuote,
                 rate_source: str, vol_source: str) -> int:
    """Append one model-priced quote and its sources; return its row ID."""
    underlying = get_instrument(underlying).instrument
    with connection:
        connection.execute(_QUOTES_TABLE)
        cursor = connection.execute("""
            INSERT INTO paper_option_quotes (
                underlying, option_type, strike, expiry, quoted_at, spot_bid, spot_ask, spot_mid,
                r_domestic, r_foreign, time_to_expiry_years, model_iv, bid_iv, ask_iv,
                theoretical_price, bid_price, ask_price, delta, vega, model_priced, rate_source, vol_source
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            underlying, quote.option_type, quote.strike, quote.expiry.isoformat(), quote.quoted_at.isoformat(),
            quote.spot_bid, quote.spot_ask, quote.spot_mid, quote.r_domestic, quote.r_foreign,
            quote.time_to_expiry_years, quote.model_iv, quote.bid_iv, quote.ask_iv, quote.theoretical_price,
            quote.bid_price, quote.ask_price, quote.delta, quote.vega, quote.model_priced, rate_source, vol_source,
        ))
    return cursor.lastrowid


def open_option_position(connection: sqlite3.Connection, book: str, underlying: str,
                         quote: PaperOptionQuote, side: str, contracts: float) -> int:
    """Open a paper position in base-currency units. Premium is in quote currency per unit."""
    underlying = get_instrument(underlying).instrument
    if side not in ("long", "short"):
        raise ValueError("side must be long or short")
    if not (contracts > 0 and isfinite(contracts)):
        raise ValueError("contracts must be positive and finite")
    entry_price, entry_iv = (quote.ask_price, quote.ask_iv) if side == "long" else (quote.bid_price, quote.bid_iv)
    with connection:
        connection.execute(_POSITIONS_TABLE)
        cursor = connection.execute("""
            INSERT INTO paper_option_positions (
                book, underlying, option_type, side, strike, expiry, contracts, entry_price, entry_iv, opened_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (book, underlying, quote.option_type, side, quote.strike, quote.expiry.isoformat(),
              contracts, entry_price, entry_iv, quote.quoted_at.isoformat()))
    return cursor.lastrowid


def settle_option_position(connection: sqlite3.Connection, position_id: int,
                           spot_at_expiry: float, now: datetime) -> None:
    """Settle once at the expiry fixing. Premium, payout and PnL are in quote currency, without conversion."""
    if not (spot_at_expiry > 0 and isfinite(spot_at_expiry)):
        raise ValueError("spot_at_expiry must be positive and finite")
    with connection:
        connection.execute(_POSITIONS_TABLE)
        row = connection.execute("""
            SELECT option_type, side, strike, expiry, contracts, entry_price, settled_at
            FROM paper_option_positions WHERE id = ?
        """, (position_id,)).fetchone()
        if row is None:
            raise ValueError(f"No paper option position with id {position_id}")
        option_type, side, strike, expiry, contracts, entry_price, settled_at = row
        if settled_at is not None:
            raise ValueError(f"Paper option position {position_id} is already settled")
        if now < datetime.fromisoformat(expiry):
            raise ValueError("Cannot settle a paper option before expiry")
        payout = settle_intrinsic(option_type, strike, spot_at_expiry) * contracts
        premium = entry_price * contracts
        pnl = payout - premium if side == "long" else premium - payout
        updated = connection.execute("""
            UPDATE paper_option_positions SET settled_at = ?, settle_spot = ?, payout = ?, pnl = ?
            WHERE id = ? AND settled_at IS NULL
        """, (now.isoformat(), spot_at_expiry, payout, pnl, position_id))
        if updated.rowcount != 1:
            raise ValueError(f"Paper option position {position_id} is already settled")
