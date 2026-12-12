"""
Evaluate F5 search quality.

Query sets
  A. Topic queries (120): each topic's search phrase and its 4 keywords, e.g. "object detection".
     Relevant = papers belonging to that topic. Metrics: P@10, NDCG@10, MRR.
  B. Known-item, typo titles (planted duplicates): query = the duplicate's altered title,
     target = the original paper. Metrics: Hit@1, Hit@10, MRR.
  C. Known-item, "remember the content": query = 6 distinctive words from a paper's abstract
     (not from its title), target = that paper. Tests meaning-based search.

Methods compared
  baseline_like  naive substring search (SQL LIKE on the whole query, newest first) as in Phase 2
  keyword        BM25 full-text search
  semantic       TF-IDF + LSA cosine similarity
  hybrid         Reciprocal Rank Fusion of keyword + semantic
  hybrid+pagerank  hybrid plus the citation PageRank boost (the app default)

    python evaluation/eval_search.py
"""
import random
import time
from collections import defaultdict

from common import (hit_at_k, mean, ndcg_at_k, precision_at_k, reciprocal_rank, table, write_report,
                    load_ground_truth)

from app import app
from models import Paper, Tag, db, paper_tags
from modules.catalog import TOPIC_KEYWORDS, topic_query
from modules.search import get_index
from modules.textutil import word_set

METHODS = ["baseline_like", "keyword", "semantic", "hybrid", "hybrid+pagerank"]


def baseline_like(query, limit=100):
    like = f"%{query}%"
    rows = (db.session.query(Paper.id).filter(Paper.canonical_id.is_(None))
            .filter((Paper.title.ilike(like)) | (Paper.abstract.ilike(like)))
            .order_by(Paper.publication_year.desc(), Paper.id.desc()).limit(limit))
    return [r[0] for r in rows]


def run_method(idx, method, query, pagerank):
    if method == "baseline_like":
        return baseline_like(query)
    mode = "hybrid" if method.startswith("hybrid") else method
    pr = pagerank if method == "hybrid+pagerank" else None
    return [h[0] for h in idx.ranked("papers", query, mode, 100, pr)]


def main():
    rng = random.Random(42)
    with app.app_context():
        gt = load_ground_truth(app)
        idx = get_index(force_refresh=True)
        pagerank = dict(db.session.query(Paper.id, Paper.pagerank))
        canonical = {pid: (cid or pid) for pid, cid in db.session.query(Paper.id, Paper.canonical_id)}

        by_topic = defaultdict(set)
        for pid, name in db.session.query(paper_tags.c.paper_id, Tag.name).join(Tag, Tag.id == paper_tags.c.tag_id):
            by_topic[name].add(canonical.get(pid, pid))

        topic_queries = []
        for topic, kws in TOPIC_KEYWORDS.items():
            for q in [topic_query(topic)] + kws:
                topic_queries.append((q, by_topic[topic]))

        typo_queries = [(d["duplicate_title"], {canonical[d["original_id"]]}) for d in gt["duplicates"]]

        content_queries = []
        papers = [p for p in Paper.query.filter(Paper.canonical_id.is_(None), Paper.item_type == "paper",
                                                db.func.length(Paper.abstract) > 400).order_by(Paper.id)]
        for p in rng.sample(papers, min(100, len(papers))):
            words = sorted(word_set(p.abstract) - word_set(p.title))
            if len(words) >= 6:
                content_queries.append((" ".join(rng.sample(words, 6)), {p.id}))

        results, latency = {}, {}
        for method in METHODS:
            t = time.perf_counter()
            topic_rank = [(run_method(idx, method, q, pagerank), rel) for q, rel in topic_queries]
            typo_rank = [(run_method(idx, method, q, pagerank), rel) for q, rel in typo_queries]
            content_rank = [(run_method(idx, method, q, pagerank), rel) for q, rel in content_queries]
            n = len(topic_queries) + len(typo_queries) + len(content_queries)
            latency[method] = (time.perf_counter() - t) / n * 1000
            results[method] = {
                "topic_P@10": mean(precision_at_k(r, rel, 10) for r, rel in topic_rank),
                "topic_NDCG@10": mean(ndcg_at_k(r, rel, 10) for r, rel in topic_rank),
                "topic_MRR": mean(reciprocal_rank(r, rel) for r, rel in topic_rank),
                "typo_Hit@1": mean(hit_at_k(r, rel, 1) for r, rel in typo_rank),
                "typo_Hit@10": mean(hit_at_k(r, rel, 10) for r, rel in typo_rank),
                "typo_MRR": mean(reciprocal_rank(r, rel) for r, rel in typo_rank),
                "content_Hit@10": mean(hit_at_k(r, rel, 10) for r, rel in content_rank),
                "content_MRR": mean(reciprocal_rank(r, rel) for r, rel in content_rank),
                "ms_per_query": round(latency[method], 1),
            }
            print(f"{method:16s} " + "  ".join(f"{k}={v:.3f}" for k, v in results[method].items()))

    rows = [{"method": m, **results[m]} for m in METHODS]
    cols = ["method", "topic_P@10", "topic_NDCG@10", "topic_MRR", "typo_Hit@1", "typo_Hit@10", "typo_MRR",
            "content_Hit@10", "content_MRR", "ms_per_query"]
    body = f"""Queries: {len(topic_queries)} topic queries, {len(typo_queries)} typo-title known-item queries,
{len(content_queries)} abstract-content known-item queries. Corpus: {len(idx.paper_ids)} canonical papers/articles.

{table(rows, cols)}

**How to read this.** P@10 = share of the top 10 results that are relevant. NDCG@10 also rewards putting
relevant results higher. MRR = 1 / position of the first relevant result (1.0 = always first).
Hit@k = share of known-item queries whose target paper appears in the top k.

**Caveat.** Topic relevance uses the topic each paper was fetched for, which is a coarse label: a paper
found for "machine learning" may also be relevant to "data mining" but counts as non-relevant there.
Absolute topic scores are therefore underestimates; the comparison between methods is what matters.
"""
    write_report("eval_search", "F5 search evaluation", body,
                 {"queries": {"topic": len(topic_queries), "typo": len(typo_queries), "content": len(content_queries)},
                  "results": results})


if __name__ == "__main__":
    main()
