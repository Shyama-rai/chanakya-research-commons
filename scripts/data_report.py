"""
Print and save a data-quality report (PDF minimums + consistency checks).

    python scripts/data_report.py        # writes reports/data_summary.md
"""
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app import app  # noqa: E402
from modules.data_quality import descriptive_tables, run_checks, to_markdown  # noqa: E402

REPORT = os.path.join(os.path.dirname(__file__), "..", "reports", "data_summary.md")


def main():
    with app.app_context():
        rows = run_checks(os.path.join(app.config["GROUND_TRUTH_DIR"], "ground_truth.json"))
        tables = descriptive_tables()
    for r in rows:
        req = "" if r["required"] is None else f"(need >= {r['required']})"
        print(f"[{'PASS' if r['ok'] else 'FAIL'}] {r['group']:24s} {r['check']:62s} {r['value']} {req}")
    os.makedirs(os.path.dirname(REPORT), exist_ok=True)
    with open(REPORT, "w", encoding="utf-8") as fh:
        fh.write(to_markdown(rows, tables))
    failed = sum(not r["ok"] for r in rows)
    print(f"\n{len(rows) - failed}/{len(rows)} checks passed. Report: reports/data_summary.md")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
