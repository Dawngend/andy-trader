from contextlib import closing
from datetime import UTC, datetime, timedelta
import hashlib
import json
import sqlite3

import pytest

from andy_trader import fx_calendar
from andy_trader.collector import FetchSettings


EVENT_TIME = datetime(2026, 12, 13, 21, 30, tzinfo=UTC)
OPTIONS = {"minutes_before": 15, "minutes_after": 10, "min_impact": "high"}
SAMPLE = [
    {
        "title": "Jobs Report", "country": "USD", "date": "2026-12-13T16:30:00-05:00",
        "impact": "High", "forecast": "", "previous": "150K",
    },
    {
        "title": "Housing Survey", "country": "USD", "date": "2026-12-13T16:05:00-05:00",
        "impact": "Low", "forecast": "51", "previous": "",
    },
    {
        "title": "Bank Holiday", "country": "USD", "date": "2026-12-13T16:00:00-05:00",
        "impact": "Holiday", "forecast": "", "previous": "",
    },
    {
        "title": "Central Bank Forum", "country": "All", "date": "2026-12-14T16:30:00-05:00",
        "impact": "High", "forecast": "", "previous": "",
    },
    {
        "title": "Bad Date", "country": "USD", "date": "not a date",
        "impact": "High", "forecast": "", "previous": "",
    },
]


@pytest.fixture
def connection(tmp_path):
    with closing(sqlite3.connect(tmp_path / "calendar.db")) as database:
        yield database


def test_parse_events():
    events, skipped = fx_calendar.parse_events(SAMPLE)
    expected_id = hashlib.sha256(b"Jobs Report|USD|2026-12-13T21:30:00+00:00").hexdigest()
    assert skipped == 1
    assert len(events) == 4
    assert events[0] == {
        "event_id": expected_id, "title": "Jobs Report", "currency": "USD",
        "scheduled_at": "2026-12-13T21:30:00+00:00", "impact": "high",
        "forecast": None, "previous": "150K",
    }
    same_event = {**SAMPLE[0], "date": "2026-12-13T21:30:00+00:00", "forecast": "160K"}
    assert fx_calendar.parse_events([same_event])[0][0]["event_id"] == expected_id
    assert events[1]["previous"] is None
    assert events[2]["impact"] == "holiday"
    assert events[3]["currency"] == "ALL"


def test_record_events_keeps_original_row(connection):
    events, _ = fx_calendar.parse_events(SAMPLE[:1])
    now = EVENT_TIME - timedelta(days=2)
    later = now + timedelta(days=1)
    assert fx_calendar.record_events(connection, events, now) == (1, 0)
    assert fx_calendar.record_events(connection, events, now) == (0, 1)
    revised = {**events[0], "forecast": "160K", "previous": "155K", "impact": "medium"}
    assert fx_calendar.record_events(connection, [revised], later) == (0, 1)
    assert connection.execute("""
        SELECT impact, actual, forecast, previous, first_seen_at FROM economic_calendar
    """).fetchall() == [("high", None, None, "150K", now.isoformat())]


def test_collect_records_valid_feed_items(connection):
    def fetch(url, settings):
        assert url == "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
        assert isinstance(settings, FetchSettings)
        return SAMPLE

    assert fx_calendar.collect(connection, EVENT_TIME, fetch) == {
        "inserted": 4, "already_known": 0, "skipped": 1,
    }
    assert fx_calendar.collect(connection, EVENT_TIME, fetch) == {
        "inserted": 0, "already_known": 4, "skipped": 1,
    }
    rows = connection.execute("SELECT currency, impact FROM economic_calendar")
    assert set(rows) == {("USD", "high"), ("USD", "low"), ("USD", "holiday"), ("ALL", "high")}


def test_collect_network_error_writes_nothing(connection):
    def fetch(url, settings):
        raise ConnectionError("offline")

    assert "offline" in fx_calendar.collect(connection, EVENT_TIME, fetch)["error"]
    assert connection.execute("SELECT name FROM sqlite_master").fetchall() == []


@pytest.mark.parametrize("offset, expected", [(-16, False), (-15, True), (10, True), (11, False)])
def test_blackout_boundaries(connection, offset, expected):
    events, _ = fx_calendar.parse_events(SAMPLE)
    fx_calendar.record_events(connection, events, EVENT_TIME)
    check_time = EVENT_TIME + timedelta(minutes=offset)
    assert fx_calendar.blackout_active(connection, {"USD"}, check_time, **OPTIONS) is expected
    blocked = fx_calendar.blocking_events(connection, {"USD"}, check_time, **OPTIONS)
    assert [event["title"] for event in blocked] == (["Jobs Report"] if expected else [])


def test_blackout_impact_threshold_and_holiday(connection):
    events, _ = fx_calendar.parse_events(SAMPLE)
    fx_calendar.record_events(connection, events, EVENT_TIME)
    low_time = EVENT_TIME - timedelta(minutes=25)
    assert not fx_calendar.blackout_active(connection, {"USD"}, low_time, **OPTIONS)
    low_options = {**OPTIONS, "min_impact": "low"}
    assert fx_calendar.blackout_active(connection, {"USD"}, low_time, **low_options)
    medium_options = {**OPTIONS, "min_impact": "medium"}
    assert fx_calendar.blackout_active(connection, {"USD"}, EVENT_TIME, **medium_options)
    holiday_time = EVENT_TIME - timedelta(minutes=30)
    assert not fx_calendar.blackout_active(
        connection, {"USD"}, holiday_time, minutes_before=0, minutes_after=0, min_impact="low",
    )


def test_instrument_blackout_checks_both_legs_and_all(connection):
    events, _ = fx_calendar.parse_events(SAMPLE)
    fx_calendar.record_events(connection, events, EVENT_TIME)
    assert fx_calendar.instrument_blackout(connection, "EUR-USD", EVENT_TIME, **OPTIONS)
    assert fx_calendar.instrument_blackout(connection, "USD-JPY", EVENT_TIME, **OPTIONS)
    assert not fx_calendar.instrument_blackout(connection, "EUR-GBP", EVENT_TIME, **OPTIONS)
    all_time = EVENT_TIME + timedelta(days=1)
    for instrument in ("EUR-USD", "USD-JPY", "EUR-GBP"):
        assert fx_calendar.instrument_blackout(connection, instrument, all_time, **OPTIONS)


def test_minutes_to_next_event(connection):
    now = EVENT_TIME - timedelta(minutes=40, seconds=30)
    assert fx_calendar.minutes_to_next_event(connection, {"USD"}, now, "high") is None
    assert not fx_calendar.blackout_active(connection, {"USD"}, now, **OPTIONS)
    events, _ = fx_calendar.parse_events(SAMPLE)
    fx_calendar.record_events(connection, events, now)
    assert fx_calendar.minutes_to_next_event(connection, {"USD"}, now, "high") == 40.5
    assert fx_calendar.minutes_to_next_event(connection, {"USD"}, now, "low") == 15.5
    assert fx_calendar.minutes_to_next_event(connection, {"EUR"}, EVENT_TIME, "high") == 1440
    assert fx_calendar.minutes_to_next_event(connection, {"USD"}, EVENT_TIME, "high") == 0
    assert fx_calendar.minutes_to_next_event(
        connection, {"USD"}, EVENT_TIME + timedelta(days=2), "high",
    ) is None


@pytest.mark.parametrize("missing", ["--before", "--after", "--min-impact"])
def test_cli_check_requires_all_options(missing, capsys):
    argv = ["--check", "EUR-USD"]
    for flag, value in [("--before", "15"), ("--after", "10"), ("--min-impact", "high")]:
        if flag != missing:
            argv.extend([flag, value])
    with pytest.raises(SystemExit) as error:
        fx_calendar.main(argv)
    assert error.value.code != 0
    assert "--check requires --before, --after, and --min-impact" in capsys.readouterr().err


def test_cli_collect_and_check_print_summary_and_blockers(tmp_path, monkeypatch, capsys):
    class FixedClock(datetime):
        @classmethod
        def now(cls, tz):
            return EVENT_TIME.astimezone(tz)

    monkeypatch.setattr(fx_calendar, "datetime", FixedClock)
    monkeypatch.setattr(fx_calendar, "_http_json", lambda url, settings: SAMPLE)
    db = str(tmp_path / "cli.db")
    assert fx_calendar.main(["--collect", "--db", db]) == 0
    assert json.loads(capsys.readouterr().out) == {"inserted": 4, "already_known": 0, "skipped": 1}
    assert fx_calendar.main([
        "--check", "EUR-USD", "--db", db, "--before", "15", "--after", "10", "--min-impact", "high",
    ]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "EUR-USD blackout: True",
        "  2026-12-13T21:30:00+00:00 USD high: Jobs Report",
    ]
