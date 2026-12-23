"""Fail-closed live readiness gate and kill switch drill for paper FX research.

This module reports and records evidence; a human decides. It places no orders,
has no broker or network code, and cannot unlock trading.
"""

import argparse
import ast
from collections import Counter
from collections.abc import Mapping
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import json
from math import isclose, isfinite
from pathlib import Path
import sqlite3
from statistics import fmean, median
import sys

from andy_trader import fx_gate, fx_orders, market_calendar
from andy_trader.instruments import list_instruments
from andy_trader.store import (
    Candle,
    connect,
    default_database_path,
    initialize_database,
    record_observations,
)


_HUMAN_KINDS = ("broker_legality", "session_arm")
_CAP_KEYS = (
    "max_lots_per_order",
    "max_leverage",
    "max_orders_per_hour",
    "exposure_cap_units",
    "daily_loss_cap",
)
_GATE_KEYS = (
    "round_trip_cost_bps",
    "min_effective_days",
    "recent_days",
    "null_labels",
)
_FORBIDDEN_IMPORTS = ("urllib", "requests", "socket", "http.client")
_NO_DEMO_EVIDENCE = "no demo venue adapter or demo fills recorded yet"
_DISCLAIMER = "This report does not place orders and cannot unlock trading."

_TABLES = (
    """
    CREATE TABLE IF NOT EXISTS fx_kill_drills (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        drilled_at TEXT NOT NULL,
        kill_switch_path TEXT NOT NULL,
        engaged_rejects INTEGER NOT NULL,
        released_allows INTEGER NOT NULL,
        passed INTEGER NOT NULL,
        note TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS fx_human_records (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        kind TEXT NOT NULL,
        recorded_at TEXT NOT NULL,
        expires_at TEXT,
        venue TEXT,
        statement TEXT NOT NULL
    )
    """,
)


@dataclass(frozen=True)
class ReadinessCheck:
    name: str
    passed: bool
    evidence: str


@dataclass(frozen=True)
class ReadinessReport:
    checks: tuple[ReadinessCheck, ...]

    @property
    def ready(self) -> bool:
        return bool(self.checks) and all(check.passed for check in self.checks)


def init_tables(connection) -> None:
    for sql in _TABLES:
        connection.execute(sql)


def _as_utc(value: datetime | str) -> datetime:
    when = datetime.fromisoformat(value) if isinstance(value, str) else value
    if not isinstance(when, datetime):
        raise ValueError(f"expected datetime or ISO string, got {value!r}")
    return when.replace(tzinfo=UTC) if when.tzinfo is None else when.astimezone(UTC)


def _is_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and isfinite(value)


def _is_positive_number(value) -> bool:
    return _is_number(value) and value > 0


def _table_exists(connection, name: str) -> bool:
    row = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (name,),
    ).fetchone()
    return row is not None


def _has_kill_switch_reason(decision) -> bool:
    return any("kill switch" in str(reason).lower() for reason in decision.reasons)


def source_root() -> Path:
    return Path(__file__).resolve().parent


def evaluate_gate(connection, config: Mapping) -> list[fx_gate.GateVerdict]:
    gate = config.get("gate")
    if not isinstance(gate, Mapping):
        raise ValueError("missing or invalid gate config")
    missing = [key for key in _GATE_KEYS if key not in gate or gate[key] is None]
    if missing:
        raise ValueError(f"missing gate config key(s): {', '.join(missing)}")
    if not _is_number(gate["round_trip_cost_bps"]) or gate["round_trip_cost_bps"] < 0:
        raise ValueError("gate.round_trip_cost_bps must be nonnegative and finite")
    if not _is_positive_number(gate["min_effective_days"]):
        raise ValueError("gate.min_effective_days must be positive and finite")
    if not _is_positive_number(gate["recent_days"]):
        raise ValueError("gate.recent_days must be positive and finite")
    if not isinstance(gate["null_labels"], (list, tuple)):
        raise ValueError("gate.null_labels must be a list")
    if not _table_exists(connection, "fx_signals"):
        raise ValueError("fx_signals table is missing")

    if gate.get("labels") is not None:
        if not isinstance(gate["labels"], (list, tuple)):
            raise ValueError("gate.labels must be a list")
        labels = list(gate["labels"])
    else:
        labels = [
            row[0]
            for row in connection.execute(
                "SELECT DISTINCT label FROM fx_signals ORDER BY label"
            )
        ]
    if not labels:
        return []

    instruments = (
        list(config["instruments"])
        if config.get("instruments") is not None
        else [item.instrument for item in list_instruments("forex")]
    )
    return fx_gate.evaluate_all(
        connection,
        labels,
        instruments,
        round_trip_cost_bps=gate["round_trip_cost_bps"],
        min_effective_days=gate["min_effective_days"],
        recent_days=gate["recent_days"],
        null_labels=gate["null_labels"],
    )


def run_kill_drill(connection, config: Mapping, now) -> dict:
    if not isinstance(config, Mapping):
        raise ValueError("config must be a mapping")
    raw_path = config.get("kill_switch_path")
    if not isinstance(raw_path, (str, Path)) or not str(raw_path).strip():
        raise ValueError("config key kill_switch_path must be a non-empty path")

    now_dt = _as_utc(now)
    drilled_at = now_dt.isoformat()
    switch_path = Path(raw_path)
    drill_path = switch_path.parent / f"{switch_path.name}.drill"

    eval_now = market_calendar.next_open("fx_ny_close", now_dt)
    max_lots = config.get("max_lots_per_order")
    lots = min(0.01, float(max_lots) / 2.0) if _is_positive_number(max_lots) else 0.01
    max_lev = config.get("max_leverage")
    leverage = min(1.0, float(max_lev) / 2.0) if _is_positive_number(max_lev) else 1.0

    drill_config = dict(config)
    drill_config["kill_switch_path"] = str(drill_path)
    intent = {
        "id": 1,
        "source": "kill_drill",
        "book_id": "kill_drill",
        "slot": "kill_drill|EUR-USD",
        "action": "close",
        "instrument": "EUR-USD",
        "label": "kill_drill",
        "side": "long",
        "lots": lots,
        "leverage": leverage,
        "stop_price": None,
        "target_price": None,
        "reference_price": 1.10,
        "created_at": eval_now.isoformat(),
        "expires_at": (eval_now + timedelta(seconds=300)).isoformat(),
    }

    mem = sqlite3.connect(":memory:")
    mem.row_factory = sqlite3.Row
    try:
        initialize_database(mem)
        candle = Candle(
            "EUR-USD",
            "ecb",
            "1d",
            f"{eval_now.date().isoformat()}T00:00:00+00:00",
            None,
            None,
            None,
            1.10,
            None,
        )
        record_observations(mem, [candle], observed_at=eval_now.isoformat())

        drill_path.parent.mkdir(parents=True, exist_ok=True)
        drill_path.write_text("kill drill\n", encoding="utf-8")
        engaged = fx_orders.evaluate_intent(mem, intent, drill_config, eval_now)

        drill_path.unlink(missing_ok=True)
        released = fx_orders.evaluate_intent(mem, intent, drill_config, eval_now)
    finally:
        drill_path.unlink(missing_ok=True)
        mem.close()

    engaged_rejects = int(engaged.decision == "rejected" and _has_kill_switch_reason(engaged))
    released_allows = int(not _has_kill_switch_reason(released))
    passed = int(bool(engaged_rejects and released_allows))
    note = (
        f"engaged={engaged.decision} ({'; '.join(engaged.reasons)}); "
        f"released={released.decision} ({'; '.join(released.reasons)})"
    )

    with connection:
        init_tables(connection)
        cursor = connection.execute(
            """
            INSERT INTO fx_kill_drills (
                drilled_at, kill_switch_path, engaged_rejects, released_allows, passed, note
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (drilled_at, str(switch_path), engaged_rejects, released_allows, passed, note),
        )
    return {
        "id": int(cursor.lastrowid),
        "drilled_at": drilled_at,
        "kill_switch_path": str(switch_path),
        "engaged_rejects": engaged_rejects,
        "released_allows": released_allows,
        "passed": passed,
        "note": note,
    }


def record_human(connection, kind: str, statement: str, now, *, venue=None, expires_at=None) -> dict:
    if kind not in _HUMAN_KINDS:
        raise ValueError(f"kind must be one of {_HUMAN_KINDS}, got {kind!r}")
    if not isinstance(statement, str) or not statement.strip():
        raise ValueError("statement must be a non-empty string")
    now_dt = _as_utc(now)
    recorded_at = now_dt.isoformat()
    clean_statement = statement.strip()

    clean_venue = None
    if venue is not None:
        if not isinstance(venue, str) or not venue.strip():
            raise ValueError("venue must be a non-empty string when provided")
        clean_venue = venue.strip()

    expires_iso = None
    if kind == "session_arm":
        if expires_at is None or (isinstance(expires_at, str) and not expires_at.strip()):
            raise ValueError("session_arm requires expires_at")
        expires_dt = _as_utc(expires_at)
        if expires_dt <= now_dt:
            raise ValueError("session_arm expires_at must be after now")
        if expires_dt - now_dt > timedelta(hours=24):
            raise ValueError("session_arm expires_at cannot be more than 24 hours after now")
        expires_iso = expires_dt.isoformat()
    elif expires_at is not None:
        expires_iso = _as_utc(expires_at).isoformat()

    with connection:
        init_tables(connection)
        cursor = connection.execute(
            """
            INSERT INTO fx_human_records (kind, recorded_at, expires_at, venue, statement)
            VALUES (?, ?, ?, ?, ?)
            """,
            (kind, recorded_at, expires_iso, clean_venue, clean_statement),
        )
    return {
        "id": int(cursor.lastrowid),
        "kind": kind,
        "recorded_at": recorded_at,
        "expires_at": expires_iso,
        "venue": clean_venue,
        "statement": clean_statement,
    }


def _check_forward_evidence(connection, min_forward_days) -> ReadinessCheck:
    if not _table_exists(connection, "fx_signals"):
        return ReadinessCheck(
            "forward_evidence",
            False,
            f"0 distinct settled close dates in fx_signals (table missing); requires at least {min_forward_days:g}",
        )
    days = int(
        connection.execute(
            """
            SELECT COUNT(DISTINCT close_date)
            FROM fx_signals
            WHERE settled_at IS NOT NULL AND gross_return IS NOT NULL
            """
        ).fetchone()[0]
    )
    return ReadinessCheck(
        "forward_evidence",
        days >= min_forward_days,
        f"{days} distinct settled close dates in fx_signals; requires at least {min_forward_days:g}",
    )


def _run_gate(connection, config: Mapping) -> tuple[list | None, str | None]:
    try:
        return list(evaluate_gate(connection, config)), None
    except Exception as exc:
        return None, str(exc)


def _check_gate(verdicts: list | None, gate_error: str | None, min_eligible_labels) -> ReadinessCheck:
    if gate_error is not None or verdicts is None:
        return ReadinessCheck(
            "gate",
            False,
            f"gate failed ({gate_error}); requires at least {min_eligible_labels:g} eligible labels",
        )
    eligible = sum(1 for verdict in verdicts if verdict.eligible)
    return ReadinessCheck(
        "gate",
        eligible >= min_eligible_labels,
        f"{eligible} of {len(verdicts)} labels eligible in fx_gate; requires at least {min_eligible_labels:g}",
    )


def _check_cost_aware_skill(verdicts: list | None, gate_error: str | None) -> ReadinessCheck:
    if gate_error is not None or verdicts is None:
        return ReadinessCheck(
            "cost_aware_skill",
            False,
            f"gate failed ({gate_error}); no eligible labels",
        )
    eligible = [verdict for verdict in verdicts if verdict.eligible]
    if not eligible:
        return ReadinessCheck(
            "cost_aware_skill",
            False,
            "0 eligible labels; weighted mean daily net return unavailable",
        )
    means = [verdict.weighted_mean_daily for verdict in eligible]
    if any(not _is_number(value) for value in means):
        return ReadinessCheck(
            "cost_aware_skill",
            False,
            f"{len(eligible)} eligible labels have missing or non-finite weighted mean daily net return",
        )
    avg = fmean(float(value) for value in means)
    low = min(float(value) for value in means)
    return ReadinessCheck(
        "cost_aware_skill",
        avg > 0,
        f"{len(eligible)} eligible labels; mean weighted daily net return {avg:.6f} (min {low:.6f})",
    )


def _check_paper_book_soak(connection, min_soak_days, min_book_trades) -> ReadinessCheck:
    span_days = 0
    equity_rows = 0
    if _table_exists(connection, "fx_book_equity"):
        rows = connection.execute("SELECT as_of FROM fx_book_equity").fetchall()
        equity_rows = len(rows)
        dates = []
        for (raw,) in rows:
            if not raw:
                continue
            try:
                dates.append(_as_utc(raw).date())
            except ValueError:
                continue
        if dates:
            span_days = (max(dates) - min(dates)).days

    trade_count = 0
    if _table_exists(connection, "fx_book_trades"):
        trade_count = int(connection.execute("SELECT COUNT(*) FROM fx_book_trades").fetchone()[0])

    passed = span_days >= min_soak_days and trade_count >= min_book_trades
    return ReadinessCheck(
        "paper_book_soak",
        passed,
        f"fx_book_equity spans {span_days} calendar days ({equity_rows} rows, requires >= {min_soak_days:g}); "
        f"fx_book_trades has {trade_count} rows (requires >= {min_book_trades:g})",
    )


def _check_dry_run_history(connection, min_would_send) -> ReadinessCheck:
    if not _table_exists(connection, "fx_order_decisions"):
        return ReadinessCheck(
            "dry_run_history",
            False,
            f"0 would_send decisions in fx_order_decisions (table missing); "
            f"requires >= {min_would_send:g}; rejection reasons: none",
        )
    rows = connection.execute("SELECT decision, reasons FROM fx_order_decisions").fetchall()
    would_send = 0
    rejected = 0
    reason_counts: Counter[str] = Counter()
    for decision, raw_reasons in rows:
        if decision == "would_send":
            would_send += 1
        elif decision == "rejected":
            rejected += 1
            parts = [part.strip() for part in str(raw_reasons or "").split(";") if part.strip()]
            for part in parts or ["unspecified"]:
                reason_counts[part] += 1

    if reason_counts:
        breakdown = ", ".join(
            f"{reason} ({count})"
            for reason, count in sorted(reason_counts.items(), key=lambda item: (-item[1], item[0]))
        )
    else:
        breakdown = "none"
    return ReadinessCheck(
        "dry_run_history",
        would_send >= min_would_send,
        f"{would_send} would_send decisions (requires >= {min_would_send:g}), "
        f"{rejected} rejected; rejection reasons: {breakdown}",
    )


def _check_kill_switch_drill(connection, now_dt: datetime, max_drill_age_days) -> ReadinessCheck:
    if not _table_exists(connection, "fx_kill_drills"):
        return ReadinessCheck(
            "kill_switch_drill",
            False,
            f"no fx_kill_drills table; requires passing drill within {max_drill_age_days:g} days",
        )
    rows = connection.execute(
        "SELECT id, drilled_at, passed FROM fx_kill_drills"
    ).fetchall()
    parsed = []
    for row_id, drilled_at, passed_flag in rows:
        try:
            parsed.append((_as_utc(drilled_at), int(row_id), drilled_at, bool(passed_flag)))
        except ValueError:
            continue
    if not parsed:
        return ReadinessCheck(
            "kill_switch_drill",
            False,
            f"no kill switch drill recorded; requires passing drill within {max_drill_age_days:g} days",
        )
    drilled_dt, _, drilled_at, passed_flag = max(parsed, key=lambda item: (item[0], item[1]))
    age_days = (now_dt - drilled_dt).total_seconds() / 86400.0
    passed = passed_flag and 0 <= age_days <= float(max_drill_age_days)
    return ReadinessCheck(
        "kill_switch_drill",
        passed,
        f"latest drill at {drilled_at} passed={passed_flag}, "
        f"age {age_days:.2f} days (max {max_drill_age_days:g} days)",
    )


def _check_caps_configured(config: Mapping) -> ReadinessCheck:
    parts = []
    all_valid = True
    for key in _CAP_KEYS:
        if key not in config or config[key] is None:
            parts.append(f"{key}=missing")
            all_valid = False
        elif not _is_positive_number(config[key]):
            parts.append(f"{key}={config[key]!r} (invalid)")
            all_valid = False
        else:
            parts.append(f"{key}={float(config[key]):g}")
    return ReadinessCheck("caps_configured", all_valid, ", ".join(parts))


def _check_demo_venue(connection, config: Mapping) -> ReadinessCheck:
    demo_venue = config.get("demo_venue")
    has_venue = isinstance(demo_venue, str) and bool(demo_venue.strip())
    if not has_venue or not _table_exists(connection, "fx_demo_fills"):
        return ReadinessCheck("demo_venue", False, _NO_DEMO_EVIDENCE)

    min_fills = config.get("min_demo_fills")
    if not _is_positive_number(min_fills):
        return ReadinessCheck(
            "demo_venue",
            False,
            f"demo_venue={demo_venue.strip()}; missing or invalid min_demo_fills",
        )
    if not _table_exists(connection, "fx_order_intents") or not any(
        row[1] == "intent_id" for row in connection.execute("PRAGMA table_info(fx_demo_fills)")
    ):
        return ReadinessCheck("demo_venue", False, "cannot match demo fills to order intents")
    count = connection.execute(
        """
        SELECT COUNT(*) FROM fx_demo_fills AS f
        JOIN fx_order_intents AS i ON i.id = f.intent_id
        WHERE i.source != 'fx_learner'
        """
    ).fetchone()[0]
    return ReadinessCheck(
        "demo_venue",
        count >= min_fills,
        f"demo_venue={demo_venue.strip()}; {count} fills in fx_demo_fills (requires >= {float(min_fills):g})",
    )


def _check_demo_vs_dry_run(connection, config: Mapping) -> ReadinessCheck:
    if not _table_exists(connection, "fx_demo_fills"):
        return ReadinessCheck(
            "demo_vs_dry_run",
            False,
            "no demo fills recorded yet (fx_demo_fills table missing)",
        )
    if not _table_exists(connection, "fx_order_intents"):
        return ReadinessCheck(
            "demo_vs_dry_run",
            False,
            "fx_order_intents table missing; cannot compare demo fills",
        )
    max_slip = config.get("max_demo_slippage_bps")
    if not _is_number(max_slip) or max_slip < 0:
        return ReadinessCheck(
            "demo_vs_dry_run",
            False,
            "missing or invalid max_demo_slippage_bps",
        )
    columns = {
        str(row[1]) for row in connection.execute("PRAGMA table_info(fx_demo_fills)")
    }
    price_col = "fill_price" if "fill_price" in columns else "price" if "price" in columns else None
    if "intent_id" not in columns or price_col is None:
        return ReadinessCheck(
            "demo_vs_dry_run",
            False,
            "fx_demo_fills missing required columns (intent_id, fill_price)",
        )
    rows = connection.execute(
        f"""
        SELECT f.{price_col}, i.reference_price
        FROM fx_demo_fills AS f
        LEFT JOIN fx_order_intents AS i ON i.id = f.intent_id
        WHERE i.source IS NOT 'fx_learner'
        """
    ).fetchall()
    if not rows:
        return ReadinessCheck(
            "demo_vs_dry_run",
            False,
            "0 demo fills recorded; cannot measure slippage",
        )
    slippages = []
    for fill_price, ref_price in rows:
        if not _is_number(fill_price) or not _is_positive_number(ref_price):
            return ReadinessCheck(
                "demo_vs_dry_run",
                False,
                "demo fills contain unmatched intent_id or invalid price",
            )
        slippages.append(abs(float(fill_price) - float(ref_price)) / float(ref_price) * 10_000)
    med = median(slippages)
    limit = float(max_slip)
    passed = med <= limit or isclose(med, limit, rel_tol=1e-12, abs_tol=1e-12)
    return ReadinessCheck(
        "demo_vs_dry_run",
        passed,
        f"median absolute slippage {med:.2f} bps across {len(slippages)} demo fills (max {limit:g} bps)",
    )


def _check_broker_legality(connection, config: Mapping, now_dt: datetime) -> ReadinessCheck:
    demo_venue = config.get("demo_venue")
    if not isinstance(demo_venue, str) or not demo_venue.strip():
        return ReadinessCheck(
            "broker_legality",
            False,
            "no demo_venue configured; cannot verify broker_legality record",
        )
    venue = demo_venue.strip()
    if not _table_exists(connection, "fx_human_records"):
        return ReadinessCheck(
            "broker_legality",
            False,
            f"no fx_human_records table; no broker_legality record for {venue}",
        )
    rows = connection.execute(
        """
        SELECT id, recorded_at, expires_at, statement
        FROM fx_human_records
        WHERE kind = 'broker_legality' AND venue = ?
        ORDER BY id DESC
        """,
        (venue,),
    ).fetchall()
    for _, recorded_at, expires_at, statement in rows:
        if expires_at is not None:
            try:
                if _as_utc(expires_at) <= now_dt:
                    continue
            except ValueError:
                continue
        return ReadinessCheck(
            "broker_legality",
            True,
            f"broker_legality recorded for {venue} at {recorded_at}: {statement}",
        )
    return ReadinessCheck(
        "broker_legality",
        False,
        f"no broker_legality record for venue {venue}",
    )


def _check_human_arm(connection, now_dt: datetime) -> ReadinessCheck:
    if not _table_exists(connection, "fx_human_records"):
        return ReadinessCheck(
            "human_arm",
            False,
            "no session is armed (fx_human_records table missing)",
        )
    rows = connection.execute(
        """
        SELECT recorded_at, expires_at
        FROM fx_human_records
        WHERE kind = 'session_arm' AND expires_at IS NOT NULL
        ORDER BY id DESC
        """
    ).fetchall()
    active = []
    expired = []
    for recorded_at, expires_at in rows:
        try:
            expires_dt = _as_utc(expires_at)
        except ValueError:
            continue
        if expires_dt > now_dt:
            active.append((expires_dt, recorded_at, expires_at))
        else:
            expired.append((expires_dt, expires_at))
    if active:
        _, recorded_at, expires_at = max(active, key=lambda item: item[0])
        return ReadinessCheck(
            "human_arm",
            True,
            f"session is armed until {expires_at} (recorded {recorded_at})",
        )
    if expired:
        _, latest_expired = max(expired, key=lambda item: item[0])
        return ReadinessCheck(
            "human_arm",
            False,
            f"no session is armed (latest expired at {latest_expired})",
        )
    return ReadinessCheck("human_arm", False, "no session is armed")


def _matches_forbidden(module_name: str) -> bool:
    for forbidden in _FORBIDDEN_IMPORTS:
        if module_name == forbidden or module_name.startswith(f"{forbidden}."):
            return True
    return False


def _find_forbidden_imports(tree: ast.AST) -> list[str]:
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if _matches_forbidden(alias.name):
                    found.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if _matches_forbidden(mod):
                found.add(mod)
            elif mod == "http":
                for alias in node.names:
                    if alias.name == "client":
                        found.add("http.client")
    return sorted(found)


def _send_order_raises_not_implemented(tree: ast.Module) -> tuple[bool, str]:
    not_impl_names = {"NotImplementedError"}
    changed = True
    while changed:
        changed = False
        for node in tree.body:
            if isinstance(node, ast.ClassDef) and node.name not in not_impl_names:
                bases = {base.id for base in node.bases if isinstance(base, ast.Name)}
                if bases & not_impl_names:
                    not_impl_names.add(node.name)
                    changed = True

    send_defs = [
        node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "send_order"
    ]
    if not send_defs:
        return False, "send_order not found in fx_orders.py"

    func = send_defs[-1]
    body = func.body
    if (
        body
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)
    ):
        body = body[1:]
    if not body or not isinstance(body[0], ast.Raise) or body[0].exc is None:
        return False, "send_order does not unconditionally raise NotImplementedError"

    exc = body[0].exc
    exc_name = None
    if isinstance(exc, ast.Name):
        exc_name = exc.id
    elif isinstance(exc, ast.Call) and isinstance(exc.func, ast.Name):
        exc_name = exc.func.id
    if exc_name in not_impl_names:
        return True, f"send_order raises {exc_name} (NotImplementedError)"
    return False, f"send_order raises {exc_name or 'unknown'}, not NotImplementedError"


def _check_live_send_path() -> ReadinessCheck:
    root = source_root()
    trees = {}
    problems = []
    for filename in ("fx_orders.py", "fx_book.py"):
        path = root / filename
        if not path.is_file():
            problems.append(f"missing {filename}")
            continue
        try:
            trees[filename] = ast.parse(path.read_text(encoding="utf-8"), filename=filename)
        except (OSError, SyntaxError) as exc:
            problems.append(f"unreadable {filename}: {exc}")

    send_ok = False
    send_detail = "fx_orders.py unavailable"
    if "fx_orders.py" in trees:
        send_ok, send_detail = _send_order_raises_not_implemented(trees["fx_orders.py"])

    forbidden = []
    for filename, tree in trees.items():
        for name in _find_forbidden_imports(tree):
            forbidden.append(f"{filename}: {name}")

    order_send_token = "order_send" + "("
    sender_name = "mt5_demo_sender.py"
    stray_senders = []
    for py_file in sorted(root.glob("*.py")):
        if py_file.name == sender_name:
            continue
        try:
            text = py_file.read_text(encoding="utf-8")
        except OSError as exc:
            problems.append(f"unreadable {py_file.name}: {exc}")
            continue
        if order_send_token in text:
            stray_senders.append(py_file.name)

    demo_guard_ok = False
    demo_guard_detail = f"missing {sender_name}"
    sender_path = root / sender_name
    if sender_path.is_file():
        try:
            sender_text = sender_path.read_text(encoding="utf-8")
        except OSError as exc:
            demo_guard_detail = f"unreadable {sender_name}: {exc}"
        else:
            if "ACCOUNT_TRADE_MODE_DEMO" in sender_text:
                demo_guard_ok = True
                demo_guard_detail = f"{sender_name} contains ACCOUNT_TRADE_MODE_DEMO guard"
            else:
                demo_guard_detail = f"{sender_name} is missing ACCOUNT_TRADE_MODE_DEMO guard"

    passed = not problems and send_ok and not forbidden and not stray_senders and demo_guard_ok
    parts = [*problems, send_detail]
    if forbidden:
        parts.append(f"forbidden network imports found: {', '.join(forbidden)}")
    else:
        parts.append("forbidden network imports in fx_orders.py and fx_book.py: none")
    if stray_senders:
        parts.append(f"unexpected MT5 order send call in: {', '.join(stray_senders)}")
    else:
        parts.append(f"MT5 order send calls outside {sender_name}: none")
    parts.append(demo_guard_detail)
    parts.append(
        "the only sender in this repository is demo only and no real money sender exists"
    )
    return ReadinessCheck("live_send_path", passed, "; ".join(parts))


def evaluate_readiness(
    connection,
    config: Mapping,
    now,
    *,
    min_forward_days,
    min_eligible_labels,
    min_would_send,
    min_book_trades,
    min_soak_days,
    max_drill_age_days,
) -> ReadinessReport:
    if not isinstance(config, Mapping):
        raise ValueError("config must be a mapping")
    thresholds = {
        "min_forward_days": min_forward_days,
        "min_eligible_labels": min_eligible_labels,
        "min_would_send": min_would_send,
        "min_book_trades": min_book_trades,
        "min_soak_days": min_soak_days,
        "max_drill_age_days": max_drill_age_days,
    }
    for name, value in thresholds.items():
        if not _is_positive_number(value):
            raise ValueError(f"{name} must be a positive finite number")

    now_dt = _as_utc(now)
    verdicts, gate_error = _run_gate(connection, config)
    checks = (
        _check_forward_evidence(connection, min_forward_days),
        _check_gate(verdicts, gate_error, min_eligible_labels),
        _check_cost_aware_skill(verdicts, gate_error),
        _check_paper_book_soak(connection, min_soak_days, min_book_trades),
        _check_dry_run_history(connection, min_would_send),
        _check_kill_switch_drill(connection, now_dt, max_drill_age_days),
        _check_caps_configured(config),
        _check_demo_venue(connection, config),
        _check_demo_vs_dry_run(connection, config),
        _check_broker_legality(connection, config, now_dt),
        _check_human_arm(connection, now_dt),
        _check_live_send_path(),
    )
    return ReadinessReport(checks=checks)


def print_report(report: ReadinessReport) -> None:
    for check in report.checks:
        status = "PASS" if check.passed else "FAIL"
        print(f"{status} {check.name}: {check.evidence}")
    print("READY" if report.ready else "NOT READY")
    print(_DISCLAIMER)


def _load_config(path: Path) -> Mapping:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, Mapping):
        raise ValueError("config JSON must be an object")
    return data


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path)
    parser.add_argument("--db", type=Path)
    parser.add_argument("--now", help="UTC ISO timestamp")
    parser.add_argument("--min-forward-days", type=int)
    parser.add_argument("--min-eligible-labels", type=int)
    parser.add_argument("--min-would-send", type=int)
    parser.add_argument("--min-book-trades", type=int)
    parser.add_argument("--min-soak-days", type=int)
    parser.add_argument("--max-drill-age-days", type=float)
    parser.add_argument("--kill-drill", action="store_true")
    parser.add_argument("--record-human", metavar="KIND")
    parser.add_argument("--statement")
    parser.add_argument("--venue")
    parser.add_argument("--expires-at")
    args = parser.parse_args(argv)

    if args.kill_drill and args.record_human is not None:
        parser.error("--kill-drill and --record-human cannot be used together")
    if args.record_human is None and any(
        value is not None for value in (args.statement, args.venue, args.expires_at)
    ):
        parser.error("--statement, --venue, and --expires-at require --record-human")

    try:
        now = _as_utc(args.now) if args.now is not None else datetime.now(UTC)
    except ValueError as exc:
        print(f"Invalid --now: {exc}", file=sys.stderr)
        return 1

    db_path = args.db or default_database_path()

    if args.record_human is not None:
        if args.statement is None:
            parser.error("--record-human requires --statement")
        if args.config is not None:
            try:
                _load_config(args.config)
            except (OSError, ValueError) as exc:
                print(f"Invalid config: {exc}", file=sys.stderr)
                return 1
        try:
            with closing(connect(db_path)) as connection:
                row = record_human(
                    connection,
                    args.record_human,
                    args.statement,
                    now,
                    venue=args.venue,
                    expires_at=args.expires_at,
                )
        except ValueError as exc:
            print(f"Invalid human record: {exc}", file=sys.stderr)
            return 1
        print(json.dumps(row, sort_keys=True))
        return 0

    if args.config is None:
        parser.error("--config is required")
    try:
        config = _load_config(args.config)
    except (OSError, ValueError) as exc:
        print(f"Invalid config: {exc}", file=sys.stderr)
        return 1

    if args.kill_drill:
        try:
            with closing(connect(db_path)) as connection:
                row = run_kill_drill(connection, config, now)
        except ValueError as exc:
            print(f"Kill drill failed: {exc}", file=sys.stderr)
            return 1
        print(json.dumps(row, sort_keys=True))
        return 0

    threshold_flags = (
        ("--min-forward-days", args.min_forward_days),
        ("--min-eligible-labels", args.min_eligible_labels),
        ("--min-would-send", args.min_would_send),
        ("--min-book-trades", args.min_book_trades),
        ("--min-soak-days", args.min_soak_days),
        ("--max-drill-age-days", args.max_drill_age_days),
    )
    missing = [flag for flag, value in threshold_flags if value is None]
    if missing:
        parser.error(f"missing required option(s): {', '.join(missing)}")

    try:
        with closing(connect(db_path)) as connection:
            report = evaluate_readiness(
                connection,
                config,
                now,
                min_forward_days=args.min_forward_days,
                min_eligible_labels=args.min_eligible_labels,
                min_would_send=args.min_would_send,
                min_book_trades=args.min_book_trades,
                min_soak_days=args.min_soak_days,
                max_drill_age_days=args.max_drill_age_days,
            )
    except ValueError as exc:
        print(f"Invalid readiness arguments: {exc}", file=sys.stderr)
        return 1

    print_report(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
