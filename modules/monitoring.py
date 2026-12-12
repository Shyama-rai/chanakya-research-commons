"""
One entry point for the F7 monitoring jobs, used by scripts/monitor.py, the scheduler and the admin page.

Order matters: spam/abnormal-activity flags are computed first, so that flagged members' activity is
left out when topic spikes are detected.
"""
import time

from modules import spam, trends


def run_monitoring(log=print):
    start = time.time()
    scored = spam.run_spam_detection(log)
    alerts = trends.run_spike_detection(log)
    trends.clear_cache()
    return {"flags": int(scored["flagged"].sum()) if len(scored) else 0, "alerts": len(alerts),
            "seconds": round(time.time() - start, 1)}
