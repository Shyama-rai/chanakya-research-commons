"""
F5 graph-based ranking: PageRank on the citation graph.

Idea: a paper is important if important papers cite it. PageRank imagines a
reader who follows citations at random (and sometimes jumps to a random paper,
probability 1 - alpha = 15%). The share of time the reader spends on a paper is
its PageRank. Unlike a raw citation count, a citation from an influential paper
counts more than one from an obscure paper.

Duplicate records are folded into their canonical paper first, so a paper's
citations are not split across its copies.
"""
import math

import networkx as nx
from sqlalchemy import bindparam

from models import Citation, Paper, db


def build_citation_graph():
    canonical = {pid: (cid or pid) for pid, cid in db.session.query(Paper.id, Paper.canonical_id)}
    graph = nx.DiGraph()
    # fixed node and edge order: PageRank sums floats in graph order, so the scores are then identical everywhere
    graph.add_nodes_from(sorted(set(canonical.values())))
    for citing, cited in db.session.query(Citation.citing_id, Citation.cited_id).order_by(Citation.id):
        a, b = canonical.get(citing), canonical.get(cited)
        if a and b and a != b:
            graph.add_edge(a, b)
    return graph, canonical


def compute_pagerank(alpha=0.85):
    """Compute PageRank, store it on every paper (duplicates get their canonical's value)."""
    graph, canonical = build_citation_graph()
    if graph.number_of_nodes() == 0:
        return {"nodes": 0, "edges": 0}
    scores = nx.pagerank(graph, alpha=alpha)
    n = graph.number_of_nodes()
    # Store as "times the average paper" (1.0 = average), easier to read than tiny probabilities.
    rows = [{"pid": pid, "pr": round(scores.get(cid, 0.0) * n, 6)} for pid, cid in canonical.items()]
    table = Paper.__table__
    db.session.execute(table.update().where(table.c.id == bindparam("pid")).values(pagerank=bindparam("pr")), rows)
    db.session.commit()
    top = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)[:5]
    titles = dict(db.session.query(Paper.id, Paper.title).filter(Paper.id.in_([t[0] for t in top])))
    return {"nodes": n, "edges": graph.number_of_edges(),
            "top": [(titles.get(pid, "")[:70], round(s * n, 2)) for pid, s in top]}


def pagerank_boost(value):
    """Map PageRank ('x times average') to 0..1 on a log scale, for mixing into search scores."""
    return min(math.log1p(max(value or 0.0, 0.0)) / math.log1p(50), 1.0)
