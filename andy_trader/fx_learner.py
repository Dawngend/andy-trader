"""Pick hourly FX strategies and plan orders for a verified MT5 demo account."""

import argparse
import json
import logging
import re
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Mapping
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from itertools import combinations, pairwise
from math import fsum, isclose, isfinite, sqrt
from pathlib import Path
from statistics import fmean, pstdev

from andy_trader import fx_book, fx_demo_config, fx_gate, fx_orders, fx_sizing, fx_strategies, market_calendar
from andy_trader import mt5_collector, mt5_demo_sender, opus_trader
from andy_trader.instruments import get_instrument
from andy_trader.mt5_demo_sender import _field


_HOUR = timedelta(hours=1)
_WARMUP = 250
_BASELINES = {"buy_and_hold", "always_flat", "seeded_random"}
_HOLE_WINDOW_MINUTES = 48 * 60
_MAX_HOLE_MINUTES = 3 * 60
# Intents 12 to 19 were closed by hand on 24 Dec 2026 to remove duplicate positions, so their
# results say nothing about the strategies.
_FORCED_CLOSES = (12, 19)
_OPUS_MAX_AGE_MINUTES = 30 * 60
_OPUS_REASONS = {
    "open": "Opus decided on this trade.",
    "close": "Opus changed its decision; wait until the trade closes.",
    "flat": "Opus decided to stay out.",
}
_EXIT_REASONS = {0: "by hand", 1: "by hand", 2: "by hand", 3: "own close", 4: "stop", 5: "target"}
_TRADE_DETAILS = {"gross_pnl": "REAL", "swap": "REAL", "commission": "REAL", "exit_reason": "TEXT",
                  "recorded_at": "TEXT"}


class _Skip(ValueError):
    """Reason not to plan an order for one instrument."""


@dataclass(frozen=True)
class _Pick:
    label: str
    score: float
    trade_count: int
    target: int
    close: float
    daily_move: float
    problem: str | None = None  # why nothing may open


@dataclass(frozen=True)
class _Position:
    label: str
    direction: int
    lots: float


def validate_config(config):
    if "learner" not in config:
        return
    settings = config["learner"]
    if not isinstance(settings, Mapping):
        raise ValueError("config key learner must be an object")
    if type(settings.get("bars")) is not int or settings["bars"] < 300:
        raise ValueError("learner.bars must be an integer >= 300")
    for key in ("half_life_bars", "trade_weight", "risk_fraction", "stop_vol_multiple",
                "target_vol_multiple", "expiry_seconds"):
        fx_book._require_number(settings, key, positive=True, prefix="learner.")
    if settings["risk_fraction"] > 1:
        raise ValueError("learner.risk_fraction must not exceed 1")
    if settings.get("decided_by", "opus") != "opus":
        raise ValueError('learner.decided_by must be "opus" or left out')


def init_tables(connection):
    connection.execute("""
        CREATE TABLE IF NOT EXISTS fx_learner_trades (
            intent_id INTEGER PRIMARY KEY, instrument TEXT NOT NULL, label TEXT NOT NULL,
            side TEXT NOT NULL, volume REAL NOT NULL, opened_at TEXT NOT NULL,
            closed_at TEXT NOT NULL, net_pnl REAL NOT NULL, net_return REAL NOT NULL,
            counts INTEGER NOT NULL DEFAULT 1, gross_pnl REAL, swap REAL, commission REAL,
            exit_reason TEXT, recorded_at TEXT
        )
    """)
    _migrate_trades(connection)
    connection.execute("""
        CREATE TABLE IF NOT EXISTS fx_learner_decisions (
            decided_at TEXT NOT NULL, instrument TEXT NOT NULL, label TEXT, score REAL,
            trade_count INTEGER NOT NULL, target INTEGER, action TEXT NOT NULL, reason TEXT NOT NULL
        )
    """)
    # What the demo account was worth on each run, and the open result of each trade. The dashboard draws these.
    connection.execute("""
        CREATE TABLE IF NOT EXISTS fx_account_history (
            recorded_at TEXT PRIMARY KEY, balance REAL NOT NULL, equity REAL NOT NULL,
            estimated INTEGER NOT NULL DEFAULT 0
        )
    """)
    connection.execute("""
        CREATE TABLE IF NOT EXISTS fx_position_history (
            recorded_at TEXT NOT NULL, ticket INTEGER NOT NULL, instrument TEXT NOT NULL, side TEXT NOT NULL,
            volume REAL NOT NULL, profit REAL NOT NULL, PRIMARY KEY (recorded_at, ticket)
        )
    """)


def _migrate_trades(connection):
    columns = {row[1] for row in connection.execute("PRAGMA table_info(fx_learner_trades)")}
    if "counts" not in columns:
        with connection:
            connection.execute("ALTER TABLE fx_learner_trades ADD COLUMN counts INTEGER NOT NULL DEFAULT 1")
            connection.execute("UPDATE fx_learner_trades SET counts = 0 WHERE intent_id BETWEEN ? AND ?",
                               _FORCED_CLOSES)
    for name, kind in _TRADE_DETAILS.items():
        if name not in columns:
            connection.execute(f"ALTER TABLE fx_learner_trades ADD COLUMN {name} {kind}")


def _load_bars(connection, instrument, venue, limit, now):
    # Read newest first so the observation index can stop at the requested window.
    rows = connection.execute("""
        SELECT open_time, close, spread_bps FROM crypto_observations
        WHERE instrument = ? AND interval = '1h' AND venue = ? AND degraded = 0
          AND julianday(open_time) <= julianday(?) AND close IS NOT NULL
        ORDER BY open_time DESC, last_seen_at DESC, rowid DESC
    """, (instrument, venue, (now - _HOUR).isoformat()))
    closes, spreads, open_times = [], [], []
    previous_time = None
    for open_time, close, spread in rows:
        if open_time == previous_time:
            continue
        if not closes and now - datetime.fromisoformat(open_time) > 3 * _HOUR:
            raise _Skip("stale hourly prices: newest bar ended more than two hours ago")
        if not isfinite(close) or close <= 0:
            raise _Skip("invalid hourly close")
        closes.append(close)
        open_times.append(datetime.fromisoformat(open_time))
        if spread is not None and isfinite(spread) and spread >= 0:
            spreads.append(spread)
        previous_time = open_time
        if len(closes) == limit:
            break
    _check_recent_holes(instrument, open_times, now)
    if len(closes) < 300:
        raise _Skip(f"insufficient finished hourly bars: {len(closes)} of 300")
    if not spreads:
        raise _Skip("no usable hourly spread")
    closes.reverse()
    return closes, fmean(spreads) / 20_000


def _check_recent_holes(instrument, open_times, now):
    """Skip a pair whose last 48 market hours miss more than 3 market hours of bars.

    The strategies read the bars as back-to-back hours, so a hole changes the pick.
    """
    calendar_id = get_instrument(instrument).calendar_id
    later = now
    for opened in open_times:  # newest first
        missing = market_calendar.trading_age_minutes(calendar_id, opened + _HOUR, later)
        if missing > _MAX_HOLE_MINUTES:
            raise _Skip(f"hole in hourly prices: {missing / 60:.1f} market hours missing "
                        f"before {later.isoformat()}")
        if market_calendar.trading_age_minutes(calendar_id, opened, now) >= _HOLE_WINDOW_MINUTES:
            return
        later = opened


def _trade_evidence(connection, instrument, now, settings):
    rows = connection.execute("""
        SELECT label, opened_at, closed_at, net_return FROM fx_learner_trades
        WHERE instrument = ? AND closed_at <= ? AND counts = 1
    """, (instrument, now.isoformat()))
    calendar_id = get_instrument(instrument).calendar_id
    evidence = {}
    for label, opened_at, closed_at, net_return in rows:
        closed = datetime.fromisoformat(closed_at)
        held = market_calendar.trading_age_minutes(calendar_id, datetime.fromisoformat(opened_at), closed)
        hours = max(1.0, held / 60)
        age = (now - closed) / _HOUR
        weight = settings["trade_weight"] * hours * 0.5 ** (age / settings["half_life_bars"])
        total, weights, count = evidence.get(label, (0.0, 0.0, 0))
        evidence[label] = total + weight * net_return / hours, weights + weight, count + 1
    return evidence


def _pick(connection, instrument, config, now):
    settings = config["learner"]
    closes, half_cost = _load_bars(connection, instrument, config["venue"], settings["bars"], now)
    returns = [(b - a) / a for a, b in pairwise(closes)]
    periods = range(_WARMUP, len(returns))
    weights = [0.5 ** ((len(returns) - 1 - t) / settings["half_life_bars"]) for t in periods]
    bar_weight = fsum(weights)
    evidence = _trade_evidence(connection, instrument, now, settings)
    best = None
    for family in fx_strategies.STRATEGIES:
        if family in _BASELINES:
            continue
        for label, strategy in fx_strategies.expand(family):
            positions = strategy(closes)
            net = fsum(w * (positions[t] * returns[t] - half_cost * abs(positions[t] - positions[t - 1]))
                       for w, t in zip(weights, periods))
            total, weight, count = evidence.get(label, (0.0, 0.0, 0))
            score = (net + total) / (bar_weight + weight)
            if best is None or score > best[0] or (score == best[0] and label < best[1]):
                best = score, label, count, positions[-1]
    score, label, count, position = best
    return _Pick(label, score, count, position if score > 0 else 0, closes[-1],
                 pstdev(returns[-240:]) * sqrt(24) * closes[-1])


def _save_shadows(connection, now, shadows):
    """Keep the strategy pick of every run where Opus decided instead, so both can be compared later."""
    connection.execute("""
        CREATE TABLE IF NOT EXISTS fx_learner_shadow (
            decided_at TEXT NOT NULL, instrument TEXT NOT NULL, label TEXT NOT NULL, score REAL NOT NULL,
            target INTEGER NOT NULL, close REAL NOT NULL, PRIMARY KEY (decided_at, instrument)
        )
    """)
    connection.executemany("INSERT OR IGNORE INTO fx_learner_shadow VALUES (?, ?, ?, ?, ?, ?)", [
        (now.isoformat(), name, pick.label, pick.score, pick.target, pick.close) for name, pick in shadows.items()])


def _opus_pick(connection, instrument, config, now, shadows):
    """Opus's newest target, at the prices of the strategy pick. An old decision opens and closes nothing.

    Without fresh prices an open trade can still be closed, because a close needs no price or size from here.
    """
    calendar_id = get_instrument(instrument).calendar_id
    try:
        pick = shadows[instrument] = _pick(connection, instrument, config, now)
    except _Skip as exc:
        if not market_calendar.is_open(calendar_id, now):
            raise
        pick = _Pick("", 0.0, 0, 0, _last_close(connection, instrument, config["venue"]), 0.0, problem=str(exc))
    decision = opus_trader.newest_decision(connection, instrument, now)
    if decision is None or market_calendar.trading_age_minutes(
            calendar_id, decision.decided_at, now) > _OPUS_MAX_AGE_MINUTES:
        raise _Skip("no Opus decision in the last 30 market hours")
    target = {"long": 1, "short": -1, "flat": 0}[decision.target] if decision.conviction > 0 else 0
    if _ended_after(connection, instrument, decision.decided_at):
        pick = replace(pick, problem="the last trade ended after this Opus decision")
    return replace(pick, label=opus_trader.BOOK, score=decision.conviction, trade_count=0, target=target)


def _ended_after(connection, instrument, decided_at):
    """Tell if a trade ended after the decision by its stop, its target or by hand.

    A trade without a recorded exit counts too: it is still open, or the broker has not reported the exit yet.
    A close sent by the learner does not count, because a reversal closes first and opens in a later run.
    """
    exits = connection.execute("""
        SELECT t.closed_at FROM fx_order_intents i JOIN fx_demo_fills f ON f.intent_id = i.id
        LEFT JOIN fx_learner_trades t ON t.intent_id = i.id
        WHERE i.source = 'fx_learner' AND i.action = 'open' AND i.instrument = ? AND f.position_ticket IS NOT NULL
          AND NOT EXISTS (SELECT 1 FROM fx_demo_fills c WHERE c.action = 'close' AND c.position_ticket = f.position_ticket)
    """, (instrument,)).fetchall()
    return any(closed_at is None or datetime.fromisoformat(closed_at) >= decided_at for closed_at, in exits)


def _last_close(connection, instrument, venue):
    """The newest stored close, however old. It is only the reference a finished close is compared with."""
    row = connection.execute("""
        SELECT close FROM crypto_observations
        WHERE instrument = ? AND interval = '1h' AND venue = ? AND degraded = 0 AND close > 0
        ORDER BY open_time DESC, last_seen_at DESC LIMIT 1
    """, (instrument, venue)).fetchone()
    return row[0] if row else 0.0


def _position_owner(connection, position):
    tag = re.fullmatch(r"fxi([0-9]+)", _field(position, "comment") or "")
    if tag:
        row = connection.execute("""
            SELECT source, instrument, label FROM fx_order_intents WHERE id = ? AND action = 'open'
        """, (tag[1],)).fetchone()
        if row is not None:
            return row
    return connection.execute("""
        SELECT i.source, i.instrument, i.label FROM fx_demo_fills f
        JOIN fx_order_intents i ON i.id = f.intent_id
        WHERE f.position_ticket = ? AND i.action = 'open' ORDER BY i.id DESC LIMIT 1
    """, (_field(position, "ticket"),)).fetchone()


def _inventory(connection, positions, config):
    held = defaultdict(list)
    blocked_symbols = set()
    for pos in positions:
        if _field(pos, "magic") != config["magic"]:
            continue
        symbol = _field(pos, "symbol")
        owner = _position_owner(connection, pos)
        if owner is None or config["symbol_map"].get(owner[1]) != symbol:
            blocked_symbols.add(symbol)
            continue
        source, instrument, label = owner
        if source == "fx_learner":
            # MT5 POSITION_TYPE_BUY = 0, POSITION_TYPE_SELL = 1.
            direction = {0: 1, 1: -1}[_field(pos, "type")]
            held[instrument].append(_Position(label, direction, _field(pos, "volume")))
    return held, blocked_symbols


def _finished_trade(deals, volume, filled_at, offset):
    # MT5 DEAL_ENTRY_OUT = 1, DEAL_ENTRY_OUT_BY = 3 (close by opposite position).
    exits = [d for d in deals if _field(d, "entry") in (1, 3)]
    if not exits or not isclose(fsum(_field(d, "volume") for d in exits), volume, abs_tol=1e-9):
        return None
    starts = [_field(d, "time") for d in deals if _field(d, "entry") == 0]
    opened_at = mt5_collector.to_utc(min(starts), offset).isoformat() if starts else filled_at
    # A position may close in several deals, even within the same second.
    last = max(exits, key=lambda d: (_field(d, "time"), _field(d, "time_msc") or 0, _field(d, "ticket") or 0))
    closed_at = mt5_collector.to_utc(_field(last, "time"), offset).isoformat()
    gross = fsum(_field(d, "profit") or 0 for d in deals)
    swap = fsum(_field(d, "swap") or 0 for d in deals)
    commission = fsum(_field(d, k) or 0 for d in deals for k in ("commission", "fee"))
    return opened_at, closed_at, gross, swap, commission, _EXIT_REASONS.get(_field(last, "reason"), "other")


def _positive_spec_value(raw, field):
    value = raw.get(field)
    if not fx_demo_config._is_finite_number(value) or value <= 0:
        raise _Skip(f"broker spec requires a positive finite {field}")
    return float(value)


def _broker_spec(connection, instrument, config):
    row = connection.execute("""
        SELECT spec_json FROM mt5_symbol_specs WHERE venue = ? AND instrument = ?
        ORDER BY id DESC LIMIT 1
    """, (config["venue"], instrument)).fetchone()
    if row is None:
        raise _Skip(f"missing broker spec for {config['venue']}")
    try:
        raw = json.loads(row[0])
    except json.JSONDecodeError as exc:
        raise _Skip("invalid JSON in broker spec") from exc
    if not isinstance(raw, dict):
        raise _Skip("broker spec must be a JSON object")

    info = get_instrument(instrument)
    pip_size = info.pip_size if info.pip_size is not None else _positive_spec_value(raw, "point")
    max_leverage = info.max_leverage if info.max_leverage is not None else config["max_leverage"]
    return fx_sizing.spec_from_registry(
        instrument,
        pip_size=pip_size,
        contract_size=_positive_spec_value(raw, "trade_contract_size"),
        lot_step=_positive_spec_value(raw, "volume_step"),
        min_lot=_positive_spec_value(raw, "volume_min"),
        max_leverage=float(max_leverage),
    )


def _record_finished(connection, mt5, config, open_tickets, offset, now):
    pending = connection.execute("""
        SELECT i.id, i.instrument, i.label, i.side, f.volume, f.fill_price, f.filled_at, f.position_ticket
        FROM fx_order_intents i JOIN fx_demo_fills f ON f.intent_id = i.id
        LEFT JOIN fx_learner_trades t ON t.intent_id = i.id
        WHERE i.source = 'fx_learner' AND i.action = 'open' AND t.intent_id IS NULL
          AND f.position_ticket IS NOT NULL
    """).fetchall()
    for intent_id, instrument, label, side, volume, price, filled_at, ticket in pending:
        if ticket in open_tickets:
            continue
        deals = mt5.history_deals_get(position=ticket)
        result = _finished_trade(deals or (), volume, filled_at, offset)
        if result is None:
            continue
        opened_at, closed_at, gross, swap, commission, exit_reason = result
        pnl = fsum((gross, swap, commission))
        try:
            spec = _broker_spec(connection, instrument, config)
        except _Skip as exc:
            logging.getLogger(__name__).warning("%s intent %s stays pending: %s", instrument, intent_id, exc)
            continue
        _, b2a = fx_book._conversion_rates(instrument, price, config["account_currency"], config)
        notional = fx_sizing.notional_account(spec, volume, b2a)
        connection.execute("""
            INSERT INTO fx_learner_trades
                (intent_id, instrument, label, side, volume, opened_at, closed_at, net_pnl, net_return,
                 gross_pnl, swap, commission, exit_reason, recorded_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (intent_id, instrument, label, side, volume, opened_at, closed_at, pnl, pnl / notional,
              gross, swap, commission, exit_reason, now.isoformat()))


def _record_account(connection, now, account, positions, config):
    """Save what the dashboard draws. Runs after the trading decisions, so it can never hold one up."""
    instruments = {symbol: name for name, symbol in config["symbol_map"].items()}
    connection.execute("INSERT OR IGNORE INTO fx_account_history (recorded_at, balance, equity) VALUES (?, ?, ?)",
                       (now.isoformat(), _field(account, "balance"), _field(account, "equity")))
    connection.executemany("""
        INSERT OR IGNORE INTO fx_position_history (recorded_at, ticket, instrument, side, volume, profit)
        VALUES (?, ?, ?, ?, ?, ?)
    """, [(now.isoformat(), _field(p, "ticket"), instruments[_field(p, "symbol")],
           "long" if _field(p, "type") == 0 else "short", _field(p, "volume"),
           _field(p, "profit") + _field(p, "swap"))
          for p in positions if _field(p, "magic") == config["magic"] and _field(p, "symbol") in instruments])


def _demo_snapshot(connection, config, offset, now):
    mt5 = mt5_collector._mt5()
    with mt5_collector.ready_terminal(mt5):
        account = mt5_demo_sender._require_demo_account(mt5)
        positions = mt5.positions_get()
        if positions is None:
            raise RuntimeError("MT5 positions_get() returned None")
        held, blocked = _inventory(connection, positions, config)
        if offset is not None:
            with connection:
                _record_finished(connection, mt5, config, {_field(p, "ticket") for p in positions}, offset, now)
        return account, positions, held, blocked


def _order_size(connection, instrument, pick, equity, config):
    settings = config["learner"]
    stop_distance = pick.daily_move * settings["stop_vol_multiple"]
    stop = pick.close - pick.target * stop_distance
    target = pick.close + pick.target * pick.daily_move * settings["target_vol_multiple"]
    if stop_distance <= 0 or min(stop, target) <= 0:
        raise _Skip("invalid stop or target distance")
    spec = _broker_spec(connection, instrument, config)
    q2a, _ = fx_book._conversion_rates(instrument, pick.close, config["account_currency"], config)
    lots = min(fx_sizing.lots_for_risk(spec, equity, settings["risk_fraction"], stop_distance, q2a),
               config["max_lots_per_order"])
    if lots < spec.min_lot:
        raise _Skip("below minimum lot")
    return lots, stop, target


def _intent(connection, config, now, leverage, instrument, label, action, direction, lots, stop, target, reference):
    # The sender compares the live price with this reference before a new trade.
    expires = now + timedelta(seconds=config["learner"]["expiry_seconds"])
    connection.execute("""
        INSERT INTO fx_order_intents (source, book_id, slot, action, instrument, label, side,
            lots, leverage, stop_price, target_price, reference_price, created_at, expires_at)
        VALUES ('fx_learner', 'learner', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(source, book_id, slot, action, created_at) DO NOTHING
    """, (instrument, action, instrument, label, "long" if direction == 1 else "short", lots, leverage,
          stop, target, reference, now.isoformat(), expires.isoformat()))


def _has_sending_open(connection, instrument):
    return connection.execute("""
        SELECT 1 FROM fx_demo_orders o JOIN fx_order_intents i ON i.id = o.intent_id
        WHERE i.instrument = ? AND i.action = 'open' AND o.status = 'sending'
        LIMIT 1
    """, (instrument,)).fetchone() is not None


def _plan(connection, config, now, account, instrument, pick, positions, blocked, exposures, allow_opens):
    leverage = min(_field(account, "leverage"), config["max_leverage"])
    if len(positions) > 1:
        raise _Skip("multiple learner positions on symbol; close is ambiguous")
    if positions:
        pos = positions[0]
        if pos.direction == pick.target:
            return "hold", "real position matches target"
        _intent(connection, config, now, leverage, instrument, pos.label, "close", pos.direction,
                pos.lots, None, None, pick.close)
        return "close", "target changed; wait for confirmed exit before opening"
    if blocked:
        raise _Skip("unmapped position with demo magic on symbol")
    if not pick.target:
        return "flat", "nonpositive best score" if pick.score <= 0 else "strategy target is flat"
    if not allow_opens:
        raise _Skip("broker clock mismatch")
    if pick.problem:
        raise _Skip(pick.problem)
    if _has_sending_open(connection, instrument):
        raise _Skip("previous open order is awaiting confirmation")

    for units in exposures:
        proposed = {**units, instrument: units[instrument] + pick.target}
        breached = fx_gate.check_exposure(fx_gate.net_currency_exposure(proposed), config["exposure_cap_units"])
        if breached:
            raise _Skip(f"exposure cap exceeded for {', '.join(sorted(breached))}")
    lots, stop, target = _order_size(connection, instrument, pick, _field(account, "equity"), config)
    _intent(connection, config, now, leverage, instrument, pick.label, "open", pick.target, lots, stop, target,
            pick.close)
    # This order can be rejected too, so later ones must fit with it and without it.
    exposures += [Counter({**units, instrument: units[instrument] + pick.target}) for units in exposures]
    return "open", "positive score and no learner position"


def _expire_superseded_intents(connection, now, instrument, action):
    # Expiry is inclusive, so an older intent must expire before this decision.
    expired_at = (now - timedelta(microseconds=1)).isoformat()
    connection.execute("""
        UPDATE fx_order_intents SET expires_at = ?
        WHERE source = 'fx_learner' AND instrument = ? AND expires_at > ?
          AND NOT (created_at = ? AND action = ?)
          AND NOT EXISTS (SELECT 1 FROM fx_demo_orders WHERE intent_id = fx_order_intents.id)
    """, (expired_at, instrument, expired_at, now.isoformat(), action))


def _log(connection, now, instrument, pick, action, reason):
    _expire_superseded_intents(connection, now, instrument, action)
    connection.execute("""
        INSERT INTO fx_learner_decisions (decided_at, instrument, label, score, trade_count, target, action, reason)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
    """, (now.isoformat(), instrument, pick.label if pick else None, pick.score if pick else None,
          pick.trade_count if pick else 0, pick.target if pick else None, action, reason))


def run_once(connection, config, now, server_utc_offset_hours):
    validate_config(config)
    if "learner" not in config:
        return "off"
    now = fx_orders._as_utc(now)
    init_tables(connection)
    fx_orders.init_tables(connection)
    mt5_demo_sender.init_tables(connection)
    mt5_collector.initialize_spec_table(connection)
    account, positions, held, blocked = _demo_snapshot(connection, config, server_utc_offset_hours, now)
    opus_decides = "decided_by" in config["learner"]
    if opus_decides:
        opus_trader.create_decisions_table(connection)
    picks = {}
    shadows = {}
    skips = {}
    for name in config["instruments"]:
        try:
            picks[name] = _opus_pick(connection, name, config, now, shadows) if opus_decides \
                else _pick(connection, name, config, now)
        except _Skip as exc:
            skips[name] = str(exc)

    # Each close of this run can still fail, so a new trade must fit whichever of them succeed.
    units = Counter({name: sum(pos.direction for pos in positions) for name, positions in held.items()})
    closing = [name for name, pick in picks.items() if len(held[name]) == 1 and units[name] != pick.target]
    exposures = [Counter({name: count for name, count in units.items() if name not in closed})
                 for number in range(len(closing) + 1) for closed in combinations(closing, number)]
    counts = Counter()
    with connection:
        if opus_decides:
            _save_shadows(connection, now, shadows)
        for name, reason in skips.items():
            _log(connection, now, name, None, "skip", reason)
            counts["skip"] += 1
        for name, pick in sorted(picks.items(), key=lambda item: (-item[1].score, item[0])):
            try:
                action, reason = _plan(connection, config, now, account, name, pick, held[name],
                                       config["symbol_map"][name] in blocked, exposures,
                                       allow_opens=server_utc_offset_hours is not None)
                if opus_decides:
                    reason = _OPUS_REASONS.get(action, reason)
            except _Skip as exc:
                action, reason = "skip", str(exc)
            _log(connection, now, name, pick, action, reason)
            counts[action] += 1
    try:
        with connection:
            _record_account(connection, now, account, positions, config)
    except sqlite3.Error:
        logging.getLogger(__name__).exception("the account value was not saved for the dashboard")
    return " ".join(f"{action}={count}" for action, count in sorted(counts.items()))


def report(connection):
    lines = ["Latest learner decisions:"]
    for when, instrument, label, score, count, target, action, reason in connection.execute("""
        SELECT decided_at, instrument, label, score, trade_count, target, action, reason FROM (
            SELECT *, row_number() OVER (PARTITION BY instrument ORDER BY decided_at DESC, rowid DESC) AS n
            FROM fx_learner_decisions
        ) WHERE n = 1 ORDER BY instrument
    """):
        lines.append(f"{when} {instrument} {label or '-'} score={score} trades={count} "
                     f"target={target} {action}: {reason}")
    count, pnl = connection.execute("SELECT COUNT(*), total(net_pnl) FROM fx_learner_trades").fetchone()
    lines.append(f"Finished trades: {count}")
    for closed_at, instrument, label, side, volume, net in connection.execute("""
        SELECT closed_at, instrument, label, side, volume, net_pnl FROM fx_learner_trades
        ORDER BY closed_at, intent_id
    """):
        lines.append(f"{closed_at} {instrument} {label} {side} {volume:g} lots: {net:.2f}")
    lines.extend([f"Net P&L: {pnl:.2f}", "P&L per label:"])
    for label, pnl in connection.execute("SELECT label, sum(net_pnl) FROM fx_learner_trades GROUP BY label ORDER BY label"):
        lines.append(f"{label}: {pnl:.2f}")
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--report", action="store_true", required=True)
    args = parser.parse_args(argv)
    with closing(sqlite3.connect(f"{args.db.resolve().as_uri()}?mode=ro", uri=True)) as connection:
        print(report(connection))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
