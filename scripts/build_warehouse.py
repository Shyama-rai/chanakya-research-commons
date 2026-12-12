"""
F9: rebuild the analytics warehouse (star schema as Parquet in data/warehouse/, queried with DuckDB).

    python scripts/build_warehouse.py

Takes a few seconds. The admin dashboard also has a "Refresh data" button that does the same.
"""
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app import app  # noqa: E402
from modules.warehouse import build_warehouse  # noqa: E402


def main():
    with app.app_context():
        print("Building the analytics warehouse (star schema -> Parquet + DuckDB)...")
        meta = build_warehouse(log=lambda m: print("   ", m))
        for table, rows in meta["rows"].items():
            print(f"    {table:22s} {rows:>8,d} rows")
    return 0


if __name__ == "__main__":
    sys.exit(main())
