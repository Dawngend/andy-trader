"""Update the long-term paper mix through the latest finished US close."""

from contextlib import closing
from datetime import UTC, datetime
import json

from andy_trader.env import REPO_ROOT
from andy_trader.grow_book import run_once
from andy_trader.store import connect, default_database_path

JOURNAL_PATH = REPO_ROOT / ".grow-book.jsonl"


def main() -> int:
    try:
        with closing(connect(default_database_path())) as connection:
            print(run_once(connection))
        return 0
    except Exception as exc:
        error = " ".join(f"{type(exc).__name__}: {exc}".splitlines())
        print("Long-term mix unchanged:", error)
        with JOURNAL_PATH.open("a", encoding="utf-8") as journal:  # trade_watch.py sends the alert
            journal.write(json.dumps({"at": datetime.now(UTC).isoformat(), "event": "error", "error": error}) + "\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
