"""Ask Claude Opus for today's decisions, then trade the coin decisions on paper. Run once a day.

With --book-only it asks nothing. It charges funding, checks the stops and the loss limits, does what is left of
the newest decision, and saves what the book is worth. It can run while Claude is thinking.
"""
import argparse
from contextlib import closing, contextmanager
from datetime import UTC, datetime
import json
import msvcrt
from pathlib import Path
import sys
import time

from andy_trader.env import REPO_ROOT, load_env_file
from andy_trader.opus_trader import decide, run_book
from andy_trader.store import connect, default_database_path

JOURNAL_PATH = REPO_ROOT / ".opus-book.jsonl"
# Two locks, so that --book-only can run while Claude is thinking.
QUESTION_LOCK = REPO_ROOT / ".opus-question.lock"
BOOK_LOCK = REPO_ROOT / ".opus-book.lock"


def journal(event, **details):
    try:
        with JOURNAL_PATH.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"at": datetime.now(UTC).isoformat(), "event": event, **details}) + "\n")
    except OSError as exc:
        print(f"Could not write the journal: {exc}", file=sys.stderr)


@contextmanager
def lock(path):
    """Tell if this run got the lock. Windows frees it when the run ends, however it ends."""
    with path.open("a") as handle:
        try:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            yield False
            return
        try:
            yield True
        finally:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)


def succeeds(step):
    try:
        step()
        return True
    except Exception as exc:
        journal("error", error=f"{type(exc).__name__}: {exc}")
        return False


def ask(database, forex_database):
    with lock(QUESTION_LOCK) as free:
        if free:
            decide(database, forex_database, journal)


def trade_book(database):
    unpriced = None
    while unpriced is None:
        with lock(BOOK_LOCK) as free:
            if free:
                with closing(connect(database)) as connection:
                    unpriced = run_book(connection, datetime.now(UTC))
            else:
                time.sleep(1)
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
    # A failed decision keeps the old positions, and the book is still looked after.
    asked = args.book_only or succeeds(lambda: ask(args.database, forex_database))
    traded = succeeds(lambda: trade_book(args.database))
    return 0 if asked and traded else 1


if __name__ == "__main__":
    raise SystemExit(main())
