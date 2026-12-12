"""
F6 Recommendations.

Papers for a member:
  * CONTENT-BASED: build a "taste vector" from the member's declared interests and
    the LSA concept vectors of papers they saved; papers whose vectors point the
    same way (cosine similarity) are on the member's topics.
  * POPULARITY: how many members saved a paper.
  * TOPIC-AWARE POPULARITY = content x popularity: well-known papers *within the
    member's own topics* (plain popularity ignores topics; plain content cannot tell
    a classic from an obscure paper on the same topic).
  * ITEM-BASED COLLABORATIVE FILTERING: two papers are similar if the same members
    saved both (cosine similarity of their columns in the member x paper save
    matrix). Recommend papers similar to what the member already saved.
  Hybrid = 0.8 * topic-aware popularity + 0.2 * collaborative filtering
  (weights chosen on a validation split; the first, linear design scored lower).
  Cold start (no saves yet): declared interests x popularity.

"Members who saved this also saved":
  * FP-GROWTH association rules (A -> B with support, confidence and lift)
    mined from every member's saved set; fallback to plain co-occurrence counts,
    then to the most similar papers by content, so every item shows something.

People to connect with:
  * cosine similarity of members' interest/activity vectors
  * + Jaccard overlap of their interest tags
  * + same research community (Louvain community detection on the follow and
    discussion graph).
"""
from collections import Counter, defaultdict

import networkx as nx
import numpy as np
import pandas as pd
from scipy import sparse
from sklearn.preprocessing import normalize
from sqlalchemy import func
from sqlalchemy.orm import aliased

from models import (Comment, FollowUser, Paper, Post, SavedPaper, SpamFlag, Tag, User, db, user_tags)

CONTENT_W, CF_W, POP_W = 0.5, 0.35, 0.15     # used only by the 'linear' variant in the evaluation
HYBRID_TOPICAL_W, HYBRID_CF_W = 0.8, 0.2   # chosen on a validation split (evaluation/eval_recommendations.py)
POP_FLOOR = 0.2   # never-saved papers keep 20% of the popularity weight


# ---------------------------------------------------------------------------
# Phase 2 helper (kept for compatibility): plain co-occurrence counting
# ---------------------------------------------------------------------------
def also_saved(paper_id, limit=5):
    """[(paper, shared_saver_count)] for papers co-saved with paper_id."""
    this_save, other_save = aliased(SavedPaper), aliased(SavedPaper)
    rows = (db.session.query(other_save.paper_id, func.count(other_save.user_id).label("n"))
            .join(this_save, this_save.user_id == other_save.user_id)
            .filter(this_save.paper_id == paper_id, other_save.paper_id != paper_id)
            .group_by(other_save.paper_id)
            .order_by(func.count(other_save.user_id).desc(), other_save.paper_id)
            .limit(limit).all())
    papers = {p.id: p for p in Paper.query.filter(Paper.id.in_([r[0] for r in rows])).all()}
    return [(papers[pid], n) for pid, n in rows if pid in papers]


# ---------------------------------------------------------------------------
# Data helpers
# ---------------------------------------------------------------------------
def canonical_map():
    return {pid: (cid or pid) for pid, cid in db.session.query(Paper.id, Paper.canonical_id)}


def load_saves():
    """{user_id: [(canonical_paper_id, saved_at), ...]} oldest first."""
    canon = canonical_map()
    saves = defaultdict(list)
    for uid, pid, when in db.session.query(SavedPaper.user_id, SavedPaper.paper_id, SavedPaper.saved_at).order_by(
            SavedPaper.saved_at):
        saves[uid].append((canon.get(pid, pid), when))
    return saves


def load_profiles():
    """{user_id: {"text": interests + tags, "dept": ..., "tags": set}}"""
    tags = defaultdict(set)
    for uid, name in db.session.query(user_tags.c.user_id, Tag.name).join(Tag, Tag.id == user_tags.c.tag_id):
        tags[uid].add(name)
    profiles = {}
    for u in User.query.order_by(User.id):
        t = " ".join(x.replace("-", " ") for x in sorted(tags[u.id]))
        profiles[u.id] = {"text": f"{t} {t} {u.research_interests or ''}", "dept": u.department, "tags": tags[u.id]}
    return profiles


def minmax(x):
    if x.size == 0:
        return x
    lo, hi = float(x.min()), float(x.max())
    return (x - lo) / (hi - lo) if hi > lo else np.zeros_like(x)


# ---------------------------------------------------------------------------
# Paper recommender
# ---------------------------------------------------------------------------
class PaperRecommender:
    def __init__(self, idx, user_items, profiles, weights=(CONTENT_W, CF_W, POP_W)):
        """
        idx:        SearchIndex (paper ids + LSA vectors)
        user_items: {user_id: iterable of canonical paper ids the user saved}
        profiles:   {user_id: {"text", "dept", "tags"}}
        """
        self.idx, self.profiles, self.weights = idx, profiles, weights
        self.items = idx.paper_ids
        self.col = idx.paper_row
        self.user_items = {u: [i for i in items if i in self.col] for u, items in user_items.items()}
        users = sorted(self.user_items)
        self.urow = {u: r for r, u in enumerate(users)}
        self._interest_cache = {}
        if len(self.items) == 0 or not users:  # empty platform: nothing to recommend yet
            self.X = sparse.csr_matrix((len(users), len(self.items)), dtype=np.float32)
            self.item_sim = np.zeros((len(self.items), len(self.items)), dtype=np.float32)
            self.global_pop = np.zeros(len(self.items), dtype=np.float32)
            self.dept_pop = {}
            return
        rows, cols = [], []
        for u, items in self.user_items.items():
            for i in set(items):
                rows.append(self.urow[u])
                cols.append(self.col[i])
        self.X = sparse.csr_matrix((np.ones(len(rows), dtype=np.float32), (rows, cols)),
                                   shape=(len(users), len(self.items)))
        # Item-item cosine similarity from co-saves (dense is fine for a few thousand papers).
        Xn = normalize(self.X.T.tocsr(), axis=1)
        self.item_sim = (Xn @ Xn.T).toarray().astype(np.float32)
        np.fill_diagonal(self.item_sim, 0.0)
        # Popularity: overall and per department.
        counts = np.asarray(self.X.sum(axis=0)).ravel()
        self.global_pop = minmax(np.log1p(counts))
        self.dept_pop = {}
        by_dept = defaultdict(list)
        for u in users:
            by_dept[profiles.get(u, {}).get("dept")].append(self.urow[u])
        for dept, rws in by_dept.items():
            self.dept_pop[dept] = minmax(np.log1p(np.asarray(self.X[rws].sum(axis=0)).ravel()))
        self._interest_cache = {}

    # ----- individual signals -----------------------------------------------------
    @property
    def smoothed_pop(self):
        """Popularity with a floor, so a relevant paper nobody has saved yet can still be recommended."""
        return POP_FLOOR + (1 - POP_FLOOR) * self.global_pop

    def interest_vector(self, uid):
        if uid not in self._interest_cache:
            text = self.profiles.get(uid, {}).get("text", "")
            self._interest_cache[uid] = self.idx.embed([text])[0] if text.strip() else None
        return self._interest_cache[uid]

    def content_scores(self, uid, use_history=True):
        parts = []
        iv = self.interest_vector(uid)
        if iv is not None and iv.any():
            parts.append(iv)
        items = self.user_items.get(uid, []) if use_history else []
        if items:
            # Recent saves count more (exponential decay over the last saves).
            vecs = self.idx.paper_vecs[[self.col[i] for i in items]]
            w = np.exp(np.linspace(-1.0, 0.0, len(items)))[:, None]
            parts.append((vecs * w).sum(axis=0) / w.sum())
        if not parts:
            return np.zeros(len(self.items), dtype=np.float32)
        profile = normalize(np.mean(parts, axis=0, keepdims=True))[0]
        return self.idx.paper_vecs @ profile

    def cf_scores(self, uid):
        items = self.user_items.get(uid, [])
        if not items:
            return np.zeros(len(self.items), dtype=np.float32)
        cols = [self.col[i] for i in set(items)]
        return self.item_sim[:, cols].sum(axis=1) / len(cols)

    def pop_scores(self, uid):
        dept = self.profiles.get(uid, {}).get("dept")
        dept_pop = self.dept_pop.get(dept)
        return self.global_pop if dept_pop is None else 0.6 * dept_pop + 0.4 * self.global_pop

    # ----- combined -------------------------------------------------------------------
    def scores(self, uid, method="hybrid"):
        has_history = bool(self.user_items.get(uid))
        if method == "content":
            return self.content_scores(uid)
        if method == "cf":
            return self.cf_scores(uid)
        if method == "popular":
            return self.pop_scores(uid)
        if method == "linear":  # first design: weighted sum of the three signals (kept for comparison)
            c, f, p = self.weights
            return c * minmax(self.content_scores(uid)) + f * minmax(self.cf_scores(uid)) + p * self.pop_scores(uid)
        if method == "content_x_popularity":
            return minmax(self.content_scores(uid)) * self.smoothed_pop
        if method == "cold_start" or not has_history:
            # "Popular within YOUR topics": topic match from declared interests x popularity.
            return minmax(self.content_scores(uid, use_history=False)) * self.smoothed_pop
        # Hybrid (chosen by evaluation, see reports/eval_recommendations.md):
        # topic-aware popularity (content x popularity) + item-based collaborative filtering.
        topical = minmax(minmax(self.content_scores(uid)) * self.smoothed_pop)
        return HYBRID_TOPICAL_W * topical + HYBRID_CF_W * minmax(self.cf_scores(uid))

    def recommend(self, uid, k=10, method="hybrid", exclude=()):
        if len(self.items) == 0:
            return []
        s = np.array(self.scores(uid, method), dtype=np.float64)
        banned = set(self.user_items.get(uid, [])) | set(exclude)
        for i in banned:
            if i in self.col:
                s[self.col[i]] = -np.inf
        top = np.argsort(-s)[:k]
        return [(int(self.items[i]), float(s[i])) for i in top if np.isfinite(s[i])]

    def explain(self, uid, item):
        """Short human-readable reason for one recommendation."""
        col = self.col[item]
        saved = list(dict.fromkeys(self.user_items.get(uid, [])))  # unique, original order
        if not saved:
            return ("interest", None)
        cols = [self.col[i] for i in saved]
        cf = self.item_sim[col, cols]
        if cf.max() > 0.2:
            return ("cf", saved[int(np.argmax(cf))])
        content = self.idx.paper_vecs[cols] @ self.idx.paper_vecs[col]
        return ("content", saved[int(np.argmax(content))])


# ---------------------------------------------------------------------------
# Association rules (FP-Growth) for "members who saved this also saved"
# ---------------------------------------------------------------------------
def mine_association_rules(user_items, min_users=3, min_confidence=0.3):
    """
    FP-Growth finds item sets that appear together in many members' saved lists
    without enumerating every possible combination (it compresses the data into
    a prefix tree). From frequent pairs we derive rules A -> B:
      support    = share of members who saved both
      confidence = P(saved B | saved A)
      lift       = confidence / P(B)   (> 1 means 'more often together than by chance')
    """
    from mlxtend.frequent_patterns import association_rules, fpgrowth
    # Every member with at least one save is a 'transaction' (members with one save still count
    # towards how common each paper is, which lift depends on).
    baskets = [sorted(set(items)) for items in user_items.values() if items]
    if len(baskets) < 3:
        return pd.DataFrame(columns=["antecedent", "consequent", "support", "confidence", "lift", "score"])
    counts = Counter(i for b in baskets for i in b)
    keep = sorted(i for i, n in counts.items() if n >= min_users)
    if len(keep) < 2:
        return pd.DataFrame(columns=["antecedent", "consequent", "support", "confidence", "lift", "score"])
    col = {i: c for c, i in enumerate(keep)}
    onehot = np.zeros((len(baskets), len(keep)), dtype=bool)
    for r, b in enumerate(baskets):
        for i in b:
            if i in col:
                onehot[r, col[i]] = True
    df = pd.DataFrame(onehot, columns=keep)
    itemsets = fpgrowth(df, min_support=min_users / len(baskets), use_colnames=True, max_len=2)
    if itemsets.empty or not (itemsets["itemsets"].apply(len) == 2).any():
        return pd.DataFrame(columns=["antecedent", "consequent", "support", "confidence", "lift", "score"])
    rules = association_rules(itemsets, metric="confidence", min_threshold=min_confidence)
    rules = rules[rules["lift"] > 1.0]
    out = pd.DataFrame({
        "antecedent": rules["antecedents"].apply(lambda s: next(iter(s))).astype(int),
        "consequent": rules["consequents"].apply(lambda s: next(iter(s))).astype(int),
        "support": rules["support"].round(4), "confidence": rules["confidence"].round(4),
        "lift": rules["lift"].round(3),
    })
    # Rank rules by confidence x support: reliable AND backed by many members. (Ranking by lift alone
    # over-rewards rare items; see reports/eval_recommendations.md.)
    out["score"] = (out["confidence"] * out["support"]).round(5)
    return out.sort_values(["antecedent", "score"], ascending=[True, False]).reset_index(drop=True)


# ---------------------------------------------------------------------------
# People recommendations
# ---------------------------------------------------------------------------
def interaction_graph(follow_pairs, comment_pairs=()):
    """Undirected weighted graph: follows (weight 1) + comments on someone's post (weight 0.5)."""
    g = nx.Graph()
    for a, b in follow_pairs:
        g.add_edge(a, b, weight=g.get_edge_data(a, b, {}).get("weight", 0) + 1.0)
    for a, b in comment_pairs:
        if a != b:
            g.add_edge(a, b, weight=g.get_edge_data(a, b, {}).get("weight", 0) + 0.5)
    return g


def communities(graph, seed=42):
    """Louvain community detection: groups of members who interact more with each other than with others."""
    if graph.number_of_edges() == 0:
        return {}
    groups = nx.community.louvain_communities(graph, weight="weight", seed=seed)
    return {node: gi for gi, group in enumerate(groups) for node in group}


class PeopleRecommender:
    def __init__(self, idx, profiles, follow_pairs, comment_pairs=(), sim_w=0.6, tag_w=0.25, community_w=0.15):
        self.idx, self.profiles = idx, profiles
        self.following = defaultdict(set)
        for a, b in follow_pairs:
            self.following[a].add(b)
        self.community = communities(interaction_graph(follow_pairs, comment_pairs))
        self.weights = (sim_w, tag_w, community_w)
        self.followers = Counter(b for _, b in follow_pairs)

    def candidates(self, uid, allowed):
        return [v for v in allowed if v != uid and v not in self.following[uid] and v in self.idx.user_row]

    def score(self, uid, v):
        sim_w, tag_w, com_w = self.weights
        r1, r2 = self.idx.user_row.get(uid), self.idx.user_row.get(v)
        cos = float(self.idx.user_vecs[r1] @ self.idx.user_vecs[r2]) if r1 is not None and r2 is not None else 0.0
        a, b = self.profiles.get(uid, {}).get("tags", set()), self.profiles.get(v, {}).get("tags", set())
        jac = len(a & b) / len(a | b) if a | b else 0.0
        same = 1.0 if uid in self.community and self.community.get(uid) == self.community.get(v) else 0.0
        return sim_w * cos + tag_w * jac + com_w * same, {"shared_tags": sorted(a & b), "same_community": bool(same)}

    def recommend(self, uid, allowed, k=6, method="full"):
        cands = self.candidates(uid, allowed)
        if method == "popular":
            return sorted(cands, key=lambda v: (-self.followers[v], v))[:k]
        if method == "same_department":
            dept = self.profiles.get(uid, {}).get("dept")
            return sorted(cands, key=lambda v: (self.profiles.get(v, {}).get("dept") != dept, -self.followers[v], v))[:k]
        if method == "interests_only":
            old = self.weights
            self.weights = (old[0], old[1], 0.0)
            ranked = sorted(cands, key=lambda v: (-self.score(uid, v)[0], v))[:k]
            self.weights = old
            return ranked
        # equal scores: lower member id first (before, ties kept the candidates' input order)
        return sorted(cands, key=lambda v: (-self.score(uid, v)[0], v))[:k]


# ---------------------------------------------------------------------------
# App-facing functions (cached on the search index, rebuilt when data changes)
# ---------------------------------------------------------------------------
def _cached(name, builder):
    from modules.search import get_index
    idx = get_index()
    if name not in idx.cache:
        idx.cache[name] = builder(idx)
    return idx.cache[name]


def flagged_user_ids():
    return {uid for (uid,) in db.session.query(SpamFlag.user_id).filter(SpamFlag.status == "confirmed")}


def paper_recommender():
    return _cached("paper_rec", lambda idx: PaperRecommender(
        idx, {u: [i for i, _ in rows] for u, rows in load_saves().items()}, load_profiles()))


def association_rules_table():
    return _cached("rules", lambda idx: mine_association_rules(
        {u: [i for i, _ in rows] for u, rows in load_saves().items()}))


def people_recommender():
    def build(idx):
        follows = list(db.session.query(FollowUser.follower_id, FollowUser.followed_id))
        comments = list(db.session.query(Comment.user_id, Post.user_id).join(Post, Post.id == Comment.post_id))
        return PeopleRecommender(idx, load_profiles(), follows, comments)
    return _cached("people_rec", build)


def recommend_papers_for(user, k=10):
    """[{'paper', 'score', 'reason'}] for the logged-in user."""
    rec = paper_recommender()
    hits = rec.recommend(user.id, k)
    papers = {p.id: p for p in Paper.query.filter(Paper.id.in_([h[0] for h in hits]))}
    titles = {}
    profile_tags = rec.profiles.get(user.id, {}).get("tags", set())
    paper_topics = defaultdict(set)
    from models import paper_tags
    for pid, name in db.session.query(paper_tags.c.paper_id, Tag.name).join(Tag, Tag.id == paper_tags.c.tag_id).filter(
            paper_tags.c.paper_id.in_(list(papers))):
        paper_topics[pid].add(name)
    out = []
    for pid, score in hits:
        if pid not in papers:
            continue
        kind, source = rec.explain(user.id, pid)
        if source is not None and source not in titles:
            titles[source] = (db.session.get(Paper, source).title if db.session.get(Paper, source) else "")
        if kind == "cf":
            reason = f"Members who saved \"{titles[source][:60]}\" also saved this"
        elif kind == "content":
            reason = f"Similar to \"{titles[source][:60]}\" in your library"
        else:
            shared = sorted(paper_topics[pid] & profile_tags)
            reason = (f"Matches your interest in #{shared[0]}" if shared
                      else f"Popular with {user.department or 'members'}")
        out.append({"paper": papers[pid], "score": round(score, 3), "reason": reason})
    return out


def recommend_people_for(user, k=6):
    rec = people_recommender()
    excluded = flagged_user_ids()
    allowed = [u for (u,) in db.session.query(User.id).filter(User.active.is_(True), User.role != "admin")
               .order_by(User.id) if u not in excluded]
    ids = rec.recommend(user.id, allowed, k)
    users = {u.id: u for u in User.query.filter(User.id.in_(ids))}
    out = []
    for v in ids:
        score, why = rec.score(user.id, v)
        reasons = []
        if why["shared_tags"]:
            reasons.append("Shares " + ", ".join(f"#{t}" for t in why["shared_tags"][:3]))
        if why["same_community"]:
            reasons.append("in your research community")
        if not reasons:
            reasons.append("similar research interests")
        out.append({"user": users[v], "score": round(score, 3), "reason": "; ".join(reasons)})
    return out


def also_saved_for(paper_id, k=5):
    """'Members who saved this also saved' for every item: rules -> co-saves -> similar content."""
    from modules.search import get_index
    canon = canonical_map()
    pid = canon.get(paper_id, paper_id)
    out, seen = [], {pid}
    rules = association_rules_table()
    if not rules.empty:
        for r in rules[rules["antecedent"] == pid].head(k).itertuples():
            out.append((r.consequent, f"{round(r.confidence * 100)}% of members who saved this also saved it "
                                      f"(lift {r.lift:.1f})", "rule"))
            seen.add(r.consequent)
    if len(out) < k:
        for paper, n in also_saved(pid, limit=k * 2):
            c = canon.get(paper.id, paper.id)
            if c not in seen and len(out) < k:
                out.append((c, f"Saved together by {n} member{'s' if n != 1 else ''}", "cosave"))
                seen.add(c)
    if len(out) < k:
        for c, sim in get_index().similar_papers(pid, limit=k * 2):
            if c not in seen and len(out) < k:
                out.append((c, "Similar topic and content", "similar"))
                seen.add(c)
    papers = {p.id: p for p in Paper.query.filter(Paper.id.in_([o[0] for o in out]))}
    return [{"paper": papers[c], "reason": reason, "kind": kind} for c, reason, kind in out if c in papers]


def recommend_posts_for(user, k=20, days=90):
    """Posts whose content matches the member's interests and saved papers (used in the feed)."""
    from datetime import timedelta
    from models import utcnow
    rec = paper_recommender()
    idx = rec.idx
    if len(idx.post_ids) == 0:
        return []
    parts = []
    iv = rec.interest_vector(user.id)
    if iv is not None and iv.any():
        parts.append(iv)
    items = rec.user_items.get(user.id, [])
    if items:
        parts.append(idx.paper_vecs[[rec.col[i] for i in items]].mean(axis=0))
    if not parts:
        return []
    profile = normalize(np.mean(parts, axis=0, keepdims=True))[0]
    sims = idx.post_vecs @ profile
    order = np.argsort(-sims)[:k * 4]
    ids = [int(idx.post_ids[i]) for i in order if sims[i] > 0.2]
    since = utcnow() - timedelta(days=days)
    posts = {p.id: p for p in Post.query.filter(Post.id.in_(ids), Post.user_id != user.id, Post.created_at >= since)}
    return [posts[i] for i in ids if i in posts][:k]
