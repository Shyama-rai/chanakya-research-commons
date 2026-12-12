"""
Evaluate F7 spam / abnormal-activity flags against the planted accounts
(3 promotional spammers, 2 subtle spammers, 1 scraper bot).

Detectors compared
  baseline_volume   flag the 6 members with the most activity events (naive "too active" rule)
  content_rule      links or advertising in most of a member's texts
  robust_z          any behaviour feature >= 3.5 robust spreads above typical members
  isolation_forest  top 10% Isolation Forest anomaly scores
  app               content_rule OR (robust_z AND isolation_forest AND NOT well-received)  - the app's flags
                    (well-received = 3+ posts/comments and >= 0.5 upvotes per item; added after a very active,
                    well-liked faculty member was flagged in a deployment run)

Hard test: the same detectors with the content features removed (links, advertising words, duplicated
text), i.e. spammers who learned to write "normal" text. Only behaviour remains.

Metrics: precision, recall, F1 of the flagged set; average precision (AP) of the ranking score; recall per
spam kind.

    python evaluation/eval_spam.py
"""
import numpy as np
from common import load_ground_truth, prf, table, write_report
from sklearn.metrics import average_precision_score

from app import app
from modules import spam

BEHAVIOUR = ["content_per_day", "follow_burst", "peak_hour", "night_share", "engagement_gap"]


def evaluate(name, flagged_ids, scores, truth, kinds, uids):
    r = prf(set(flagged_ids), truth)
    y = np.array([1 if u in truth else 0 for u in uids])
    ap = average_precision_score(y, [scores.get(u, 0.0) for u in uids]) if y.any() else 0.0
    per_kind = {}
    for kind in sorted(set(kinds.values())):
        ids = {u for u, k in kinds.items() if k == kind}
        per_kind[kind] = f"{len(ids & set(flagged_ids))}/{len(ids)}"
    return {"detector": name, **r, "avg_precision": round(float(ap), 3), **per_kind}


def run(df, truth, kinds, features, label):
    uids = list(df.index)
    z = spam.robust_z(df, features)
    iso = spam.isolation_scores(df, features)
    extreme = z.max(axis=1)
    use_content = "links_share" in features
    content = spam.content_rule(df) if use_content else (extreme < -1e9)
    iso_flag = iso >= iso.quantile(0.9)
    z_flag = extreme >= spam.ROBUST_Z
    well_received = (df["items"] >= spam.CONTENT_MIN_ITEMS) & (df["upvotes_received"] >= 0.5 * df["items"])
    app_flag = content | (z_flag & iso_flag & ~well_received)
    app_score = (0.5 * iso + 0.5 * np.clip(extreme / (2 * spam.ROBUST_Z), 0, 1)).where(~content, np.maximum(iso, 0.9))
    volume = df["events"].astype(float)
    rows = [
        evaluate(f"baseline_volume{label}", list(volume.nlargest(len(truth)).index), volume.to_dict(), truth, kinds, uids),
        evaluate(f"content_rule{label}", list(df.index[content]), content.astype(float).to_dict(), truth, kinds, uids),
        evaluate(f"robust_z{label}", list(df.index[z_flag]), extreme.to_dict(), truth, kinds, uids),
        evaluate(f"isolation_forest{label}", list(df.index[iso_flag]), iso.to_dict(), truth, kinds, uids),
        evaluate(f"app{label}", list(df.index[app_flag]), app_score.to_dict(), truth, kinds, uids),
    ]
    if not use_content:
        rows = [r for r in rows if not r["detector"].startswith("content_rule")]
    false_pos = [df.loc[u, "name"] for u in df.index[app_flag] if u not in truth]
    return rows, false_pos


def main():
    with app.app_context():
        gt = load_ground_truth(app)
        kinds = {s["user_id"]: s["kind"] for s in gt["spam_accounts"]}
        truth = set(kinds)
        df = spam.member_features()
        main_rows, fp = run(df, truth, kinds, spam.FEATURES, "")
        hard_rows, hard_fp = run(df, truth, kinds, BEHAVIOUR, " (behaviour only)")
        flagged = spam.score_members(df)
        examples = [{"member": df.loc[u, "name"], "truth": kinds.get(u, "regular"),
                     "reasons": "; ".join(flagged.loc[u, "reasons"])[:160]}
                    for u in flagged.index[flagged["flagged"]]]

    cols = ["detector", "precision", "recall", "f1", "avg_precision", "promo_spam", "subtle_spam", "scraper_bot"]
    body = f"""Members scored: {len(df)} (admins excluded). Planted: {len(truth)} accounts
(3 promotional spammers, 2 subtle spammers, 1 scraper bot).

## All features
{table(main_rows, cols)}

App false positives: {', '.join(fp) or 'none'}.

## Hard test: behaviour features only (spammers who write normal-looking text)
{table(hard_rows, [c for c in cols])}

App false positives in the hard test: {', '.join(hard_fp) or 'none'}.

## Reasons shown to admins
{table(examples, ["member", "truth", "reasons"])}
"""
    write_report("eval_spam", "F7 spam and abnormal-activity flags", body,
                 {"all_features": main_rows, "behaviour_only": hard_rows, "false_positives": fp,
                  "hard_false_positives": hard_fp, "examples": examples})
    print(body)


if __name__ == "__main__":
    main()
