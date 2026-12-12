"""
Evaluate F6 recommendations against held-out data and planted ground truth.

1. Paper recommendations - temporal hold-out
   For every regular member with >= 5 saves, the most recent 20% of saves are hidden.
   Models are trained on everything else; we check whether the hidden papers appear
   in the top 10. Baselines: random and most-popular. Also tested: "cold start",
   where the model may only use the member's declared interests (no history).
2. "Also saved" - FP-Growth association rules vs the 48 planted co-save bundles.
3. People recommendations - 20% of each member's follow links are hidden; can we
   predict them? Baselines: random, most-followed, same department.

    python evaluation/eval_recommendations.py
"""
import random
from collections import Counter, defaultdict

from common import (hit_at_k, load_ground_truth, mean, ndcg_at_k, precision_at_k, recall_at_k, table,
                    write_report)

from app import app
from models import Comment, FollowUser, Post, User, db
from modules import recommendations as rec
from modules.search import get_index

K = 10


def temporal_split(saves, idx, excluded):
    """Hide each eligible member's most recent 20% of saves."""
    train, test = {}, {}
    for uid, items in saves.items():
        items = [i for i in items if i in idx.paper_row]
        if uid in excluded or len(set(items)) < 5:
            train[uid] = items
            continue
        n_test = max(1, round(0.2 * len(items)))
        train[uid] = items[:-n_test]
        test[uid] = set(items[-n_test:]) - set(train[uid])
    return train, {u: t for u, t in test.items() if t}


def select_weights(idx, saves, profiles, excluded):
    """Choose the hybrid weights on a VALIDATION split (the period just before the test period),
    so the reported test scores are not tuned on the test data."""
    train_full, _ = temporal_split(saves, idx, excluded)
    train, valid = temporal_split(train_full, idx, excluded)
    rows = []
    for w in (1.0, 0.8, 0.6, 0.4):
        rec.HYBRID_TOPICAL_W, rec.HYBRID_CF_W = w, round(1 - w, 2)
        model = rec.PaperRecommender(idx, train, profiles)
        recs = {u: [i for i, _ in model.recommend(u, K)] for u in valid}
        rows.append({"topical_weight": w, "cf_weight": round(1 - w, 2),
                     "valid_P@10": mean(precision_at_k(recs[u], valid[u], K) for u in valid),
                     "valid_HitRate@10": mean(hit_at_k(recs[u], valid[u], K) for u in valid)})
        print(f"validation topical={w} cf={1 - w:.1f}  P@10={rows[-1]['valid_P@10']:.3f}  Hit={rows[-1]['valid_HitRate@10']:.3f}")
    best = max(rows, key=lambda r: (round(r["valid_P@10"], 3), r["valid_HitRate@10"]))
    rec.HYBRID_TOPICAL_W, rec.HYBRID_CF_W = best["topical_weight"], best["cf_weight"]
    return rows, best


def evaluate_papers(idx, gt, rng):
    excluded = {a["user_id"] for a in gt["spam_accounts"]} | set(gt["newcomers"])
    saves = {u: [i for i, _ in rows] for u, rows in rec.load_saves().items()}
    profiles = rec.load_profiles()
    weight_rows, best = select_weights(idx, saves, profiles, excluded)
    train, test = temporal_split(saves, idx, excluded)
    model = rec.PaperRecommender(idx, train, profiles)

    results, all_items = {}, list(idx.paper_ids)
    for method in ["random", "popular", "content", "cf", "content_x_popularity", "linear", "hybrid", "cold_start"]:
        recs = {}
        for uid in test:
            if method == "random":
                pool = [i for i in all_items if i not in set(train[uid])]
                recs[uid] = [int(x) for x in rng.sample(pool, K)]
            else:
                recs[uid] = [i for i, _ in model.recommend(uid, K, method)]
        results[method] = {
            "P@10": mean(precision_at_k(recs[u], test[u], K) for u in test),
            "Recall@10": mean(recall_at_k(recs[u], test[u], K) for u in test),
            "NDCG@10": mean(ndcg_at_k(recs[u], test[u], K) for u in test),
            "HitRate@10": mean(hit_at_k(recs[u], test[u], K) for u in test),
            "coverage": len({i for r in recs.values() for i in r}) / len(all_items),
        }
        print(f"papers  {method:11s} " + "  ".join(f"{k}={v:.3f}" for k, v in results[method].items()))
    return results, {"users_evaluated": len(test), "hidden_saves": sum(len(t) for t in test.values()),
                     "weight_selection": weight_rows, "chosen_weights": best}


def evaluate_rules(idx, gt):
    canon = rec.canonical_map()
    user_items = {u: [i for i, _ in rows] for u, rows in rec.load_saves().items()}
    rules = rec.mine_association_rules(user_items)
    bundle_pairs = set()
    for b in gt["co_save_bundles"]:
        ids = [canon.get(i, i) for i in b["paper_ids"]]
        for a in range(len(ids)):
            for c in range(a + 1, len(ids)):
                bundle_pairs.add(frozenset((ids[a], ids[c])))
    def ranked_pairs(order):
        pairs = []
        for r in rules.sort_values(order, ascending=False).itertuples():
            p = frozenset((r.antecedent, r.consequent))
            if p not in pairs:
                pairs.append(p)
        return pairs

    rule_pairs = ranked_pairs("score")
    lift_pairs = ranked_pairs("lift")
    co = Counter()
    for items in user_items.values():
        s = sorted(set(items))
        for a in range(len(s)):
            for c in range(a + 1, len(s)):
                co[frozenset((s[a], s[c]))] += 1
    n = len(bundle_pairs)
    co_top = [p for p, _ in co.most_common(n)]
    out = {
        "fp_growth (confidence x support)": {"rules": len(rules), "pairs": len(rule_pairs),
                                             "bundle_recall": len(set(rule_pairs) & bundle_pairs) / n,
                                             f"precision@{n}": len(set(rule_pairs[:n]) & bundle_pairs) / n},
        "fp_growth (ranked by lift)": {"rules": len(rules), "pairs": len(lift_pairs),
                                       "bundle_recall": len(set(lift_pairs) & bundle_pairs) / n,
                                       f"precision@{n}": len(set(lift_pairs[:n]) & bundle_pairs) / n},
        "cooccurrence_baseline": {"pairs": len(co), "bundle_recall": len(set(co) & bundle_pairs) / n,
                                  f"precision@{n}": len(set(co_top) & bundle_pairs) / n},
    }
    for k, v in out.items():
        print(f"rules   {k:34s} " + "  ".join(f"{a}={b:.3f}" if isinstance(b, float) else f"{a}={b}" for a, b in v.items()))
    return out, n


def evaluate_people(idx, gt, rng):
    excluded = {a["user_id"] for a in gt["spam_accounts"]}
    # ORDER BY (members in the order they joined): the random baseline samples from this list with a fixed seed, so
    # its order must not depend on the database. It is the order SQLite returned, so earlier results are unchanged.
    regular = [u for (u,) in db.session.query(User.id).order_by(User.created_at, User.id) if u not in excluded]
    follows = [(a, b) for a, b in db.session.query(FollowUser.follower_id, FollowUser.followed_id)
               if a not in excluded and b not in excluded]
    by_user = defaultdict(list)
    for a, b in follows:
        by_user[a].append(b)
    hidden = {}
    for uid in sorted(by_user):
        targets = sorted(by_user[uid])
        if len(targets) >= 5:
            hidden[uid] = set(rng.sample(targets, max(1, round(0.2 * len(targets)))))
    train = [(a, b) for a, b in follows if b not in hidden.get(a, set())]
    comments = [(a, b) for a, b in db.session.query(Comment.user_id, Post.user_id).join(Post, Post.id == Comment.post_id)
                if a not in excluded and b not in excluded]
    model = rec.PeopleRecommender(idx, rec.load_profiles(), train, comments)
    results = {}
    for method in ["random", "popular", "same_department", "interests_only", "full"]:
        recs = {}
        for uid in hidden:
            if method == "random":
                recs[uid] = rng.sample(model.candidates(uid, regular), K)
            else:
                recs[uid] = model.recommend(uid, regular, K, method)
        results[method] = {
            "P@5": mean(precision_at_k(recs[u], hidden[u], 5) for u in hidden),
            "Recall@10": mean(recall_at_k(recs[u], hidden[u], K) for u in hidden),
            "HitRate@10": mean(hit_at_k(recs[u], hidden[u], K) for u in hidden),
        }
        print(f"people  {method:15s} " + "  ".join(f"{k}={v:.3f}" for k, v in results[method].items()))
    return results, {"users_evaluated": len(hidden), "hidden_follows": sum(len(h) for h in hidden.values()),
                     "communities": len(set(model.community.values()))}


def main():
    rng = random.Random(42)
    with app.app_context():
        gt = load_ground_truth(app)
        idx = get_index(force_refresh=True)
        paper_res, paper_info = evaluate_papers(idx, gt, rng)
        rule_res, n_bundle_pairs = evaluate_rules(idx, gt)
        people_res, people_info = evaluate_people(idx, gt, rng)

    body = f"""## 1. Paper recommendations (temporal hold-out)

{paper_info['users_evaluated']} members, {paper_info['hidden_saves']} hidden (most recent) saves. Top-10 lists.

{table([{"method": m, **v} for m, v in paper_res.items()], ["method", "P@10", "Recall@10", "NDCG@10", "HitRate@10", "coverage"])}

* **popular**: most-saved papers in the member's department and overall (non-personalised baseline)
* **content**: taste vector from interests + saved papers (TF-IDF/LSA cosine similarity)
* **cf**: item-based collaborative filtering (cosine similarity of co-save patterns)
* **content_x_popularity**: "popular within your topics" = content score x popularity
* **linear**: the first design, 0.5 content + 0.35 CF + 0.15 popularity. It lost to plain popularity,
  because members mostly save the well-known papers of their own topics, which neither content
  nor global popularity captures alone. This motivated the final design:
* **hybrid** (used in the app): {paper_info['chosen_weights']['topical_weight']} content_x_popularity + {paper_info['chosen_weights']['cf_weight']} CF
* **cold_start**: declared interests x popularity only, no history at all (strategy for new members)
* **coverage**: share of the catalogue that appears in at least one list (higher = less 'filter bubble')

Popularity has a floor of 0.2, so a relevant paper that nobody has saved yet can still be recommended
(without it such papers score exactly 0). This costs a little accuracy on this benchmark, which only
rewards already-popular papers, but is necessary for new content.

**Hybrid weights were chosen on a separate validation split** (the 20% of saves just before the test
period), then evaluated once on the test period:

{table(paper_info['weight_selection'], ["topical_weight", "cf_weight", "valid_P@10", "valid_HitRate@10"])}

The cold-start result is high because synthetic members' declared interests match their saving
behaviour more closely than real members' would.

## 2. "Members who saved this also saved" (FP-Growth vs planted bundles)

The generator planted 48 bundles of 3 papers ({n_bundle_pairs} paper pairs) that members tend to save together.

{table([{"method": m, **v} for m, v in rule_res.items()], ["method"] + list(next(iter(rule_res.values())).keys()))}

FP-Growth keeps only pairs saved together by >= 3 members with confidence >= 0.3 and lift > 1.
precision@{n_bundle_pairs} = share of the top-{n_bundle_pairs} strongest pairs that are planted bundle pairs.
Ranking rules by confidence x support beats ranking by lift (lift over-rewards rare papers) and beats raw
co-occurrence counts. Precision cannot reach 1.0: popular papers of the same topic are also genuinely
saved together, and those rules are useful even though they were not planted.

## 3. People recommendations (hidden follow links)

{people_info['users_evaluated']} members, {people_info['hidden_follows']} hidden follows,
{people_info['communities']} Louvain communities in the training graph.

{table([{"method": m, **v} for m, v in people_res.items()], ["method", "P@5", "Recall@10", "HitRate@10"])}

* **interests_only**: cosine similarity of interest/activity vectors + shared-tag Jaccard
* **full** (used in the app): interests_only + same Louvain community bonus
"""
    write_report("eval_recommendations", "F6 recommendation evaluation", body,
                 {"papers": paper_res, "papers_info": paper_info, "rules": rule_res,
                  "people": people_res, "people_info": people_info})


if __name__ == "__main__":
    main()
