"""Slow, once-a-day, paper-only trend-following books.

Every other book in this project trades the AI's direction calls many times
a day. Measured on the ledger, those calls have no edge over the next 15 to
480 minutes, and every round trip costs 30 bps (10 bps fee and 5 bps
slippage per leg), so the churn loses money. An offline test on 18 months of
daily Bybit candles found that a 40-day momentum rule at 1x was net positive
after the same costs in both halves of the data, with very low turnover.
This book trades that rule forward, on paper, to see if it holds up live.

`trend_vote` runs alongside trend40, voting on the signs of 20-, 40- and
60-day close changes. It needs 61 completed daily closes and is a forward
paper test, not a replacement for trend40.

`trend40_nostop` is a separate paper test of the same 40-day rule with
no daily loss stop. It keeps the drawdown and total loss halts.

`acct500` is a separate 500 dollar paper account running the trend40 rule,
split evenly across the instruments. It opens its first position as soon as
it can, even on a day already claimed.

It reuses `andy_trader.portfolio` exactly as the probe books do: same
`get_or_create_state`, same `execute_paper_trade`, same `mark_to_market`, same
costs. It also runs the same `check_and_enforce` risk interlock the probe
loop runs, so a kill switch tripped against this book's own equity still
forces it flat. It never touches the sender, the gated book, or the probe
books.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import sqlite3

from andy_trader.funding import charge_funding, initialize_funding
from andy_trader.portfolio import execute_paper_trade, get_or_create_state, initialize_portfolio, mark_to_market
from andy_trader.risk import RiskLimits, check_and_enforce

TREND_BOOK = "trend40"
NO_DAILY_STOP_BOOK = "trend40_nostop"
STARTING_CASH = 1000.0
LEVERAGE = 1.0
LOOKBACK_DAYS = 40
VOTE_LOOKBACK_DAYS = 60
STALE_PRICE_SECONDS = 150
DEFAULT_LIMITS = RiskLimits()
NO_DAILY_STOP_LIMITS = RiskLimits(max_daily_loss_pct=float("inf"))

# Same universe as run_probe_watch.INSTRUMENTS, duplicated rather than
# imported so this paper-only module never depends on the probe watch script.
INSTRUMENTS = tuple(f"{coin}-USD" for coin in ("BTC", "ETH", "SOL", "XRP", "DOGE", "ADA", "AVAX", "LINK"))

ACCOUNT_BOOK = "acct500"
ACCOUNT_STARTING_CASH = 500.0
BOOK_STARTING_CASH = {
    TREND_BOOK: STARTING_CASH,
    NO_DAILY_STOP_BOOK: STARTING_CASH,
    "trend_vote": STARTING_CASH,
    ACCOUNT_BOOK: ACCOUNT_STARTING_CASH / len(INSTRUMENTS),
}


def initialize_trend_book(connection: sqlite3.Connection) -> None:
    connection.execute(
        "CREATE TABLE IF NOT EXISTS trend_rebalance_claims "
        "(day TEXT PRIMARY KEY, claimed_at TEXT NOT NULL)"
    )
    connection.commit()


def _completed_daily_closes(connection: sqlite3.Connection, instrument: str, *, now: datetime) -> list[float]:
    """Consecutive confirmed Bybit closes through yesterday, oldest first."""
    close_day = now.date()
    rows = connection.execute(
        """
        SELECT open_time, close,
               CASE WHEN last_seen_at <= :now THEN last_seen_at ELSE first_seen_at END AS seen_at
        FROM crypto_observations
        WHERE instrument = :instrument AND venue = 'bybit' AND interval = '1d' AND degraded = 0
          AND open_time >= :oldest AND open_time < :today AND first_seen_at <= :now
        ORDER BY open_time DESC, seen_at DESC
        """,
        {"instrument": instrument, "now": now.isoformat(), "today": close_day.isoformat(),
         "oldest": (close_day - timedelta(days=VOTE_LOOKBACK_DAYS + 1)).isoformat()},
    )
    closes: list[float] = []
    for row in rows:
        open_day = datetime.fromisoformat(row["open_time"]).date()
        if open_day >= close_day:
            continue
        if open_day != close_day - timedelta(days=1):
            break  # don't shift a calendar lookback across a missing close
        if row["seen_at"] >= close_day.isoformat():
            closes.append(float(row["close"]))
            close_day = open_day
    closes.reverse()
    return closes


def _target_side(closes: list[float]) -> tuple[str, float] | None:
    if len(closes) < LOOKBACK_DAYS + 1:
        return None
    latest = closes[-1]
    earlier = closes[-1 - LOOKBACK_DAYS]
    if earlier == 0:
        return None
    change = latest / earlier - 1.0
    return ("long" if latest > earlier else "short"), change


def _vote_target_side(closes: list[float]) -> tuple[str, int] | None:
    if len(closes) < VOTE_LOOKBACK_DAYS + 1:
        return None
    latest = closes[-1]
    votes = sum(
        (latest > closes[-1 - days]) - (latest < closes[-1 - days])
        for days in (20, 40, VOTE_LOOKBACK_DAYS)
    )
    return ("long" if votes > 0 else "short"), votes


def _has_traded(connection: sqlite3.Connection, book: str, instrument: str) -> bool:
    return connection.execute(
        "SELECT 1 FROM paper_trades WHERE predictor = ? AND instrument = ? LIMIT 1", (book, instrument)
    ).fetchone() is not None


def _funding_start(connection: sqlite3.Connection, now_iso: str) -> str:
    with connection:
        connection.execute("INSERT OR IGNORE INTO trend_rebalance_claims VALUES ('funding_started', ?)", (now_iso,))
        return connection.execute(
            "SELECT claimed_at FROM trend_rebalance_claims WHERE day = 'funding_started'"
        ).fetchone()[0]


def run_once(connection: sqlite3.Connection, *, now: datetime | None = None) -> None:
    initialize_trend_book(connection)
    initialize_portfolio(connection)
    initialize_funding(connection)
    moment = (now or datetime.now(UTC)).astimezone(UTC)
    moment_iso = moment.isoformat()
    today = moment.date().isoformat()
    funding_start = _funding_start(connection, moment_iso)

    # Record the start even when there are no fresh quotes on the first run.
    started = connection.execute(
        "INSERT OR IGNORE INTO trend_rebalance_claims VALUES (?, ?)", (NO_DAILY_STOP_BOOK, moment_iso)
    ).rowcount
    if started:
        for instrument in INSTRUMENTS:
            get_or_create_state(connection, predictor=NO_DAILY_STOP_BOOK, instrument=instrument,
                                starting_cash=STARTING_CASH, leverage=LEVERAGE, now_iso=moment_iso)

    price_cutoff = (moment - timedelta(minutes=1)).isoformat()
    for instrument in INSTRUMENTS:
        price_row = connection.execute(
            "SELECT open_time, close FROM crypto_observations WHERE instrument = ? "
            "AND venue = 'binance' AND interval = '1m' AND degraded = 0 AND close > 0 "
            "AND open_time <= ? ORDER BY open_time DESC, first_seen_at DESC LIMIT 1",
            (instrument, price_cutoff),
        ).fetchone()
        price = None
        if price_row is not None and (moment - datetime.fromisoformat(price_row["open_time"])).total_seconds() <= STALE_PRICE_SECONDS:
            price = price_row["close"]
        closes = None

        for book, target_side in (
            (TREND_BOOK, _target_side),
            (NO_DAILY_STOP_BOOK, _target_side),
            ("trend_vote", _vote_target_side),
            (ACCOUNT_BOOK, _target_side),
        ):
            charge_funding(connection, book, instrument, moment_iso)
            if price is None:
                continue
            # Old funding changes reported cash, not the capital on which past and current risk are compared.
            cash_offset = connection.execute("""
                SELECT total(amount) FROM paper_funding WHERE book = ? AND instrument = ? AND funding_time < ?
            """, (book, instrument, funding_start)).fetchone()[0]
            starting_cash = BOOK_STARTING_CASH[book]
            state = get_or_create_state(connection, predictor=book, instrument=instrument,
                                         starting_cash=starting_cash, leverage=LEVERAGE, now_iso=moment_iso)
            decision = check_and_enforce(connection, predictor=book, instrument=instrument,
                                          starting_cash=starting_cash, now_iso=moment_iso,
                                          current_equity=max(0.0, state.cash - cash_offset + state.position_qty * price),
                                          use_adjusted_equity=True,
                                          limits=NO_DAILY_STOP_LIMITS if book == NO_DAILY_STOP_BOOK else DEFAULT_LIMITS)
            if not decision.allowed:
                if state.position_qty:
                    execute_paper_trade(connection, predictor=book, instrument=instrument,
                                         target_side="flat", price=price, now_iso=moment_iso,
                                         cash_offset=cash_offset,
                                         reason=f"{book} RISK INTERLOCK forced exit: {decision.reason}")
            else:
                claim = f"{today}:{instrument}:{book}"
                # A legacy day-wide claim covered only coins marked on that pass.
                claimed_today = connection.execute(
                    "SELECT 1 FROM trend_rebalance_claims WHERE day = ? OR (day = ? AND EXISTS ("
                    "SELECT 1 FROM paper_equity_curve "
                    "WHERE predictor = ? AND instrument = ? AND recorded_at = claimed_at))",
                    (claim, today, book, instrument),
                ).fetchone() is not None
                target = None
                if not claimed_today or (book == ACCOUNT_BOOK and not _has_traded(connection, book, instrument)):
                    if closes is None:
                        closes = _completed_daily_closes(connection, instrument, now=moment)
                    target = target_side(closes)
                if target is not None:
                    side, change = target
                    current_side = ("long" if state.position_qty > 0
                                     else "short" if state.position_qty < 0 else "flat")
                    if side != current_side:
                        reason = (
                            f"{book}: {LOOKBACK_DAYS}d return {change * 100:+.1f}% -> {side}"
                            if target_side is _target_side
                            else f"{book}: 20/40/60d vote {change:+.0f} -> {side}"
                        )
                        if current_side != "flat":
                            # A position can't jump straight from long to short or
                            # back; execute_paper_trade requires passing through flat.
                            execute_paper_trade(
                                connection, predictor=book, instrument=instrument,
                                target_side="flat", price=price, now_iso=moment_iso,
                                cash_offset=cash_offset,
                                reason=reason,
                            )
                        execute_paper_trade(
                            connection, predictor=book, instrument=instrument,
                            target_side=side, price=price, now_iso=moment_iso,
                            cash_offset=cash_offset,
                            reason=reason,
                        )
                    connection.execute(
                        "INSERT OR IGNORE INTO trend_rebalance_claims VALUES (?, ?)", (claim, moment_iso)
                    )

            mark_to_market(connection, predictor=book, instrument=instrument, price=price,
                            now_iso=moment_iso, starting_cash=starting_cash, cash_offset=cash_offset)
