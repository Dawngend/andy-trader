from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from andy_trader import total_pnl, trend_book
from andy_trader.dashboard import build_dashboard_state
from andy_trader.portfolio import execute_paper_trade, get_or_create_state, mark_to_market
from andy_trader.risk import RiskDecision
from andy_trader.signals import initialize_signals
from andy_trader.store import Candle, connect, record_observations

NOW = datetime(2026, 10, 19, 12, tzinfo=UTC)
INSTRUMENT = "BTC-USD"


def daily(day_offset, close, *, instrument=INSTRUMENT):
    """A completed daily Bybit candle `day_offset` days before NOW's date."""

    open_time = datetime.combine((NOW - timedelta(days=day_offset)).date(), datetime.min.time(), tzinfo=UTC)
    return Candle(instrument, "bybit", "1d", open_time.isoformat(), close, close, close, close, 1)


def price_bar(price=100, age_seconds=65, instrument=INSTRUMENT, *, at=NOW):
    open_time = at - timedelta(seconds=age_seconds)
    return Candle(instrument, "binance", "1m", open_time.isoformat(), price, price, price, price, 1)


def record(db, candles, *, at=NOW):
    record_observations(db, candles, observed_at=at.isoformat())


@pytest.fixture
def db():
    with connect(Path(":memory:")) as connection:
        yield connection


def rising_closes(count=41, start=100.0, step=1.0):
    # day_offset 1 is the latest completed day (yesterday); larger offsets are older.
    return [daily(offset, start + step * (count - offset)) for offset in range(1, count + 1)]


def falling_closes(count=41, start=100.0, step=1.0):
    return [daily(offset, start + step * offset) for offset in range(1, count + 1)]


def test_rising_series_opens_long(db):
    record(db, rising_closes() + [price_bar()])
    trend_book.run_once(db, now=NOW)
    state = get_or_create_state(db, predictor="trend40", instrument=INSTRUMENT, now_iso=NOW.isoformat())
    assert state.position_qty > 0


def test_falling_series_opens_short(db):
    record(db, falling_closes() + [price_bar()])
    trend_book.run_once(db, now=NOW)
    state = get_or_create_state(db, predictor="trend40", instrument=INSTRUMENT, now_iso=NOW.isoformat())
    assert state.position_qty < 0


@pytest.mark.parametrize(
    "earlier_closes, vote_side",
    [
        ((90, 90, 110), "long"),
        ((90, 110, 90), "long"),
        ((110, 90, 90), "long"),
        ((110, 110, 90), "short"),
        ((110, 90, 110), "short"),
        ((90, 110, 110), "short"),
        ((90, 100, 110), "short"),
        ((100, 100, 100), "short"),
    ],
)
def test_vote_uses_three_lookbacks_without_changing_trend40(db, earlier_closes, vote_side):
    closes = {offset: daily(offset, 100) for offset in range(1, 62)}
    for offset, close in zip((21, 41, 61), earlier_closes):
        closes[offset] = daily(offset, close)
    record(db, list(closes.values()) + [price_bar()])
    trend_book.run_once(db, now=NOW)
    sides = dict(db.execute("SELECT predictor, side FROM paper_trades").fetchall())
    trend40_side = "long" if 100 > earlier_closes[1] else "short"
    assert sides == {"trend_vote": vote_side, "trend40": trend40_side,
                     "trend40_nostop": trend40_side, "acct500": trend40_side}


@pytest.mark.parametrize("count", [0, 40, 41, 60])
def test_vote_fewer_than_61_closes_skips_trade(db, count):
    record(db, rising_closes(count=count) + [price_bar()])
    trend_book.run_once(db, now=NOW)
    state = get_or_create_state(db, predictor="trend_vote", instrument=INSTRUMENT, now_iso=NOW.isoformat())
    assert state.position_qty == 0
    assert db.execute("SELECT count(*) FROM paper_trades WHERE predictor='trend_vote'").fetchone()[0] == 0


def test_fewer_than_41_closes_skips_instrument(db):
    record(db, rising_closes(count=40) + [price_bar()])
    trend_book.run_once(db, now=NOW)
    state = get_or_create_state(db, predictor="trend40", instrument=INSTRUMENT, now_iso=NOW.isoformat())
    assert state.position_qty == 0
    assert db.execute("SELECT count(*) FROM paper_trades").fetchone()[0] == 0


@pytest.mark.parametrize("book, count", [("trend40", 41), ("trend_vote", 61)])
def test_todays_incomplete_candle_is_ignored(db, book, count):
    # A today-dated candle with a value that would flip the signal if counted.
    record(db, rising_closes(count=count) + [daily(0, 1.0), price_bar()])
    trend_book.run_once(db, now=NOW)
    state = get_or_create_state(db, predictor=book, instrument=INSTRUMENT, now_iso=NOW.isoformat())
    assert state.position_qty > 0


def test_trend_waits_until_yesterdays_close_is_confirmed(db):
    midnight = NOW.replace(hour=0)
    finished = daily(1, 200.0)
    record(db, rising_closes(count=42)[1:] + [price_bar()])
    record(db, [finished], at=midnight - timedelta(minutes=1))
    record(db, [daily(1, 1.0)], at=midnight - timedelta(seconds=1))
    trend_book.run_once(db, now=NOW)
    assert db.execute("SELECT side FROM paper_trades WHERE predictor='trend40'").fetchone() is None

    record(db, [finished], at=midnight)
    trend_book.run_once(db, now=NOW + timedelta(minutes=1))
    assert db.execute("SELECT side FROM paper_trades WHERE predictor='trend40'").fetchone()[0] == "long"


def test_no_trade_when_side_already_matches(db):
    record(db, rising_closes() + [price_bar()])
    execute_paper_trade(db, predictor="trend40", instrument=INSTRUMENT, target_side="long",
                         price=100, now_iso=(NOW - timedelta(days=1)).isoformat(),
                         starting_cash=1000, reason="pre-existing long")
    trend_book.run_once(db, now=NOW)
    assert db.execute("SELECT count(*) FROM paper_trades WHERE predictor='trend40'").fetchone()[0] == 1


def test_flip_when_side_differs(db):
    record(db, falling_closes() + [price_bar()])
    execute_paper_trade(db, predictor="trend40", instrument=INSTRUMENT, target_side="long",
                         price=100, now_iso=(NOW - timedelta(days=1)).isoformat(),
                         starting_cash=1000, reason="pre-existing long")
    trend_book.run_once(db, now=NOW)
    state = get_or_create_state(db, predictor="trend40", instrument=INSTRUMENT, now_iso=NOW.isoformat())
    assert state.position_qty < 0
    trades = db.execute("SELECT side FROM paper_trades WHERE predictor='trend40' ORDER BY id").fetchall()
    assert [row["side"] for row in trades] == ["long", "flat", "short"]


def test_trend_claims_each_coin_once_per_day(db, monkeypatch):
    other = "ETH-USD"
    monkeypatch.setattr(trend_book, "INSTRUMENTS", (INSTRUMENT, other))
    record(db, rising_closes(count=61) + [price_bar()])
    trend_book.run_once(db, now=NOW)

    later = NOW + timedelta(minutes=1)
    record(db, [daily(offset, 200 - offset, instrument=other) for offset in range(1, 62)]
           + [daily(1, 1.0), price_bar(price=101, age_seconds=5), price_bar(instrument=other)], at=later)
    trend_book.run_once(db, now=later)
    trades = db.execute("SELECT instrument, side FROM paper_trades WHERE predictor='trend40' ORDER BY id")
    assert [tuple(trade) for trade in trades] == [(INSTRUMENT, "long"), (other, "long")]
    marks = db.execute(
        "SELECT predictor, mark_price FROM paper_equity_curve WHERE instrument = ? AND recorded_at = ?",
        (INSTRUMENT, later.isoformat()),
    ).fetchall()
    assert dict(marks) == {"trend40": 101.0, "trend40_nostop": 101.0, "trend_vote": 101.0, "acct500": 101.0}


@pytest.mark.parametrize("book", ["trend40", "trend_vote"])
def test_stale_price_skips_instrument(db, book):
    record(db, [price_bar(age_seconds=200)])
    trend_book.run_once(db, now=NOW)
    state = get_or_create_state(db, predictor=book, instrument=INSTRUMENT, now_iso=NOW.isoformat())
    assert state.position_qty == 0
    assert db.execute("SELECT count(*) FROM paper_trades").fetchone()[0] == 0
    assert db.execute("SELECT count(*) FROM paper_equity_curve").fetchone()[0] == 0


@pytest.mark.parametrize("book", ["trend40", "trend_vote", "acct500"])
def test_risk_interlock_closes_open_position_and_opens_nothing(db, monkeypatch, book):
    record(db, rising_closes(count=61) + [price_bar()])
    execute_paper_trade(db, predictor=book, instrument=INSTRUMENT, target_side="short",
                         price=100, now_iso=(NOW - timedelta(days=1)).isoformat(),
                         starting_cash=1000, reason="pre-existing short")
    monkeypatch.setattr(trend_book, "check_and_enforce",
                         lambda *a, **k: RiskDecision(allowed=False, reason="test block"))
    trend_book.run_once(db, now=NOW)
    state = get_or_create_state(db, predictor=book, instrument=INSTRUMENT, now_iso=NOW.isoformat())
    assert state.position_qty == 0
    trades = db.execute("SELECT side, reason FROM paper_trades WHERE predictor=? ORDER BY id", (book,)).fetchall()
    assert [row["side"] for row in trades] == ["short", "flat"]
    assert trades[-1]["reason"].startswith(f"{book} RISK INTERLOCK forced exit:")


def test_account_book_starts_with_its_own_cash(db):
    record(db, [price_bar()])
    trend_book.run_once(db, now=NOW)
    cash = dict(db.execute("SELECT predictor, starting_cash FROM paper_portfolio_state").fetchall())
    assert cash == {"trend40": 1000.0, "trend40_nostop": 1000.0, "trend_vote": 1000.0, "acct500": 62.5}


def test_account_book_opens_first_position_on_a_claimed_day(db):
    record(db, rising_closes(count=61) + [price_bar()])
    trend_book.initialize_trend_book(db)
    for book in ("trend40", "trend_vote", "acct500"):
        mark_to_market(db, predictor=book, instrument=INSTRUMENT, price=100,
                       starting_cash=trend_book.BOOK_STARTING_CASH[book], now_iso=NOW.isoformat())
    db.execute("INSERT INTO trend_rebalance_claims VALUES (?, ?)", (NOW.date().isoformat(), NOW.isoformat()))
    trend_book.run_once(db, now=NOW)
    trades = db.execute("SELECT predictor, side, reason FROM paper_trades ORDER BY predictor").fetchall()
    assert [(row["predictor"], row["side"]) for row in trades] == [("acct500", "long"), ("trend40_nostop", "long")]
    assert trades[0]["reason"].startswith("acct500: 40d return +")

    # Once it has traded, it waits for the next day like the other books.
    later = NOW + timedelta(minutes=1)
    record(db, [daily(1, 1.0), price_bar(price=101, age_seconds=5)], at=later)
    trend_book.run_once(db, now=later)
    assert db.execute("SELECT count(*) FROM paper_trades").fetchone()[0] == 2


@pytest.mark.parametrize("price, halt", [(90, None), (75, "drawdown"), (60, "total loss")])
def test_trend_no_daily_stop_is_a_separate_paper_test(db, price, halt):
    trend_book.run_once(db, now=NOW - timedelta(days=1))  # first run has no quote
    funded = dict(db.execute("SELECT instrument, cash FROM paper_portfolio_state WHERE predictor='trend40_nostop'"))
    assert funded == dict.fromkeys(trend_book.INSTRUMENTS, 1000.0)
    record(db, rising_closes() + [price_bar()])
    trend_book.run_once(db, now=NOW)
    fills = dict(db.execute(
        "SELECT predictor, qty FROM paper_trades WHERE predictor IN ('trend40', 'trend40_nostop')"
    ))
    assert fills["trend40_nostop"] == fills["trend40"] > 0

    later = NOW + timedelta(minutes=1)
    record(db, [price_bar(price=price, age_seconds=5)], at=later)
    trend_book.run_once(db, now=later)
    switches = dict(db.execute("SELECT predictor, tripped_reason FROM risk_kill_switch"))
    assert switches["trend40"].startswith(halt or "daily loss")
    state = get_or_create_state(db, predictor="trend40_nostop", instrument=INSTRUMENT, now_iso=later.isoformat())
    if halt is None:
        assert "trend40_nostop" not in switches and state.position_qty == fills["trend40_nostop"]
    else:
        assert switches["trend40_nostop"].startswith(halt) and state.position_qty == 0

    *groups, total = total_pnl.collect_all_groups(db)
    test_book = next(group for group in groups if group.name == "trend40_nostop")
    assert test_book.starting_cash == 8000.0 and test_book.pnl < 0
    assert test_book.note.startswith("separate paper test; started 2026-10-18 UTC")
    assert total == total_pnl.collect_total([group for group in groups if group is not test_book])
    books = build_dashboard_state(db)["crypto_overview"]["books"]
    assert any(book["name"] == "40-day trend, no daily stop" for book in books)


def funding_rate(db, at, rate, *, seen=None):
    initialize_signals(db)
    seen = (seen or at).isoformat()
    with db:
        db.execute("""
            INSERT INTO crypto_signals (content_hash, signal, source, instrument, observed_time, value, first_seen_at, last_seen_at)
            VALUES (?, 'funding_rate', 'bybit', ?, ?, ?, ?, ?)
        """, (f"{INSTRUMENT}{at}", INSTRUMENT, at.isoformat(), rate, seen, seen))


def funding_price(db, at, price):
    record(db, [Candle(INSTRUMENT, "bybit", "1h", at.isoformat(), price, price, price, price, 1)], at=at)


@pytest.mark.parametrize("side, rate", [("long", 0.01), ("short", 0.01), ("long", -0.01), ("short", -0.01)])
def test_trend_books_pay_live_funding_and_show_it_in_profit(db, side, rate):
    trend_book.run_once(db, now=NOW)
    opened = {}
    for book, cash in trend_book.BOOK_STARTING_CASH.items():
        opened[book] = execute_paper_trade(db, predictor=book, instrument=INSTRUMENT, target_side=side, price=100,
                                           now_iso=NOW.isoformat(), starting_cash=cash, reason="entry")

    at = NOW.replace(hour=16)
    funding_rate(db, at, rate)
    funding_price(db, at, 110)
    record(db, [price_bar(at=at)], at=at)
    trend_book.run_once(db, now=at)

    groups = {group.name: group for group in total_pnl.collect_crypto_portfolios(db)}
    for book, instrument, funding_time, stored_rate, quantity, price, amount in db.execute(
        "SELECT book, instrument, funding_time, rate, quantity, price, amount FROM paper_funding"
    ):
        trade = opened.pop(book)
        signed_qty = trade.qty if side == "long" else -trade.qty
        expected = -signed_qty * 110 * rate
        assert (instrument, funding_time, stored_rate, quantity, price) == (INSTRUMENT, at.isoformat(), rate, signed_qty, 110)
        state = get_or_create_state(db, predictor=book, instrument=INSTRUMENT, now_iso=at.isoformat())
        assert amount == pytest.approx(expected)
        assert state.cash == pytest.approx(trade.cash_after + expected)
        assert groups[book].pnl == pytest.approx(expected - trade.fee_cost - trade.slippage_cost)
        assert "funding included" in groups[book].note
    assert not opened
    dashboard = build_dashboard_state(db)["crypto_overview"]["books"]
    trend = next(book for book in dashboard if book["name"] == "40-day trend")
    assert trend["profit"] == total_pnl.format_money(groups["trend40"].pnl, show_sign=True)


def test_trend_backfill_uses_held_side_and_leveraged_trade_quantity_once(db):
    first = NOW.replace(hour=16) - timedelta(days=1)
    second = NOW.replace(hour=0)
    entry = first - timedelta(hours=1)
    flip = first + timedelta(hours=1)
    trades = [
        execute_paper_trade(db, predictor="trend40", instrument=INSTRUMENT, target_side=side, price=100,
                            now_iso=at.isoformat(), starting_cash=1000, leverage=2, reason="history")
        for side, at in (("long", entry), ("flat", flip), ("short", flip))
    ]
    for at in (first, second):
        funding_rate(db, at, 0.01)
        funding_price(db, at, 100)
    expected = [(first.isoformat(), trades[0].qty, -trades[0].qty),
                (second.isoformat(), -trades[2].qty, trades[2].qty)]
    for _ in range(2):
        trend_book.run_once(db, now=NOW)  # No fresh minute price is required to settle funding.
        rows = db.execute("SELECT funding_time, quantity, amount FROM paper_funding "
                          "WHERE book = 'trend40' AND instrument = ? ORDER BY funding_time", (INSTRUMENT,)).fetchall()
        assert [(row[0], row[1]) for row in rows] == [(at, qty) for at, qty, _ in expected]
        assert [row[2] for row in rows] == pytest.approx([amount for _, _, amount in expected])
        state = get_or_create_state(db, predictor="trend40", instrument=INSTRUMENT, now_iso=NOW.isoformat())
        assert state.cash == pytest.approx(trades[-1].cash_after + sum(amount for _, _, amount in expected))


@pytest.mark.parametrize("missing", ["price", "rate"])
def test_trend_funding_waits_for_the_rate_and_the_exact_hour_price(db, missing):
    opened = execute_paper_trade(db, predictor="trend40", instrument=INSTRUMENT, target_side="long", price=100,
                                 now_iso=NOW.isoformat(), starting_cash=1000, reason="entry")
    at = NOW.replace(hour=16)
    later = at + timedelta(hours=1)
    if missing == "price":
        funding_rate(db, at, 0.01)
        funding_price(db, later, 130)
    else:
        funding_price(db, at, 110)
    trend_book.run_once(db, now=later)
    assert db.execute("SELECT amount FROM paper_funding").fetchall() == []

    if missing == "price":
        funding_price(db, at, 110)
    else:
        funding_rate(db, at, 0.01, seen=later)
    trend_book.run_once(db, now=later)
    amount, = db.execute("SELECT amount FROM paper_funding").fetchone()
    assert amount == pytest.approx(-opened.qty * 110 * 0.01)


def _capture_risk_checks(monkeypatch):
    captured = {}
    real_check = trend_book.check_and_enforce

    def wrapper(*args, **kwargs):
        decision = real_check(*args, **kwargs)
        captured[(kwargs["predictor"], kwargs["instrument"])] = (kwargs.get("day_open_equity"), decision)
        return decision

    monkeypatch.setattr(trend_book, "check_and_enforce", wrapper)
    return captured


def _seed_overnight_long(db, book, *, instrument=INSTRUMENT):
    midnight = NOW.replace(hour=0)
    opened_at = midnight - timedelta(hours=12)
    ended_at = midnight - timedelta(minutes=5)
    execute_paper_trade(
        db, predictor=book, instrument=instrument, target_side="long",
        price=100.0, now_iso=opened_at.isoformat(), starting_cash=1000.0,
        fee_bps=0.0, slippage_bps=0.0, reason="overnight entry",
    )
    mark_to_market(db, predictor=book, instrument=instrument, price=90.0,
                   now_iso=opened_at.isoformat(), starting_cash=1000.0)
    mark_to_market(db, predictor=book, instrument=instrument, price=100.0,
                   now_iso=ended_at.isoformat(), starting_cash=1000.0)


def test_overnight_loss_of_6pct_forces_trend40_exit_and_spares_nostop(db, monkeypatch):
    for book in ("trend40", "trend40_nostop"):
        _seed_overnight_long(db, book)
    record(db, rising_closes() + [price_bar(price=94.0)])

    checks = _capture_risk_checks(monkeypatch)
    trend_book.run_once(db, now=NOW)

    day_open, trend_decision = checks[("trend40", INSTRUMENT)]
    assert day_open == pytest.approx(1000.0)
    assert trend_decision.daily_loss_pct == pytest.approx(6.0)
    assert trend_decision.allowed is False
    trend_state = get_or_create_state(db, predictor="trend40", instrument=INSTRUMENT, now_iso=NOW.isoformat())
    assert trend_state.position_qty == 0.0
    trend_trades = db.execute(
        "SELECT side, reason FROM paper_trades WHERE predictor = 'trend40' ORDER BY id"
    ).fetchall()
    assert [row["side"] for row in trend_trades] == ["long", "flat"]
    assert trend_trades[-1]["reason"].startswith("trend40 RISK INTERLOCK forced exit: daily loss 6.00%")

    nostop_open, nostop_decision = checks[("trend40_nostop", INSTRUMENT)]
    assert nostop_open == pytest.approx(1000.0)
    assert nostop_decision.daily_loss_pct == pytest.approx(6.0)
    assert nostop_decision.allowed is True
    nostop_state = get_or_create_state(db, predictor="trend40_nostop", instrument=INSTRUMENT, now_iso=NOW.isoformat())
    assert nostop_state.position_qty == pytest.approx(10.0)
    nostop_trades = db.execute(
        "SELECT side FROM paper_trades WHERE predictor = 'trend40_nostop' ORDER BY id"
    ).fetchall()
    assert [row["side"] for row in nostop_trades] == ["long"]
    assert db.execute(
        "SELECT tripped FROM risk_kill_switch WHERE predictor = 'trend40_nostop' AND instrument = ?",
        (INSTRUMENT,),
    ).fetchone() is None


def test_overnight_loss_of_4pct_keeps_both_books_open(db, monkeypatch):
    for book in ("trend40", "trend40_nostop"):
        _seed_overnight_long(db, book)
    record(db, rising_closes() + [price_bar(price=96.0)])

    checks = _capture_risk_checks(monkeypatch)
    trend_book.run_once(db, now=NOW)

    for book in ("trend40", "trend40_nostop"):
        day_open, decision = checks[(book, INSTRUMENT)]
        assert day_open == pytest.approx(1000.0)
        assert decision.daily_loss_pct == pytest.approx(4.0)
        assert decision.allowed is True
        state = get_or_create_state(db, predictor=book, instrument=INSTRUMENT, now_iso=NOW.isoformat())
        assert state.position_qty == pytest.approx(10.0)
        trades = db.execute("SELECT side FROM paper_trades WHERE predictor = ? ORDER BY id", (book,)).fetchall()
        assert [row["side"] for row in trades] == ["long"]


def test_instrument_without_previous_equity_retains_first_day_behavior(db, monkeypatch):
    other = "ETH-USD"
    midnight = NOW.replace(hour=0)
    _seed_overnight_long(db, "trend40", instrument=INSTRUMENT)
    execute_paper_trade(
        db, predictor="trend40", instrument=other, target_side="long",
        price=100.0, now_iso=midnight.isoformat(), starting_cash=1000.0,
        fee_bps=0.0, slippage_bps=0.0, reason="first day entry",
    )
    record(db, [daily(offset, 200 - offset, instrument=other) for offset in range(1, 42)]
           + [price_bar(price=94.0, instrument=other, at=midnight)], at=midnight)

    checks = _capture_risk_checks(monkeypatch)
    trend_book.run_once(db, now=midnight)

    # First mark at today's UTC midnight has no prior equity: daily loss is 0% and position stays open.
    day_open, decision = checks[("trend40", other)]
    assert day_open is None
    assert decision.daily_loss_pct == pytest.approx(0.0)
    assert decision.allowed is True
    state = get_or_create_state(db, predictor="trend40", instrument=other, now_iso=midnight.isoformat())
    assert state.position_qty == pytest.approx(10.0)

    # Later the same day, today's midnight mark is excluded from prior-day lookup and used via fallback ($940 -> $883.60 = 6%).
    record(db, [price_bar(price=88.36, instrument=other, at=NOW)], at=NOW)
    trend_book.run_once(db, now=NOW)

    day_open_later, decision_later = checks[("trend40", other)]
    assert day_open_later is None
    assert decision_later.daily_loss_pct == pytest.approx(6.0)
    assert decision_later.allowed is False
    state_after = get_or_create_state(db, predictor="trend40", instrument=other, now_iso=NOW.isoformat())
    assert state_after.position_qty == 0.0

