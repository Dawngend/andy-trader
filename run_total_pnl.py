"""Total Paper P&L Report Across All Books."""
from __future__ import annotations

import argparse
from datetime import UTC, datetime
import json
from pathlib import Path

from andy_trader.env import REPO_ROOT
from andy_trader.store import connect, default_database_path
from andy_trader.total_pnl import (
    collect_all_groups,
    ensure_baseline,
    format_report,
    format_table,
    record_snapshot,
    set_baseline,
)

DEFAULT_OUTPUT_PATH = REPO_ROOT / "research" / "total_pnl.md"
ERROR_LOG = REPO_ROOT / ".total-pnl-errors.jsonl"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", help="Path to database file")
    parser.add_argument("--output", help="Path to output markdown file")
    parser.add_argument(
        "--reset-baseline",
        action="store_true",
        help="Reset zero point baseline to current total P&L",
    )
    args = parser.parse_args(argv)

    db_path = Path(args.database) if args.database else default_database_path()
    output_path = Path(args.output) if args.output else DEFAULT_OUTPUT_PATH
    try:
        write_report(db_path, output_path, args.reset_baseline)
    except Exception as exc:
        try:
            with ERROR_LOG.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps({
                    "at": datetime.now(UTC).isoformat(), "event": "error", "error": str(exc),
                }) + "\n")
        except OSError as log_error:
            exc.add_note(f"Could not write profit report error log: {log_error}")
        raise
    return 0


def write_report(db_path: Path, output_path: Path, reset_baseline: bool) -> None:
    now = datetime.now(UTC)
    now_iso = now.isoformat()

    with connect(db_path) as connection:
        groups = collect_all_groups(connection)
        record_snapshot(connection, groups, recorded_at=now_iso)

        total_group = next((g for g in groups if g.name == "TOTAL"), None)
        total_pnl = total_group.pnl if total_group is not None else None

        if total_pnl is not None:
            if reset_baseline:
                set_baseline(connection, total_pnl, recorded_at=now_iso)
            else:
                ensure_baseline(connection, total_pnl, recorded_at=now_iso)

        report = format_report(connection, groups, recorded_at=now_iso, current_time=now)
        table = format_table(groups)

    print(table)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(report, encoding="utf-8")


if __name__ == "__main__":
    raise SystemExit(main())
