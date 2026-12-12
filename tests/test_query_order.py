"""
Results must not depend on the order in which the database happens to return rows.

SQLite and PostgreSQL return rows of a query WITHOUT ORDER BY in different orders (PostgreSQL makes no promise at
all). Code that then samples, averages, breaks ties or writes files in that order gives different results per
database. SQLite's PRAGMA reverse_unordered_selects returns every unordered query in reverse order, so running a
computation with and without it exposes any hidden dependence on row order; ORDER BY queries are unaffected.
"""
from datetime import datetime, timedelta

import pytest
from sqlalchemy import event

from models import ActivityEvent, Citation, Paper, Post, User, db, paper_tags, post_tags
from modules import data_quality, ranking, recommendations, search, trends, warehouse
from modules.utils import get_or_create_tags
from test_search_recs import world  # noqa: F401  (pytest fixture)


def _reversed_unordered(on):
    def set_pragma(dbapi_conn, _record):
        cur = dbapi_conn.cursor()
        cur.execute(f"PRAGMA reverse_unordered_selects = {1 if on else 0}")
        cur.close()
    return set_pragma


def run_both_ways(fn):
    """Run fn() with normal and with reversed unordered row order; return both results."""
    if db.engine.dialect.name != "sqlite":
        pytest.skip("uses SQLite's reverse_unordered_selects")
    results = []
    for on in (False, True):
        listener = _reversed_unordered(on)
        db.session.remove()
        db.engine.dispose()  # new connections pick up the pragma
        event.listen(db.engine, "connect", listener)
        try:
            trends.clear_cache()
            results.append(fn())
        finally:
            event.remove(db.engine, "connect", listener)
            db.session.remove()
            db.engine.dispose()
    return results


def test_the_pragma_really_reverses_unordered_queries(app, world):
    """Guard for the test method itself: without ORDER BY the order flips, with ORDER BY it does not."""
    unordered = run_both_ways(lambda: [r for r in db.session.query(paper_tags.c.paper_id, paper_tags.c.tag_id)])
    assert len(unordered[0]) > 2 and unordered[0] != unordered[1] and sorted(unordered[0]) == sorted(unordered[1])
    ordered = run_both_ways(lambda: [r for r in db.session.query(paper_tags.c.paper_id, paper_tags.c.tag_id)
                                     .order_by(paper_tags.c.paper_id, paper_tags.c.tag_id)])
    assert ordered[0] == ordered[1]


@pytest.fixture
def busy_world(app, world):
    """The search/recommendation world plus several tags per item, citations and activity on several days."""
    papers = Paper.query.order_by(Paper.id).all()
    tags = get_or_create_tags(["graph-mining", "nlp", "privacy"])
    for i, p in enumerate(papers):
        for t in tags[: 1 + i % 3]:
            if t not in p.tags:
                p.tags.append(t)
    existing = set(db.session.query(Citation.citing_id, Citation.cited_id))
    for i in range(len(papers) - 1):
        if (papers[i].id, papers[i + 1].id) not in existing:
            db.session.add(Citation(citing_id=papers[i].id, cited_id=papers[i + 1].id))
    users = User.query.order_by(User.id).all()
    post = Post(user_id=users[0].id, title="Multi-topic post", content="graph mining and privacy")
    post.tags.extend(tags)
    db.session.add(post)
    start = datetime(2026, 9, 1, 9)
    for k in range(40):
        db.session.add(ActivityEvent(user_id=users[k % len(users)].id, event_type="view", target_type="paper",
                                     target_id=papers[k % len(papers)].id, created_at=start + timedelta(hours=7 * k)))
    db.session.commit()


def test_search_documents_do_not_depend_on_row_order(busy_world):
    a, b = run_both_ways(lambda: (search.paper_documents(), search.post_documents(), search.user_documents()))
    assert a == b


def test_recommendation_profiles_do_not_depend_on_row_order(busy_world):
    a, b = run_both_ways(lambda: list(recommendations.load_profiles().items()))
    assert a == b


def test_topic_activity_does_not_depend_on_row_order(busy_world):
    a, b = run_both_ways(lambda: trends.build_topic_activity(use_index=False).reset_index(drop=True))
    assert a.equals(b)


def test_citation_graph_and_pagerank_do_not_depend_on_row_order(busy_world):
    import networkx as nx

    def graph_and_scores():
        graph, _canonical = ranking.build_citation_graph()
        return list(graph.nodes), list(graph.edges), list(nx.pagerank(graph).items())
    a, b = run_both_ways(graph_and_scores)
    assert a == b  # exact: same node/edge order gives bit-identical PageRank floats


def test_warehouse_tables_do_not_depend_on_row_order(busy_world):
    a, b = run_both_ways(lambda: {k: v.reset_index(drop=True) for k, v in warehouse.build_frames().items()})
    for name in a:
        assert a[name].equals(b[name]), name


def test_data_quality_values_have_one_type_on_every_database(busy_world):
    """AVG() is a Decimal on PostgreSQL and a float on SQLite; scalar() returns a float on both."""
    value = data_quality.scalar('SELECT AVG(CASE WHEN id > 0 THEN 1.0 ELSE 0 END) FROM "user"')
    assert isinstance(value, float) and value == 1.0
    assert isinstance(data_quality.scalar('SELECT COUNT(*) FROM "user"'), int)
