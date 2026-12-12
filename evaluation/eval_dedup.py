"""
Evaluate F5 near-duplicate detection (MinHash + LSH) against the 40 planted duplicate pairs.

Only planted pairs are labelled, so precision is measured on predicted pairs that involve a
planted duplicate record (for those we know the correct partner). Other predicted pairs are
duplicates that already existed in the real external data (e.g. a preprint and its journal
version); they are listed for manual inspection.

    python evaluation/eval_dedup.py
"""
import time

from common import load_ground_truth, prf, table, write_report

from app import app
from modules import dedup


def main():
    with app.app_context():
        gt = load_ground_truth(app)
        records = dedup.load_records()
    titles = {r["id"]: r["title"] for r in records}
    truth = {tuple(sorted((d["duplicate_id"], d["original_id"]))) for d in gt["duplicates"]}
    planted = {d["duplicate_id"] for d in gt["duplicates"]}

    t = time.perf_counter()
    pairs, stats = dedup.detect_duplicates(records, threshold=0.0, return_stats=True)
    seconds = time.perf_counter() - t

    rows = []
    for th in (0.5, 0.6, 0.7, 0.8, 0.9):
        pred = {(a, b) for a, b, s, _ in pairs if s >= th}
        touching = {p for p in pred if p[0] in planted or p[1] in planted}
        m = prf(touching, truth)
        rows.append({"method": f"MinHash+LSH, threshold {th}", "precision": m["precision"], "recall": m["recall"],
                     "f1": m["f1"], "found": m["tp"], "other_pairs": len(pred - touching)})
    base = set(dedup.exact_title_baseline(records))
    touching = {p for p in base if p[0] in planted or p[1] in planted}
    m = prf(touching, truth)
    rows.append({"method": "Baseline: identical normalised title", "precision": m["precision"], "recall": m["recall"],
                 "f1": m["f1"], "found": m["tp"], "other_pairs": len(base - touching)})
    for r in rows:
        print(r)

    chosen = {(a, b): (s, d) for a, b, s, d in pairs if s >= 0.6}
    missed = sorted(truth - set(chosen))
    natural = [(a, b, s, d) for (a, b), (s, d) in chosen.items() if a not in planted and b not in planted]
    perturb_recall = {}
    for d in gt["duplicates"]:
        key = tuple(sorted((d["duplicate_id"], d["original_id"])))
        for p in d["perturbations"]:
            hit, tot = perturb_recall.get(p, (0, 0))
            perturb_recall[p] = (hit + (key in chosen), tot + 1)

    body = f"""Records compared: {stats['records']}. Candidate pairs produced by LSH: {stats['candidates']}
out of {stats['all_pairs']:,} possible pairs ({stats['candidates'] / stats['all_pairs']:.3%}); time {seconds:.2f}s.
The app uses threshold **0.6**.

{table(rows, ["method", "precision", "recall", "f1", "found", "other_pairs"])}

`other_pairs` = pairs that do not involve a planted record: duplicates that already exist in the external data.

### Recall by type of planted change (threshold 0.6)

{table([{"change": k, "found": f"{h}/{n}", "recall": h / n} for k, (h, n) in sorted(perturb_recall.items())], ["change", "found", "recall"])}

### Missed planted duplicates

{chr(10).join(f"- {titles[b][:90]!r} vs {titles[a][:90]!r}" for a, b in missed) or "None"}

### Duplicates found in the real external data (manual inspection)

{chr(10).join(f"- score {s:.2f}: {titles[a][:70]!r} / {titles[b][:70]!r}" for a, b, s, _ in natural[:20]) or "None"}
"""
    write_report("eval_dedup", "F5 near-duplicate detection evaluation", body,
                 {"stats": stats, "results": rows, "missed": missed, "natural_pairs": len(natural)})


if __name__ == "__main__":
    main()
