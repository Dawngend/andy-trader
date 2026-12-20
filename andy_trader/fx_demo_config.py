"""Build the merged MT5 demo config and initialize the execution database."""

from __future__ import annotations

import argparse
from contextlib import closing
import json
from math import isfinite
from pathlib import Path
import sqlite3
from statistics import median
import sys

from andy_trader import (
    fx_book,
    fx_orders,
    fx_strategies,
    mt5_collector,
    mt5_demo_sender,
    registry,
)
from andy_trader.instruments import get_instrument
from andy_trader.store import connect


_MIN_SPREAD_ROWS = 200
_SWAP_MODE_POINTS = 1
_OBSERVATION_COLUMNS = (
    "content_hash, instrument, venue, interval, open_time, open, high, low, close, "
    "volume, degraded, degraded_reason, first_seen_at, last_seen_at, times_seen, "
    "bid_open, bid_high, bid_low, bid_close, ask_open, ask_high, ask_low, ask_close, spread_bps"
)


def _is_finite_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and isfinite(value)


def _table_exists(connection: sqlite3.Connection, name: str, schema: str = "main") -> bool:
    row = connection.execute(
        f"SELECT 1 FROM {schema}.sqlite_master WHERE type = 'table' AND name = ?",
        (name,),
    ).fetchone()
    return row is not None


def _book_id(prefix: str, leverage: float) -> str:
    value = float(leverage)
    suffix = str(int(value)) if value.is_integer() else f"{value:g}"
    return f"{prefix}{suffix}"


def _read_symbol_map(mt5_config_path: Path) -> dict[str, str]:
    data = json.loads(Path(mt5_config_path).read_text(encoding="utf-8"))
    if not isinstance(data, dict) or "symbol_map" not in data:
        raise ValueError(f"missing symbol_map in {mt5_config_path}")
    symbol_map = data["symbol_map"]
    if not isinstance(symbol_map, dict) or not symbol_map:
        raise ValueError(f"symbol_map in {mt5_config_path} must be a non-empty mapping")
    cleaned: dict[str, str] = {}
    for instrument, symbol in symbol_map.items():
        if not isinstance(instrument, str) or not instrument.strip():
            raise ValueError(f"invalid instrument in symbol_map: {instrument!r}")
        if not isinstance(symbol, str) or not symbol.strip():
            raise ValueError(f"invalid broker symbol for {instrument!r}")
        cleaned[instrument.strip()] = symbol.strip()
    return cleaned


def measured_half_spread_bps(
    connection: sqlite3.Connection,
    instrument: str,
    venue: str,
) -> float | None:
    """Return half the median 1h spread_bps when at least 200 positive rows exist."""
    if not _table_exists(connection, "crypto_observations"):
        return None
    rows = connection.execute(
        """
        SELECT spread_bps
        FROM crypto_observations
        WHERE instrument = ? AND venue = ? AND interval = '1h'
          AND degraded = 0 AND spread_bps IS NOT NULL AND spread_bps > 0
        """,
        (instrument, venue),
    ).fetchall()
    spreads = [float(row[0]) for row in rows if _is_finite_number(row[0]) and float(row[0]) > 0]
    if len(spreads) < _MIN_SPREAD_ROWS:
        return None
    return median(spreads) / 2.0


def _latest_daily_close(connection: sqlite3.Connection, venue: str, instrument: str) -> float | None:
    if not _table_exists(connection, "crypto_observations"):
        return None
    row = connection.execute(
        """
        SELECT close
        FROM crypto_observations
        WHERE instrument = ? AND venue = ? AND interval = '1d'
          AND degraded = 0 AND close IS NOT NULL
        ORDER BY open_time DESC, last_seen_at DESC
        LIMIT 1
        """,
        (instrument, venue),
    ).fetchone()
    if row is None or not _is_finite_number(row[0]) or float(row[0]) <= 0:
        return None
    return float(row[0])


def _swap_bps_with_reason(
    connection: sqlite3.Connection,
    venue: str,
    instrument: str,
) -> tuple[dict[str, float] | None, str | None]:
    if not _table_exists(connection, "mt5_symbol_specs"):
        return None, "missing mt5_symbol_specs table"
    row = connection.execute(
        """
        SELECT spec_json
        FROM mt5_symbol_specs
        WHERE venue = ? AND instrument = ?
        ORDER BY id DESC
        LIMIT 1
        """,
        (venue, instrument),
    ).fetchone()
    if row is None:
        return None, f"missing mt5_symbol_specs for {venue}"

    spec = json.loads(row[0])
    swap_mode = spec.get("swap_mode")
    if isinstance(swap_mode, bool) or swap_mode != _SWAP_MODE_POINTS:
        return None, f"unsupported swap_mode={swap_mode!r} (only swap_mode=1 is supported)"

    point = spec.get("point")
    swap_long = spec.get("swap_long")
    swap_short = spec.get("swap_short")
    if not (_is_finite_number(point) and float(point) > 0):
        return None, f"invalid point in spec for swap_mode={swap_mode}"
    if not (_is_finite_number(swap_long) and _is_finite_number(swap_short)):
        return None, f"missing swap_long or swap_short in spec for swap_mode={swap_mode}"

    last_close = _latest_daily_close(connection, venue, instrument)
    if last_close is None:
        return None, f"missing 1d close for {venue}"

    point_val = float(point)
    long_bps = -float(swap_long) * point_val / last_close * 10_000.0
    short_bps = -float(swap_short) * point_val / last_close * 10_000.0
    return {
        "long": 0.0 if long_bps == 0.0 else long_bps,
        "short": 0.0 if short_bps == 0.0 else short_bps,
    }, None


def swap_bps_per_day(
    connection: sqlite3.Connection,
    venue: str,
    instrument: str,
) -> dict[str, float] | None:
    """Convert latest MT5 points swap spec to daily cost in bps.

    Only ``swap_mode == 1`` (SYMBOL_SWAP_MODE_POINTS, swap in points) is
    converted. For each side (long, short), daily cost in bps is:
    ``-swap * point / last_close * 10000``.
    MT5 reports negative swap values when the account pays and positive values
    when the account receives a credit, so negating makes a cost positive and a
    credit negative, matching ``fx_book``.
    """
    rates, _ = _swap_bps_with_reason(connection, venue, instrument)
    return rates


def quote_rate(instrument: str, account_currency: str) -> float | str | None:
    """Return 1.0 when quote equals account currency, 'inverse_close' when base does, else None."""
    try:
        info = get_instrument(instrument)
    except KeyError:
        return None
    if info.quote_currency == account_currency:
        return 1.0
    if info.base_currency == account_currency:
        return "inverse_close"
    return None


def build_config(connection: sqlite3.Connection, args) -> dict[str, object]:
    """Build the merged paper/demo config from stored MT5 observations, specs, and args."""
    symbol_map = _read_symbol_map(args.mt5_config)
    venue = str(args.venue)
    account_currency = str(args.account_currency)

    half_spreads: dict[str, float] = {}
    swaps: dict[str, dict[str, float]] = {}
    quote_rates: dict[str, float | str] = {}
    excluded: dict[str, str] = {}

    for instrument in symbol_map:
        reasons: list[str] = []
        half = measured_half_spread_bps(connection, instrument, venue)
        if half is None:
            reasons.append(f"fewer than {_MIN_SPREAD_ROWS} 1h spread_bps rows")
        swap, swap_reason = _swap_bps_with_reason(connection, venue, instrument)
        if swap is None and swap_reason is not None:
            reasons.append(swap_reason)
        q_rate = quote_rate(instrument, account_currency)
        if q_rate is None:
            reasons.append(f"cross currency cannot convert to {account_currency}")

        if reasons:
            excluded[instrument] = "; ".join(reasons)
        else:
            assert half is not None and swap is not None and q_rate is not None
            half_spreads[instrument] = half
            swaps[instrument] = swap
            quote_rates[instrument] = q_rate

    null_labels = [label for label, _ in fx_strategies.expand("seeded_random")]
    return {
        "venue": venue,
        "symbol_map": symbol_map,
        "instruments": list(half_spreads),
        "account_currency": account_currency,
        "starting_equity": float(args.starting_equity),
        "stop_out_fraction": float(args.stop_out_fraction),
        "assumed_half_spread_bps": half_spreads,
        "swap_bps_per_day": swaps,
        "quote_to_account_rate": quote_rates,
        "excluded": excluded,
        "books": [
            {
                "id": _book_id("flat_x", args.flat_leverage),
                "mode": "flat",
                "leverage": float(args.flat_leverage),
                "margin_budget_per_slot": float(args.flat_margin_budget),
            },
            {
                "id": _book_id("shared_x", args.shared_leverage),
                "mode": "shared",
                "leverage": float(args.shared_leverage),
                "risk_fraction": float(args.shared_risk_fraction),
                "stop_vol_multiple": float(args.stop_vol_multiple),
                "target_vol_multiple": float(args.target_vol_multiple),
            },
        ],
        "blackout_minutes_before": float(args.blackout_before),
        "blackout_minutes_after": float(args.blackout_after),
        "blackout_min_impact": str(args.blackout_min_impact),
        "exposure_cap_units": float(args.exposure_cap_units),
        "kill_switch_path": str(args.kill_switch_path),
        "max_lots_per_order": float(args.max_lots_per_order),
        "max_leverage": float(args.max_leverage),
        "max_orders_per_hour": int(args.max_orders_per_hour),
        "max_price_drift_bps": float(args.max_price_drift_bps),
        "expiry_seconds": float(args.expiry_seconds),
        "magic": int(args.magic),
        "deviation_points": int(args.deviation_points),
        "daily_loss_cap": float(args.daily_loss_cap),
        "reconcile_after_seconds": float(args.reconcile_after_seconds),
        "gate": {
            "round_trip_cost_bps": float(args.gate_cost_bps),
            "min_effective_days": float(args.gate_min_effective_days),
            "recent_days": float(args.gate_recent_days),
            "null_labels": null_labels,
        },
        "lifecycle": {
            "min_settled": int(args.lifecycle_min_settled),
            "alpha": float(args.lifecycle_alpha),
            "recent_n": int(args.lifecycle_recent_n),
        },
    }


def _validate_merged_config(config: dict[str, object]) -> None:
    fx_book.validate_config(config, require_gate=True)
    fx_orders.validate_config(config)
    mt5_demo_sender.validate_config(config)


def _init_chain_tables(connection: sqlite3.Connection) -> None:
    registry.initialize_registry(connection)
    registry.initialize_demotions(connection)
    mt5_collector.initialize_spec_table(connection)
    fx_book.init_tables(connection)
    fx_orders.init_tables(connection)
    mt5_demo_sender.init_tables(connection)


def init_execution_database(
    source_path: Path,
    target_path: Path,
    venue: str,
    *,
    force: bool = False,
) -> dict[str, int]:
    """Initialize a separate execution DB and copy only one venue's observations and specs."""
    source = Path(source_path)
    target = Path(target_path)
    if not source.exists():
        raise FileNotFoundError(f"source database does not exist: {source}")
    if source.resolve() == target.resolve():
        raise ValueError(f"target database path must differ from source path: {target}")
    if target.exists():
        if not force:
            raise FileExistsError(f"target database already exists: {target}")
        target.unlink()

    with closing(connect(target)) as connection:
        _init_chain_tables(connection)
        connection.commit()

        connection.execute("ATTACH DATABASE ? AS src", (str(source),))
        try:
            if _table_exists(connection, "crypto_observations", schema="src"):
                connection.execute(
                    f"""
                    INSERT OR IGNORE INTO main.crypto_observations ({_OBSERVATION_COLUMNS})
                    SELECT {_OBSERVATION_COLUMNS}
                    FROM src.crypto_observations
                    WHERE venue = ?
                    """,
                    (venue,),
                )
            if _table_exists(connection, "mt5_symbol_specs", schema="src"):
                connection.execute(
                    """
                    INSERT OR IGNORE INTO main.mt5_symbol_specs (
                        id, venue, instrument, symbol, captured_at, spec_json
                    )
                    SELECT id, venue, instrument, symbol, captured_at, spec_json
                    FROM src.mt5_symbol_specs
                    WHERE venue = ?
                    """,
                    (venue,),
                )
            connection.commit()
        finally:
            connection.execute("DETACH DATABASE src")

        rows = connection.execute(
            """
            SELECT interval, COUNT(*)
            FROM main.crypto_observations
            WHERE venue = ?
            GROUP BY interval
            ORDER BY interval
            """,
            (venue,),
        ).fetchall()
        counts = {str(interval): int(count) for interval, count in rows}
        spec_count = connection.execute(
            "SELECT COUNT(*) FROM main.mt5_symbol_specs WHERE venue = ?",
            (venue,),
        ).fetchone()[0]

    if counts:
        summary = ", ".join(f"{interval}={count}" for interval, count in counts.items())
        print(f"Copied observations for {venue}: {summary} (specs={spec_count})")
    else:
        print(f"Copied observations for {venue}: none (specs={spec_count})")
    return counts


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-db", type=Path, required=True)
    parser.add_argument("--mt5-config", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--venue", required=True)
    parser.add_argument("--init-db", type=Path)
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--account-currency", required=True)
    parser.add_argument("--starting-equity", type=float, required=True)
    parser.add_argument("--stop-out-fraction", type=float, required=True)
    parser.add_argument("--max-lots-per-order", type=float, required=True)
    parser.add_argument("--max-leverage", type=float, required=True)
    parser.add_argument("--max-orders-per-hour", type=int, required=True)
    parser.add_argument("--exposure-cap-units", type=float, required=True)
    parser.add_argument("--max-price-drift-bps", type=float, required=True)
    parser.add_argument("--expiry-seconds", type=float, required=True)
    parser.add_argument("--daily-loss-cap", type=float, required=True)
    parser.add_argument("--blackout-before", type=float, required=True)
    parser.add_argument("--blackout-after", type=float, required=True)
    parser.add_argument("--blackout-min-impact", required=True)
    parser.add_argument("--magic", type=int, required=True)
    parser.add_argument("--deviation-points", type=int, required=True)
    parser.add_argument("--reconcile-after-seconds", type=float, required=True)
    parser.add_argument("--kill-switch-path", required=True)
    parser.add_argument("--gate-cost-bps", type=float, required=True)
    parser.add_argument("--gate-min-effective-days", type=float, required=True)
    parser.add_argument("--gate-recent-days", type=float, required=True)
    parser.add_argument("--flat-margin-budget", type=float, required=True)
    parser.add_argument("--flat-leverage", type=float, required=True)
    parser.add_argument("--shared-leverage", type=float, required=True)
    parser.add_argument("--shared-risk-fraction", type=float, required=True)
    parser.add_argument("--stop-vol-multiple", type=float, required=True)
    parser.add_argument("--target-vol-multiple", type=float, required=True)
    parser.add_argument("--lifecycle-min-settled", type=int, required=True)
    parser.add_argument("--lifecycle-alpha", type=float, required=True)
    parser.add_argument("--lifecycle-recent-n", type=int, required=True)
    return parser


def main(argv=None) -> int:
    args = _build_parser().parse_args(argv)
    source_path = Path(args.source_db)
    if not source_path.exists():
        print(f"Source database does not exist: {source_path}", file=sys.stderr)
        return 1

    try:
        uri = source_path.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as connection:
            config = build_config(connection, args)
        _validate_merged_config(config)
    except (OSError, ValueError, KeyError) as exc:
        print(f"Invalid config: {exc}", file=sys.stderr)
        return 1

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")

    included = sorted(config["assumed_half_spread_bps"])
    print(f"Included ({len(included)}): {', '.join(included) if included else 'none'}")
    excluded = config["excluded"]
    if excluded:
        for instrument, reason in sorted(excluded.items()):
            print(f"Excluded {instrument}: {reason}")
    else:
        print("Excluded: none")

    if args.init_db is not None:
        try:
            init_execution_database(source_path, args.init_db, args.venue, force=args.force)
        except (OSError, ValueError) as exc:
            print(f"Database init failed: {exc}", file=sys.stderr)
            return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
