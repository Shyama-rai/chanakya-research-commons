"""
Evaluate the F9 analytics layer.

1. Correctness (reconciliation): totals in the warehouse star schema must equal the same totals counted
   directly in the app database. Every dashboard number depends on this.
2. Speed: the same dashboard questions answered by DuckDB over Parquet vs SQLite over the app tables
   (median of 7 runs, warm cache).
3. Hierarchical clustering of research topics: do the topic groups found from paper content match
   the university's departments? Adjusted Rand Index (ARI: 0 = chance, 1 = identical), purity, and
   cophenetic correlation (how faithfully the tree keeps the original distances). Compared with a
   random grouping and with clustering on member co-activity instead of content.

    python evaluation/eval_analytics.py
"""
import random
import statistics
import time

import numpy as np
from common import table, write_report
from scipy.cluster.hierarchy import cophenet
from scipy.spatial.distance import squareform
from sklearn.metrics import adjusted_rand_score

from app import app
from models import db
from modules import analytics, warehouse
from modules.catalog import topic_department


def week_label_sql(column, dialect):
    """SQL for a 'year-week' label of a timestamp column in the app database's own dialect.

    Only the speed benchmark below uses it; it must stay native SQL so the timing is fair. SQLite has
    strftime(), PostgreSQL has to_char(). ("user" is quoted in all queries: reserved word in PostgreSQL.)
    """
    if dialect == "sqlite":
        return f"strftime('%Y-%W', {column})"  # dialect-specific (chosen by dialect above)
    if dialect == "postgresql":
        return f"to_char({column}, 'IYYY-IW')"
    raise ValueError(f"no week expression for database dialect {dialect!r}")


def timed(fn, runs=7):
    fn()
    times = []
    for _ in range(runs):
        t = time.perf_counter()
        fn()
        times.append((time.perf_counter() - t) * 1000)
    return statistics.median(times)


def purity(truth, labels):
    total = 0
    for c in set(labels):
        members = [t for t, l in zip(truth, labels) if l == c]
        total += max(members.count(x) for x in set(members))
    return total / len(truth)


def main():
    with app.app_context():
        meta = warehouse.build_warehouse(log=lambda *_: None)
        con = warehouse.connect()
        sq = lambda sql: db.session.execute(db.text(sql)).scalar()  # noqa: E731
        dk = lambda sql: con.execute(sql).fetchone()[0]  # noqa: E731

        # 1. reconciliation
        checks = [
            ("activity events (with a member)", sq("SELECT COUNT(*) FROM activity_event WHERE user_id IS NOT NULL"),
             dk("SELECT COUNT(*) FROM fact_activity")),
            ("save events", sq("SELECT COUNT(*) FROM activity_event WHERE event_type='save' AND user_id IS NOT NULL"),
             dk("SELECT COUNT(*) FROM fact_activity WHERE event_type='save'")),
            ("saved items", sq("SELECT COUNT(*) FROM saved_paper"), dk("SELECT COUNT(*) FROM fact_save")),
            ("members", sq('SELECT COUNT(*) FROM "user"'), dk("SELECT COUNT(*) FROM dim_member")),
            ("canonical papers", sq("SELECT COUNT(*) FROM paper WHERE canonical_id IS NULL"),
             dk("SELECT COUNT(*) FROM dim_paper")),
            ("follows between different members", sq("SELECT COUNT(*) FROM follow_user WHERE follower_id <> followed_id"),
             dk("SELECT COUNT(*) FROM fact_interaction WHERE kind='follow'")),
            ("upvotes on others' posts/comments",
             sq("SELECT (SELECT COUNT(*) FROM upvote u JOIN post p ON u.target_type='post' AND p.id=u.target_id "
                "WHERE u.user_id <> p.user_id) + (SELECT COUNT(*) FROM upvote u JOIN comment c ON "
                "u.target_type='comment' AND c.id=u.target_id WHERE u.user_id <> c.user_id)"),
             dk("SELECT COUNT(*) FROM fact_interaction WHERE kind='upvote'")),
            ("events per department (sum)", sq('SELECT COUNT(*) FROM activity_event e JOIN "user" u ON u.id=e.user_id'),
             dk("SELECT COUNT(*) FROM fact_activity f JOIN dim_member m USING (member_key)")),
        ]
        rec_rows = [{"check": name, "app_database": a, "warehouse": b, "match": "yes" if a == b else "no"}
                    for name, a, b in checks]

        # 2. speed: DuckDB/Parquet vs the app database (SQLite today)
        dialect = db.engine.dialect.name
        app_ms = f"{dialect}_ms"  # column label: "sqlite_ms" on SQLite, "postgresql_ms" on PostgreSQL
        queries = {
            "weekly events by type and department": (
                f"""SELECT u.department, {week_label_sql('e.created_at', dialect)} AS wk, e.event_type, COUNT(*)
                   FROM activity_event e JOIN "user" u ON u.id = e.user_id GROUP BY 1, 2, 3""",
                """SELECT m.department, d.week_start, f.event_type, COUNT(*) FROM fact_activity f
                   JOIN dim_member m USING (member_key) JOIN dim_date d USING (date_key) GROUP BY 1, 2, 3"""),
            "department x department interactions": (
                """SELECT a.department, b.department, COUNT(*) FROM comment c JOIN post p ON p.id = c.post_id
                   JOIN "user" a ON a.id = c.user_id JOIN "user" b ON b.id = p.user_id GROUP BY 1, 2""",
                """SELECT s.department, d.department, COUNT(*) FROM fact_interaction i
                   JOIN dim_member s ON s.member_key = i.src_member_key
                   JOIN dim_member d ON d.member_key = i.dst_member_key GROUP BY 1, 2"""),
            "most saved papers (distinct members)": (
                """SELECT paper_id, COUNT(DISTINCT user_id) n FROM saved_paper GROUP BY 1 ORDER BY n DESC LIMIT 10""",
                """SELECT paper_key, COUNT(DISTINCT member_key) n FROM fact_save GROUP BY 1 ORDER BY n DESC LIMIT 10"""),
        }
        speed_rows = []
        with db.engine.connect() as app_con:  # exec_driver_sql: plain SQL with minimal overhead, any driver
            for name, (app_sql, duck_sql) in queries.items():
                a_ms = timed(lambda: app_con.exec_driver_sql(app_sql).fetchall())
                d_ms = timed(lambda: con.execute(duck_sql).fetchall())
                speed_rows.append({"query": name, app_ms: round(a_ms, 2), "duckdb_parquet_ms": round(d_ms, 2)})
        page_ms = {lvl: round(timed(lambda: analytics.dashboard(f), runs=3)) for lvl, f in [
            ("university", analytics.Filters()), ("department", analytics.Filters(dept="Biotechnology")),
            ("topic", analytics.Filters(dept="Biotechnology", topic="crispr")),
            ("member", analytics.Filters(member=5))]}

        # 3. topic clustering vs departments
        names, vecs = analytics.topic_vectors()
        home = topic_department()
        truth = [home[n] for n in names]
        k = len(set(truth))
        clus_rows = []
        for method in ["single", "complete", "average", "ward"]:
            Z, labels, dist = analytics.cluster_topics(names, vecs, k, method)
            d = np.sqrt(2 * dist) if method == "ward" else dist
            coph, _ = cophenet(Z, squareform(d, checks=False))
            clus_rows.append({"representation": "paper content (LSA)", "linkage": method + (" (app)" if method == "ward" else ""),
                              "ARI": adjusted_rand_score(truth, labels), "purity": purity(truth, list(labels)),
                              "cophenetic": float(coph)})
        # co-activity: topic vectors = which members are active in it (member x topic engagement)
        rows = con.execute("""SELECT t.topic, f.member_key, SUM(f.weight) FROM fact_topic_activity f
                              JOIN dim_topic t USING (topic_key) JOIN dim_member m USING (member_key)
                              WHERE NOT m.excluded GROUP BY 1, 2""").fetchall()
        mids = sorted({r[1] for r in rows})
        M = np.zeros((len(names), len(mids)))
        for topic, mk, w in rows:
            if topic in names:
                M[names.index(topic), mids.index(mk)] = w
        M = M / np.maximum(np.linalg.norm(M, axis=1, keepdims=True), 1e-9)
        Z, labels, dist = analytics.cluster_topics(names, M, k, "ward")
        clus_rows.append({"representation": "member co-activity", "linkage": "ward",
                          "ARI": adjusted_rand_score(truth, labels), "purity": purity(truth, list(labels)),
                          "cophenetic": float(cophenet(Z, squareform(np.sqrt(2 * dist), checks=False))[0])})
        rng = random.Random(42)
        rand_ari, rand_pur = [], []
        for _ in range(200):
            perm = truth[:]
            rng.shuffle(perm)
            rand_ari.append(adjusted_rand_score(truth, perm))
            rand_pur.append(purity(truth, perm))
        clus_rows.append({"representation": "random grouping (200 runs)", "linkage": "-",
                          "ARI": float(np.mean(rand_ari)), "purity": float(np.mean(rand_pur)), "cophenetic": "-"})
        groups = analytics._dendrogram_data(k)["clusters"]
        con.close()

    body = f"""Warehouse: {sum(meta['rows'].values()):,} rows in {len(meta['rows'])} tables, built in {meta['seconds']} s.

## 1. Reconciliation: warehouse vs app database
{table(rec_rows, ["check", "app_database", "warehouse", "match"])}

## 2. Query speed (median of 7 runs)
{table(speed_rows, ["query", app_ms, "duckdb_parquet_ms"])}

Whole dashboard page (all queries for one drill-down level, median of 3):
{', '.join(f'{k}: {v} ms' for k, v in page_ms.items())}.

At this size (about 22,000 events) both engines answer in milliseconds. DuckDB is already faster on the
scan-heavy weekly aggregation; SQLite is faster on tiny lookups, where DuckDB's per-query overhead of opening
Parquet files dominates. The columnar layout pays off as activity grows, because DuckDB reads only the
columns a query uses while SQLite reads whole rows - and analytics never competes with the website for the
app database.

## 3. Hierarchical clustering of the {len(names)} research topics (k = {k} groups, one per department)
{table(clus_rows, ["representation", "linkage", "ARI", "purity", "cophenetic"])}

Groups found by the app (Ward on paper content):
{chr(10).join(f'* {", ".join(g)}' for g in groups)}

Reading: content clusters agree with departments far more than chance, but not perfectly, because related
departments genuinely share subject matter (for example machine learning, computer vision and NLP sit together
although they belong to two departments). Those cross-department groups are exactly what the dashboard is
meant to surface. Clustering by member co-activity reproduces the departments almost exactly, but on this
synthetic data that is partly circular: the generator gave members interests from their own department. The
dashboard offers both views ("by paper content" and "by who works on them").
"""
    write_report("eval_analytics", "F9 analytics warehouse and topic clustering", body,
                 {"reconciliation": rec_rows, "speed": speed_rows, "page_ms": page_ms, "clustering": clus_rows,
                  "groups": groups})
    print(body)


if __name__ == "__main__":
    main()
