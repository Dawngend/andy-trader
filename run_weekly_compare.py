"""Write research/weekly_compare.md: the coin trend books against the calm stock, bond and gold mix."""

import argparse
from pathlib import Path

from andy_trader.env import REPO_ROOT
from andy_trader.store import default_database_path
from andy_trader.weekly_compare import build_report

DEFAULT_OUTPUT_PATH = REPO_ROOT / "research" / "weekly_compare.md"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", help="Path to database file")
    parser.add_argument("--output", help="Path to output markdown file")
    args = parser.parse_args(argv)

    database = Path(args.database) if args.database else default_database_path()
    output = Path(args.output) if args.output else DEFAULT_OUTPUT_PATH
    if output.exists() and database.exists() and output.samefile(database):
        parser.error("--output must not be the database file")
    report = build_report(database)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(report, encoding="utf-8")
    print(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
