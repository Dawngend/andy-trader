"""Local, real-time, read-only monitor for Andy Trader.

Serves plain HTTP on 127.0.0.1, never the network -- this reads your live
trading database and has no reason to ever leave your machine. `/` is the simple
page (`dashboard_home.py`, `web/home.html`), `/details` has everything below.

**What the details page shows and what it does not.** Forex demo trades, crypto paper books,
live collected prices, logged and settled predictions, the Brier-skill
scoreboard, the model registry, and the older paper portfolio charts. Every
dollar shown is simulated; the dashboard never connects to a trading terminal.

No third-party dependencies: stdlib http.server + sqlite3 + string templating,
matching the rest of the project.
"""

from __future__ import annotations

from contextlib import closing
from datetime import UTC, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
from pathlib import Path
import sqlite3
import statistics
import sys
import threading
import time
from typing import Sequence

from andy_trader.env import REPO_ROOT, load_env_file
from andy_trader.predict import DEFAULT_MAX_DATA_AGE_MINUTES, score_all
from andy_trader.store import (
    BUSY_TIMEOUT_SECONDS,
    default_database_path,
    fetch_settled,
    settlement_lag_minutes,
)
from andy_trader.total_pnl import _table_exists, collect_all_groups, format_money, get_baseline

DEFAULT_PORT = 8787
WEB_FILES = Path(__file__).with_name("web")
STATE_CACHE_SECONDS = 60  # one full read of the 2 GB database takes about 20 seconds
RECENT_PREDICTIONS_LIMIT = 40
RECENT_REGISTRY_LIMIT = 20


def _seconds_since(iso_timestamp: str, now: datetime) -> float:
    parsed = datetime.fromisoformat(iso_timestamp)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return (now - parsed).total_seconds()


def _scheduled_series() -> tuple[tuple[str, str], ...]:
    """The series the two installed collection loops are expected to refresh."""

    from run_cycle import DEFAULT_INSTRUMENTS, DEFAULT_INTERVALS
    from run_fast import DEFAULT_INSTRUMENTS as FAST_INSTRUMENTS

    regular = ((instrument, interval) for instrument in DEFAULT_INSTRUMENTS for interval in DEFAULT_INTERVALS)
    fast = ((instrument, "1m") for instrument in FAST_INSTRUMENTS)
    return tuple(sorted({*regular, *fast}))


def _observation_values(connection: sqlite3.Connection, instrument: str | None = None):
    # Seek past each index prefix instead of walking every bar for DISTINCT.
    if instrument is None:
        sql = "SELECT instrument FROM crypto_observations WHERE instrument > ? ORDER BY instrument LIMIT 1"
        prefix = ()
    else:
        sql = ("SELECT interval FROM crypto_observations WHERE instrument = ? AND interval > ? "
               "ORDER BY interval LIMIT 1")
        prefix = (instrument,)
    value = ""
    while (entry := connection.execute(sql, (*prefix, value)).fetchone()) is not None:
        value = entry[0]
        yield value


def _observed_series(connection: sqlite3.Connection):
    for instrument in _observation_values(connection):
        for interval in _observation_values(connection, instrument):
            yield instrument, interval


def _collector_health(
    connection: sqlite3.Connection,
    now: datetime,
    *,
    expected_series: Sequence[tuple[str, str]] | None = None,
) -> dict[str, object]:
    """Per active series source reachability and usable-bar freshness.

    When an expected set is supplied, retired historical series are ignored and
    missing active series are explicitly unhealthy. Without it, all observed
    series are reported for backwards-compatible diagnostic use.
    """

    selected = _observed_series(connection) if expected_series is None else sorted(set(expected_series))
    series = []
    most_recent = None
    for instrument, interval in selected:
        # Bound the lookup even if the latest collection attempts all failed.
        row = connection.execute("""
            SELECT MAX(last_seen_at) AS last_seen_at, MAX(open_time) AS latest_bar_at
            FROM (
                SELECT last_seen_at, open_time, degraded, close
                FROM crypto_observations INDEXED BY crypto_observations_lookup
                WHERE instrument = ? AND interval = ?
                ORDER BY open_time DESC LIMIT 128
            )
            WHERE degraded = 0 AND close IS NOT NULL
        """, (instrument, interval)).fetchone()
        if row["latest_bar_at"] is None:
            if expected_series is None:
                continue
            series.append(
                {
                    "instrument": instrument,
                    "interval": interval,
                    "last_seen_at": None,
                    "age_seconds": None,
                    "stale": True,
                    "latest_bar_at": None,
                    "data_age_seconds": None,
                    "data_stale": True,
                    "missing": True,
                }
            )
            continue
        last_seen_at = row["last_seen_at"]
        age_seconds = _seconds_since(last_seen_at, now)
        latest_bar_at = row["latest_bar_at"]
        data_age_seconds = _seconds_since(latest_bar_at, now)
        interval_seconds = {"1m": 60, "1h": 3600, "4h": 14_400, "1d": 86_400}.get(
            interval, 0
        )
        # Bar open_time naturally trails the wall clock by up to one complete
        # interval. Twenty extra minutes covers the 15-minute scheduler plus a
        # small completion margin without masking a genuinely stale reference.
        data_stale = data_age_seconds > interval_seconds + 20 * 60
        series.append(
            {
                "instrument": instrument,
                "interval": interval,
                "last_seen_at": last_seen_at,
                "age_seconds": age_seconds,
                "stale": age_seconds > 20 * 60,  # scheduled cycle runs every 15 min
                "latest_bar_at": latest_bar_at,
                "data_age_seconds": data_age_seconds,
                "data_stale": data_stale,
                "missing": False,
            }
        )
        if most_recent is None or age_seconds < most_recent:
            most_recent = age_seconds
    return {
        "series": series,
        "freshest_age_seconds": most_recent,
        "healthy": bool(series) and all(
            not row["stale"] and not row["data_stale"] for row in series
        ),
    }


def _pending_overdue(connection: sqlite3.Connection, now_iso: str) -> int:
    row = connection.execute(
        "SELECT COUNT(*) AS n FROM crypto_predictions WHERE settled_at IS NULL AND resolves_at <= ?",
        (now_iso,),
    ).fetchone()
    return int(row["n"]) if row else 0


def _settlement_quality(connection: sqlite3.Connection, now: datetime) -> dict[str, object]:
    """How the last 24 hours of settlements were made.

    Settlement now uses the first price captured at or after each call's
    resolve time and records that price moment in `settle_note`. This reads it
    back so a degrading collector shows up here -- lags creeping towards the
    tolerance, or the earlier-price fallback firing -- instead of silently
    shortening or lengthening every horizon, which is what happened before
    2026-09-28 (58% of 1h calls were settled on an earlier price).
    """

    since = (now - timedelta(hours=24)).isoformat()
    rows = connection.execute(
        "SELECT resolves_at, settle_note FROM crypto_predictions WHERE settled_at >= ?",
        (since,),
    ).fetchall()
    lags: list[float] = []
    fallback = legacy = 0
    for row in rows:
        note = row["settle_note"] or ""
        if " price as of " not in note:
            legacy += 1
            continue
        if "latest price before" in note:
            fallback += 1
            continue
        lag = settlement_lag_minutes(row["resolves_at"], note)
        if lag is None:
            legacy += 1
        else:
            lags.append(lag)
    return {
        "settled": len(rows),
        "fallback": fallback,
        "legacy_notes": legacy,
        "early": sum(1 for lag in lags if lag < 0),
        "median_lag_minutes": statistics.median(lags) if lags else None,
        "max_lag_minutes": max(lags) if lags else None,
    }


def _recent_predictions(connection: sqlite3.Connection) -> list[dict[str, object]]:
    rows = connection.execute(
        """
        SELECT predictor, instrument, horizon, probability_up, reference_price,
               created_at, resolves_at, settled_at, settle_price, outcome_up
        FROM crypto_predictions
        ORDER BY created_at DESC
        LIMIT ?
        """,
        (RECENT_PREDICTIONS_LIMIT,),
    ).fetchall()
    return [dict(row) for row in rows]


def _latest_prices(connection: sqlite3.Connection) -> list[dict[str, object]]:
    prices = []
    for instrument, interval in _observed_series(connection):
        price = connection.execute("""
            SELECT instrument, interval, close, open_time
            FROM crypto_observations INDEXED BY crypto_observations_lookup
            WHERE instrument = ? AND interval = ? AND degraded = 0 AND close IS NOT NULL
            ORDER BY open_time DESC, times_seen DESC, venue ASC LIMIT 1
        """, (instrument, interval)).fetchone()
        if price is not None:
            prices.append(dict(price))
    return prices


def _chart_prices(connection: sqlite3.Connection, instrument: str) -> list[dict[str, object]]:
    prices = []
    with closing(connection.execute("""
        SELECT open_time, close
        FROM crypto_observations INDEXED BY crypto_observations_lookup
        WHERE instrument = ? AND interval = '1h' AND degraded = 0 AND close IS NOT NULL
          AND (venue != 'coingecko' OR strftime('%M:%S', open_time) = '00:00')
        ORDER BY open_time DESC, times_seen DESC, venue ASC, first_seen_at DESC
    """, (instrument,))) as rows:
        for stamp, price in rows:
            if not prices or stamp != prices[-1]["time"]:
                prices.append({"time": stamp, "close": price})
                if len(prices) == 200:
                    break
    prices.reverse()
    return prices


def _scoreboard(
    connection: sqlite3.Connection,
    *,
    corrected_settlements_only: bool = False,
    settled_rows: Sequence[sqlite3.Row] | None = None,
) -> tuple[dict[str, object], dict[str, int], dict[str, int]]:
    excluded_stale: dict[str, int] = {}
    excluded_settlement: dict[str, int] = {}
    independent: dict[str, int] = {}
    reports = score_all(
        connection,
        minimum=1,
        maximum_data_age_minutes=DEFAULT_MAX_DATA_AGE_MINUTES,
        excluded_stale=excluded_stale,
        excluded_settlement=excluded_settlement,
        independent_counts=independent,
        corrected_settlements_only=corrected_settlements_only,
        settled_rows=settled_rows,
    )
    out: dict[str, object] = {}
    for predictor, report in reports.items():
        if isinstance(report, dict):  # CalibrationError case
            out[predictor] = report
        else:
            out[predictor] = {**report.as_dict(), "independent_count": independent.get(predictor)}
    return out, excluded_stale, excluded_settlement


def _registry(connection: sqlite3.Connection) -> list[dict[str, object]]:
    try:
        rows = connection.execute(
            """
            SELECT model_id, trained_at, instrument, interval, horizon,
                   holdout_bars, holdout_brier_skill, base_rate_brier_skill,
                   promoted, promotion_reason
            FROM model_registry
            ORDER BY trained_at DESC, id DESC
            LIMIT ?
            """,
            (RECENT_REGISTRY_LIMIT,),
        ).fetchall()
    except sqlite3.OperationalError:
        return []  # table does not exist yet: no model has ever been trained

    entries = [dict(row) for row in rows]
    try:
        demotions = {
            row["model_id"]: dict(row)
            for row in connection.execute(
                "SELECT * FROM model_demotions ORDER BY demoted_at ASC"
            )
        }
    except sqlite3.OperationalError:
        demotions = {}  # no model has ever been demoted yet

    # A row's original "promoted" verdict is an honest historical fact and is
    # never rewritten (see andy_trader.training's design note); this only
    # adds what happened *since*, so the dashboard never shows a model as
    # still live-serving when a later, separate fact says it was pulled.
    for entry in entries:
        demotion = demotions.get(entry["model_id"])
        if demotion is not None:
            entry["demoted"] = True
            entry["demoted_at"] = demotion["demoted_at"]
            entry["live_skill_at_demotion"] = demotion["live_skill"]
            entry["demotion_reason"] = demotion["reason"]
        else:
            entry["demoted"] = False
    return entries


def _portfolio_summary(connection: sqlite3.Connection) -> dict[str, object] | None:
    """Aggregate P&L across every GATED coin, if portfolio_summary exists yet.

    Both probe books ("probe" and the 10x "probe_x10") are deliberately
    excluded: they trade with no skill gate and no approval step, so rolling
    either into this number would let an unproven, automatically-opened
    position move the figure a human reads as "what the gated system has
    earned." See `_probe_summary` for their own, clearly separate rollups.

    Deliberately tolerant of portfolio_summary not existing: this dashboard
    should never go down just because a dependent module hasn't landed yet.
    """

    try:
        from andy_trader.portfolio import portfolio_summary
        from andy_trader.probe_book import PROBE_BOOK, PROBE_X10_BOOK
    except ImportError:
        return None
    try:
        summary = portfolio_summary(
            connection, exclude_predictors=(PROBE_BOOK, PROBE_X10_BOOK)
        )
    except Exception:  # noqa: BLE001 - a summary glitch must never take the whole page down
        return None
    return summary.__dict__ if hasattr(summary, "__dict__") else dict(summary)


def _probe_summary(
    connection: sqlite3.Connection, *, book: str = "probe"
) -> dict[str, object] | None:
    """Aggregate P&L across one probe book -- never mixed into `_portfolio_summary`.

    The 1x `probe` and the 10x `probe_x10` are summarized separately, never
    added together: a PHP 1,000 stake at 10x and the same stake at 1x are not
    two helpings of the same thing, and one number covering both would hide
    exactly the difference the experiment exists to measure.
    """

    try:
        from andy_trader.portfolio import portfolio_summary
    except ImportError:
        return None
    try:
        summary = portfolio_summary(connection, include_predictors=(book,))
    except Exception:  # noqa: BLE001 - a summary glitch must never take the whole page down
        return None
    return summary.__dict__ if hasattr(summary, "__dict__") else dict(summary)


def _portfolios(
    connection: sqlite3.Connection,
    *,
    only_predictor: str | Sequence[str] | None = None,
) -> list[dict[str, object]]:
    """One summary row per (predictor, instrument) pair that has ever paper-traded.

    With `only_predictor` omitted, this returns every GATED book -- both probe
    books ("probe" and the 10x "probe_x10") are excluded so neither appears
    mixed in with books that cleared the skill gate. Pass a name, or several,
    to get those books' own rows instead.
    """

    from andy_trader.probe_book import PROBE_BOOK, PROBE_X10_BOOK

    try:
        columns = {
            row["name"]
            for row in connection.execute("PRAGMA table_info(paper_portfolio_state)")
        }
        if not columns:
            return []
        # Keep the monitor genuinely read-only even while an older CT-08
        # database is waiting for portfolio.initialize_portfolio to perform
        # its explicit migration. The only pre-migration bankroll was the
        # original fixed $10,000 default.
        starting_cash_sql = (
            "s.starting_cash" if "starting_cash" in columns else "10000.0 AS starting_cash"
        )
        basis_sql = (
            "s.basis_started_at"
            if "basis_started_at" in columns
            else "NULL AS basis_started_at"
        )
        # Same read-only courtesy as starting_cash above: every book that
        # predates the leverage column was 1x.
        leverage_sql = "s.leverage" if "leverage" in columns else "1.0 AS leverage"
        if only_predictor is None:
            names: tuple[str, ...] = (PROBE_BOOK, PROBE_X10_BOOK)
            membership = "NOT IN"
        else:
            names = (
                (only_predictor,)
                if isinstance(only_predictor, str)
                else tuple(only_predictor)
            )
            membership = "IN"
        placeholders = ", ".join("?" for _ in names)
        predictor_filter = f"s.predictor {membership} ({placeholders})"
        # Books that have actually traded sort first. Ordering alphabetically
        # put eight brand-new, never-traded pairs above eight with a hundred
        # points of history each, so the monitor opened on a wall of empty
        # charts and looked broken when it was merely sorted badly.
        rows = connection.execute(
            f"SELECT s.predictor, s.instrument, {starting_cash_sql}, {basis_sql}, "
            f"{leverage_sql}, "
            "s.cash, s.position_qty, s.avg_entry_price, s.updated_at "
            "FROM paper_portfolio_state s "
            f"WHERE {predictor_filter} "
            "ORDER BY (SELECT COUNT(*) FROM paper_trades t "
            "          WHERE t.predictor = s.predictor AND t.instrument = s.instrument) DESC, "
            "s.predictor, s.instrument",
            names,
        ).fetchall()
    except sqlite3.OperationalError:
        return []  # no paper trade has ever run yet

    summaries: list[dict[str, object]] = []
    for row in rows:
        predictor, instrument = row["predictor"], row["instrument"]
        basis_started_at = (
            row["basis_started_at"] if "basis_started_at" in row.keys() else None
        )
        curve = [
            dict(point)
            for point in reversed(
                connection.execute(
                    "SELECT * FROM paper_equity_curve "
                    "WHERE predictor = ? AND instrument = ? "
                    # Points recorded before the book's capital basis was reset
                    # belong to a different book. Drawing them against the new
                    # starting value renders an accounting change as a vertical
                    # cliff that reads like a total loss.
                    "AND (? IS NULL OR recorded_at >= ?) "
                    "ORDER BY recorded_at DESC LIMIT 200",
                    (predictor, instrument, basis_started_at, basis_started_at),
                ).fetchall()
            )
        ]
        trades = connection.execute(
            "SELECT id FROM paper_trades WHERE predictor = ? AND instrument = ? LIMIT 1000",
            (predictor, instrument),
        ).fetchall()
        # Trades on the CURRENT capital basis. The lifetime count stays in the
        # table as the historical record, but only these have an equity curve
        # that can honestly be drawn against today's starting value.
        trades_since_basis = connection.execute(
            "SELECT COUNT(*) AS n FROM paper_trades "
            "WHERE predictor = ? AND instrument = ? AND (? IS NULL OR executed_at >= ?)",
            (predictor, instrument, basis_started_at, basis_started_at),
        ).fetchone()["n"]
        latest_equity = curve[-1]["equity"] if curve else float(row["cash"])
        starting_equity = float(row["starting_cash"])
        risk_state = _risk_state(connection, predictor=predictor, instrument=instrument)
        price_series = _chart_prices(connection, instrument)
        summaries.append(
            {
                "predictor": predictor,
                "instrument": instrument,
                "leverage": float(row["leverage"]),
                "cash": float(row["cash"]),
                "position_qty": float(row["position_qty"]),
                "avg_entry_price": row["avg_entry_price"],
                "equity": latest_equity,
                "starting_equity": starting_equity,
                "return_pct": (latest_equity / starting_equity - 1.0) * 100.0 if starting_equity else 0.0,
                "trade_count": len(trades),
                "trades_since_basis": trades_since_basis,
                "equity_curve": [point["equity"] for point in curve[-100:]],
                "equity_curve_full": [
                    {"time": point["recorded_at"], "equity": point["equity"]} for point in curve
                ],
                "price_series": price_series,
                "updated_at": row["updated_at"],
                "risk": risk_state,
            }
        )
    return summaries


def _risk_state(connection: sqlite3.Connection, *, predictor: str, instrument: str) -> dict[str, object]:
    """CT-10 kill-switch status for one portfolio. Read-only; never trips or clears anything."""

    try:
        row = connection.execute(
            "SELECT tripped, severity, tripped_at, tripped_reason FROM risk_kill_switch "
            "WHERE predictor = ? AND instrument = ?",
            (predictor, instrument),
        ).fetchone()
    except sqlite3.OperationalError:
        return {"tripped": False, "severity": None, "reason": None}
    if row is None or not row["tripped"]:
        return {"tripped": False, "severity": None, "reason": None}
    return {"tripped": True, "severity": row["severity"], "reason": row["tripped_reason"]}


def _json_safe(value: object) -> object:
    """Recursively replace non-finite floats with None before serializing.

    Python's json.dumps happily emits the non-standard tokens Infinity,
    -Infinity, and NaN. A real predictor can legitimately produce one --
    CT-02's calibration harness deliberately reports -inf skill for a
    degenerate sample rather than a flattering 0.0 (see calibration.py) --
    and a brand-new predictor with only a couple of settled calls hits that
    exact case in practice, not just in theory. Standard JSON has no token
    for these values, so a strict client-side JSON.parse rejects the entire
    payload the instant one appears anywhere in it. The frontend already
    knows how to display a degenerate reading (it checks the `degenerate`
    flag independently of the number itself); it just needs a value it can
    actually receive.
    """

    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {key: _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    return value


def _read_only(path: Path, timeout: float = BUSY_TIMEOUT_SECONDS) -> sqlite3.Connection:
    connection = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=timeout)
    connection.row_factory = sqlite3.Row
    return connection


def _manila(stamp: str) -> str:
    when = datetime.fromisoformat(stamp)
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return when.astimezone(timezone(timedelta(hours=8))).strftime("%d %b %Y, %H:%M")


def _fx_strategy(label: str) -> str:
    family, _, args = label.rstrip(")").partition("(")
    settings = dict(item.split("=", 1) for item in args.split(", ") if "=" in item)
    if family == "trend_ma" and {"fast", "slow"} <= settings.keys():
        return f"Moving-average trend ({settings['fast']} and {settings['slow']} hours)"
    names = {"opus": "Opus decision", "trend_ma": "Moving-average trend", "momentum": "Momentum",
             "breakout": "Price breakout", "mean_reversion": "Return to the average"}
    name = names.get(family, "Other strategy")
    hours = settings.get("lookback") or settings.get("window")
    if hours and "entry_z" in settings and "exit_z" in settings:
        return (f"{name} ({hours} hours; enter {settings['entry_z']} and exit "
                f"{settings['exit_z']} standard deviations from average)")
    return f"{name} ({hours} hours)" if hours else name


def _fx_loop_status(connection: sqlite3.Connection, now: datetime) -> str:
    from andy_trader.fx_loop import STEP_ORDER

    if _table_exists(connection, "fx_loop_runs"):
        last = connection.execute("""
            SELECT MIN(started_at) AS started_at, SUM(ok) AS passed FROM fx_loop_runs
            WHERE run_id = (SELECT run_id FROM fx_loop_runs ORDER BY id DESC LIMIT 1)
        """).fetchone()
        if last["started_at"] is not None:
            stamp, passed = last
            minutes = max(0, int(_seconds_since(stamp, now) / 60))
            if minutes < 1:
                age = "just now"
            elif minutes < 60:
                age = f"{minutes} {'minute' if minutes == 1 else 'minutes'} ago"
            else:
                hours = minutes // 60
                age = f"{hours} {'hour' if hours == 1 else 'hours'} ago"
            steps = len(STEP_ORDER)
            status = f"all {steps} steps ok" if passed == steps else f"{passed} of {steps} steps ok"
            return f"Ran {age}, {status} ({_manila(stamp)})."
    return "No loop has been recorded yet."


def _fx_open_trades(connection: sqlite3.Connection) -> list[dict[str, object]]:
    from andy_trader.fx_learner import _Skip, _broker_spec
    from andy_trader.instruments import get_instrument

    if not all(_table_exists(connection, table) for table in ("fx_order_intents", "fx_demo_fills")):
        return []
    trades = connection.execute("""
        SELECT i.instrument, i.label, i.side, i.stop_price, i.target_price, f.filled_at, f.fill_price,
               f.volume - COALESCE((
                   SELECT SUM(c.volume) FROM fx_demo_fills c
                   WHERE c.position_ticket = f.position_ticket AND c.action = 'close' AND c.id > f.id
               ), 0) AS lots
        FROM fx_order_intents i
        JOIN fx_demo_fills f ON f.intent_id = i.id
        LEFT JOIN fx_learner_trades t ON t.intent_id = i.id
        WHERE i.source = 'fx_learner' AND i.action = 'open' AND t.intent_id IS NULL
          AND f.position_ticket IS NOT NULL
        ORDER BY f.filled_at DESC, f.id DESC
    """)
    has_prices = _table_exists(connection, "crypto_observations")
    has_specs = _table_exists(connection, "mt5_symbol_specs")
    result = []
    for trade in trades:
        if trade["lots"] <= 1e-9:
            continue
        instrument = trade["instrument"]
        info = get_instrument(instrument)
        price = connection.execute("""
            SELECT close, open_time, venue FROM crypto_observations
            WHERE instrument = ? AND degraded = 0 AND close > 0
            ORDER BY open_time DESC, last_seen_at DESC, rowid DESC LIMIT 1
        """, (instrument,)).fetchone() if has_prices else None
        pnl = None
        if price is not None:
            contract_size = info.contract_size
            if has_specs:
                try:
                    contract_size = _broker_spec(connection, instrument, {"venue": price["venue"]}).contract_size
                except _Skip:
                    pass
            if contract_size is not None:
                direction = 1 if trade["side"] == "long" else -1
                pnl = direction * (price["close"] - trade["fill_price"]) * trade["lots"] * contract_size
        result.append({
            "pair": instrument.replace("-", "/"), "strategy": _fx_strategy(trade["label"]),
            "side": "Buy" if trade["side"] == "long" else "Sell", "lots": trade["lots"],
            "opened": _manila(trade["filled_at"]), "stop": trade["stop_price"], "target": trade["target_price"],
            "price": price["close"] if price is not None else None,
            "price_time": _manila(price["open_time"]) if price is not None else None,
            "approx_result": pnl, "currency": info.quote_currency,
        })
    return result


def _fx_decisions(connection: sqlite3.Connection) -> list[dict[str, str]]:
    if not _table_exists(connection, "fx_learner_decisions"):
        return []
    actions = {"close": "Plan to close", "hold": "Keep open", "flat": "Stay out", "skip": "Skip this round"}
    reasons = {
        "real position matches target": "The demo trade already matches the strategy.",
        "target changed; wait for confirmed exit before opening": "The strategy changed direction; wait until the trade closes.",
        "unmapped position with demo magic on symbol": "A demo trade on this pair could not be identified.",
        "nonpositive best score": "No strategy had a positive score.",
        "strategy target is flat": "The strategy calls for no trade.",
        "positive score and no learner position": "The strategy scored above zero and has no open trade.",
        "below minimum lot": "The trade would be smaller than the broker allows.",
        "stale hourly prices: newest bar ended more than two hours ago":
            "No new price for over two hours, usually because the market is closed.",
    }
    return [
        {"pair": pair.replace("-", "/"), "time": _manila(stamp),
         "action": ("Plan to buy" if target == 1 else "Plan to sell") if action == "open"
         else actions.get(action, "Unknown decision"),
         "reason": reasons.get(reason) or (
             (reason or "No reason was recorded.")
             .replace("mt5_demo", "the demo broker")
             .replace("JSON", "stored data")
         )}
        for stamp, pair, action, target, reason in connection.execute("""
            SELECT decided_at, instrument, action, target, reason FROM (
                SELECT decided_at, instrument, action, target, reason,
                       row_number() OVER (PARTITION BY instrument ORDER BY decided_at DESC, rowid DESC) AS n
                FROM fx_learner_decisions
            ) WHERE n = 1 ORDER BY instrument
        """)
    ]


def _forex_overview(path: Path, now: datetime) -> dict[str, object]:
    if not path.is_file():
        return {"message": "The forex demo database is missing."}
    try:
        with closing(_read_only(path, timeout=0.5)) as connection:
            opened = []
            finished = []
            if _table_exists(connection, "fx_learner_trades"):
                opened = _fx_open_trades(connection)
                finished = [
                    {"pair": pair.replace("-", "/"), "strategy": _fx_strategy(label),
                     "side": "Buy" if side == "long" else "Sell", "lots": lots,
                     "closed": _manila(stamp), "result": pnl}
                    for pair, label, side, lots, stamp, pnl in connection.execute("""
                        SELECT instrument, label, side, volume, closed_at, net_pnl
                        FROM fx_learner_trades ORDER BY closed_at DESC, intent_id DESC
                    """)
                ]
            return {
                "message": "" if opened or finished else "No forex demo trades have been recorded yet.",
                "loop": _fx_loop_status(connection, now), "open": opened, "finished": finished,
                "finished_total": math.fsum(trade["result"] for trade in finished),
                "decisions": _fx_decisions(connection),
            }
    except sqlite3.Error as exc:
        if (exc.sqlite_errorcode & 255) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            return {"message": "The forex demo database is locked right now."}
        return {"message": "The forex demo database could not be read."}


STOPPED_STRATEGIES = {
    "bond_book", "price_target_book", "copy_book", "cheap_ask_book", "probe", "probe_x10",
}


def _book_name(name: str) -> str:
    names = {
        "complete_set": "Matching bets", "bond_book": "High-probability bets",
        "price_target_book": "Price-target bets", "copy_book": "Copied bets",
        "cheap_ask_book": "Cheap asks", "weather_book": "Weather bets",
        "acct500": "Separate $500 test book", "trend40": "40-day trend",
        "trend40_nostop": "40-day trend, no daily stop",
        "acct500_copy_v2": "Separate $500 copied-bets book",
        "trend_vote": "Trend vote", "probe": "Prediction test (1×)",
        "probe_x10": "Prediction test (10×)", "llm:agent": "AI predictions",
        "model:promoted": "Selected prediction model", "fast:continuation": "Fast price momentum",
        "opus": "Opus decisions",
    }
    return names.get(name, name.replace("_", " ").replace(":", " ").capitalize())


def _betting_decisions(connection: sqlite3.Connection) -> list[dict[str, str]]:
    from andy_trader.learning_rule import _stat

    if not _table_exists(connection, "learning_rule_journal"):
        return []
    names = {"price_target_no": "Price target: No", "price_target_yes": "Price target: Yes",
             "up_down": "Up or down", "above_below": "Above or below", "other": "Other markets"}
    decisions = []
    for key, stamp, count, average in connection.execute("""
        SELECT strategy_key, decided_at, events, mean FROM (
            SELECT *, row_number() OVER (PARTITION BY strategy_key ORDER BY id DESC) AS n
            FROM learning_rule_journal
        ) WHERE n = 1 AND decision = 'cut' AND applied = 1 ORDER BY strategy_key
    """):
        book, _, strategy = key.partition(":")
        name = _book_name(f"{book}_book")
        if strategy:
            name += f" — {names.get(strategy, strategy.replace('_', ' '))}"
        results = "result" if count == 1 else "results"
        decisions.append({"name": name, "time": _manila(stamp),
                          "decision": f"Stopped betting: {count:,} {results}, average {_stat(average)}"})
    return decisions


def _crypto_overview(connection: sqlite3.Connection) -> dict[str, object]:
    *groups, total = collect_all_groups(connection, read_books=None)  # read only: no requests, no saving
    baseline = get_baseline(connection)
    positions = {}
    if _table_exists(connection, "paper_portfolio_state"):
        positions = dict(connection.execute("""
            SELECT predictor, SUM(position_qty != 0) FROM paper_portfolio_state GROUP BY predictor
        """))
    return {
        "since_zero": format_money(total.pnl - baseline[1], show_sign=True) if baseline else None,
        "zero_time": _manila(baseline[0]) if baseline else None,
        "books": [
            {"name": _book_name(group.name), "profit": format_money(group.pnl, show_sign=True),
             "positions": positions.get(group.name, group.open_count)}
            for group in groups
            if group.newest_time is not None or positions.get(group.name)
        ],
        "decisions": _betting_decisions(connection),
    }


def build_dashboard_state(connection: sqlite3.Connection) -> dict[str, object]:
    """Pure, read-only snapshot of everything the dashboard displays.

    Deliberately separate from the HTTP layer so it can be tested and reasoned
    about without spinning up a server.
    """

    now = datetime.now(UTC)
    now_iso = now.isoformat()
    settled_rows = fetch_settled(connection)
    scoreboard, score_exclusions, _ = _scoreboard(
        connection, settled_rows=settled_rows
    )
    corrected_scoreboard, corrected_score_exclusions, settlement_exclusions = _scoreboard(
        connection,
        corrected_settlements_only=True,
        settled_rows=settled_rows,
    )
    return {
        "generated_at": now_iso,
        "crypto_overview": _crypto_overview(connection),
        "collector_health": _collector_health(
            connection, now, expected_series=_scheduled_series()
        ),
        "pending_overdue": _pending_overdue(connection, now_iso),
        "latest_prices": _latest_prices(connection),
        "recent_predictions": _recent_predictions(connection),
        "scoreboard": scoreboard,
        "score_exclusions": score_exclusions,
        "scoreboard_corrected": corrected_scoreboard,
        "score_exclusions_corrected": corrected_score_exclusions,
        "settlement_exclusions_corrected": settlement_exclusions,
        "settlement_quality": _settlement_quality(connection, now),
        "registry": _registry(connection),
        "portfolios": _portfolios(connection),
        "portfolio_summary": _portfolio_summary(connection),
        "probe_portfolios": _portfolios(
            connection, only_predictor=("probe", "probe_x10")
        ),
        "probe_summary": _probe_summary(connection, book="probe"),
        "probe_x10_summary": _probe_summary(connection, book="probe_x10"),
    }


_PAGE = """<!doctype html>
<html>
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Andy Trader Monitor</title>
<style>
  :root { color-scheme: dark; }
  body { background:#0b0f14; color:#d8e1e8; font:14px/1.4 -apple-system,Segoe UI,sans-serif; margin:0; padding:24px; }
  h1 { font-size:18px; margin:0 0 4px; }
  .badge { display:inline-block; background:#7a3b00; color:#ffd699; padding:3px 10px; border-radius:4px; font-weight:700; font-size:12px; letter-spacing:.04em; }
  .sub { color:#8fa3b0; font-size:12px; margin-bottom:20px; }
  .grid { display:grid; grid-template-columns:1fr 1fr; gap:20px; align-items:start; }
  .card { background:#11161d; border:1px solid #1e2833; border-radius:8px; padding:14px 16px; }
  .card h2 { font-size:13px; text-transform:uppercase; letter-spacing:.05em; color:#8fa3b0; margin:0 0 10px; }
  .card-head { display:flex; justify-content:space-between; align-items:center; gap:12px; margin-bottom:10px; }
  .card-head h2 { margin:0; }
  select { background:#0b0f14; color:#d8e1e8; border:1px solid #2a3947; border-radius:4px; padding:4px 7px; font-size:11px; }
  table { width:100%; border-collapse:collapse; font-size:12.5px; }
  th, td { text-align:left; padding:4px 6px; border-bottom:1px solid #1a232c; white-space:nowrap; }
  th { color:#6d8494; font-weight:600; }
  .ok { color:#4ade80; } .bad { color:#f87171; } .warn { color:#facc15; } .muted { color:#5c7080; }
  .pill { padding:1px 7px; border-radius:10px; font-size:11px; font-weight:600; }
  .pill.promoted { background:#123a1f; color:#4ade80; }
  .pill.rejected { background:#3a1212; color:#f87171; }
  #err { color:#f87171; display:none; margin-bottom:12px; }
  .updated { font-size:11px; color:#5c7080; }
  .bigchart-card { display:flex; flex-direction:column; gap:6px; }
  .bigchart-head { display:flex; justify-content:space-between; align-items:baseline; flex-wrap:wrap; gap:8px 20px; }
  .bigchart-title { font-size:12px; color:#8fa3b0; text-transform:uppercase; letter-spacing:.05em; }
  .bigchart-value { font-size:26px; font-weight:700; }
  .bigchart-change { font-size:14px; font-weight:600; }
  .bigchart-row { display:grid; grid-template-columns:1fr 1fr; gap:20px; }
  .bigchart-svg-wrap { position:relative; }
  .bigchart-svg-wrap svg { width:100%; height:auto; display:block; }
  .bigchart-empty { color:#5c7080; font-size:12px; padding:40px 0; text-align:center; }
  .blocked-note { color:#7a8b99; font-size:12px; line-height:1.5; padding:10px 14px;
                  margin-bottom:16px; border:1px solid #1e2a35; border-radius:6px;
                  background:#0d141b; }
  .summary-strip { display:flex; gap:24px; flex-wrap:wrap; background:#11161d; border:1px solid #1e2833; border-radius:8px; padding:16px 20px; margin-bottom:20px; }
  .summary-item { display:flex; flex-direction:column; gap:2px; }
  .summary-label { font-size:11px; color:#8fa3b0; text-transform:uppercase; letter-spacing:.05em; }
  .summary-value { font-size:22px; font-weight:700; }
  .summary-sub { font-size:12px; color:#8fa3b0; }
  #overview { margin-bottom:20px; }
  .overview-grid { display:grid; grid-template-columns:minmax(0, 3fr) minmax(0, 2fr); gap:20px; align-items:start; }
  #overview h2 { font-size:16px; color:inherit; text-transform:none; letter-spacing:0; }
  #overview h3 { font-size:13px; margin:16px 0 4px; }
  #overview p { margin:0 0 8px; }
  #overview p:empty { display:none; }
  #overview th, #overview td { white-space:normal; vertical-align:top; }
  #overview th, #overview small { color:#8fa3b0; }
  #overview small { display:block; font-size:12px; }
  #overview .number { text-align:right; font-variant-numeric:tabular-nums; }
  #overview .amount { white-space:nowrap; font-variant-numeric:tabular-nums; }
  #overview ul { list-style:none; margin:0; padding:0; }
  #overview li { border-bottom:1px solid #1a232c; padding:5px 6px; }
  @media (max-width:760px) {
    body { padding:12px; }
    .overview-grid, .grid, .bigchart-row { grid-template-columns:minmax(0, 1fr); }
    .grid > .card { overflow-x:auto; }
    #overview .card { padding:12px 10px; }
    #overview th, #overview td { padding:4px; }
  }
</style>
</head>
<body>
  <section id="overview" aria-label="Trading overview">
    <p><strong>No real money is involved.</strong> All times below are in Manila.</p>
    <div class="overview-grid">
      <section class="card">
        <h2>Forex, demo money</h2>
        <p id="fx-loop"></p>
        <p id="fx-message">Reading the forex demo records.</p>
        <div id="fx-trades" hidden>
          <h3>Open trades</h3>
          <p id="fx-no-open" hidden>No open trades.</p>
          <table id="fx-open">
            <thead><tr><th>Trade</th><th class="number">Stop / target</th><th class="number">Latest price</th><th class="number">Result (approx.)</th></tr></thead>
            <tbody></tbody>
          </table>
          <h3>Finished trades</h3>
          <p id="fx-total"></p>
          <table id="fx-finished">
            <thead><tr><th>Trade</th><th>Closed</th><th class="number">Result</th></tr></thead>
            <tbody></tbody>
          </table>
        </div>
        <div id="fx-decisions" hidden>
          <h3>Last decision for each pair</h3>
          <ul></ul>
        </div>
      </section>
      <section class="card">
        <h2>Crypto, paper money</h2>
        <p id="crypto-total">Reading the paper book results.</p>
        <h3>Active books</h3>
        <p id="crypto-no-books" hidden>No active paper books yet.</p>
        <table id="crypto-books">
          <thead><tr><th>Book</th><th class="number">Profit or loss</th><th class="number">Open positions</th></tr></thead>
          <tbody></tbody>
        </table>
        <h3>Betting decisions in force</h3>
        <ul id="crypto-decisions"></ul>
      </section>
    </div>
  </section>
  <p><a href="/" style="color:inherit">Back to the simple page</a></p>
  <h1>Andy Trader &mdash; Live Monitor <span class="badge">PAPER &middot; SIMULATED CAPITAL &middot; REAL MARKET</span></h1>
  <div class="sub">Real prices, real predictions, real settlement, simulated cash and positions only &mdash; nothing here ever touches a real exchange account.</div>
  <div id="err"></div>
  <div id="summary"></div>
  <div id="bigcharts"></div>
  <div class="grid">
    <div class="card" style="grid-column:1/-1;">
      <h2>Paper Portfolios (CT-08)</h2>
      <table id="portfolios"><thead><tr><th>Predictor</th><th>Instrument</th><th>Side</th><th>Cash</th><th>Position</th><th>Equity</th><th>Return</th><th>Trades</th><th>Curve</th><th>Risk (CT-10)</th></tr></thead><tbody></tbody></table>
    </div>
    <div class="card" style="grid-column:1/-1;">
      <h2>Probe Books (ungated)</h2>
      <p class="sub" style="margin-bottom:8px;">Trade every <code>llm:agent</code> call automatically, with no skill gate and no approval step. PHP 1,000 per coin, booked separately from the gated books above. Never counted toward the skill gate or any real-money evidence bar. Two books on the same calls: <code>probe</code> at 1x and <code>probe_x10</code> at 10x, so the cost of leverage is visible instead of argued about. Both are paper.</p>
      <p class="updated" id="probe_summaries"></p>
      <table id="probe_portfolios"><thead><tr><th>Predictor</th><th>Leverage</th><th>Instrument</th><th>Side</th><th>Cash</th><th>Position</th><th>Equity</th><th>Return</th><th>Trades</th><th>Curve</th><th>Risk (CT-10)</th></tr></thead><tbody></tbody></table>
    </div>
    <div class="card">
      <h2>Collector Health</h2>
      <table id="health"><thead><tr><th>Instrument</th><th>Interval</th><th>Last Success</th><th>Source Age</th><th>Latest Bar</th><th>Bar Age</th></tr></thead><tbody></tbody></table>
    </div>
    <div class="card">
      <h2>Latest Prices</h2>
      <table id="prices"><thead><tr><th>Instrument</th><th>Interval</th><th>Close</th><th>Open Time</th></tr></thead><tbody></tbody></table>
    </div>
    <div class="card">
      <div class="card-head">
        <h2>Scoreboard (Brier skill vs. base rate)</h2>
        <select id="score-scope" title="Corrected-only is the decision-grade view. Historical preserves the immutable audit record across both settlement rules.">
          <option value="corrected" selected>Corrected settlements only</option>
          <option value="all">All historical outcomes</option>
        </select>
      </div>
      <p class="updated" id="score-quality"></p>
      <p class="updated" id="settle-quality" title="Each call settles on the first price captured at or after its resolve time. Only when no such price can arrive any more does it fall back to the latest earlier one (counted as fallback). Lag is how long after the resolve time the price was captured."></p>
      <table id="scoreboard"><thead><tr><th>Predictor</th><th>N</th><th title="Calls whose forecast windows do not overlap within the same instrument and horizon. Still an upper bound on independent evidence: a 1h and a 4h window on one coin cover the same hours, and coins move together.">Non-overlapping</th><th>Skill</th><th>Hit Rate</th></tr></thead><tbody></tbody></table>
    </div>
    <div class="card">
      <h2>Model Registry (CT-07)</h2>
      <table id="registry"><thead><tr><th>Model</th><th>Trained</th><th>Holdout Skill</th><th>vs Base</th><th>Verdict</th></tr></thead><tbody></tbody></table>
    </div>
    <div class="card" style="grid-column:1/-1;">
      <h2>Recent Predictions</h2>
      <table id="predictions"><thead><tr><th>Predictor</th><th>Instrument</th><th>Horizon</th><th>P(up)</th><th>Created</th><th>Status</th></tr></thead><tbody></tbody></table>
    </div>
  </div>
  <p class="updated" id="updated"></p>
<script>
function fmtAge(s) {
  if (s == null) return "-";
  if (s < 90) return Math.round(s) + "s";
  if (s < 5400) return Math.round(s/60) + "m";
  return (s/3600).toFixed(1) + "h";
}
function fmtTime(iso) {
  if (!iso) return "-";
  return iso.replace("T"," ").slice(0,19) + "Z";
}
function td(v) { const e = document.createElement("td"); e.textContent = v; return e; }
function row(cells) { const r = document.createElement("tr"); cells.forEach(c => r.appendChild(c)); return r; }

function detail(cell, text) {
  const small = document.createElement("small");
  small.textContent = text;
  cell.appendChild(small);
  return cell;
}

const prices = new Intl.NumberFormat("en-US", {maximumFractionDigits: 6});
const results = new Intl.NumberFormat("en-US", {
  minimumFractionDigits: 2, maximumFractionDigits: 2, signDisplay: "exceptZero"
});
function price(value) { return value == null ? "—" : prices.format(value); }
function numberCell(value) {
  const cell = td(value);
  cell.className = "number";
  return cell;
}
function setOverviewRows(id, rows) {
  const table = document.getElementById(id);
  table.hidden = !rows.length;
  table.tBodies[0].replaceChildren(...rows);
}
function decisionItem(title, text, time) {
  const item = document.createElement("li");
  const name = document.createElement("strong");
  name.textContent = title;
  item.append(name, `: ${text}`);
  if (time) detail(item, time);
  return item;
}
function tradeCell(trade) {
  return detail(td(`${trade.pair} · ${trade.side} · ${prices.format(trade.lots)} lots`), trade.strategy);
}

function renderOverview(fx, crypto) {
  document.getElementById("fx-loop").textContent = fx.loop || "";
  document.getElementById("fx-message").textContent = fx.message;
  document.getElementById("fx-trades").hidden = !!fx.message;
  const open = fx.open || [], finished = fx.finished || [], decisions = fx.decisions || [];
  document.getElementById("fx-no-open").hidden = open.length > 0;
  setOverviewRows("fx-open", open.map(t => row([
    detail(tradeCell(t), `Opened ${t.opened}`),
    detail(numberCell(price(t.stop)), price(t.target)),
    detail(numberCell(price(t.price)), t.price_time || "Not stored"),
    numberCell(t.approx_result == null ? "Unavailable" : `${results.format(t.approx_result)} ${t.currency}`),
  ])));
  const total = document.getElementById("fx-total");
  total.textContent = "No finished trades.";
  if (finished.length) {
    const amount = document.createElement("strong");
    amount.className = "amount";
    amount.textContent = results.format(fx.finished_total);
    total.replaceChildren("Total from finished trades: ", amount, " (demo account currency)");
  }
  setOverviewRows("fx-finished", finished.map(t => row([
    tradeCell(t), td(t.closed), numberCell(results.format(t.result)),
  ])));
  const fxDecisions = document.getElementById("fx-decisions");
  fxDecisions.hidden = !decisions.length;
  fxDecisions.querySelector("ul").replaceChildren(...decisions.map(d =>
    decisionItem(d.pair, `${d.action}. ${d.reason}`, d.time)));

  const since = document.getElementById("crypto-total");
  since.textContent = "No zero point has been recorded yet.";
  if (crypto.since_zero != null) {
    const amount = document.createElement("strong");
    amount.className = "amount";
    amount.textContent = crypto.since_zero;
    since.replaceChildren("Since the zero point: ", amount);
    detail(since, `Counting from ${crypto.zero_time}`);
  }
  document.getElementById("crypto-no-books").hidden = crypto.books.length > 0;
  setOverviewRows("crypto-books", crypto.books.map(b => row([
    td(b.name), numberCell(b.profit), numberCell(b.positions),
  ])));
  const cuts = document.getElementById("crypto-decisions");
  cuts.replaceChildren(...crypto.decisions.map(d => decisionItem(d.name, d.decision, d.time)));
  if (!crypto.decisions.length) {
    const item = document.createElement("li");
    item.textContent = "No strategies are stopped.";
    cuts.append(item);
  }
}

function sparkline(values) {
  if (!values || values.length < 2) return document.createTextNode("-");
  const w = 120, h = 28, pad = 2;
  const min = Math.min(...values), max = Math.max(...values);
  const span = (max - min) || 1;
  const step = (w - 2*pad) / (values.length - 1);
  const points = values.map((v, i) => {
    const x = pad + i * step;
    const y = h - pad - ((v - min) / span) * (h - 2*pad);
    return x.toFixed(1) + "," + y.toFixed(1);
  }).join(" ");
  const rising = values[values.length - 1] >= values[0];
  const svgns = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(svgns, "svg");
  svg.setAttribute("width", w); svg.setAttribute("height", h);
  const poly = document.createElementNS(svgns, "polyline");
  poly.setAttribute("points", points);
  poly.setAttribute("fill", "none");
  poly.setAttribute("stroke", rising ? "#4ade80" : "#f87171");
  poly.setAttribute("stroke-width", "1.5");
  svg.appendChild(poly);
  return svg;
}

const SVGNS = "http://www.w3.org/2000/svg";

function bigLineChart(values, opts) {
  // opts: { referenceValue?, valuePrefix?, valueSuffix? }
  const w = 640, h = 200, padL = 8, padR = 8, padT = 12, padB = 12;
  const wrap = document.createElement("div");
  wrap.className = "bigchart-svg-wrap";
  if (!values || values.length < 2) {
    const empty = document.createElement("div");
    empty.className = "bigchart-empty";
    empty.textContent = opts.emptyMessage || "not enough data points yet";
    wrap.appendChild(empty);
    return wrap;
  }
  const ref = opts.referenceValue != null ? opts.referenceValue : values[0];
  const min = Math.min(...values, ref), max = Math.max(...values, ref);
  const span = (max - min) || Math.abs(ref) * 0.01 || 1;
  const x = i => padL + (i / (values.length - 1)) * (w - padL - padR);
  const y = v => padT + (1 - (v - min) / span) * (h - padT - padB);
  const rising = values[values.length - 1] >= ref;
  const color = rising ? "#4ade80" : "#f87171";

  const svg = document.createElementNS(SVGNS, "svg");
  svg.setAttribute("viewBox", `0 0 ${w} ${h}`);
  svg.setAttribute("preserveAspectRatio", "none");

  const gradId = "grad-" + Math.random().toString(36).slice(2);
  const defs = document.createElementNS(SVGNS, "defs");
  const grad = document.createElementNS(SVGNS, "linearGradient");
  grad.setAttribute("id", gradId);
  grad.setAttribute("x1", "0"); grad.setAttribute("y1", "0");
  grad.setAttribute("x2", "0"); grad.setAttribute("y2", "1");
  const stop1 = document.createElementNS(SVGNS, "stop");
  stop1.setAttribute("offset", "0%"); stop1.setAttribute("stop-color", color); stop1.setAttribute("stop-opacity", "0.35");
  const stop2 = document.createElementNS(SVGNS, "stop");
  stop2.setAttribute("offset", "100%"); stop2.setAttribute("stop-color", color); stop2.setAttribute("stop-opacity", "0");
  grad.appendChild(stop1); grad.appendChild(stop2);
  defs.appendChild(grad);
  svg.appendChild(defs);

  // Reference line (starting equity, or the window's opening price).
  const refLine = document.createElementNS(SVGNS, "line");
  refLine.setAttribute("x1", padL); refLine.setAttribute("x2", w - padR);
  refLine.setAttribute("y1", y(ref)); refLine.setAttribute("y2", y(ref));
  refLine.setAttribute("stroke", "#3a4756"); refLine.setAttribute("stroke-dasharray", "4,4");
  svg.appendChild(refLine);

  const linePoints = values.map((v, i) => `${x(i).toFixed(1)},${y(v).toFixed(1)}`).join(" ");
  const areaPoints = `${padL.toFixed(1)},${(h - padB).toFixed(1)} ` + linePoints +
    ` ${x(values.length - 1).toFixed(1)},${(h - padB).toFixed(1)}`;

  const area = document.createElementNS(SVGNS, "polygon");
  area.setAttribute("points", areaPoints);
  area.setAttribute("fill", `url(#${gradId})`);
  svg.appendChild(area);

  const poly = document.createElementNS(SVGNS, "polyline");
  poly.setAttribute("points", linePoints);
  poly.setAttribute("fill", "none");
  poly.setAttribute("stroke", color);
  poly.setAttribute("stroke-width", "2");
  poly.setAttribute("stroke-linejoin", "round");
  svg.appendChild(poly);

  // A dot on the last point makes "where are we right now" unambiguous.
  const dot = document.createElementNS(SVGNS, "circle");
  dot.setAttribute("cx", x(values.length - 1)); dot.setAttribute("cy", y(values[values.length - 1]));
  dot.setAttribute("r", "3.5"); dot.setAttribute("fill", color);
  svg.appendChild(dot);

  const maxLabel = document.createElementNS(SVGNS, "text");
  maxLabel.setAttribute("x", padL); maxLabel.setAttribute("y", padT + 4);
  maxLabel.setAttribute("fill", "#5c7080"); maxLabel.setAttribute("font-size", "10");
  maxLabel.textContent = (opts.valuePrefix || "") + max.toFixed(2) + (opts.valueSuffix || "");
  svg.appendChild(maxLabel);

  const minLabel = document.createElementNS(SVGNS, "text");
  minLabel.setAttribute("x", padL); minLabel.setAttribute("y", h - 2);
  minLabel.setAttribute("fill", "#5c7080"); minLabel.setAttribute("font-size", "10");
  minLabel.textContent = (opts.valuePrefix || "") + min.toFixed(2) + (opts.valueSuffix || "");
  svg.appendChild(minLabel);

  wrap.appendChild(svg);
  return wrap;
}

function bigChartCard(title, values, opts) {
  const card = document.createElement("div");
  card.className = "card bigchart-card";
  const head = document.createElement("div");
  head.className = "bigchart-head";
  const titleEl = document.createElement("div");
  titleEl.className = "bigchart-title";
  titleEl.textContent = title;
  head.appendChild(titleEl);

  if (values && values.length >= 2) {
    const ref = opts.referenceValue != null ? opts.referenceValue : values[0];
    const current = values[values.length - 1];
    const changePct = ref ? ((current / ref - 1) * 100) : 0;
    const valueEl = document.createElement("div");
    valueEl.className = "bigchart-value";
    valueEl.textContent = (opts.valuePrefix || "") + current.toFixed(2) + (opts.valueSuffix || "");
    valueEl.style.color = changePct >= 0 ? "#4ade80" : "#f87171";
    const changeEl = document.createElement("span");
    changeEl.className = "bigchart-change";
    changeEl.style.color = changePct >= 0 ? "#4ade80" : "#f87171";
    changeEl.textContent = (changePct >= 0 ? "+" : "") + changePct.toFixed(2) + "% " + (changePct >= 0 ? "▲" : "▼");
    valueEl.appendChild(document.createTextNode(" "));
    valueEl.appendChild(changeEl);
    head.appendChild(valueEl);
  }
  card.appendChild(head);
  card.appendChild(bigLineChart(values, opts));
  return card;
}

function summaryItem(label, valueText, valueColor, subText) {
  const item = document.createElement("div");
  item.className = "summary-item";
  const lab = document.createElement("div");
  lab.className = "summary-label"; lab.textContent = label;
  const val = document.createElement("div");
  val.className = "summary-value"; val.textContent = valueText;
  if (valueColor) val.style.color = valueColor;
  item.appendChild(lab); item.appendChild(val);
  if (subText) {
    const sub = document.createElement("div");
    sub.className = "summary-sub"; sub.textContent = subText;
    item.appendChild(sub);
  }
  return item;
}

function renderSummary(summary) {
  const container = document.getElementById("summary");
  container.innerHTML = "";
  if (!summary || summary.total_starting_cash === 0) {
    return;  // nothing paper-traded yet -- the per-coin section already explains that
  }
  const strip = document.createElement("div");
  strip.className = "summary-strip";
  const upColor = "#4ade80", downColor = "#f87171";
  const pnlColor = summary.total_return_pct >= 0 ? upColor : downColor;

  strip.appendChild(summaryItem(
    "Total Equity (all coins)",
    "$" + summary.total_equity.toFixed(2),
    pnlColor,
    "started at $" + summary.total_starting_cash.toFixed(2)
  ));
  strip.appendChild(summaryItem(
    "Total Return",
    (summary.total_return_pct >= 0 ? "+" : "") + summary.total_return_pct.toFixed(2) + "%",
    pnlColor,
    (summary.total_equity - summary.total_starting_cash >= 0 ? "+$" : "-$") +
      Math.abs(summary.total_equity - summary.total_starting_cash).toFixed(2)
  ));
  strip.appendChild(summaryItem("Winners / Losers", summary.winners + " / " + summary.losers, null, summary.total_trade_count + " trades total"));
  if (summary.best) {
    strip.appendChild(summaryItem("Best Coin", summary.best[1], upColor, summary.best[0] + " · " + (summary.best[2] >= 0 ? "+" : "") + summary.best[2].toFixed(2) + "%"));
  }
  if (summary.worst) {
    strip.appendChild(summaryItem("Worst Coin", summary.worst[1], downColor, summary.worst[0] + " · " + (summary.worst[2] >= 0 ? "+" : "") + summary.worst[2].toFixed(2) + "%"));
  }
  container.appendChild(strip);
}

function renderBigCharts(portfolios) {
  const container = document.getElementById("bigcharts");
  container.innerHTML = "";

  // A book that has never traded has no equity curve to draw, and rendering a
  // full-height empty panel for each one buried the books that DO have history
  // under a wall of blank boxes. Blocked pairs are still worth knowing about,
  // so they are summarised in one line instead of eight charts.
  // Only a book that has traded on its CURRENT capital basis has an equity
  // curve worth drawing. Lifetime trade count is not the test: after a rebase a
  // book can have 26 historical trades and no curve, because those trades
  // belong to a different starting value.
  const traded = portfolios.filter(p => p.trades_since_basis > 0);
  const idle = portfolios.filter(p => p.trades_since_basis === 0);

  if (idle.length) {
    const note = document.createElement("div");
    note.className = "blocked-note";
    const blocked = idle.filter(p => p.trade_count === 0);
    const rebased = idle.filter(p => p.trade_count > 0);
    const parts = [];
    if (blocked.length) {
      parts.push(
        `${blocked.length} pair${blocked.length === 1 ? " has" : "s have"} never traded ` +
        `— not cleared by the skill gate.`
      );
    }
    if (rebased.length) {
      parts.push(
        `${rebased.length} pair${rebased.length === 1 ? " has" : "s have"} trade history ` +
        `on an earlier capital basis but nothing since being rebased, so there is no ` +
        `curve to draw against today's starting value.`
      );
    }
    note.textContent = "Nothing is currently trading. " + parts.join(" ");
    container.appendChild(note);
  }

  // Price charts render for every instrument regardless of whether anything is
  // trading it. The market is worth watching even when the book is idle, and
  // tying them to the equity loop meant an idle book hid the market entirely.
  const instruments = [];
  portfolios.forEach(p => {
    if (!instruments.some(i => i.instrument === p.instrument)) {
      instruments.push({ instrument: p.instrument, price_series: p.price_series });
    }
  });

  traded.forEach(p => {
    const row = document.createElement("div");
    row.className = "bigchart-row";
    row.style.marginBottom = "20px";
    const equityValues = (p.equity_curve_full || []).map(pt => pt.equity);
    row.appendChild(
      bigChartCard(
        `Equity — ${p.predictor} on ${p.instrument} (PAPER)`,
        equityValues,
        { referenceValue: p.starting_equity, valuePrefix: "$" }
      )
    );
    const priceValues = (p.price_series || []).map(pt => pt.close);
    row.appendChild(
      bigChartCard(`${p.instrument} Price (real market)`, priceValues, { valuePrefix: "$" })
    );
    container.appendChild(row);
  });

  const shown = new Set(traded.map(p => p.instrument));
  const remaining = instruments.filter(i => !shown.has(i.instrument));
  for (let n = 0; n < remaining.length; n += 2) {
    const row = document.createElement("div");
    row.className = "bigchart-row";
    row.style.marginBottom = "20px";
    remaining.slice(n, n + 2).forEach(i => {
      const priceValues = (i.price_series || []).map(pt => pt.close);
      row.appendChild(
        bigChartCard(`${i.instrument} Price (real market)`, priceValues, { valuePrefix: "$" })
      );
    });
    container.appendChild(row);
  }
}

async function refresh() {
  try {
    const res = await fetch("/api/state", {cache: "no-store"});
    if (!res.ok) throw new Error("HTTP " + res.status);
    const s = await res.json();
    document.getElementById("err").style.display = "none";
    renderOverview(s.forex_overview, s.crypto_overview);

    renderSummary(s.portfolio_summary);
    renderBigCharts(s.portfolios);

    const pfBody = document.querySelector("#portfolios tbody");
    pfBody.innerHTML = "";
    s.portfolios.forEach(p => {
      const sideCell = td(p.position_qty > 0 ? "LONG" : p.position_qty < 0 ? "SHORT" : "flat");
      sideCell.className = p.position_qty > 0 ? "ok" : p.position_qty < 0 ? "warn" : "muted";
      const retCell = td(p.return_pct.toFixed(2) + "%");
      retCell.className = p.return_pct > 0 ? "ok" : (p.return_pct < 0 ? "bad" : "muted");
      const curveCell = document.createElement("td");
      curveCell.appendChild(sparkline(p.equity_curve));
      const riskCell = document.createElement("td");
      if (p.risk && p.risk.tripped) {
        const pill = document.createElement("span");
        pill.className = "pill " + (p.risk.severity === "hard" ? "rejected" : "promoted");
        pill.style.background = p.risk.severity === "hard" ? "#3a1212" : "#3a2a12";
        pill.style.color = p.risk.severity === "hard" ? "#f87171" : "#facc15";
        pill.textContent = p.risk.severity === "hard" ? "HARD HALT" : "SOFT TRIPPED";
        pill.title = p.risk.reason || "";
        riskCell.appendChild(pill);
      } else {
        const ok = document.createElement("span");
        ok.className = "muted";
        ok.textContent = "ok";
        riskCell.appendChild(ok);
      }
      pfBody.appendChild(row([
        td(p.predictor), td(p.instrument), sideCell,
        td("$" + p.cash.toFixed(2)), td(p.position_qty.toFixed(6)),
        td("$" + p.equity.toFixed(2)), retCell, td(p.trade_count), curveCell, riskCell,
      ]));
    });
    if (s.portfolios.length === 0) {
      pfBody.appendChild(row([td("no paper trading has run yet -- run: python -m andy_trader.portfolio --predictor <name> --instrument <inst>"), td(""), td(""), td(""), td(""), td(""), td(""), td(""), td(""), td("")]));
    }

    const probeBody = document.querySelector("#probe_portfolios tbody");
    probeBody.innerHTML = "";
    (s.probe_portfolios || []).forEach(p => {
      const sideCell = td(p.position_qty > 0 ? "LONG" : p.position_qty < 0 ? "SHORT" : "flat");
      sideCell.className = p.position_qty > 0 ? "ok" : p.position_qty < 0 ? "warn" : "muted";
      const retCell = td(p.return_pct.toFixed(2) + "%");
      retCell.className = p.return_pct > 0 ? "ok" : (p.return_pct < 0 ? "bad" : "muted");
      const curveCell = document.createElement("td");
      curveCell.appendChild(sparkline(p.equity_curve));
      const riskCell = document.createElement("td");
      if (p.risk && p.risk.tripped) {
        const pill = document.createElement("span");
        pill.className = "pill " + (p.risk.severity === "hard" ? "rejected" : "promoted");
        pill.style.background = p.risk.severity === "hard" ? "#3a1212" : "#3a2a12";
        pill.style.color = p.risk.severity === "hard" ? "#f87171" : "#facc15";
        pill.textContent = p.risk.severity === "hard" ? "HARD HALT" : "SOFT TRIPPED";
        pill.title = p.risk.reason || "";
        riskCell.appendChild(pill);
      } else {
        const ok = document.createElement("span");
        ok.className = "muted";
        ok.textContent = "ok";
        riskCell.appendChild(ok);
      }
      const levCell = td(((p.leverage || 1) === 1 ? "1x" : (p.leverage || 1) + "x"));
      levCell.className = (p.leverage || 1) > 1 ? "warn" : "muted";
      probeBody.appendChild(row([
        td(p.predictor), levCell, td(p.instrument), sideCell,
        td("$" + p.cash.toFixed(2)), td(p.position_qty.toFixed(6)),
        td("$" + p.equity.toFixed(2)), retCell, td(p.trade_count), curveCell, riskCell,
      ]));
    });
    if (!s.probe_portfolios || s.probe_portfolios.length === 0) {
      probeBody.appendChild(row([td("neither probe book has traded yet"), td(""), td(""), td(""), td(""), td(""), td(""), td(""), td(""), td(""), td("")]));
    }

    const probeSummaries = document.querySelector("#probe_summaries");
    probeSummaries.textContent = [
      ["probe (1x)", s.probe_summary],
      ["probe_x10 (10x)", s.probe_x10_summary],
    ].map(([label, sum]) => sum && sum.total_starting_cash
      ? label + ": $" + sum.total_equity.toFixed(2) + " of $" + sum.total_starting_cash.toFixed(2)
        + " (" + sum.total_return_pct.toFixed(2) + "%, " + sum.total_trade_count + " trades)"
      : label + ": no trades yet").join("  ·  ");

    const healthBody = document.querySelector("#health tbody");
    healthBody.innerHTML = "";
    s.collector_health.series.forEach(row_ => {
      const ageCell = td(fmtAge(row_.age_seconds));
      ageCell.className = row_.stale ? "bad" : "ok";
      const dataAgeCell = td(fmtAge(row_.data_age_seconds));
      dataAgeCell.className = row_.data_stale ? "bad" : "ok";
      healthBody.appendChild(row([
        td(row_.instrument), td(row_.interval), td(fmtTime(row_.last_seen_at)), ageCell,
        td(fmtTime(row_.latest_bar_at)), dataAgeCell,
      ]));
    });

    const pricesBody = document.querySelector("#prices tbody");
    pricesBody.innerHTML = "";
    s.latest_prices.forEach(p => {
      pricesBody.appendChild(row([td(p.instrument), td(p.interval), td(p.close), td(fmtTime(p.open_time))]));
    });

    const sbBody = document.querySelector("#scoreboard tbody");
    sbBody.innerHTML = "";
    const scoreScope = document.getElementById("score-scope");
    const correctedOnly = scoreScope.value === "corrected";
    const scores = correctedOnly ? s.scoreboard_corrected : s.scoreboard;
    const exclusions = correctedOnly ? s.score_exclusions_corrected : s.score_exclusions;
    const excluded = Object.values(exclusions || {}).reduce((a, b) => a + b, 0);
    const settlementExcluded = correctedOnly
      ? Object.values(s.settlement_exclusions_corrected || {}).reduce((a, b) => a + b, 0)
      : 0;
    const sq = s.settlement_quality || {};
    const settleLine = document.getElementById("settle-quality");
    if (!sq.settled) {
      settleLine.textContent = "Settlement (24h): nothing settled yet";
      settleLine.className = "updated muted";
    } else {
      const lag = sq.median_lag_minutes == null ? "n/a"
        : "median +" + sq.median_lag_minutes.toFixed(1) + " min, max +" + sq.max_lag_minutes.toFixed(1) + " min after resolve";
      settleLine.textContent = "Settlement (24h): " + sq.settled + " settled, " + lag
        + ", " + sq.fallback + " fallback, " + sq.early + " early"
        + (sq.legacy_notes ? ", " + sq.legacy_notes + " under the old rule" : "");
      settleLine.className = "updated " + ((sq.fallback || sq.early) ? "warn" : "ok");
    }
    const qualityParts = [];
    qualityParts.push(correctedOnly ? "Decision view: corrected at/after-resolution outcomes only" : "Audit view: old and corrected settlement rules mixed");
    if (settlementExcluded) qualityParts.push(settlementExcluded + " old/fallback/invalid outcomes excluded");
    if (excluded) qualityParts.push(excluded + " stale-reference calls excluded");
    document.getElementById("score-quality").textContent = qualityParts.join("; ");
    Object.keys(scores || {}).sort().forEach(name => {
      const r = scores[name];
      if (r.error) { sbBody.appendChild(row([td(name), td("-"), td("-"), td(r.error), td("-")])); return; }
      const skillCell = td(r.degenerate ? "degenerate" : r.brier_skill_score.toFixed(4));
      skillCell.className = r.degenerate ? "muted" : (r.brier_skill_score > 0 ? "ok" : "bad");
      const independentCell = td(r.independent_count == null ? "-" : r.independent_count);
      sbBody.appendChild(row([td(name), td(r.count), independentCell, skillCell, td((r.hit_rate*100).toFixed(1)+"%")]));
    });
    if (!Object.keys(scores || {}).length) {
      sbBody.appendChild(row([td("No scoreable outcomes in this evidence view"), td("-"), td("-"), td("-"), td("-")]));
    }
    scoreScope.onchange = refresh;

    const regBody = document.querySelector("#registry tbody");
    regBody.innerHTML = "";
    s.registry.forEach(m => {
      const verdict = document.createElement("td");
      const pill = document.createElement("span");
      if (m.demoted) {
        pill.className = "pill rejected";
        pill.textContent = "PROMOTED → DEMOTED";
        pill.title = `Live skill ${m.live_skill_at_demotion.toFixed(4)} at demotion (${fmtTime(m.demoted_at)}): ${m.demotion_reason}`;
      } else {
        pill.className = "pill " + (m.promoted ? "promoted" : "rejected");
        pill.textContent = m.promoted ? "PROMOTED" : "REJECTED";
      }
      verdict.appendChild(pill);
      regBody.appendChild(row([
        td(m.model_id), td(fmtTime(m.trained_at)),
        td(m.holdout_brier_skill.toFixed(4)), td(m.base_rate_brier_skill.toFixed(4)),
        verdict,
      ]));
    });
    if (s.registry.length === 0) {
      regBody.appendChild(row([td("no model has been trained yet"), td(""), td(""), td(""), td("")]));
    }

    const predBody = document.querySelector("#predictions tbody");
    predBody.innerHTML = "";
    s.recent_predictions.forEach(p => {
      let status;
      if (p.settled_at) {
        const correct = (p.outcome_up === 1) === (p.probability_up >= 0.5);
        status = document.createElement("span");
        status.textContent = p.outcome_up === 1 ? "settled: UP" : "settled: DOWN";
        status.className = correct ? "ok" : "bad";
      } else {
        status = document.createElement("span");
        status.textContent = "pending";
        status.className = "warn";
      }
      const statusCell = document.createElement("td");
      statusCell.appendChild(status);
      predBody.appendChild(row([
        td(p.predictor), td(p.instrument), td(p.horizon),
        td(p.probability_up.toFixed(3)), td(fmtTime(p.created_at)), statusCell,
      ]));
    });

    document.getElementById("updated").textContent = "updated " + fmtTime(s.generated_at);
  } catch (e) {
    const err = document.getElementById("err");
    err.textContent = "Could not reach the dashboard server: " + e.message;
    err.style.display = "block";
  }
}
async function keepFresh() {
  await refresh();
  setTimeout(keepFresh, 30000);
}
keepFresh();
</script>
</body>
</html>
"""


class _Handler(BaseHTTPRequestHandler):
    database_path: Path = None  # set by run()
    state_lock = threading.Lock()
    state_body: bytes | None = None
    state_time = 0.0

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        pass  # keep stdout quiet; this is a local monitor, not a service

    def _state(self) -> bytes:
        """The page data, rebuilt at most once a minute however many tabs are open."""
        handler = type(self)
        with self.state_lock:
            if handler.state_body is None or time.monotonic() - handler.state_time > STATE_CACHE_SECONDS:
                with closing(_read_only(self.database_path)) as connection:
                    state = build_dashboard_state(connection)
                state["forex_overview"] = _forex_overview(
                    self.database_path.with_name("fx_demo.db"), datetime.now(UTC)
                )
                handler.state_body = json.dumps(_json_safe(state)).encode("utf-8")
                handler.state_time = time.monotonic()
            return handler.state_body

    def _home(self) -> bytes:
        from andy_trader.dashboard_home import home_state

        state = home_state(self.database_path, self.database_path.with_name("fx_demo.db"), datetime.now(UTC))
        return json.dumps(_json_safe(state)).encode("utf-8")

    def _send(self, status: int, content_type: str, body: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        if self.path in ("/", ""):
            self._send(200, "text/html; charset=utf-8", (WEB_FILES / "home.html").read_bytes())
        elif self.path == "/details":
            self._send(200, "text/html; charset=utf-8", _PAGE.encode("utf-8"))
        elif self.path == "/figtree.woff2":
            self._send(200, "font/woff2", (WEB_FILES / "figtree.woff2").read_bytes())
        elif self.path in ("/api/home", "/api/state"):
            try:
                self._send(200, "application/json", self._home() if self.path == "/api/home" else self._state())
            except Exception as exc:  # noqa: BLE001 - surface any failure to the page
                self._send(500, "application/json", json.dumps({"error": str(exc)}).encode("utf-8"))
        else:
            self._send(404, "text/plain; charset=utf-8", b"Not found")


def run(database_path: Path, port: int = DEFAULT_PORT) -> None:
    _Handler.database_path = database_path
    server = ThreadingHTTPServer(("127.0.0.1", port), _Handler)
    print(f"Andy Trader monitor: http://127.0.0.1:{port}  (database: {database_path})")
    print("Local only -- not reachable from the network. Ctrl+C to stop.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


def main(argv: Sequence[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--database", help="Override database path")
    args = parser.parse_args(argv)

    load_env_file(REPO_ROOT / ".env")
    db_path = Path(args.database) if args.database else default_database_path()
    run(db_path, port=args.port)
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
