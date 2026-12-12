"""Shared helpers for evaluation scripts: metrics, ground truth loading, report writing."""
import json
import math
import os
import sys
from datetime import datetime

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)
REPORTS = os.path.join(ROOT, "reports")


def load_ground_truth(app):
    path = os.path.join(app.config["GROUND_TRUTH_DIR"], "ground_truth.json")
    if not os.path.exists(path):
        raise SystemExit("No ground truth found. Run: python scripts/build_dataset.py --yes")
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


# ----- ranking metrics (binary relevance) ------------------------------------
def precision_at_k(ranked, relevant, k):
    return sum(1 for d in ranked[:k] if d in relevant) / k


def recall_at_k(ranked, relevant, k):
    return sum(1 for d in ranked[:k] if d in relevant) / len(relevant) if relevant else 0.0


def ndcg_at_k(ranked, relevant, k):
    """Normalised Discounted Cumulative Gain: rewards relevant items near the top."""
    dcg = sum(1 / math.log2(i + 2) for i, d in enumerate(ranked[:k]) if d in relevant)
    ideal = sum(1 / math.log2(i + 2) for i in range(min(len(relevant), k)))
    return dcg / ideal if ideal else 0.0


def reciprocal_rank(ranked, relevant):
    for i, d in enumerate(ranked):
        if d in relevant:
            return 1 / (i + 1)
    return 0.0


def hit_at_k(ranked, relevant, k):
    return 1.0 if any(d in relevant for d in ranked[:k]) else 0.0


def mean(values):
    values = list(values)
    return sum(values) / len(values) if values else 0.0


def prf(predicted, truth):
    tp = len(predicted & truth)
    p = tp / len(predicted) if predicted else 0.0
    r = tp / len(truth) if truth else 0.0
    f = 2 * p * r / (p + r) if p + r else 0.0
    return {"precision": round(p, 3), "recall": round(r, 3), "f1": round(f, 3), "tp": tp,
            "predicted": len(predicted), "truth": len(truth)}


# ----- reports -----------------------------------------------------------------
def table(rows, columns):
    lines = ["| " + " | ".join(columns) + " |", "|" + "---|" * len(columns)]
    for r in rows:
        lines.append("| " + " | ".join(_fmt(r.get(c, "")) for c in columns) + " |")
    return "\n".join(lines)


def _fmt(v):
    return f"{v:.3f}" if isinstance(v, float) else str(v)


def write_report(name, title, markdown_body, results):
    os.makedirs(REPORTS, exist_ok=True)
    stamp = datetime.now().isoformat(timespec="seconds")
    with open(os.path.join(REPORTS, f"{name}.md"), "w", encoding="utf-8") as fh:
        fh.write(f"# {title}\n\nGenerated {stamp} by `python evaluation/{name}.py`.\n\n{markdown_body}\n")
    with open(os.path.join(REPORTS, f"{name}.json"), "w", encoding="utf-8") as fh:
        json.dump({"generated_at": stamp, **results}, fh, indent=2, default=str)
    print(f"\nReport written: reports/{name}.md and reports/{name}.json")
