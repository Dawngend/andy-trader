"""Read-only collector for paper FX and gold data from a logged-in MT5 demo terminal."""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
from contextlib import closing
from datetime import UTC, datetime, timedelta
import json
from math import isfinite
from pathlib import Path
import sqlite3

from andy_trader.instruments import get_instrument
from andy_trader.market_calendar import is_open
from andy_trader.store import (
    Candle,
    connect,
    default_database_path,
    horizon_delta,
    record_observations,
)

_REQUIRED_CONFIG_KEYS = (
    "venue",
    "server_utc_offset_hours",
    "symbol_map",
    "intervals",
    "history_days",
)
_FORBIDDEN_CONFIG_KEYS = ("login", "password", "server")
_ALLOWED_INTERVALS = ("1h", "1d")
_SPEC_FIELDS = (
    "symbol",
    "digits",
    "point",
    "trade_contract_size",
    "volume_min",
    "volume_max",
    "volume_step",
    "trade_tick_size",
    "trade_tick_value",
    "currency_base",
    "currency_profit",
    "currency_margin",
    "swap_mode",
    "swap_long",
    "swap_short",
    "swap_rollover3days",
    "trade_mode",
    "spread",
    "spread_float",
    "margin_initial",
    "margin_maintenance",
    "description",
)


def _mt5():
    """Import MetaTrader5 lazily so tests and non-Windows machines do not require it."""
    import MetaTrader5

    return MetaTrader5


def _as_utc(moment: datetime) -> datetime:
    return moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment.astimezone(UTC)


def _field(row: object, name: str):
    if isinstance(row, Mapping):
        return row.get(name)
    try:
        return row[name]  # type: ignore[index]
    except (TypeError, KeyError, IndexError, ValueError):
        return getattr(row, name, None)


def _opt_float(value: object) -> float | None:
    return None if value is None else float(value)


def validate_config(config: Mapping[str, object]) -> dict[str, object]:
    """Fail closed when any required config key is missing or invalid."""
    if not isinstance(config, Mapping):
        raise ValueError("Config must be a JSON object")
    for key in _FORBIDDEN_CONFIG_KEYS:
        if key in config:
            raise ValueError(f"Credentials are not allowed in config: {key}")
    for key in _REQUIRED_CONFIG_KEYS:
        if key not in config or config[key] is None:
            raise ValueError(f"Missing required config key: {key}")

    venue = config["venue"]
    if not isinstance(venue, str) or not venue.strip():
        raise ValueError("Config key 'venue' must be a non-empty string")

    offset = config["server_utc_offset_hours"]
    if isinstance(offset, bool) or not isinstance(offset, (int, float)) or not isfinite(offset):
        raise ValueError("Config key 'server_utc_offset_hours' must be a finite number")

    symbol_map = config["symbol_map"]
    if not isinstance(symbol_map, Mapping) or not symbol_map:
        raise ValueError("Config key 'symbol_map' must be a non-empty mapping")
    for instrument, symbol in symbol_map.items():
        if not isinstance(instrument, str):
            raise ValueError(f"Invalid instrument name in symbol_map: {instrument!r}")
        try:
            get_instrument(instrument)
        except KeyError as exc:
            raise ValueError(f"Unknown instrument in symbol_map: {instrument!r}") from exc
        if not isinstance(symbol, str) or not symbol.strip():
            raise ValueError(f"Broker symbol for {instrument!r} must be a non-empty string")

    intervals = config["intervals"]
    if isinstance(intervals, (str, bytes)) or not isinstance(intervals, Sequence) or not intervals:
        raise ValueError("Config key 'intervals' must be a non-empty list")
    for interval in intervals:
        if interval not in _ALLOWED_INTERVALS:
            raise ValueError(
                f"Unsupported interval {interval!r}; allowed: {', '.join(_ALLOWED_INTERVALS)}"
            )

    history_days = config["history_days"]
    if isinstance(history_days, bool) or not isinstance(history_days, int) or history_days <= 0:
        raise ValueError("Config key 'history_days' must be a positive integer")

    return {
        "venue": venue.strip(),
        "server_utc_offset_hours": float(offset),
        "symbol_map": {inst: sym.strip() for inst, sym in symbol_map.items()},
        "intervals": list(intervals),
        "history_days": history_days,
    }


def load_config(path: Path) -> dict[str, object]:
    data = json.loads(path.read_text(encoding="utf-8"))
    return validate_config(data)


def to_utc(server_epoch: int | float, offset_hours: float) -> datetime:
    """Convert an MT5 server-time epoch to an aware UTC datetime.

    MT5 encodes broker server local time as Unix epoch seconds. Daylight saving
    shifts (such as EET UTC+2 vs EEST UTC+3) are supplied in config by the
    human rather than computed here.
    """
    return datetime.fromtimestamp(float(server_epoch), UTC) - timedelta(hours=offset_hours)


def check_demo(mt5) -> tuple[object, object]:
    """Verify the running terminal is logged in to a demo account."""
    info = mt5.account_info()
    if info is None:
        raise RuntimeError("MT5 account_info() returned None; only demo accounts are allowed")
    trade_mode = getattr(info, "trade_mode", None)
    if trade_mode != mt5.ACCOUNT_TRADE_MODE_DEMO:
        raise RuntimeError(f"Only demo accounts are allowed (got trade_mode={trade_mode!r})")
    return getattr(info, "login", None), getattr(info, "server", None)


def check_server_offset(
    mt5,
    symbol: str,
    offset_hours: float,
    now: datetime,
    *,
    calendar_id: str = "fx_ny_close",
) -> float | None:
    """Check server_utc_offset_hours against the latest tick while the market is open."""
    now_utc = _as_utc(now)
    if not is_open(calendar_id, now_utc):
        return None
    tick = mt5.symbol_info_tick(symbol)
    tick_time = None if tick is None else _field(tick, "time")
    if tick_time is None or float(tick_time) <= 0:
        return None
    tick_utc = to_utc(tick_time, offset_hours)
    observed_hours = (
        datetime.fromtimestamp(float(tick_time), UTC) - now_utc
    ).total_seconds() / 3600
    observed_offset = round(observed_hours * 2) / 2
    if abs((tick_utc - now_utc).total_seconds()) > 3600:
        raise ValueError(
            f"Configured server_utc_offset_hours ({offset_hours:g}) looks wrong; "
            f"observed offset is {observed_offset:g} hours"
        )
    return observed_offset


def read_spec(mt5, symbol: str) -> dict[str, object] | None:
    """Return raw MT5 symbol specifications with missing attributes as None.

    Values are stored without conversion: swap units depend on swap_mode and
    are interpreted later by a human.
    """
    info = mt5.symbol_info(symbol)
    if info is None:
        return None
    return {field: _field(info, field) for field in _SPEC_FIELDS}


def initialize_spec_table(connection: sqlite3.Connection) -> None:
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS mt5_symbol_specs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            venue TEXT NOT NULL,
            instrument TEXT NOT NULL,
            symbol TEXT NOT NULL,
            captured_at TEXT NOT NULL,
            spec_json TEXT NOT NULL
        )
        """
    )


def record_spec(
    connection: sqlite3.Connection,
    venue: str,
    instrument: str,
    spec: Mapping[str, object],
    now: datetime | str,
) -> bool:
    """Append a symbol spec snapshot only when it differs from the latest stored one."""
    initialize_spec_table(connection)
    spec_json = json.dumps(dict(spec), sort_keys=True)
    latest = connection.execute(
        """
        SELECT spec_json FROM mt5_symbol_specs
        WHERE venue = ? AND instrument = ?
        ORDER BY id DESC
        LIMIT 1
        """,
        (venue, instrument),
    ).fetchone()
    if latest is not None and latest[0] == spec_json:
        return False

    captured_at = _as_utc(now).isoformat() if isinstance(now, datetime) else str(now)
    symbol = "" if spec.get("symbol") is None else str(spec["symbol"])
    connection.execute(
        """
        INSERT INTO mt5_symbol_specs (venue, instrument, symbol, captured_at, spec_json)
        VALUES (?, ?, ?, ?, ?)
        """,
        (venue, instrument, symbol, captured_at, spec_json),
    )
    connection.commit()
    return True


def _bar_is_open(calendar_id: str, interval: str, bar_start: datetime) -> bool:
    if interval == "1d":
        return calendar_id == "24x7" or bar_start.weekday() != 5
    bar_end = bar_start + horizon_delta(interval) - timedelta(microseconds=1)
    return is_open(calendar_id, bar_start) and is_open(calendar_id, bar_end)


def rates_to_candles(
    rates: Sequence[object],
    instrument: str,
    venue: str,
    interval: str,
    offset_hours: float,
    point: float | None,
    calendar_id: str,
) -> tuple[list[Candle], int]:
    """Convert MT5 copy_rates_range rows to store Candles and a closed-bar skip count.

    MT5 historical bar prices are bid-based; ask_close is derived from the bar
    spread in points and ask_open/ask_high/ask_low remain None.
    """
    candles: list[Candle] = []
    skipped_closed = 0
    for row in rates:
        bar_start = to_utc(_field(row, "time"), offset_hours)
        if not _bar_is_open(calendar_id, interval, bar_start):
            skipped_closed += 1
            continue

        bid_open = _opt_float(_field(row, "open"))
        bid_high = _opt_float(_field(row, "high"))
        bid_low = _opt_float(_field(row, "low"))
        bid_close = _opt_float(_field(row, "close"))
        volume = _opt_float(_field(row, "tick_volume"))
        raw_spread = _opt_float(_field(row, "spread"))

        ask_close: float | None = None
        spread_bps: float | None = None
        if bid_close is not None and raw_spread is not None and point is not None:
            ask_close = bid_close + raw_spread * float(point)
            if raw_spread > 0 and (ask_close + bid_close) > 0:
                spread_bps = (ask_close - bid_close) / ((ask_close + bid_close) / 2) * 10_000

        candles.append(
            Candle(
                instrument=instrument,
                venue=venue,
                interval=interval,
                open_time=bar_start.isoformat(),
                open=bid_open,
                high=bid_high,
                low=bid_low,
                close=bid_close,
                volume=volume,
                bid_open=bid_open,
                bid_high=bid_high,
                bid_low=bid_low,
                bid_close=bid_close,
                ask_open=None,
                ask_high=None,
                ask_low=None,
                ask_close=ask_close,
                spread_bps=spread_bps,
            )
        )
    return candles, skipped_closed


def _timeframe(mt5, interval: str):
    if interval == "1h":
        return mt5.TIMEFRAME_H1
    if interval == "1d":
        return mt5.TIMEFRAME_D1
    raise ValueError(f"Unsupported interval {interval!r}; allowed: {', '.join(_ALLOWED_INTERVALS)}")


def collect(
    connection: sqlite3.Connection,
    mt5,
    config: Mapping[str, object],
    now: datetime,
) -> list[dict[str, object]]:
    """Collect specs and bid/ask candles for all configured instruments and intervals.

    MT5 copy_rates_range takes naive datetimes in broker server time, so start
    and end are shifted from UTC by server_utc_offset_hours before stripping tz.
    """
    validated = validate_config(config)
    check_demo(mt5)

    now_utc = _as_utc(now)
    venue = str(validated["venue"])
    offset_hours = float(validated["server_utc_offset_hours"])
    symbol_map = validated["symbol_map"]
    intervals = validated["intervals"]
    history_days = int(validated["history_days"])

    end = (now_utc + timedelta(hours=offset_hours)).replace(tzinfo=None)
    start = end - timedelta(days=history_days)

    summary: list[dict[str, object]] = []
    for instrument_name, symbol in symbol_map.items():  # type: ignore[union-attr]
        calendar_id = get_instrument(instrument_name).calendar_id
        mt5.symbol_select(symbol, True)
        spec = read_spec(mt5, symbol)
        point: float | None = None
        if spec is not None:
            record_spec(connection, venue, instrument_name, spec, now_utc)
            point = _opt_float(spec["point"])

        for interval in intervals:  # type: ignore[union-attr]
            rates = mt5.copy_rates_range(symbol, _timeframe(mt5, interval), start, end)
            if rates is None or len(rates) == 0:
                if is_open(calendar_id, now_utc):
                    reason = f"MT5 {symbol} {interval} returned no rates: {mt5.last_error()}"[:400]
                    degraded = Candle(
                        instrument=instrument_name,
                        venue=venue,
                        interval=interval,
                        open_time=now_utc.isoformat(),
                        open=None,
                        high=None,
                        low=None,
                        close=None,
                        volume=None,
                        degraded=True,
                        degraded_reason=reason,
                    )
                    record_observations(connection, [degraded], observed_at=now_utc.isoformat())
                    summary.append(
                        {
                            "instrument": instrument_name,
                            "interval": interval,
                            "recorded": 0,
                            "skipped_closed": 0,
                            "failed": 1,
                        }
                    )
                else:
                    summary.append(
                        {
                            "instrument": instrument_name,
                            "interval": interval,
                            "recorded": 0,
                            "skipped_closed": 0,
                            "failed": 0,
                        }
                    )
                continue

            candles, skipped_closed = rates_to_candles(
                rates,
                instrument_name,
                venue,
                interval,
                offset_hours,
                point,
                calendar_id,
            )
            _, seen = record_observations(connection, candles, observed_at=now_utc.isoformat())
            summary.append(
                {
                    "instrument": instrument_name,
                    "interval": interval,
                    "recorded": seen,
                    "skipped_closed": skipped_closed,
                    "failed": 0,
                }
            )
    return summary


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--db", type=Path)
    parser.add_argument("--now", metavar="ISO")
    args = parser.parse_args(argv)

    if args.now is not None:
        try:
            now = _as_utc(datetime.fromisoformat(args.now))
        except ValueError:
            print(f"Invalid --now ISO timestamp: {args.now!r}")
            return 1
    else:
        now = datetime.now(UTC)

    try:
        config = load_config(args.config)
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        print(f"Invalid config: {exc}")
        return 1

    try:
        mt5 = _mt5()
    except ImportError:
        print("MetaTrader5 package is not installed; install it with: pip install MetaTrader5")
        return 1

    if not mt5.initialize():
        print(f"MT5 initialize failed: {mt5.last_error()}")
        return 1

    try:
        try:
            account_login, server = check_demo(mt5)
        except RuntimeError as exc:
            print(str(exc))
            return 1

        symbol_map = config["symbol_map"]
        first_instrument, first_symbol = next(iter(symbol_map.items()))  # type: ignore[union-attr]
        first_calendar = get_instrument(first_instrument).calendar_id
        mt5.symbol_select(first_symbol, True)
        try:
            observed_offset = check_server_offset(
                mt5,
                first_symbol,
                float(config["server_utc_offset_hours"]),  # type: ignore[arg-type]
                now,
                calendar_id=first_calendar,
            )
        except ValueError as exc:
            print(str(exc))
            return 1

        print(f"mt5 demo account {account_login} on {server}")
        if observed_offset is None:
            print(f"server offset check skipped for {first_symbol} (market closed or tick missing)")
        else:
            configured_offset = float(config["server_utc_offset_hours"])  # type: ignore[arg-type]
            print(
                f"server offset ok: configured {configured_offset:g}h, "
                f"observed {observed_offset:g}h"
            )

        with closing(connect(args.db or default_database_path())) as connection:
            summary = collect(connection, mt5, config, now)

        venue = config["venue"]
        for row in summary:
            print(
                f"{venue} {row['instrument']} {row['interval']}: "
                f"{row['recorded']} recorded, "
                f"{row['skipped_closed']} skipped closed, "
                f"{row['failed']} failed"
            )
    finally:
        mt5.shutdown()

    return 0 if any(row["failed"] == 0 for row in summary) else 1


if __name__ == "__main__":
    raise SystemExit(main())
