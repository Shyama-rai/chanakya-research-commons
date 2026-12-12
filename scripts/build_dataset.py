"""
One command to build the complete dataset from scratch (reproducible).

    python scripts/build_dataset.py --yes            # uses data/raw if present, otherwise fetches
    python scripts/build_dataset.py --yes --fetch    # always fetch fresh data from the APIs first

Steps:
  1. reset the database (DELETES all data - hence --yes)
  2. load papers: rebuild from data/raw (offline) or fetch from the APIs
  3. generate synthetic university activity (seed 42) + ground truth
  4. dedup, entity resolution, PageRank, search index (scripts/build_index.py)
  5. monitoring: spam / abnormal-activity flags and topic spike alerts (scripts/monitor.py)
  6. export analysis-ready Parquet tables to data/processed/ and build the warehouse (data/warehouse/)
  7. run the data-quality report (reports/data_summary.md)
"""
import argparse
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app import app  # noqa: E402
from modules import ingestion  # noqa: E402
from modules.schema import reset_schema  # noqa: E402
import generate_synthetic  # noqa: E402
import data_report  # noqa: E402
import build_index  # noqa: E402
import build_warehouse  # noqa: E402
import monitor  # noqa: E402


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--yes", action="store_true", help="confirm that the database will be wiped")
    parser.add_argument("--fetch", action="store_true", help="fetch from the APIs even if raw files exist")
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()
    if not args.yes:
        print("This rebuilds the database from scratch and DELETES all existing data. Re-run with --yes.")
        return 1

    with app.app_context():
        print("1/7 Resetting database...")
        reset_schema()  # SQLite: drop_all + create_all (as before); PostgreSQL: drop + Alembic migrations
        print("2/7 Loading papers...")
        if args.fetch or not ingestion.read_manifest():
            ingestion.refresh()
        else:
            ingestion.rebuild_from_raw()
    print("3/7 Generating synthetic activity...")
    if generate_synthetic.main(["--seed", str(args.seed)]) != 0:
        return 1
    print("4/7 Intelligent features: dedup, entity resolution, PageRank, search index...")
    build_index.main()
    print("5/7 Monitoring: spam flags and topic spikes...")
    monitor.main()
    with app.app_context():
        print("6/7 Exporting processed tables and building the warehouse...")
        ingestion.export_processed()
    build_warehouse.main()
    print("7/7 Data-quality report...")
    return data_report.main()


if __name__ == "__main__":
    sys.exit(main())
