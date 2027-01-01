"""Read-only collector for paper FX and gold data from a logged-in MT5 demo terminal."""

from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping, Sequence
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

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
    "server_timezone",
    "server_timezone_shift_hours",
    "symbol_map",
    "intervals",
    "history_days",
)
_ALLOWED_INTERVALS = ("1h", "1d")
_CONNECT_TIMEOUT_SECONDS = 60
_RATE_RETRIES_PER_PAIR = 3
_RATE_RETRIES_PER_RUN = 75
_SPEC_FIELDS = (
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


class TerminalUnavailable(RuntimeError):
    """MT5 is closed or not connected."""


class ServerOffsetMismatch(ValueError):
    """The latest tick disagrees with the configured broker clock."""


def _mt5():
    """Import MetaTrader5 lazily so tests and non-Windows machines do not require it."""
    import MetaTrader5

    return MetaTrader5


def _terminal_running() -> bool:
    if sys.platform != "win32":
        return False
    try:
        processes = subprocess.run(
            ["tasklist.exe", "/FI", "IMAGENAME eq terminal64.exe", "/FO", "CSV", "/NH"],
            capture_output=True,
            check=True,
            timeout=5,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise TerminalUnavailable(f"Could not check whether MT5 is running: {exc}") from exc
    return any(line.lower().startswith(b'"terminal64.exe",') for line in processes.stdout.splitlines())


@contextmanager
def ready_terminal(mt5):
    """Attach to an already-running MT5 terminal and wait for its broker connection."""
    if not _terminal_running():
        raise TerminalUnavailable("MT5 is closed")

    deadline = time.monotonic() + _CONNECT_TIMEOUT_SECONDS
    try:
        if not mt5.initialize(timeout=_CONNECT_TIMEOUT_SECONDS * 1000):
            raise TerminalUnavailable(f"MT5 initialize failed: {mt5.last_error()}")
        while True:
            terminal = mt5.terminal_info()
            if terminal is not None and terminal.connected:
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TerminalUnavailable(f"MT5 did not connect within {_CONNECT_TIMEOUT_SECONDS} seconds")
            time.sleep(min(1, remaining))
        yield
    finally:
        mt5.shutdown()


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
    for key in _REQUIRED_CONFIG_KEYS:
        if key not in config or config[key] is None:
            raise ValueError(f"Missing required config key: {key}")

    venue = config["venue"]
    if not isinstance(venue, str) or not venue.strip():
        raise ValueError("Config key 'venue' must be a non-empty string")

    zone_name = config["server_timezone"]
    if not isinstance(zone_name, str) or not zone_name.strip():
        raise ValueError("Config key 'server_timezone' must name an IANA time zone")
    try:
        ZoneInfo(zone_name)
    except (ValueError, ZoneInfoNotFoundError) as exc:
        raise ValueError(f"Invalid server_timezone: {zone_name!r}") from exc

    shift = config["server_timezone_shift_hours"]
    if isinstance(shift, bool) or not isinstance(shift, (int, float)) or not -24 < shift < 24:
        raise ValueError("Config key 'server_timezone_shift_hours' must be a number between -24 and 24")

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
        "server_timezone": zone_name,
        "server_timezone_shift_hours": shift,
        "symbol_map": {inst: sym.strip() for inst, sym in symbol_map.items()},
        "intervals": list(intervals),
        "history_days": history_days,
    }


def load_config(path: Path) -> dict[str, object]:
    data = json.loads(path.read_text(encoding="utf-8"))
    return validate_config(data)


def to_utc(server_epoch: int | float, offset_hours: float) -> datetime:
    """Convert a server-time epoch using a known offset."""
    return datetime.fromtimestamp(float(server_epoch), UTC) - timedelta(hours=offset_hours)


def _server_clock(config: Mapping[str, object]) -> tuple[ZoneInfo, timedelta]:
    return (
        ZoneInfo(str(config["server_timezone"])),
        timedelta(hours=float(config["server_timezone_shift_hours"])),  # type: ignore[arg-type]
    )


def _utc_to_server_time(moment: datetime, clock: tuple[ZoneInfo, timedelta]) -> datetime:
    zone, shift = clock
    return moment.astimezone(zone).replace(tzinfo=UTC) + shift


def _server_time_to_utc(moment: datetime, clock: tuple[ZoneInfo, timedelta]) -> datetime | None:
    zone, shift = clock
    local = (moment - shift).replace(tzinfo=zone, fold=0)
    # MT5 has no fold marker. The repeated and missing hours are outside the FX session.
    if local.utcoffset() != local.replace(fold=1).utcoffset():
        return None
    return local.astimezone(UTC)


def server_offset_hours(config: Mapping[str, object], now: datetime) -> float:
    now_utc = _as_utc(now)
    return (_utc_to_server_time(now_utc, _server_clock(config)) - now_utc) / timedelta(hours=1)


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
    calendar_id: str,
) -> float | None:
    """Check the expected broker offset against the latest tick while the market is open."""
    now_utc = _as_utc(now)
    if not is_open(calendar_id, now_utc):
        return None
    tick = mt5.symbol_info_tick(symbol)
    tick_time = None if tick is None else _field(tick, "time")
    if tick_time is None or float(tick_time) <= 0:
        return None
    observed_hours = (
        datetime.fromtimestamp(float(tick_time), UTC) - now_utc
    ).total_seconds() / 3600
    observed_offset = round(observed_hours * 2) / 2
    if abs(observed_hours - observed_offset) > 5 / 60:
        return None  # an old tick, not a wrong clock: broker offsets are whole or half hours
    if observed_offset != offset_hours:
        raise ServerOffsetMismatch(
            f"Check server_timezone and server_timezone_shift_hours: configured {offset_hours:g}h, "
            f"observed {observed_offset:g}h"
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
    spec: dict[str, object] = {"symbol": _field(info, "name") or symbol}
    for field in _SPEC_FIELDS:
        spec[field] = _field(info, field)
    return spec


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
    raw_symbol = spec.get("symbol")
    if not isinstance(raw_symbol, str) or not raw_symbol.strip():
        raise ValueError("Missing required 'symbol' in spec")
    symbol = raw_symbol.strip()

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
    connection.execute(
        """
        INSERT INTO mt5_symbol_specs (venue, instrument, symbol, captured_at, spec_json)
        VALUES (?, ?, ?, ?, ?)
        """,
        (venue, instrument, symbol, captured_at, spec_json),
    )
    connection.commit()
    return True


def _bar_is_open(
    calendar_id: str,
    interval: str,
    bar_start: datetime,
    server_start: datetime,
) -> bool:
    if interval == "1d":
        return bar_start.weekday() != 5 and server_start.weekday() != 5
    bar_end = bar_start + horizon_delta(interval) - timedelta(microseconds=1)
    return is_open(calendar_id, bar_start) and is_open(calendar_id, bar_end)


def rates_to_candles(
    rates: Sequence[object],
    instrument: str,
    venue: str,
    interval: str,
    clock: tuple[ZoneInfo, timedelta],
    point: float | None,
    calendar_id: str,
    *,
    now_utc: datetime,
) -> tuple[list[Candle], int]:
    """Convert finished MT5 bars to Candles and count skips due to market closure.

    MT5 historical bar prices are bid-based; ask_close is derived from the bar
    spread in points and ask_open/ask_high/ask_low remain None.
    """
    latest_start = now_utc - horizon_delta(interval)
    candles: list[Candle] = []
    skipped_closed = 0
    for row in rates:
        server_start = datetime.fromtimestamp(float(_field(row, "time")), UTC)
        bar_start = _server_time_to_utc(server_start, clock)
        if bar_start is None:
            skipped_closed += 1
            continue
        if bar_start > latest_start:
            continue
        if not _bar_is_open(calendar_id, interval, bar_start, server_start):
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


def _prepare_symbol(
    connection: sqlite3.Connection,
    mt5,
    venue: str,
    instrument_name: str,
    symbol: str,
    now_utc: datetime,
) -> tuple[str, float | None]:
    calendar_id = get_instrument(instrument_name).calendar_id
    mt5.symbol_select(symbol, True)
    spec = read_spec(mt5, symbol)
    point: float | None = None
    if spec is not None:
        record_spec(connection, venue, instrument_name, spec, now_utc)
        point = _opt_float(spec["point"])
    return calendar_id, point


def _record_degraded_candle(
    connection: sqlite3.Connection,
    mt5,
    venue: str,
    instrument_name: str,
    symbol: str,
    interval: str,
    open_time: datetime,
    observed_at: datetime,
    label: str = "",
) -> None:
    prefix = f"MT5 {symbol} {interval}" + (f" ({label})" if label else "")
    reason = f"{prefix} returned no rates: {mt5.last_error()}"[:400]
    degraded = Candle(
        instrument=instrument_name,
        venue=venue,
        interval=interval,
        open_time=open_time.isoformat(),
        open=None,
        high=None,
        low=None,
        close=None,
        volume=None,
        degraded=True,
        degraded_reason=reason,
    )
    record_observations(connection, [degraded], observed_at=observed_at.isoformat())


def year_chunks(start_year: int, end_dt: datetime) -> list[tuple[datetime, datetime]]:
    """Return broker wall-time calendar-year chunks tagged UTC for MT5."""
    end = end_dt.replace(tzinfo=UTC)
    if start_year > end.year:
        raise ValueError(f"start_year ({start_year}) must not be after {end.year}")
    chunks: list[tuple[datetime, datetime]] = []
    for year in range(start_year, end.year + 1):
        chunk_start = datetime(year, 1, 1, tzinfo=UTC)
        chunk_end = end if year == end.year else datetime(year, 12, 31, 23, 59, 59, tzinfo=UTC)
        chunks.append((chunk_start, chunk_end))
    return chunks


def collect(
    connection: sqlite3.Connection,
    mt5,
    config: Mapping[str, object],
    now: datetime,
    *,
    sleeper: Callable[[float], None] | None = None,
) -> list[dict[str, object]]:
    """Collect specs and bid/ask candles for all configured instruments and intervals.

    MT5 interprets naive datetimes as PC local time. Pass broker server wall
    time tagged UTC so MT5 encodes those clock values without shifting them.
    """
    now_utc = _as_utc(now)
    venue = str(config["venue"])
    clock = _server_clock(config)
    symbol_map = config["symbol_map"]
    intervals = config["intervals"]
    history_days = int(config["history_days"])  # type: ignore[arg-type]
    timeframes = {"1h": mt5.TIMEFRAME_H1, "1d": mt5.TIMEFRAME_D1}

    end = _utc_to_server_time(now_utc, clock)
    start = _utc_to_server_time(now_utc - timedelta(days=history_days), clock)

    if sleeper is None:
        sleeper = time.sleep
    retries_left = _RATE_RETRIES_PER_RUN
    summary: list[dict[str, object]] = []
    for instrument_name, symbol in symbol_map.items():  # type: ignore[union-attr]
        calendar_id, point = _prepare_symbol(
            connection, mt5, venue, instrument_name, symbol, now_utc
        )

        for interval in intervals:  # type: ignore[union-attr]
            recorded = 0
            skipped_closed = 0
            failed = 0
            rates = mt5.copy_rates_range(symbol, timeframes[interval], start, end)
            missing = rates is None or len(rates) == 0
            if missing and is_open(calendar_id, now_utc):
                for _ in range(min(_RATE_RETRIES_PER_PAIR, retries_left)):
                    sleeper(1)
                    retries_left -= 1
                    rates = mt5.copy_rates_range(symbol, timeframes[interval], start, end)
                    missing = rates is None or len(rates) == 0
                    if not missing:
                        break
                if missing:
                    _record_degraded_candle(
                        connection,
                        mt5,
                        venue,
                        instrument_name,
                        symbol,
                        interval,
                        now_utc,
                        now_utc,
                    )
                    failed = 1
            if not missing:
                candles, skipped_closed = rates_to_candles(
                    rates,
                    instrument_name,
                    venue,
                    interval,
                    clock,
                    point,
                    calendar_id,
                    now_utc=now_utc,
                )
                _, recorded = record_observations(connection, candles, observed_at=now_utc.isoformat())

            summary.append(
                {
                    "instrument": instrument_name,
                    "interval": interval,
                    "recorded": recorded,
                    "skipped_closed": skipped_closed,
                    "failed": failed,
                }
            )
    return summary


def backfill(
    connection: sqlite3.Connection,
    mt5,
    config: Mapping[str, object],
    now: datetime,
    *,
    start_year: int,
    intervals: Sequence[str] = ("1d",),
    sleeper: Callable[[float], None] = time.sleep,
) -> list[dict[str, object]]:
    """Backfill historical bid/ask candles in calendar-year chunks."""
    now_utc = _as_utc(now)
    venue = str(config["venue"])
    clock = _server_clock(config)
    symbol_map = config["symbol_map"]
    configured_intervals = config["intervals"]
    if isinstance(intervals, (str, bytes)) or not intervals:
        raise ValueError("Backfill intervals must be a non-empty sequence")
    selected_intervals = list(dict.fromkeys(intervals))
    for interval in selected_intervals:
        if interval not in configured_intervals:  # type: ignore[operator]
            raise ValueError(
                f"Backfill interval {interval!r} is not configured; "
                f"configured: {', '.join(configured_intervals)}"  # type: ignore[arg-type]
            )

    timeframes = {"1h": mt5.TIMEFRAME_H1, "1d": mt5.TIMEFRAME_D1}
    end = _utc_to_server_time(now_utc, clock)
    chunks = year_chunks(start_year, end)
    year_range = f"{start_year}-{end.year}"

    summary: list[dict[str, object]] = []
    first_call = True
    for instrument_name, symbol in symbol_map.items():  # type: ignore[union-attr]
        calendar_id, point = _prepare_symbol(
            connection, mt5, venue, instrument_name, symbol, now_utc
        )

        for interval in selected_intervals:
            has_data = False
            first_bar_date: str | None = None
            recorded = 0
            skipped_closed = 0
            failed = 0

            for chunk_start, chunk_end in chunks:
                if first_call:
                    first_call = False
                else:
                    sleeper(0.2)
                rates = mt5.copy_rates_range(symbol, timeframes[interval], chunk_start, chunk_end)
                if rates is None or len(rates) == 0:
                    if has_data:
                        failed += 1
                        chunk_open_utc = _server_time_to_utc(chunk_start, clock)
                        if chunk_open_utc is None:
                            continue
                        _record_degraded_candle(
                            connection,
                            mt5,
                            venue,
                            instrument_name,
                            symbol,
                            interval,
                            chunk_open_utc,
                            now_utc,
                            str(chunk_start.year),
                        )
                    continue

                candles, chunk_skipped = rates_to_candles(
                    rates,
                    instrument_name,
                    venue,
                    interval,
                    clock,
                    point,
                    calendar_id,
                    now_utc=now_utc,
                )
                skipped_closed += chunk_skipped
                if candles:
                    has_data = True
                    if first_bar_date is None:
                        first_bar_date = min(candle.open_time for candle in candles)[:10]
                    _, chunk_recorded = record_observations(
                        connection, candles, observed_at=now_utc.isoformat()
                    )
                    recorded += chunk_recorded

            summary.append(
                {
                    "instrument": instrument_name,
                    "interval": interval,
                    "year_range": year_range,
                    "recorded": recorded,
                    "skipped_closed": skipped_closed,
                    "failed": failed,
                    "first_bar_date": first_bar_date,
                }
            )
    return summary


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--db", type=Path)
    parser.add_argument("--now", metavar="ISO")
    parser.add_argument("--backfill-from", metavar="YEAR")
    parser.add_argument("--backfill-intervals", nargs="+", default=["1d"], metavar="INTERVAL")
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

    backfill_from: int | None = None
    backfill_intervals: list[str] = []
    if args.backfill_from is not None:
        raw_year = args.backfill_from.strip()
        if not raw_year.isdigit():
            print(f"Invalid --backfill-from year: {args.backfill_from!r}")
            return 1
        backfill_from = int(raw_year)
        if backfill_from < 1990 or backfill_from > now.year:
            print(
                f"Invalid --backfill-from year {backfill_from}: "
                f"must be between 1990 and {now.year}"
            )
            return 1

        backfill_intervals = [
            part.strip()
            for item in args.backfill_intervals
            for part in item.split(",")
            if part.strip()
        ]
        configured_intervals = config["intervals"]
        if not backfill_intervals:
            print("Invalid --backfill-intervals: must not be empty")
            return 1
        for interval in backfill_intervals:
            if interval not in _ALLOWED_INTERVALS or interval not in configured_intervals:  # type: ignore[operator]
                print(
                    f"Invalid --backfill-intervals {interval!r}; "
                    f"configured intervals: {', '.join(configured_intervals)}"  # type: ignore[arg-type]
                )
                return 1

    try:
        mt5 = _mt5()
    except ImportError:
        print("MetaTrader5 package is not installed; install it with: pip install MetaTrader5")
        return 1

    try:
        with ready_terminal(mt5):
            try:
                account_login, server = check_demo(mt5)
            except RuntimeError as exc:
                print(str(exc))
                return 1

            symbol_map = config["symbol_map"]
            first_instrument, first_symbol = next(iter(symbol_map.items()))  # type: ignore[union-attr]
            first_calendar = get_instrument(first_instrument).calendar_id
            mt5.symbol_select(first_symbol, True)
            configured_offset = server_offset_hours(config, now)
            try:
                observed_offset = check_server_offset(
                    mt5,
                    first_symbol,
                    configured_offset,
                    now,
                    first_calendar,
                )
            except ValueError as exc:
                print(str(exc))
                return 1

            print(f"mt5 demo account {account_login} on {server}")
            if observed_offset is None:
                print(f"server offset check skipped for {first_symbol} (market closed or tick missing)")
            else:
                print(
                    f"server offset ok: configured {configured_offset:g}h, "
                    f"observed {observed_offset:g}h"
                )

            with closing(connect(args.db or default_database_path())) as connection:
                if backfill_from is not None:
                    summary = backfill(
                        connection,
                        mt5,
                        config,
                        now,
                        start_year=backfill_from,
                        intervals=backfill_intervals,
                        sleeper=time.sleep,
                    )
                else:
                    summary = collect(connection, mt5, config, now)
    except TerminalUnavailable as exc:
        print(str(exc))
        return 1

    venue = config["venue"]
    for row in summary:
        if backfill_from is not None:
            first_bar = row["first_bar_date"] or "none"
            print(
                f"{venue} {row['instrument']} {row['interval']} ({row['year_range']}): "
                f"{row['recorded']} recorded, "
                f"{row['skipped_closed']} skipped closed, "
                f"{row['failed']} failed, "
                f"first bar {first_bar}"
            )
        else:
            print(
                f"{venue} {row['instrument']} {row['interval']}: "
                f"{row['recorded']} recorded, "
                f"{row['skipped_closed']} skipped closed, "
                f"{row['failed']} failed"
            )

    # Closed-market runs are silent (failed == 0) and exit 0, matching collect_forex.py.
    return 0 if any(row["failed"] == 0 for row in summary) else 1


if __name__ == "__main__":
    raise SystemExit(main())
