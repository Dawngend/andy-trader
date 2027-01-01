"""Write research/weekly_compare.md: the coin trend books against the calm stock, bond and gold mix."""

from andy_trader.env import REPO_ROOT
from andy_trader.store import default_database_path
from andy_trader.weekly_compare import build_report

OUTPUT_PATH = REPO_ROOT / "research" / "weekly_compare.md"


if __name__ == "__main__":
    report = build_report(default_database_path())
    OUTPUT_PATH.write_text(report, encoding="utf-8")
    print(report)
