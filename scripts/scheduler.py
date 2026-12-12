"""
Simple scheduler for incremental refreshes (F4: "refresh on a schedule in batches"), followed by the
F7 monitoring checks and the F9 warehouse rebuild.

    python scripts/scheduler.py --every-hours 24          # keep running, refresh once a day
    python scripts/scheduler.py --once                    # one refresh, then exit

Each refresh only fetches items newer than the stored watermarks, so nothing is
reprocessed. On Windows you can instead let Task Scheduler start one refresh a day:

    schtasks /Create /SC DAILY /ST 02:00 /TN "ChanakyaRefresh" ^
      /TR "C:\\path\\to\\project\\.venv\\Scripts\\python.exe C:\\path\\to\\project\\scripts\\scheduler.py --once"
"""
import argparse
import os
import sys
import time
from datetime import datetime, timedelta

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app import app  # noqa: E402
from modules import ingestion  # noqa: E402
from modules.monitoring import run_monitoring  # noqa: E402
from modules.warehouse import build_warehouse  # noqa: E402


def run_once(per_topic):
    with app.app_context():
        print(f"[{datetime.now():%Y-%m-%d %H:%M}] incremental refresh starting")
        try:
            ingestion.refresh(per_topic=per_topic, expand_top=50)
        except Exception as exc:  # keep the scheduler alive even if one run fails
            app.logger.exception("Refresh failed: %s", exc)
        try:  # F7 monitoring and F9 warehouse follow every refresh
            print("   monitoring:", run_monitoring(log=lambda m: print("   ", m)))
            build_warehouse(log=lambda m: print("   ", m))
        except Exception as exc:
            app.logger.exception("Monitoring/warehouse failed: %s", exc)
        print(f"[{datetime.now():%Y-%m-%d %H:%M}] refresh finished")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--every-hours", type=float, default=24.0)
    parser.add_argument("--per-topic", type=int, default=25)
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    if args.once:
        run_once(args.per_topic)
        return
    while True:
        run_once(args.per_topic)
        nxt = datetime.now() + timedelta(hours=args.every_hours)
        print(f"Next refresh at {nxt:%Y-%m-%d %H:%M}. Press Ctrl+C to stop.")
        time.sleep(args.every_hours * 3600)


if __name__ == "__main__":
    main()
