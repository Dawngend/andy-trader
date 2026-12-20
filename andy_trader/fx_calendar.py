"""Paper FX news calendar from an unofficial mirror of a public calendar."""

import argparse
from contextlib import closing
from datetime import UTC, datetime, timedelta
import hashlib
import json
import sqlite3

from andy_trader import instruments
from andy_trader.collector import FetchSettings, _http_json
from andy_trader.store import default_database_path


_FEED_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
_IMPACTS = ("low", "medium", "high")


def parse_events(items):
    """Return (events, skipped) from the weekly feed."""
    events = []
    skipped = 0
    for item in items:
        try:
            when = datetime.fromisoformat(item.get("date"))
            if when.tzinfo is None:
                skipped += 1
                continue
            scheduled_at = when.astimezone(UTC).isoformat()
        except (TypeError, ValueError, OverflowError):
            skipped += 1
            continue
        title = item["title"]
        currency = item["country"].upper()
        key = f"{title}|{currency}|{scheduled_at}"
        events.append({
            "event_id": hashlib.sha256(key.encode("utf-8")).hexdigest(),
            "currency": currency,
            "title": title,
            "impact": item["impact"].lower(),
            "scheduled_at": scheduled_at,
            "forecast": item.get("forecast") or None,
            "previous": item.get("previous") or None,
        })
    return events, skipped


def _create_calendar(connection):
    connection.execute("""
        CREATE TABLE IF NOT EXISTS economic_calendar (
            event_id TEXT PRIMARY KEY,
            currency TEXT NOT NULL,
            title TEXT NOT NULL,
            impact TEXT NOT NULL,
            scheduled_at TEXT NOT NULL,
            actual TEXT,
            forecast TEXT,
            previous TEXT,
            first_seen_at TEXT NOT NULL
        )
    """)
    connection.execute("""
        CREATE INDEX IF NOT EXISTS economic_calendar_currency_scheduled_at
        ON economic_calendar (currency, scheduled_at)
    """)


def record_events(connection, events, now):
    first_seen_at = now.astimezone(UTC).isoformat()
    inserted = already_known = 0
    with connection:
        _create_calendar(connection)
        for event in events:
            cursor = connection.execute("""
                INSERT OR IGNORE INTO economic_calendar
                    (event_id, currency, title, impact, scheduled_at, forecast, previous, first_seen_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                event["event_id"], event["currency"], event["title"], event["impact"],
                event["scheduled_at"], event["forecast"], event["previous"], first_seen_at,
            ))
            inserted += cursor.rowcount
            already_known += 1 - cursor.rowcount
    return inserted, already_known


def collect(connection, now, fetcher=None):
    if fetcher is None:
        fetcher = _http_json
    try:
        items = fetcher(_FEED_URL, FetchSettings())
    except OSError as exc:
        return {"error": f"{type(exc).__name__}: {exc}"}
    events, skipped = parse_events(items)
    inserted, already_known = record_events(connection, events, now)
    return {"inserted": inserted, "already_known": already_known, "skipped": skipped}


def _calendar_exists(connection):
    return connection.execute("""
        SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'economic_calendar'
    """).fetchone() is not None


def _event_filter(currencies, min_impact):
    currencies = {"ALL", *currencies}
    impacts = _IMPACTS[_IMPACTS.index(min_impact.lower()):]
    currency_slots = ", ".join("?" for _ in currencies)
    impact_slots = ", ".join("?" for _ in impacts)
    return f"currency IN ({currency_slots}) AND impact IN ({impact_slots})", (*currencies, *impacts)


def blocking_events(connection, currencies, now, *, minutes_before, minutes_after, min_impact):
    if not _calendar_exists(connection):
        return []
    match, params = _event_filter(currencies, min_impact)
    now = now.astimezone(UTC)
    earliest = (now - timedelta(minutes=minutes_after)).isoformat()
    latest = (now + timedelta(minutes=minutes_before)).isoformat()
    cursor = connection.execute(f"""
        SELECT * FROM economic_calendar
        WHERE {match} AND scheduled_at BETWEEN ? AND ?
        ORDER BY scheduled_at, event_id
    """, (*params, earliest, latest))
    columns = [column[0] for column in cursor.description]
    return [dict(zip(columns, row)) for row in cursor]


def blackout_active(connection, currencies, now, *, minutes_before, minutes_after, min_impact):
    return bool(blocking_events(
        connection, currencies, now, minutes_before=minutes_before,
        minutes_after=minutes_after, min_impact=min_impact,
    ))


def minutes_to_next_event(connection, currencies, now, min_impact):
    if not _calendar_exists(connection):
        return None
    match, params = _event_filter(currencies, min_impact)
    now = now.astimezone(UTC)
    row = connection.execute(f"""
        SELECT scheduled_at FROM economic_calendar
        WHERE {match} AND scheduled_at >= ?
        ORDER BY scheduled_at LIMIT 1
    """, (*params, now.isoformat())).fetchone()
    if row is None:
        return None
    return (datetime.fromisoformat(row[0]) - now).total_seconds() / 60


def instrument_blackout(connection, instrument, now, **options):
    return blackout_active(connection, instruments.currencies(instrument), now, **options)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--collect", action="store_true")
    parser.add_argument("--db", help="Override the default database path")
    parser.add_argument("--check", metavar="INSTRUMENT")
    parser.add_argument("--before", type=int, metavar="M")
    parser.add_argument("--after", type=int, metavar="M")
    parser.add_argument("--min-impact", choices=_IMPACTS)
    args = parser.parse_args(argv)

    check_options = (args.before, args.after, args.min_impact)
    if args.check is not None:
        if None in check_options:
            parser.error("--check requires --before, --after, and --min-impact")
        try:
            currencies = instruments.currencies(args.check)
        except KeyError as exc:
            parser.error(exc.args[0])
    elif any(option is not None for option in check_options):
        parser.error("--before, --after, and --min-impact require --check")
    elif not args.collect:
        parser.print_help()
        return 0

    now = datetime.now(UTC)
    with closing(sqlite3.connect(args.db or default_database_path())) as connection:
        if args.collect:
            print(json.dumps(collect(connection, now)))
        if args.check is not None:
            events = blocking_events(
                connection, currencies, now, minutes_before=args.before,
                minutes_after=args.after, min_impact=args.min_impact,
            )
            print(f"{args.check} blackout: {bool(events)}")
            for event in events:
                print(f"  {event['scheduled_at']} {event['currency']} {event['impact']}: {event['title']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
