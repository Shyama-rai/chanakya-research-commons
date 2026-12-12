# F6 recommendation evaluation

Generated 2026-12-06T12:00:26 by `python evaluation/eval_recommendations.py`.

## 1. Paper recommendations (temporal hold-out)

63 members, 398 hidden (most recent) saves. Top-10 lists.

| method | P@10 | Recall@10 | NDCG@10 | HitRate@10 | coverage |
|---|---|---|---|---|---|
| random | 0.002 | 0.001 | 0.001 | 0.016 | 0.292 |
| popular | 0.143 | 0.247 | 0.229 | 0.746 | 0.080 |
| content | 0.043 | 0.072 | 0.062 | 0.317 | 0.152 |
| cf | 0.103 | 0.159 | 0.169 | 0.603 | 0.160 |
| content_x_popularity | 0.156 | 0.282 | 0.275 | 0.857 | 0.144 |
| linear | 0.110 | 0.195 | 0.179 | 0.683 | 0.163 |
| hybrid | 0.160 | 0.289 | 0.285 | 0.857 | 0.146 |
| cold_start | 0.154 | 0.280 | 0.269 | 0.889 | 0.140 |

* **popular**: most-saved papers in the member's department and overall (non-personalised baseline)
* **content**: taste vector from interests + saved papers (TF-IDF/LSA cosine similarity)
* **cf**: item-based collaborative filtering (cosine similarity of co-save patterns)
* **content_x_popularity**: "popular within your topics" = content score x popularity
* **linear**: the first design, 0.5 content + 0.35 CF + 0.15 popularity. It lost to plain popularity,
  because members mostly save the well-known papers of their own topics, which neither content
  nor global popularity captures alone. This motivated the final design:
* **hybrid** (used in the app): 0.8 content_x_popularity + 0.2 CF
* **cold_start**: declared interests x popularity only, no history at all (strategy for new members)
* **coverage**: share of the catalogue that appears in at least one list (higher = less 'filter bubble')

Popularity has a floor of 0.2, so a relevant paper that nobody has saved yet can still be recommended
(without it such papers score exactly 0). This costs a little accuracy on this benchmark, which only
rewards already-popular papers, but is necessary for new content.

**Hybrid weights were chosen on a separate validation split** (the 20% of saves just before the test
period), then evaluated once on the test period:

| topical_weight | cf_weight | valid_P@10 | valid_HitRate@10 |
|---|---|---|---|
| 1.000 | 0.000 | 0.073 | 0.476 |
| 0.800 | 0.200 | 0.079 | 0.540 |
| 0.600 | 0.400 | 0.076 | 0.508 |
| 0.400 | 0.600 | 0.079 | 0.508 |

The cold-start result is high because synthetic members' declared interests match their saving
behaviour more closely than real members' would.

## 2. "Members who saved this also saved" (FP-Growth vs planted bundles)

The generator planted 48 bundles of 3 papers (144 paper pairs) that members tend to save together.

| method | rules | pairs | bundle_recall | precision@144 |
|---|---|---|---|---|
| fp_growth (confidence x support) | 1998 | 1052 | 0.715 | 0.389 |
| fp_growth (ranked by lift) | 1998 | 1052 | 0.715 | 0.278 |
| cooccurrence_baseline |  | 36125 | 0.924 | 0.340 |

FP-Growth keeps only pairs saved together by >= 3 members with confidence >= 0.3 and lift > 1.
precision@144 = share of the top-144 strongest pairs that are planted bundle pairs.
Ranking rules by confidence x support beats ranking by lift (lift over-rewards rare papers) and beats raw
co-occurrence counts. Precision cannot reach 1.0: popular papers of the same topic are also genuinely
saved together, and those rules are useful even though they were not planted.

## 3. People recommendations (hidden follow links)

59 members, 108 hidden follows,
6 Louvain communities in the training graph.

| method | P@5 | Recall@10 | HitRate@10 |
|---|---|---|---|
| random | 0.027 | 0.153 | 0.254 |
| popular | 0.051 | 0.260 | 0.407 |
| same_department | 0.186 | 0.610 | 0.763 |
| interests_only | 0.203 | 0.689 | 0.831 |
| full | 0.210 | 0.675 | 0.814 |

* **interests_only**: cosine similarity of interest/activity vectors + shared-tag Jaccard
* **full** (used in the app): interests_only + same Louvain community bonus

