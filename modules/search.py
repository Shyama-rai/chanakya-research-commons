"""
F5 Unified search.

Two complementary ways to find documents:

* KEYWORD search (BM25, via SQLite FTS5)
  Scores documents by the query words they contain. Rare words count more than
  common ones, and a long abstract does not win just by being long. A "porter"
  stemmer makes 'networks' match 'network'. Precise, but blind to synonyms.

* SEMANTIC (meaning-based) search: TF-IDF + LSA
  TF-IDF turns each text into word weights. LSA (Latent Semantic Analysis,
  truncated SVD) compresses those thousands of word dimensions into ~200
  "concept" dimensions learned from which words appear together. Texts about
  the same idea end up close together even with different wording, and we
  rank by cosine similarity (the angle between two concept vectors).

* HYBRID = Reciprocal Rank Fusion (RRF): score = sum over methods of 1 / (60 + rank).
  A document ranked well by BOTH methods rises to the top. For papers, a small
  PageRank boost (citation importance) is added.

The index covers canonical papers (duplicates are merged, their sources listed
on the canonical record), posts and people. It is stored in data/index/ and is
refreshed automatically when the database changes.
"""
import os
import sqlite3
import threading
import time
import zlib
from collections import defaultdict

import joblib
import numpy as np
from flask import current_app
from sklearn.decomposition import TruncatedSVD
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.preprocessing import normalize
from sqlalchemy import func

from models import (Paper, PaperSource, Post, SavedPaper, Tag, User, db, paper_tags, post_tags, user_tags)
from modules.ranking import pagerank_boost
from modules.textutil import query_terms

RRF_K = 60
PAGERANK_WEIGHT = 0.004       # RRF scores are ~0.016 at best, so this is a gentle tie-breaker
CANDIDATES = 300
INDEX_VERSION = 1
REFRESH_CHECK_SECONDS = 15


def rrf(rank_lists, k=RRF_K):
    """Reciprocal Rank Fusion of several ranked id lists -> {id: score}."""
    scores = defaultdict(float)
    for ranked in rank_lists:
        for rank, doc_id in enumerate(ranked, start=1):
            scores[doc_id] += 1.0 / (k + rank)
    return scores


# ---------------------------------------------------------------------------
# Building document texts from the database
# ---------------------------------------------------------------------------
def paper_documents():
    # Every tag query in this section has an ORDER BY: the topic words are joined into the document text and the
    # TF-IDF vectorizer uses word pairs (bigrams), so their order must be the same on every database.
    topics = defaultdict(list)
    for pid, name in (db.session.query(paper_tags.c.paper_id, Tag.name).join(Tag, Tag.id == paper_tags.c.tag_id)
                      .order_by(paper_tags.c.paper_id, paper_tags.c.tag_id)):
        topics[pid].append(name.replace("-", " "))
    docs = []
    for p in Paper.query.filter(Paper.canonical_id.is_(None)).order_by(Paper.id):
        docs.append({"id": p.id, "title": p.title or "", "abstract": p.abstract or "", "authors": p.authors or "",
                     "topics": " ".join(topics.get(p.id, [])),
                     "text": f"{p.title} {p.title} {' '.join(topics.get(p.id, []))} {p.abstract or ''} {p.venue or ''}"})
    return docs


def post_documents():
    tags = defaultdict(list)
    for pid, name in (db.session.query(post_tags.c.post_id, Tag.name).join(Tag, Tag.id == post_tags.c.tag_id)
                      .order_by(post_tags.c.post_id, post_tags.c.tag_id)):
        tags[pid].append(name.replace("-", " "))
    return [{"id": p.id, "title": p.title or "", "content": p.content or "", "tags": " ".join(tags.get(p.id, [])),
             "text": f"{p.title or ''} {p.title or ''} {' '.join(tags.get(p.id, []))} {p.content or ''}"}
            for p in Post.query.order_by(Post.id)]


def user_documents():
    tags = defaultdict(list)
    for uid, name in (db.session.query(user_tags.c.user_id, Tag.name).join(Tag, Tag.id == user_tags.c.tag_id)
                      .order_by(user_tags.c.user_id, user_tags.c.tag_id)):
        tags[uid].append(name.replace("-", " "))
    post_titles = defaultdict(list)
    # id DESC breaks timestamp ties (which titles fall inside the 15/25 limits); it matches SQLite's previous order
    for uid, title in db.session.query(Post.user_id, Post.title).order_by(Post.created_at.desc(), Post.id.desc()):
        if len(post_titles[uid]) < 15:
            post_titles[uid].append(title or "")
    saved_titles = defaultdict(list)
    for uid, title in (db.session.query(SavedPaper.user_id, Paper.title).join(Paper, Paper.id == SavedPaper.paper_id)
                       .order_by(SavedPaper.saved_at.desc(), SavedPaper.id.desc())):
        if len(saved_titles[uid]) < 25:
            saved_titles[uid].append(title or "")
    docs = []
    for u in User.query.filter(User.active.is_(True)).order_by(User.id):
        t = " ".join(tags.get(u.id, []))
        works = " ".join(post_titles.get(u.id, []) + saved_titles.get(u.id, []))
        docs.append({"id": u.id, "name": u.name, "interests": f"{u.research_interests or ''} {u.bio or ''}",
                     "tags": t, "department": u.department or "", "works": works,
                     "text": f"{t} {t} {u.research_interests or ''} {u.research_interests or ''} {works}"})
    return docs


def database_fingerprint():
    """Cheap summary of the data the index depends on; if it changes, the index is refreshed."""
    parts = [
        db.session.query(func.count(Paper.id), func.max(Paper.id),
                         func.count(Paper.canonical_id)).one(),
        db.session.query(func.count(Post.id), func.max(Post.id)).one(),
        db.session.query(func.count(User.id), func.max(User.id)).one(),
        db.session.query(func.count(SavedPaper.id), func.max(SavedPaper.id)).one(),
        db.session.query(func.count()).select_from(user_tags).one(),
    ]
    interests = "".join(r[0] or "" for r in db.session.query(User.research_interests).order_by(User.id))
    return str(parts) + str(zlib.crc32(interests.encode()))


# ---------------------------------------------------------------------------
# The index
# ---------------------------------------------------------------------------
class SearchIndex:
    def __init__(self, index_dir):
        self.dir = index_dir
        os.makedirs(index_dir, exist_ok=True)
        self.model_path = os.path.join(index_dir, "lsa_model.joblib")
        self.fts_path = os.path.join(index_dir, "fts.sqlite")
        self.vectorizer = self.svd = None
        self.fingerprint = None
        self.checked_at = 0.0
        self.paper_ids = self.post_ids = self.user_ids = np.array([], dtype=np.int64)
        self.paper_vecs = self.post_vecs = self.user_vecs = np.zeros((0, 1), dtype=np.float32)
        self.paper_row, self.post_row, self.user_row = {}, {}, {}
        self.cache = {}  # derived data (recommendation matrices...), cleared on refresh

    # ----- model --------------------------------------------------------------
    def fit(self, paper_docs=None, post_docs=None):
        """Learn the TF-IDF vocabulary and LSA concept space from papers and posts."""
        paper_docs = paper_docs if paper_docs is not None else paper_documents()
        post_docs = post_docs if post_docs is not None else post_documents()
        texts = [d["text"] for d in paper_docs + post_docs]
        big = len(texts) >= 50
        self.vectorizer = TfidfVectorizer(stop_words="english", sublinear_tf=True, ngram_range=(1, 2),
                                          min_df=2 if big else 1, max_df=0.5 if big else 1.0,
                                          max_features=60000, token_pattern=r"(?u)\b[a-zA-Z][a-zA-Z0-9\-]+\b")
        try:
            tfidf = self.vectorizer.fit_transform(texts or ["chanakya research commons placeholder"])
        except ValueError:  # brand-new platform: no usable text yet
            tfidf = self.vectorizer.fit_transform(["chanakya research commons placeholder"])
        n_comp = min(200, tfidf.shape[0] - 1, tfidf.shape[1] - 1)
        self.svd = TruncatedSVD(n_components=n_comp, random_state=42).fit(tfidf) if n_comp >= 2 else None
        joblib.dump({"version": INDEX_VERSION, "vectorizer": self.vectorizer, "svd": self.svd}, self.model_path)
        return {"documents": len(texts), "vocabulary": len(self.vectorizer.vocabulary_),
                "dimensions": n_comp if self.svd else tfidf.shape[1],
                "explained_variance": round(float(self.svd.explained_variance_ratio_.sum()), 3) if self.svd else None}

    def load_model(self):
        if not os.path.exists(self.model_path):
            return False
        data = joblib.load(self.model_path)
        if data.get("version") != INDEX_VERSION:
            return False
        self.vectorizer, self.svd = data["vectorizer"], data["svd"]
        return True

    def embed(self, texts):
        """Texts -> L2-normalised concept vectors (rows). All-zero rows mean 'no known words'."""
        tfidf = self.vectorizer.transform(texts)
        vecs = self.svd.transform(tfidf) if self.svd is not None else tfidf.toarray()
        return normalize(vecs).astype(np.float32)

    # ----- refresh (embed all documents + rebuild keyword index) ------------------
    def refresh(self):
        if self.vectorizer is None and not self.load_model():
            self.fit()
        papers, posts, users = paper_documents(), post_documents(), user_documents()
        paper_vecs = self.embed([d["text"] for d in papers]) if papers else np.zeros((0, 1), np.float32)
        post_vecs = self.embed([d["text"] for d in posts]) if posts else np.zeros((0, 1), np.float32)
        user_vecs = self.embed([d["text"] for d in users]) if users else np.zeros((0, 1), np.float32)
        self._build_fts(papers, posts, users)
        # Swap in the new arrays in one go (searches running meanwhile keep using the old ones).
        self.paper_ids = np.array([d["id"] for d in papers], dtype=np.int64)
        self.post_ids = np.array([d["id"] for d in posts], dtype=np.int64)
        self.user_ids = np.array([d["id"] for d in users], dtype=np.int64)
        self.paper_vecs, self.post_vecs, self.user_vecs = paper_vecs, post_vecs, user_vecs
        self.paper_row = {int(i): r for r, i in enumerate(self.paper_ids)}
        self.post_row = {int(i): r for r, i in enumerate(self.post_ids)}
        self.user_row = {int(i): r for r, i in enumerate(self.user_ids)}
        self.cache = {}
        self.fingerprint = database_fingerprint()
        self.checked_at = time.time()
        return {"papers": len(papers), "posts": len(posts), "people": len(users)}

    def _build_fts(self, papers, posts, users):
        tmp = self.fts_path + ".tmp"
        if os.path.exists(tmp):
            os.remove(tmp)
        con = sqlite3.connect(tmp)
        con.executescript("""
            CREATE VIRTUAL TABLE papers USING fts5(doc_id UNINDEXED, title, abstract, authors, topics,
                                                   tokenize='porter unicode61');
            CREATE VIRTUAL TABLE posts USING fts5(doc_id UNINDEXED, title, content, tags, tokenize='porter unicode61');
            CREATE VIRTUAL TABLE people USING fts5(doc_id UNINDEXED, name, interests, tags, department, works,
                                                   tokenize='porter unicode61');""")
        con.executemany("INSERT INTO papers VALUES (?,?,?,?,?)",
                        [(d["id"], d["title"], d["abstract"], d["authors"], d["topics"]) for d in papers])
        con.executemany("INSERT INTO posts VALUES (?,?,?,?)",
                        [(d["id"], d["title"], d["content"], d["tags"]) for d in posts])
        con.executemany("INSERT INTO people VALUES (?,?,?,?,?,?)",
                        [(d["id"], d["name"], d["interests"], d["tags"], d["department"], d["works"]) for d in users])
        con.commit()
        con.close()
        os.replace(tmp, self.fts_path)  # atomic swap on Windows and Linux

    def is_stale(self):
        return self.fingerprint != database_fingerprint()

    # ----- queries ----------------------------------------------------------------
    BM25_WEIGHTS = {"papers": "0, 4.0, 1.0, 1.0, 2.0", "posts": "0, 3.0, 1.0, 2.0", "people": "0, 1.0, 3.0, 3.0, 0.5, 1.0"}

    def keyword(self, kind, query, limit=CANDIDATES):
        """Ranked ids by BM25. kind: papers / posts / people."""
        terms = query_terms(query)
        if not terms or not os.path.exists(self.fts_path):
            return []
        match = " OR ".join(f'"{t}"' for t in terms)
        con = sqlite3.connect(self.fts_path)
        try:
            rows = con.execute(f"SELECT doc_id FROM {kind} WHERE {kind} MATCH ? "
                               f"ORDER BY bm25({kind}, {self.BM25_WEIGHTS[kind]}) LIMIT ?", (match, limit)).fetchall()
        except sqlite3.OperationalError:
            rows = []
        finally:
            con.close()
        return [int(r[0]) for r in rows]

    def semantic(self, kind, query, limit=CANDIDATES, min_score=0.05):
        """Ranked ids by cosine similarity in LSA concept space."""
        ids, vecs = {"papers": (self.paper_ids, self.paper_vecs), "posts": (self.post_ids, self.post_vecs),
                     "people": (self.user_ids, self.user_vecs)}[kind]
        if len(ids) == 0 or self.vectorizer is None:
            return []
        q = self.embed([query])[0]
        if not q.any():
            return []
        sims = vecs @ q
        order = np.argsort(-sims)[:limit]
        return [int(ids[i]) for i in order if sims[i] >= min_score]

    def ranked(self, kind, query, mode="hybrid", limit=CANDIDATES, pagerank=None):
        """Return [(id, score, keyword_rank, semantic_rank)] best first."""
        kw = self.keyword(kind, query, limit) if mode in ("hybrid", "keyword") else []
        sem = self.semantic(kind, query, limit) if mode in ("hybrid", "semantic") else []
        kw_rank = {d: r for r, d in enumerate(kw, 1)}
        sem_rank = {d: r for r, d in enumerate(sem, 1)}
        scores = rrf([kw, sem])
        if pagerank:
            for d in scores:
                scores[d] += PAGERANK_WEIGHT * pagerank_boost(pagerank.get(d))
        ordered = sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))[:limit]
        return [(d, s, kw_rank.get(d), sem_rank.get(d)) for d, s in ordered]

    def similar_papers(self, paper_id, limit=5):
        row = self.paper_row.get(paper_id)
        if row is None:
            return []
        sims = self.paper_vecs @ self.paper_vecs[row]
        order = [i for i in np.argsort(-sims)[:limit + 1] if i != row][:limit]
        return [(int(self.paper_ids[i]), float(sims[i])) for i in order]


# ---------------------------------------------------------------------------
# One shared index per (database, index folder)
# ---------------------------------------------------------------------------
_INDEXES = {}
_LOCK = threading.RLock()


def index_dir():
    return current_app.config.get("INDEX_DIR") or os.path.join(current_app.config["DATA_DIR"], "index")


def get_index(force_refresh=False):
    """Return the ready-to-use index, building or refreshing it when the database changed."""
    key = (index_dir(), current_app.config["SQLALCHEMY_DATABASE_URI"])
    with _LOCK:
        idx = _INDEXES.get(key)
        if idx is None:
            idx = SearchIndex(key[0])
            idx.refresh()
            _INDEXES[key] = idx
        elif force_refresh or (time.time() - idx.checked_at > REFRESH_CHECK_SECONDS and idx.is_stale()):
            idx.refresh()
        idx.checked_at = time.time()
        return idx


def reset_indexes():
    with _LOCK:
        _INDEXES.clear()


def rebuild_index(log=print):
    """Full rebuild: re-learn the LSA model from current data, then refresh."""
    with _LOCK:
        key = (index_dir(), current_app.config["SQLALCHEMY_DATABASE_URI"])
        idx = SearchIndex(key[0])
        fit_stats = idx.fit()
        counts = idx.refresh()
        _INDEXES[key] = idx
    log(f"  LSA model: {fit_stats}")
    log(f"  indexed: {counts}")
    return {**fit_stats, **counts}


# ---------------------------------------------------------------------------
# Unified search: four panels
# ---------------------------------------------------------------------------
SORTS = ("relevance", "newest", "cited", "pagerank")


def paper_sources_and_saves(paper_ids):
    """For canonical papers: all sources (including their merged duplicates) and total saves."""
    if not paper_ids:
        return {}, {}, {}
    ids = list(paper_ids)
    members = defaultdict(set)
    for pid, cid in db.session.query(Paper.id, Paper.canonical_id).filter(
            (Paper.id.in_(ids)) | (Paper.canonical_id.in_(ids))):
        members[cid or pid].add(pid)
    all_ids = set().union(*members.values()) if members else set()
    owner = {m: c for c, ms in members.items() for m in ms}
    sources = defaultdict(set)
    for pid, source in db.session.query(PaperSource.paper_id, PaperSource.source).filter(PaperSource.paper_id.in_(all_ids)):
        sources[owner[pid]].add(source)
    saves = defaultdict(set)
    for pid, uid in db.session.query(SavedPaper.paper_id, SavedPaper.user_id).filter(SavedPaper.paper_id.in_(all_ids)):
        saves[owner[pid]].add(uid)
    dup_counts = {c: len(ms) - 1 for c, ms in members.items()}
    return ({k: sorted(v) for k, v in sources.items()}, {k: len(v) for k, v in saves.items()}, dup_counts)


def unified_search(query, mode="hybrid", filters=None, per_panel=8, sort="relevance", use_pagerank=False):
    """Evaluation showed PageRank lowers topical relevance slightly (reports/eval_search.md), so it is
    off by default for ranking and offered instead as the 'Most influential' sort."""
    filters = filters or {}
    idx = get_index()
    pagerank = dict(db.session.query(Paper.id, Paper.pagerank)) if use_pagerank and mode != "keyword" else None
    paper_hits = idx.ranked("papers", query, mode, CANDIDATES, pagerank)
    papers = {p.id: p for p in Paper.query.filter(Paper.id.in_([h[0] for h in paper_hits]))}
    topic_of = defaultdict(set)
    for pid, name in (db.session.query(paper_tags.c.paper_id, Tag.name).join(Tag, Tag.id == paper_tags.c.tag_id)
                      .filter(paper_tags.c.paper_id.in_(list(papers)))):
        topic_of[pid].add(name)
    sources, saves, dups = paper_sources_and_saves(list(papers))

    def keep(pid):
        p = papers.get(pid)
        if p is None:
            return False
        if filters.get("year_from") and (p.publication_year or 0) < filters["year_from"]:
            return False
        if filters.get("year_to") and (p.publication_year or 9999) > filters["year_to"]:
            return False
        if filters.get("item_type") and p.item_type != filters["item_type"]:
            return False
        if filters.get("source") and filters["source"] not in sources.get(pid, []):
            return False
        if filters.get("topic") and filters["topic"] not in topic_of.get(pid, set()):
            return False
        return True

    rows = [{"paper": papers[pid], "score": score, "keyword_rank": kr, "semantic_rank": sr,
             "sources": sources.get(pid, []), "save_count": saves.get(pid, 0), "duplicates": dups.get(pid, 0),
             "topics": sorted(topic_of.get(pid, []))}
            for pid, score, kr, sr in paper_hits if keep(pid)]
    if sort == "newest":
        rows.sort(key=lambda r: (-(r["paper"].publication_year or 0), -r["score"]))
    elif sort == "cited":
        rows.sort(key=lambda r: (-(r["paper"].cited_by_count or 0), -r["score"]))
    elif sort == "pagerank":
        rows.sort(key=lambda r: (-(r["paper"].pagerank or 0), -r["score"]))
    library = [r for r in rows if r["save_count"] > 0]

    people_hits = idx.ranked("people", query, mode, 100)
    people = {u.id: u for u in User.query.filter(User.id.in_([h[0] for h in people_hits]), User.active.is_(True))}
    people_rows = [{"user": people[uid], "score": s, "keyword_rank": kr, "semantic_rank": sr}
                   for uid, s, kr, sr in people_hits if uid in people]

    post_hits = idx.ranked("posts", query, mode, 150)
    posts = {p.id: p for p in Post.query.filter(Post.id.in_([h[0] for h in post_hits]))}
    post_rows = [{"post": posts[pid], "score": s, "keyword_rank": kr, "semantic_rank": sr}
                 for pid, s, kr, sr in post_hits if pid in posts]
    if filters.get("topic"):
        post_rows = [r for r in post_rows if filters["topic"] in {t.name for t in r["post"].tags}]

    def panel(items, cap=None):
        return {"items": items[:per_panel], "total": len(items), "capped": cap is not None and len(items) >= cap}

    return {"external": panel(rows, CANDIDATES), "library": panel(library), "people": panel(people_rows, 100),
            "posts": panel(post_rows, 150)}


# ---------------------------------------------------------------------------
# Live (federated) search: ask OpenAlex and arXiv right now, store, merge
# ---------------------------------------------------------------------------
def live_search(query, per_source=10, log=lambda *a: None):
    """Fetch fresh results from OpenAlex and arXiv for this query, through the normal ingestion
    pipeline (raw files kept, duplicates merged), then refresh the index."""
    from modules import dedup, ingestion
    clients = ingestion.make_clients()
    stats = defaultdict(int)
    oa_params = {"search": query, "per-page": per_source, "select": ingestion.OPENALEX_SELECT,
                 "filter": "has_abstract:true", **ingestion._openalex_auth_params()}
    ax_params = {"search_query": "all:" + " AND all:".join(query_terms(query)[:6] or ["research"]),
                 "max_results": per_source, "sortBy": "relevance"}
    for source, url, params, ext in (("openalex", ingestion.OPENALEX_URL, oa_params, "json"),
                                     ("arxiv", ingestion.ARXIV_URL, ax_params, "xml")):
        run = ingestion.start_run(source, f"live:{query[:60]}")
        try:
            resp = clients[source].get(url, params=params)
            if resp.status_code != 200:
                raise ingestion.FetchError(f"HTTP {resp.status_code}")
        except ingestion.FetchError as exc:
            ingestion.finish_run(run, "failed", message=str(exc))
            stats[f"{source}_error"] = 1
            continue
        entry = ingestion.store_raw(source, f"live_{query[:40]}", resp.content, ext,
                                    {"topic": None, "query": f"live:{query}", "params": ingestion.public_params(params)})
        result = ingestion.process_response(entry, resp.content, run, log)
        stats[f"{source}_fetched"] = sum(v for k, v in result.items() if k != "errors")
        stats["new"] += result.get("new", 0)
    if stats["new"]:
        dedup.apply_dedup()
    get_index(force_refresh=True)
    return dict(stats)
