"""Collect paper FX and gold data from Bybit and ECB rates from Frankfurter.

The ECB reference rate is fixed around 16:00 Central European time, not at
midnight. Use these rows for daily models only, never intraday settlement.
"""

import argparse
from collections import Counter
from collections.abc import Iterable, Sequence
from contextlib import closing
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from math import isfinite
from pathlib import Path
from sqlite3 import Connection
from time import sleep
from urllib.parse import parse_qsl, urlencode

from andy_trader.collector import FetchSettings, _http_json, collect, fetch_bybit
from andy_trader.env import REPO_ROOT, load_env_file
from andy_trader.instruments import get_instrument, list_instruments
from andy_trader.market_calendar import is_open
from andy_trader.store import Candle, connect, default_database_path, record_observations

_BYBIT = "https://api.bybit.com/v5/market"
_FRANKFURTER = "https://api.frankfurter.dev/v1"
_ECB_QUERY = "base=EUR&symbols=USD,JPY,GBP,AUD,CAD,CHF,NZD"
_HOUR_END = timedelta(hours=1, microseconds=-1)
_DAY = timedelta(days=1)


def fetch_bybit_fx(instrument: str, interval: str, settings: FetchSettings) -> list[Candle]:
    symbol = get_instrument(instrument).venue_symbols["bybit"]

    def linear_klines(url, settings):
        endpoint, query = url.split("?", 1)
        params = dict(parse_qsl(query))
        params.update(category="linear", symbol=symbol)
        return _http_json(f"{endpoint}?{urlencode(params)}", settings)

    # The spot helper needs a known spot symbol; the adapter swaps it before HTTP.
    candles = fetch_bybit("BTC-USD", interval, settings, http=linear_klines)
    if not candles:
        raise ValueError("Bybit returned no klines")
    ticker = _http_json(f"{_BYBIT}/tickers?category=linear&symbol={symbol}", settings)
    if ticker.get("retCode") != 0:
        raise ValueError(f"Bybit API error {ticker.get('retCode')}: {ticker.get('retMsg')}")
    quotes = ticker["result"]["list"]
    if not quotes:
        raise ValueError("Bybit returned no ticker")
    bid, ask = float(quotes[0]["bid1Price"]), float(quotes[0]["ask1Price"])
    if not (0 < bid <= ask and isfinite(ask)):
        raise ValueError(f"Bybit returned an invalid bid/ask: {bid}/{ask}")
    spread = (ask - bid) / ((bid + ask) / 2) * 10_000
    latest = max(range(len(candles)), key=lambda i: candles[i].open_time)
    for i, candle in enumerate(candles):
        if i == latest:
            candles[i] = replace(candle, instrument=instrument, venue="bybit_fx",
                                 bid_close=bid, ask_close=ask, spread_bps=spread)
        else:
            candles[i] = replace(candle, instrument=instrument, venue="bybit_fx")
    return candles


def bybit_bar_is_open(calendar: str, open_time: str) -> bool:
    start = datetime.fromisoformat(open_time)
    return is_open(calendar, start) and is_open(calendar, start + _HOUR_END)


def collect_bybit(connection: Connection, now: datetime, settings: FetchSettings) -> bool:
    succeeded = False
    for instrument in list_instruments():
        if instrument.asset_class not in ("forex", "gold") or "bybit" not in instrument.venue_symbols:
            continue
        name, calendar = instrument.instrument, instrument.calendar_id
        if not is_open(calendar, now):
            print(f"bybit_fx {name}: 0 candles recorded, run skipped for closure")
            succeeded = True
            continue

        candles, problems = collect(
            instruments=(name,), intervals=("1h",), venues=("bybit_fx",),
            settings=settings, fetchers={"bybit_fx": fetch_bybit_fx},
        )
        if problems:
            record_observations(connection, candles)
            print(f"bybit_fx {name}: 0 candles recorded, 1 failed: {problems[0]['reason']}")
            continue

        _, seen = record_observations(connection, (
            candle for candle in candles if bybit_bar_is_open(calendar, candle.open_time)
        ))
        print(f"bybit_fx {name}: {seen} candles recorded, {len(candles) - seen} skipped for closure")
        succeeded = True
    return succeeded


def fetch_ecb(period: str, settings: FetchSettings) -> dict[date, dict[str, float]]:
    payload = _http_json(f"{_FRANKFURTER}/{period}?{_ECB_QUERY}", settings)
    rates = payload["rates"]
    if "date" in payload:
        rates = {payload["date"]: rates}
    days = {}
    for day, quotes in rates.items():
        values = {currency: float(value) for currency, value in quotes.items()}
        if any(value <= 0 or not isfinite(value) for value in values.values()):
            raise ValueError(f"Frankfurter returned an invalid rate for {day}")
        values["EUR"] = 1.0
        days[date.fromisoformat(day)] = values
    return days


def ecb_years(start: date, end: date) -> Iterable[str]:
    while start <= end:
        last = min(end, date(start.year, 12, 31))
        yield f"{start}..{last}"
        if last == end:
            break
        start = last + _DAY


def record_ecb_failure(connection, names, settings, error):
    def failed_fetch(*_args):
        raise error

    candles, problems = collect(
        instruments=names, intervals=("1d",), venues=("ecb",), settings=settings,
        fetchers={"ecb": failed_fetch}, sleeper=lambda _: None,
    )
    record_observations(connection, candles)
    return problems[0]["reason"]


def collect_ecb(connection: Connection, periods: Iterable[str], settings: FetchSettings) -> bool:
    instruments = list_instruments("forex")
    names = [instrument.instrument for instrument in instruments]
    recorded = Counter()
    skipped = Counter()
    missing = {name: set() for name in names}
    failed = 0
    succeeded = False
    for i, period in enumerate(periods):
        if i:
            sleep(settings.rate_limit_seconds)
        try:
            days = fetch_ecb(period, settings)
        except Exception as exc:
            reason = record_ecb_failure(connection, names, settings, exc)
            failed += 1
            last_failure = f"{period}: {reason}"
            continue

        succeeded = True
        candles = []
        for day, rates in days.items():
            open_time = datetime(day.year, day.month, day.day, tzinfo=UTC).isoformat()
            for instrument in instruments:
                name = instrument.instrument
                base, quote = instrument.base_currency, instrument.quote_currency
                if base not in rates or quote not in rates:
                    skipped[name] += 1
                    missing[name].update(currency for currency in (base, quote) if currency not in rates)
                    continue
                candles.append(Candle(
                    instrument=name, venue="ecb", interval="1d", open_time=open_time,
                    open=None, high=None, low=None, close=rates[quote] / rates[base], volume=None,
                ))
                recorded[name] += 1
        record_observations(connection, candles)

    for name in names:
        summary = f"ecb {name}: {recorded[name]} candles recorded"
        if skipped[name]:
            summary += f", {skipped[name]} skipped (missing {', '.join(sorted(missing[name]))})"
        if failed:
            summary += f", {failed} failed; last failure: {last_failure}"
        print(summary)
    return succeeded


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backfill", metavar="YYYY-MM-DD")
    parser.add_argument("--skip-bybit", action="store_true")
    parser.add_argument("--skip-ecb", action="store_true")
    parser.add_argument("--db", type=Path)
    args = parser.parse_args(argv)

    now = datetime.now(UTC)
    today = now.date()
    periods = (f"{today - 9 * _DAY}..{today}",)
    if args.backfill is not None:
        try:
            start = date.fromisoformat(args.backfill)
        except ValueError:
            parser.error("--backfill must be a YYYY-MM-DD date")
        if start.isoformat() != args.backfill or start > today:
            parser.error("--backfill must be a YYYY-MM-DD date no later than today")
        periods = ecb_years(start, today)

    load_env_file(REPO_ROOT / ".env")
    settings = FetchSettings()
    results = []
    with closing(connect(args.db or default_database_path())) as connection:
        if not args.skip_bybit:
            results.append(collect_bybit(connection, now, settings))
        if not args.skip_ecb:
            results.append(collect_ecb(connection, periods, settings))
    return int(bool(results) and not any(results))


if __name__ == "__main__":
    raise SystemExit(main())
