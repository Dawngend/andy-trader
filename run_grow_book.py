"""Update the long-term paper mix through the latest finished US close."""

from contextlib import closing
import sqlite3

from andy_trader.grow_book import PriceError, run_once
from andy_trader.store import connect, default_database_path


def main() -> int:
    try:
        with closing(connect(default_database_path())) as connection:
            message = run_once(connection)
    except PriceError as exc:
        print("Long-term mix unchanged:", " ".join(str(exc).splitlines()))
        return 1
    except (OSError, sqlite3.Error) as exc:
        print("Could not finish updating the long-term mix:", " ".join(str(exc).splitlines()))
        return 1
    print(message)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
