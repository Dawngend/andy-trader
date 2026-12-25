"""Ask Claude Opus for today's decisions, then trade the coin decisions on paper. Run once a day.

With --book-only it asks nothing. It charges funding, checks the loss limits, trades today's decision if there
was no fresh price before, and saves what the book is worth.
"""
import argparse
from contextlib import closing
from datetime import UTC, datetime
import json
from pathlib import Path
import time
import uuid

from andy_trader.env import REPO_ROOT, load_env_file
from andy_trader.opus_trader import TIMEOUT_SECONDS, decide, run_book
from andy_trader.store import connect, default_database_path

LOCK_PATH = REPO_ROOT / ".opus-book.lock"
JOURNAL_PATH = REPO_ROOT / ".opus-book.jsonl"
LOCK_SECONDS = TIMEOUT_SECONDS + 600


def journal(event, **details):
    with JOURNAL_PATH.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({"at": datetime.now(UTC).isoformat(), "event": event, **details}) + "\n")


def acquire_lock():
    token = uuid.uuid4().hex
    try:
        if time.time() - LOCK_PATH.stat().st_mtime < LOCK_SECONDS:
            return None
        LOCK_PATH.unlink()
    except FileNotFoundError:
        pass
    try:
        with LOCK_PATH.open("x") as handle:
            handle.write(token)
    except FileExistsError:
        return None
    return token


def succeeds(step):
    try:
        step()
        return True
    except Exception as exc:
        journal("error", error=f"{type(exc).__name__}: {exc}")
        return False


def trade_book(database):
    with closing(connect(database)) as connection:
        unpriced = run_book(connection, datetime.now(UTC))
    if unpriced:
        raise RuntimeError(f"no fresh price for {', '.join(unpriced)}; run again with --book-only to trade them today")


def main(argv=None):
    load_env_file(REPO_ROOT / ".env")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, default=default_database_path())
    parser.add_argument("--forex-database", type=Path)
    parser.add_argument("--book-only", action="store_true")
    args = parser.parse_args(argv)
    forex_database = args.forex_database or args.database.with_name("fx_demo.db")
    token = acquire_lock()
    if token is None:
        return 0
    try:
        # A failed decision keeps the old positions, and the book is still looked after.
        decided = args.book_only or succeeds(lambda: decide(args.database, forex_database, journal))
        traded = succeeds(lambda: trade_book(args.database))
        return 0 if decided and traded else 1
    finally:
        if LOCK_PATH.exists() and LOCK_PATH.read_text() == token:
            LOCK_PATH.unlink()


if __name__ == "__main__":
    raise SystemExit(main())
