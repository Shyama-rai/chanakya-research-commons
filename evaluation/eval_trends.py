"""
Evaluate F7 trend detection against the planted topic spikes.

Protocol (no peeking at the test data)
  * Tuning period  : 15 May - 31 Jul 2026 (contains the fintech spike). Every detector's settings
                     (smoothing window, threshold, minimum volume) are chosen here only.
  * Test period    : 1 Aug - end of data (crispr and ai-regulation spikes), scored with those settings.

A planted spike counts as DETECTED when an alert for the same topic starts between 1 day before and
3 days after the spike began. "Delay" = alert start - spike start. Alerts that match no planted spike
are reported as UNPLANTED alerts: either false alarms or genuine organic bursts (inspected by hand).

Also reported
  * trending-topic rank of the planted topic 3 days into each spike (7-day window);
  * ablation: per-member cap off / spam accounts included (the scraper bot's 1,500 views);
  * Count-Min Sketch and Space-Saving accuracy versus exact counting of the search stream.

    python evaluation/eval_trends.py
"""
from collections import Counter
from datetime import timedelta

import pandas as pd
from common import load_ground_truth, table, write_report

from app import app
from modules import trends

TUNE_END = pd.Timestamp("2026-08-01")
METHODS = ["static", "zscore", "ewma", "robust"]
GRID = {"smooth_days": [1, 3, 5], "threshold": [3, 4, 5, 6, 8, 10, 12, 15], "min_count": [10, 20]}


def score_alerts(alerts, spikes, start, end):
    """Event-level precision/recall of alerts in [start, end)."""
    alerts = [a for a in alerts if start <= pd.Timestamp(a["start"]) < end]
    spikes = [s for s in spikes if start <= s["start"] < end]
    detected, delays, matched = 0, [], set()
    for s in spikes:
        hits = [i for i, a in enumerate(alerts) if a["topic"] == s["topic"]
                and s["start"] - timedelta(days=1) <= pd.Timestamp(a["start"]) <= s["start"] + timedelta(days=3)]
        if hits:
            detected += 1
            delays.append(min((pd.Timestamp(alerts[i]["start"]) - s["start"]).days for i in hits))
        # any alert overlapping the spike's own week also belongs to it (e.g. a second episode)
        matched |= {i for i, a in enumerate(alerts) if a["topic"] == s["topic"]
                    and pd.Timestamp(a["start"]) <= s["end"] + timedelta(days=3)
                    and pd.Timestamp(a["end"]) >= s["start"] - timedelta(days=1)}
    unplanted = [a for i, a in enumerate(alerts) if i not in matched]
    return {"spikes": len(spikes), "detected": detected, "recall": detected / len(spikes) if spikes else 0.0,
            "alerts": len(alerts), "precision": (len(alerts) - len(unplanted)) / len(alerts) if alerts else 0.0,
            "unplanted": len(unplanted), "mean_delay_days": sum(delays) / len(delays) if delays else None,
            "unplanted_list": [f"{a['topic']} {pd.Timestamp(a['start']):%d %b}" for a in unplanted]}


def tune(daily, spikes, method, start):
    best = None
    for smooth in GRID["smooth_days"]:
        for thr in GRID["threshold"]:
            for mc in GRID["min_count"]:
                if method == "static" and smooth > 1:
                    continue
                al = trends.detect_spikes(daily, method, thr, mc, smooth_days=smooth)
                r = score_alerts(al, spikes, start, TUNE_END)
                key = (r["recall"], -r["unplanted"], -(r["mean_delay_days"] or 9))
                if best is None or key > best[0]:
                    best = (key, {"smooth_days": smooth, "threshold": thr, "min_count": mc}, r)
    return best[1], best[2]


def sketch_eval(stream):
    exact = Counter(stream)
    rows = []
    for width in (68, 136, 272, 544):
        cms = trends.CountMinSketch(width=width, depth=5)
        for q in stream:
            cms.add(q)
        errs = [cms.estimate(q) - c for q, c in exact.items()]
        rows.append({"structure": f"Count-Min {width}x5", "counters": width * 5,
                     "mean_abs_error": sum(errs) / len(errs), "max_error": max(errs),
                     "bound_e/w*N": round(2.718 / width * len(stream), 1), "never_under": min(errs) >= 0})
    true_top = [q for q, _ in exact.most_common(10)]
    ss_rows = []
    for k in (50, 100, 200, 400):
        ss = trends.SpaceSaving(k)
        for q in stream:
            ss.add(q)
        own = [q for q, _ in ss.top(10)]
        app_rank = [r["query"] for r in trends.top_queries(stream, 10, k)]
        ss_rows.append({"structure": f"Space-Saving k={k}", "counters": k,
                        "top10_recall_own_counts": len(set(own) & set(true_top)) / 10,
                        "top10_recall_ranked_by_count_min (app)": len(set(app_rank) & set(true_top)) / 10})
    return rows, ss_rows, {"searches": len(stream), "distinct_queries": len(exact)}


def main():
    with app.app_context():
        gt = load_ground_truth(app)
        spam_ids = {s["user_id"] for s in gt["spam_accounts"]}
        spikes = [{"topic": s["topic"], "start": pd.Timestamp(s["start"]), "end": pd.Timestamp(s["end"])}
                  for s in gt["topic_spikes"]]
        full = trends.build_topic_activity()
        clean = full[~full["user_id"].isin(spam_ids)]
        daily = trends.daily_series(clean)
        first_day, last_day = daily.columns.min(), daily.columns.max() + pd.Timedelta(days=1)

        # 1. tune each method on the tuning period, then score on the test period
        rows, chosen = [], {}
        for m in METHODS:
            params, tune_r = tune(daily, spikes, m, first_day)
            al = trends.detect_spikes(daily, m, params["threshold"], params["min_count"],
                                      smooth_days=params["smooth_days"])
            test_r = score_alerts(al, spikes, TUNE_END, last_day)
            chosen[m] = {"params": params, "tune": tune_r, "test": test_r}
            rows.append({"method": m + (" (app)" if m == "robust" else ""), **params,
                         "tune_recall": tune_r["recall"], "tune_unplanted": tune_r["unplanted"],
                         "test_recall": test_r["recall"], "test_precision": test_r["precision"],
                         "test_unplanted": test_r["unplanted"], "test_delay_days": test_r["mean_delay_days"]})

        # 2. the app's own settings (constants in modules/trends.py) on the whole period
        app_alerts = trends.detect_spikes(daily)
        app_all = score_alerts(app_alerts, spikes, first_day, last_day)
        app_test = score_alerts(app_alerts, spikes, TUNE_END, last_day)

        # 3. ablations on the test period with the app settings
        abl = []
        for name, frame, cap in [("app: cap 3/member/day, spam excluded", clean, trends.CAP_PER_USER_DAY),
                                 ("no per-member cap", clean, 0),
                                 ("spam accounts included, no cap", full, 0),
                                 ("spam accounts included, with cap", full, trends.CAP_PER_USER_DAY)]:
            r = score_alerts(trends.detect_spikes(trends.daily_series(frame, cap=cap)), spikes, TUNE_END, last_day)
            abl.append({"variant": name, "recall": r["recall"], "alerts": r["alerts"], "unplanted": r["unplanted"],
                        "precision": r["precision"]})

        # 4. trending rank of the planted topic, 3 and 6 days into the spike
        ranks = []
        for s in spikes:
            for d in (2, 5):
                res = trends.trending_topics(7, as_of=s["start"] + pd.Timedelta(days=d), k=30, activity=clean)
                names = [r["topic"] for r in res["trending"]]
                ranks.append({"spike": s["topic"], "day_of_spike": d + 1,
                              "trending_rank": names.index(s["topic"]) + 1 if s["topic"] in names else "-",
                              "top3": ", ".join(names[:3])})

        # 5. stream sketches on the full search stream
        cms_rows, ss_rows, stream_info = sketch_eval(trends.search_stream(exclude_users=spam_ids))

    body = f"""Planted spikes: {', '.join(f"{s['topic']} ({s['start']:%d %b})" for s in spikes)}.
Tuning period 15 May - 31 Jul (fintech); test period 1 Aug onwards (crispr, ai-regulation).
Daily activity = capped activity units per topic (at most {trends.CAP_PER_USER_DAY} per member per day).

## Spike detectors (each tuned on the tuning period only)
{table(rows, ["method", "smooth_days", "threshold", "min_count", "tune_recall", "tune_unplanted", "test_recall",
              "test_precision", "test_unplanted", "test_delay_days"])}

`static` = day count compared with the topic's overall average (a naive baseline that also looks into the
future). `zscore` = mean/standard deviation of the previous 28 days. `ewma` = exponentially weighted mean
and variance. `robust` = median/MAD of the previous 28 days (the app).

## App settings over the whole period
Settings: robust, smoothing {trends.SPIKE_SMOOTH_DAYS} days, threshold {trends.SPIKE_THRESHOLD},
minimum {trends.SPIKE_MIN_COUNT} units. Recall {app_all['recall']:.2f}, {app_all['alerts']} alerts,
{app_all['unplanted']} unplanted, mean delay {app_all['mean_delay_days']} days.
Unplanted alerts: {', '.join(app_all['unplanted_list']) or 'none'}.

## Ablation (test period, app settings)
{table(abl, ["variant", "recall", "alerts", "unplanted", "precision"])}

## Trending topics during the planted spikes (7-day window)
{table(ranks, ["spike", "day_of_spike", "trending_rank", "top3"])}

## Trending searches: stream sketches vs exact counting
Stream: {stream_info['searches']} searches, {stream_info['distinct_queries']} distinct normalised queries.

{table(cms_rows, ["structure", "counters", "mean_abs_error", "max_error", "bound_e/w*N", "never_under"])}

{table(ss_rows, ["structure", "counters", "top10_recall_own_counts", "top10_recall_ranked_by_count_min (app)"])}

The app keeps k=200 Space-Saving candidates and a 272x5 Count-Min Sketch. On this small stream the memory saving is
modest (1,560 counters vs {stream_info['distinct_queries']} distinct queries); the benefit grows with the stream, because
the summaries stay the same size however many searches arrive.
"""
    results = {"detectors": chosen, "app_all": app_all, "app_test": app_test, "ablation": abl,
               "trending_ranks": ranks, "count_min": cms_rows, "space_saving": ss_rows, "stream": stream_info}
    write_report("eval_trends", "F7 trend and spike detection", body, results)
    print(body)


if __name__ == "__main__":
    main()
