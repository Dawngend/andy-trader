"""The data behind the dashboard's first page: what each account made or lost, and what moved it.

Each account has a list of times, the total at each time, and the parts that add up to it.
"""

from collections import defaultdict
from contextlib import closing
from datetime import UTC, datetime, timedelta
import sqlite3

from andy_trader import dashboard, grow_book, market_calendar
from andy_trader.total_pnl import COPY_BOOK, SEPARATE_ACCOUNTS, _table_exists, get_baseline

_RECENT = timedelta(days=7)
_BLOCK_SECONDS = 6 * 3600
_GROW_NAMES = {"SPY": "US stocks", "EFA": "World stocks", "IEF": "Government bonds", "GLD": "Gold"}


def home_state(crypto_path, forex_path, now):
    return {
        "now": now.timestamp(),
        "forex": _read(forex_path, _forex, now),
        "crypto": _read(crypto_path, _crypto, now),
        "grow": _read(crypto_path, _grow, now),
    }


def _read(path, build, now):
    if not path.is_file():
        return {"message": "Its database is missing."}
    try:
        with closing(dashboard._read_only(path, timeout=1)) as connection:
            return build(connection, now)
    except sqlite3.Error:
        return {"message": "Its database is busy. This page tries again in a minute."}


def _seconds(stamp):
    return datetime.fromisoformat(stamp).timestamp()


def _thin(stamps, now):
    """Keep every moment of the last 7 days, one per 6 hours before that, and always the newest."""
    kept, blocks = [], set()
    for stamp in stamps:
        block = _seconds(stamp) // _BLOCK_SECONDS
        if block not in blocks or _seconds(stamp) > (now - _RECENT).timestamp() or stamp == stamps[-1]:
            kept.append(stamp)
            blocks.add(block)
    return kept


def _history(stamps, totals, parts):
    """Parts that never made or lost anything are left out."""
    return {
        "times": [_seconds(stamp) for stamp in stamps],
        "total": [round(totals[stamp], 2) for stamp in stamps],
        "parts": [
            {"name": name, "values": [round(values.get(stamp, 0.0), 2) for stamp in stamps]}
            for name, values in parts.items() if any(abs(value) >= 0.005 for value in values.values())
        ],
    }


def _forex(connection, now):
    rows = connection.execute("""
        SELECT recorded_at, balance, equity, estimated FROM fx_account_history ORDER BY recorded_at
    """).fetchall() if _table_exists(connection, "fx_account_history") else []
    if not rows:
        return {"message": "Nothing is saved yet. The first check appears after the next hourly run."}
    first_day = connection.execute("SELECT equity FROM fx_demo_equity_start ORDER BY day LIMIT 1").fetchone()
    start = first_day["equity"] if first_day else rows[0]["balance"]

    parts = defaultdict(lambda: defaultdict(float))
    sides = {}
    others = {row["recorded_at"]: row["equity"] - row["balance"] for row in rows}
    for stamp, instrument, side, profit in connection.execute("""
        SELECT recorded_at, instrument, side, profit FROM fx_position_history ORDER BY recorded_at
    """):
        parts[instrument.replace("-", "/")][stamp] += profit
        others[stamp] -= profit
        if stamp == rows[-1]["recorded_at"]:
            sides[instrument.replace("-", "/")] = side
    parts["Closed trades"] = {row["recorded_at"]: row["balance"] - start for row in rows}
    parts["Other trades"] = others  # opened by hand, not by the bot

    stamps = _thin([row["recorded_at"] for row in rows], now)
    estimated = [_seconds(row["recorded_at"]) for row in rows if row["estimated"]]
    return {
        **_history(stamps, {row["recorded_at"]: row["equity"] - start for row in rows}, parts),
        "account": rows[-1]["equity"], "start": start,
        "estimated_until": max(estimated, default=None),
        "notes": {pair: "buy" if side == "long" else "sell" for pair, side in sides.items()},
        "trades": _trades(connection),
        "opus": _opus(connection),
        "run": _last_run(connection),
        "market_opens": _market_opens(now),
    }


def _trades(connection):
    """One row per pair the bot looks at: its open trade, if any, and what the bot decided last."""
    opened = {trade["pair"]: trade for trade in dashboard._fx_open_trades(connection)} \
        if _table_exists(connection, "fx_learner_trades") else {}
    rows = []
    for decision in dashboard._fx_decisions(connection):
        trade = opened.get(decision["pair"])
        rows.append({
            "pair": decision["pair"], "action": decision["action"], "reason": decision["reason"],
            "trade": f"{trade['side']}, {trade['lots']:g} lots" if trade else "No trade",
            "strategy": trade["strategy"].split(";")[0] + (")" if ";" in trade["strategy"] else "") if trade else "",
            "stop": trade["stop"] if trade else None, "target": trade["target"] if trade else None,
        })
    return rows


def _opus(connection):
    """What Opus decided last for each pair or coin, and why."""
    if not _table_exists(connection, "opus_decisions"):
        return []
    actions = {"long": "Buy", "short": "Sell", "flat": "Stay out"}
    return [
        {"name": instrument.replace("-", "/"), "time": _seconds(stamp), "action": actions[target],
         "conviction": conviction, "reason": reason, "proves_wrong": proves_wrong}
        for instrument, stamp, target, conviction, reason, proves_wrong in connection.execute("""
            SELECT instrument, decided_at, target, conviction, reason, proves_wrong FROM opus_decisions
            WHERE day = (SELECT MAX(day) FROM opus_decisions) ORDER BY rowid
        """)
    ]


def _last_run(connection):
    if not _table_exists(connection, "fx_loop_runs"):
        return None
    steps = connection.execute("""
        SELECT started_at, step, ok FROM fx_loop_runs
        WHERE run_id = (SELECT run_id FROM fx_loop_runs ORDER BY id DESC LIMIT 1) ORDER BY id
    """).fetchall()
    if not steps:
        return None
    return {"time": _seconds(steps[0]["started_at"]), "failed": [row["step"] for row in steps if not row["ok"]]}


def _market_opens(now):
    """When forex trading starts again, or None while it is open."""
    if market_calendar.is_open("fx_ny_close", now):
        return None
    when = now.replace(minute=0, second=0, microsecond=0)
    while not market_calendar.is_open("fx_ny_close", when):
        when += timedelta(hours=1)
    return when.timestamp()


def _crypto_history(stamps, totals, parts, start):
    since_zero = {}
    stopped = {}
    for book, values in parts.items():
        zero = values.get(start, 0.0)
        since_zero[book] = {stamp: values.get(stamp, 0.0) - zero for stamp in totals}
        if book in dashboard.STOPPED_STRATEGIES:
            stopped[book] = since_zero[book]

    history = _history(stamps, totals, since_zero)
    for part in history["parts"]:
        book = part["name"]
        part["group"] = "Stopped" if book in stopped else "Still running"
        part["name"] = dashboard._book_name(book)
    # Round the stopped books together and keep the remaining cents in the running subtotal.
    stopped_total = [round(sum(values[stamp] for values in stopped.values()), 2) for stamp in stamps]
    history["subtotals"] = {
        "Still running": [round(total - amount, 2) for total, amount in zip(history["total"], stopped_total)],
        "Stopped": stopped_total,
    }
    return history


def _crypto(connection, now):
    baseline = get_baseline(connection) if _table_exists(connection, "total_pnl_baseline") else None
    rows = connection.execute("""
        SELECT recorded_at, group_name, value, pnl, open_cost FROM total_pnl_snapshots
        WHERE recorded_at >= ? ORDER BY recorded_at
    """, (baseline[0],)).fetchall() if baseline else []
    if not rows:
        return {"message": "Nothing is saved yet. The first check appears after the next profit report."}

    totals, parts, separate, at_cost = {}, defaultdict(dict), {}, None
    for stamp, group, value, pnl, open_cost in rows:
        if group == "TOTAL":
            totals[stamp] = pnl - baseline[1]
        elif group in SEPARATE_ACCOUNTS:
            separate[group] = pnl
        else:
            parts[group][stamp] = pnl
        if group == COPY_BOOK and value is None and (open_cost or 0) > 0:
            at_cost = stamp

    overview = dashboard._crypto_overview(connection)
    every = list(totals)
    return {
        **_crypto_history(_thin(every, now), totals, parts, baseline[0]),
        "notes": {book["name"]: f"{book['positions']} open" for book in overview["books"] if book["positions"]},
        "separate": [{"name": dashboard._book_name(group), "result": pnl} for group, pnl in separate.items()],
        "stopped": [{"name": item["name"].replace(" — ", ", "), "decision": item["decision"]}
                    for item in overview["decisions"]],
        "opus": _opus(connection),
        "counting_fixed": _counting_fixed(every, parts[COPY_BOOK], at_cost),
    }


def _counting_fixed(stamps, copied, at_cost):
    """The first snapshot that counted copied bets still open at what they could sell for, not at cost."""
    if at_cost is None or at_cost == stamps[-1]:
        return None
    after = stamps[stamps.index(at_cost) + 1]
    return {"time": _seconds(after), "change": copied[after] - copied[at_cost]}


def _grow(connection, now):
    rows = connection.execute("""
        SELECT day, worth, spy, efa, ief, gld FROM grow_book_days ORDER BY day
    """).fetchall() if _table_exists(connection, "grow_book_days") else []
    if not rows:
        return {"message": "Nothing is saved yet. The first result appears after the next daily run."}

    # A rebalance moves money between holdings. Only price changes and fees affect the result.
    trades = defaultdict(list)
    for day, name, dollars, cost in connection.execute("SELECT day, name, dollars, cost FROM grow_book_trades"):
        trades[day].append((name, dollars + cost))

    invested = defaultdict(float)
    values = {symbol: [] for symbol in _GROW_NAMES}
    times, totals = [], []
    for row in rows:
        day = row["day"]
        for symbol, amount in trades.get(day, ()):
            invested[symbol] += amount
        for symbol in _GROW_NAMES:
            values[symbol].append(round(row[symbol] - invested[symbol], 2))
        times.append(datetime.fromisoformat(day).replace(tzinfo=UTC).timestamp())
        totals.append(round(row["worth"] - grow_book.STARTING_CASH, 2))
    return {
        "times": times,
        "total": totals,
        "parts": [{"name": name, "values": values[symbol]} for symbol, name in _GROW_NAMES.items()],
        "notes": {},
    }
