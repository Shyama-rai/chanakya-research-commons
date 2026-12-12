"""
Evaluate F5 author entity resolution against the planted author name variants.

Each planted duplicate paper lists its authors written differently ("Y. LeCun", "LeCun, Yann"...).
The ground truth gives the true author for every such mention. The resolver must link each
variant to the right author WITHOUT using the duplicate papers' own links.

    python evaluation/eval_entity_resolution.py
"""
from collections import defaultdict

from common import load_ground_truth, table, write_report

from app import app
from modules import entity_resolution as er


def main():
    with app.app_context():
        gt = load_ground_truth(app)
        dup_papers = {d["duplicate_id"] for d in gt["duplicates"]}
        index, topics = er.build_index_from_db(exclude_papers=dup_papers)

    by_paper = defaultdict(list)
    for v in gt["author_variants"]:
        by_paper[v["paper_id"]].append(v)

    outcome = {m: {"changed": [0, 0, 0], "unchanged": [0, 0, 0]} for m in ("model", "baseline")}
    examples, errors = [], []
    for pid, mentions in by_paper.items():
        names = [m["raw_name"] for m in sorted(mentions, key=lambda m: m["position"])]
        for m in mentions:
            group = "changed" if m["changed"] else "unchanged"
            others = [n for n in names if n != m["raw_name"]]
            aid, score, reason = er.resolve_mention(index, m["raw_name"], others, topics.get(pid, set()))
            k = 0 if aid == m["true_author_id"] else (2 if aid is None else 1)
            outcome["model"][group][k] += 1
            if k == 0 and m["changed"] and len(examples) < 12:
                examples.append(f"`{m['raw_name']}` -> {index.names[aid]} (score {score:.2f})")
            if k == 1:
                errors.append(f"`{m['raw_name']}` linked to {index.names[aid]}, truth {m['true_name']}")
            b = er.exact_match_baseline(index, m["raw_name"])
            outcome["baseline"][group][0 if b == m["true_author_id"] else (2 if b is None else 1)] += 1

    rows = []
    for method, groups in outcome.items():
        for group, (c, w, u) in groups.items():
            rows.append({"method": method, "mentions": group, "correct": c, "wrong": w, "unlinked": u,
                         "precision": c / (c + w) if c + w else 0.0, "recall": c / (c + w + u) if c + w + u else 0.0})
            print(rows[-1])

    body = f"""Mentions evaluated: {sum(len(v) for v in by_paper.values())} author mentions on {len(by_paper)} duplicate papers.
`changed` = the name was rewritten (the hard case); `unchanged` = written exactly as in the original.

{table(rows, ["method", "mentions", "correct", "wrong", "unlinked", "precision", "recall"])}

* **model**: blocking on surname keys -> name compatibility (initials, reversed order, missing middle
  names, split surnames) + co-author overlap + topic overlap; links only confident, unambiguous matches.
* **baseline**: link only when the normalised full name matches exactly one known author.

Precision = correct / linked. Recall = correct / all mentions. Leaving a mention unlinked is preferred
over a wrong link.

### Examples of resolved variants

{chr(10).join("- " + e for e in examples)}

### Wrong links

{chr(10).join("- " + e for e in errors) or "None"}
"""
    write_report("eval_entity_resolution", "F5 author entity resolution evaluation", body, {"results": rows})


if __name__ == "__main__":
    main()
