"""
F7 monitoring job: spam / abnormal-activity flags, then topic spike alerts.

    python scripts/monitor.py

Safe to run as often as you like (for example hourly with Windows Task Scheduler, or via
scripts/scheduler.py): alerts are recomputed from the full history and reviewed flags keep their status.
"""
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app import app  # noqa: E402
from modules.monitoring import run_monitoring  # noqa: E402


def main():
    with app.app_context():
        print("Monitoring: spam flags and topic spikes...")
        print("   ", run_monitoring(log=lambda m: print("   ", m)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
