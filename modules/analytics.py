"""
F9 Institutional analytics: dashboard queries (DuckDB over the Parquet star schema) and topic clustering.

Drill-down levels (each narrows the one before):
    university  ->  department  ->  topic (within the department)  ->  member

Every query applies the same filters: date range (months), department, topic, member, and - unless the
admin asks otherwise - leaves out accounts with an open or confirmed spam flag, so a bot's 1,500 views do
not distort engagement figures.

Hierarchical clustering of research topics: each topic is represented by the average LSA concept
vector of its papers (what the topic is *about*). Agglomerative clustering repeatedly merges the two
closest groups, producing a tree (dendrogram) that shows which research areas are close - useful for
spotting cross-department opportunities. Ward linkage (merge the pair that adds the least spread) gave
the most department-like and most balanced groups in evaluation/eval_analytics.py.
"""
from dataclasses import dataclass

import numpy as np
from scipy.cluster.hierarchy import dendrogram, fcluster, linkage
from scipy.spatial.distance import squareform

from constants import DEPARTMENTS
from models import Tag, db, paper_tags
from modules.catalog import topic_department
from modules.warehouse import connect

READING = ["view", "search", "save"]
DISCUSSION = ["post", "comment", "upvote"]
DEPT_SHORT = {"Computer Science and Engineering": "CSE", "Artificial Intelligence and Data Science": "AI&DS",
              "Electronics and Communication Engineering": "ECE", "Mechanical Engineering": "Mech",
              "Biotechnology": "Biotech", "Economics": "Econ", "Management": "Mgmt", "Law": "Law"}


@dataclass
class Filters:
    dept: str = ""
    topic: str = ""
    member: int = 0
    start: str = ""          # 'YYYY-MM'
    end: str = ""            # 'YYYY-MM'
    include_flagged: bool = False

    def date_keys(self):
        lo = int(self.start.replace("-", "") + "01") if self.start else 0
        hi = int(self.end.replace("-", "") + "31") if self.end else 99999999
        return lo, hi

    def level(self):
        if self.member:
            return "member"
        if self.topic:
            return "topic"
        if self.dept:
            return "department"
        return "university"


def _scope(f, fact="f", member="m", with_topic=False):
    """SQL WHERE fragment + parameters shared by all queries."""
    lo, hi = f.date_keys()
    parts, params = [f"{fact}.date_key BETWEEN ? AND ?"], [lo, hi]
    if not f.include_flagged:
        parts.append(f"NOT {member}.excluded")
    if f.dept:
        parts.append(f"{member}.department = ?")
        params.append(f.dept)
    if f.member:
        parts.append(f"{member}.member_key = ?")
        params.append(f.member)
    if with_topic and f.topic:
        parts.append("t.topic = ?")
        params.append(f.topic)
    return " AND ".join(parts), params


def _rows(con, sql, params):
    cur = con.execute(sql, params)
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


# ---------------------------------------------------------------------------
# Building blocks
# ---------------------------------------------------------------------------
def months(con):
    return [r[0] for r in con.execute("SELECT DISTINCT month FROM dim_date ORDER BY month").fetchall()]


def kpis(con, f):
    where, p = _scope(f)
    topic_join = ""
    if f.topic:  # count only events about the topic
        topic_join = ("JOIN (SELECT DISTINCT event_id FROM fact_topic_activity ta JOIN dim_topic t USING (topic_key) "
                      "WHERE t.topic = ?) te USING (event_id)")
        p = [f.topic] + p
    row = _rows(con, f"""
        SELECT COUNT(DISTINCT f.member_key) AS active_members,
               COUNT(*) FILTER (WHERE event_type = 'view') AS views,
               COUNT(*) FILTER (WHERE event_type = 'search') AS searches,
               COUNT(*) FILTER (WHERE event_type = 'save') AS saves,
               COUNT(*) FILTER (WHERE event_type = 'post') AS posts,
               COUNT(*) FILTER (WHERE event_type = 'comment') AS comments,
               COUNT(*) FILTER (WHERE event_type = 'upvote') AS upvotes
        FROM fact_activity f {topic_join} JOIN dim_member m USING (member_key) WHERE {where}""", p)[0]
    mw = ["NOT excluded"] if not f.include_flagged else ["TRUE"]
    mp = []
    if f.dept:
        mw.append("department = ?")
        mp.append(f.dept)
    row["members"] = con.execute(f"SELECT COUNT(*) FROM dim_member WHERE {' AND '.join(mw)} AND role <> 'admin'",
                                 mp).fetchone()[0]
    return row


def engagement_weekly(con, f):
    """Weekly counts per event type -> two charts (reading vs discussing: different scales, never one axis)."""
    where, p = _scope(f)
    topic_join = ""
    if f.topic:
        topic_join = ("JOIN (SELECT DISTINCT event_id FROM fact_topic_activity ta JOIN dim_topic t USING (topic_key) "
                      "WHERE t.topic = ?) te USING (event_id)")
        p = [f.topic] + p
    rows = _rows(con, f"""
        SELECT d.week_start, f.event_type, COUNT(*) AS n
        FROM fact_activity f {topic_join} JOIN dim_member m USING (member_key) JOIN dim_date d USING (date_key)
        WHERE {where} AND f.event_type IN ('view','search','save','post','comment','upvote')
        GROUP BY 1, 2 ORDER BY 1""", p)
    weeks = sorted({r["week_start"] for r in rows})
    idx = {w: i for i, w in enumerate(weeks)}
    series = {e: [0] * len(weeks) for e in READING + DISCUSSION}
    for r in rows:
        series[r["event_type"]][idx[r["week_start"]]] = r["n"]
    labels = [w.isoformat() for w in weeks]
    names = {"view": "Views", "search": "Searches", "save": "Saves", "post": "Posts", "comment": "Comments",
             "upvote": "Upvotes"}
    return ({"labels": labels, "xLabel": "Week starting", "series": [{"name": names[e], "values": series[e]} for e in READING]},
            {"labels": labels, "xLabel": "Week starting", "series": [{"name": names[e], "values": series[e]} for e in DISCUSSION]})


def topic_department_matrix(con, f):
    where, p = _scope(f, with_topic=True)
    rows = _rows(con, f"""
        SELECT m.department, t.topic, ROUND(SUM(f.weight), 1) AS units
        FROM fact_topic_activity f JOIN dim_member m USING (member_key) JOIN dim_topic t USING (topic_key)
        WHERE {where} GROUP BY 1, 2""", p)
    return rows


def topics_over_time(con, f, by="topic", top=6):
    """Monthly activity units per topic (or per department / member when drilling into a topic)."""
    where, p = _scope(f, with_topic=True)
    key = {"topic": "t.topic", "department": "m.department", "member": "m.name"}[by]
    rows = _rows(con, f"""
        SELECT d.month, {key} AS k, SUM(f.weight) AS units
        FROM fact_topic_activity f JOIN dim_member m USING (member_key) JOIN dim_topic t USING (topic_key)
             JOIN dim_date d USING (date_key)
        WHERE {where} GROUP BY 1, 2""", p)
    totals = {}
    for r in rows:
        totals[r["k"]] = totals.get(r["k"], 0) + r["units"]
    keep = sorted(totals, key=lambda k: (-totals[k], k))[:top]
    ms = sorted({r["month"] for r in rows})
    series = {k: [0.0] * len(ms) for k in keep}
    for r in rows:
        if r["k"] in series:
            series[r["k"]][ms.index(r["month"])] = round(r["units"], 1)
    return {"labels": ms, "xLabel": "Month", "series": [{"name": k, "values": series[k]} for k in keep]}


def department_interactions(con, f):
    """Who responds to whom: comments, replies, upvotes and follows between departments."""
    lo, hi = f.date_keys()
    excl = "" if f.include_flagged else "AND NOT s.excluded AND NOT d.excluded"
    rows = _rows(con, f"""
        SELECT s.department AS src, d.department AS dst, COUNT(*) AS n
        FROM fact_interaction i JOIN dim_member s ON s.member_key = i.src_member_key
             JOIN dim_member d ON d.member_key = i.dst_member_key
        WHERE i.date_key BETWEEN ? AND ? {excl}
        GROUP BY 1, 2""", [lo, hi])
    total = sum(r["n"] for r in rows)
    cross = sum(r["n"] for r in rows if r["src"] != r["dst"])
    return rows, (cross / total if total else 0.0)


def top_papers(con, f, kind="saved", limit=10):
    lo, hi = f.date_keys()
    extra, params = ["NOT m.excluded"] if not f.include_flagged else [], [lo, hi]
    if f.dept:
        extra.append("m.department = ?")
        params.append(f.dept)
    if f.member:
        extra.append("m.member_key = ?")
        params.append(f.member)
    topic_filter = ""
    if f.topic:
        topic_filter = ("AND x.paper_key IN (SELECT b.paper_key FROM bridge_paper_topic b "
                        "JOIN dim_topic t USING (topic_key) WHERE t.topic = ?)")
        params.append(f.topic)
    cond = (" AND " + " AND ".join(extra)) if extra else ""
    if kind == "saved":
        sql = f"""SELECT x.paper_key, p.title, COUNT(DISTINCT x.member_key) AS n
                  FROM fact_save x JOIN dim_member m USING (member_key) JOIN dim_paper p USING (paper_key)
                  WHERE x.date_key BETWEEN ? AND ? {cond} {topic_filter}
                  GROUP BY 1, 2 ORDER BY n DESC, x.paper_key LIMIT {int(limit)}"""
    else:
        sql = f"""SELECT x.paper_key, p.title, COUNT(*) AS n,
                         COUNT(DISTINCT x.post_id) AS posts, COUNT(*) FILTER (WHERE x.kind = 'comment') AS comments
                  FROM fact_discussion x JOIN dim_member m USING (member_key) JOIN dim_paper p USING (paper_key)
                  WHERE x.date_key BETWEEN ? AND ? {cond} {topic_filter}
                  GROUP BY 1, 2 ORDER BY n DESC, x.paper_key LIMIT {int(limit)}"""
    return _rows(con, sql, params)


def member_table(con, f, limit=60):
    where, p = _scope(f)
    topic_cond, tp = "", []
    if f.topic:
        topic_cond = "AND t.topic = ?"
        tp = [f.topic]
    rows = _rows(con, f"""
        WITH act AS (
            SELECT f.member_key, COUNT(*) AS events,
                   COUNT(*) FILTER (WHERE event_type = 'post') AS posts,
                   COUNT(*) FILTER (WHERE event_type = 'comment') AS comments,
                   COUNT(*) FILTER (WHERE event_type = 'save') AS saves
            FROM fact_activity f JOIN dim_member m USING (member_key) WHERE {where} GROUP BY 1),
        tops AS (
            SELECT f.member_key, t.topic, SUM(f.weight) AS u,
                   ROW_NUMBER() OVER (PARTITION BY f.member_key ORDER BY SUM(f.weight) DESC, t.topic) AS rk
            FROM fact_topic_activity f JOIN dim_member m USING (member_key) JOIN dim_topic t USING (topic_key)
            WHERE {where} {topic_cond} GROUP BY 1, 2)
        SELECT m.member_key, m.name, m.role, m.department, m.flag_status, a.events, a.posts, a.comments, a.saves,
               tp.topic AS top_topic, ROUND(tp.u, 1) AS topic_units
        FROM act a JOIN dim_member m USING (member_key)
             {'JOIN' if f.topic else 'LEFT JOIN'} (SELECT * FROM tops WHERE rk = 1) tp USING (member_key)
        ORDER BY {'tp.u' if f.topic else 'a.events'} DESC, m.name LIMIT {int(limit)}""", p + p + tp)
    return rows


def partner_departments(con, f):
    rows, _ = department_interactions(con, Filters(start=f.start, end=f.end, include_flagged=f.include_flagged))
    out = {}
    for r in rows:
        if r["src"] == f.dept and r["dst"] != f.dept:
            out[r["dst"]] = out.get(r["dst"], 0) + r["n"]
        elif r["dst"] == f.dept and r["src"] != f.dept:
            out[r["src"]] = out.get(r["src"], 0) + r["n"]
    return sorted(out.items(), key=lambda kv: -kv[1])


def member_detail(con, f):
    lo, hi = f.date_keys()
    m = _rows(con, "SELECT * FROM dim_member WHERE member_key = ?", [f.member])
    if not m:
        return None
    topics = _rows(con, """
        SELECT t.topic, ROUND(SUM(f.weight), 1) AS units FROM fact_topic_activity f JOIN dim_topic t USING (topic_key)
        WHERE f.member_key = ? AND f.date_key BETWEEN ? AND ? GROUP BY 1 ORDER BY 2 DESC, 1 LIMIT 10""",
                   [f.member, lo, hi])
    collaborators = _rows(con, """
        SELECT o.member_key, o.name, o.department, COUNT(*) AS n,
               STRING_AGG(DISTINCT i.kind, ', ' ORDER BY i.kind) AS kinds
        FROM fact_interaction i
             JOIN dim_member o ON o.member_key = CASE WHEN i.src_member_key = ? THEN i.dst_member_key
                                                      ELSE i.src_member_key END
        WHERE (i.src_member_key = ? OR i.dst_member_key = ?) AND i.date_key BETWEEN ? AND ?
        GROUP BY 1, 2, 3 ORDER BY n DESC, o.name LIMIT 10""", [f.member, f.member, f.member, lo, hi])
    return {"member": m[0], "topics": topics, "collaborators": collaborators}


# ---------------------------------------------------------------------------
# One call per dashboard page
# ---------------------------------------------------------------------------
def dashboard(f):
    con = connect()
    try:
        data = {"level": f.level(), "months": months(con), "kpis": kpis(con, f)}
        data["reading"], data["discussion"] = engagement_weekly(con, f)
        data["saved"] = top_papers(con, f, "saved")
        data["discussed"] = top_papers(con, f, "discussed")
        if data["level"] == "university":
            data["matrix"] = topic_department_matrix(con, f)
            data["topics_time"] = topics_over_time(con, f, "topic")
            data["interactions"], data["cross_share"] = department_interactions(con, f)
        elif data["level"] == "department":
            data["topics_time"] = topics_over_time(con, f, "topic")
            data["matrix"] = topic_department_matrix(con, f)
            data["members"] = member_table(con, f)
            data["partners"] = partner_departments(con, f)
        elif data["level"] == "topic":
            data["topics_time"] = topics_over_time(con, f, "member" if f.dept else "department")
            data["members"] = member_table(con, f)
        else:
            data["detail"] = member_detail(con, f)
        return data
    finally:
        con.close()


# ---------------------------------------------------------------------------
# Hierarchical clustering of research topics
# ---------------------------------------------------------------------------
def topic_vectors(min_papers=3):
    """Average LSA vector of each catalog topic's papers -> (names, unit-length matrix)."""
    from modules.search import get_index
    idx = get_index()
    home = topic_department()
    rows = {}
    # ORDER BY: the per-topic lists are averaged below; a fixed order gives the same floating-point sums everywhere
    for pid, name in (db.session.query(paper_tags.c.paper_id, Tag.name).join(Tag, Tag.id == paper_tags.c.tag_id)
                      .order_by(paper_tags.c.paper_id, paper_tags.c.tag_id)):
        r = idx.paper_row.get(pid)
        if r is not None and name in home:
            rows.setdefault(name, []).append(r)
    names = sorted(n for n in rows if len(rows[n]) >= min_papers)
    if len(names) < 3:
        return names, None
    vecs = np.vstack([idx.paper_vecs[rows[n]].mean(axis=0) for n in names])
    vecs /= np.linalg.norm(vecs, axis=1, keepdims=True)
    return names, vecs


def cluster_topics(names, vecs, k=None, method="ward"):
    """Agglomerative clustering on cosine distance. Returns linkage matrix and flat cluster labels (k groups).

    Ward needs Euclidean distances; for unit vectors |a - b| = sqrt(2 * cosine distance), same ordering."""
    dist = np.clip(1.0 - vecs @ vecs.T, 0, 2)
    np.fill_diagonal(dist, 0.0)
    d = np.sqrt(2.0 * dist) if method == "ward" else dist
    Z = linkage(squareform(d, checks=False), method=method)
    k = k or len(DEPARTMENTS)
    labels = fcluster(Z, t=k, criterion="maxclust")
    return Z, labels, dist


def coactivity_vectors(names):
    """Topic -> which members are active in it (weighted activity units), from the warehouse."""
    con = connect()
    try:
        rows = con.execute("""SELECT t.topic, f.member_key, SUM(f.weight) FROM fact_topic_activity f
                              JOIN dim_topic t USING (topic_key) JOIN dim_member m USING (member_key)
                              WHERE NOT m.excluded GROUP BY 1, 2""").fetchall()
    finally:
        con.close()
    members = sorted({r[1] for r in rows})
    if not members:
        return None
    M = np.zeros((len(names), len(members)))
    pos = {m: i for i, m in enumerate(members)}
    for topic, mk, w in rows:
        if topic in names:
            M[names.index(topic), pos[mk]] = w
    return M / np.maximum(np.linalg.norm(M, axis=1, keepdims=True), 1e-9)


def topic_dendrogram(k=None, basis="content"):
    """Cached dendrogram data. basis: 'content' (what papers are about) or 'people' (who works on the topics)."""
    from modules.recommendations import _cached
    return _cached(f"topic_dendrogram_{basis}", lambda idx: _dendrogram_data(k, basis))


def _dendrogram_data(k=None, basis="content"):
    names, vecs = topic_vectors()
    if vecs is None:
        return None
    if basis == "people":
        vecs = coactivity_vectors(names)
        if vecs is None or not vecs.any():
            return None
    Z, labels, _ = cluster_topics(names, vecs, k)
    d = dendrogram(Z, labels=names, no_plot=True)
    palette = ["#2B5797", "#D6A329", "#00b894", "#c4467a", "#008a17", "#6a4ce2", "#ec4647", "#38a3d6"]  # brand chart palette
    cluster_of = dict(zip(names, labels))
    home = topic_department()
    order = d["ivl"]
    k_eff = len(set(labels))
    cut = float(Z[-k_eff + 1, 2] + Z[-k_eff, 2]) / 2 if k_eff > 1 else None
    return {"icoord": d["icoord"], "dcoord": d["dcoord"],
            "labels": [f"{n} ({DEPT_SHORT.get(home.get(n, ''), '?')})" for n in order],
            "leafColors": [palette[(cluster_of[n] - 1) % len(palette)] for n in order], "cut": cut,
            "clusters": [[n for n in names if cluster_of[n] == c] for c in sorted(set(labels))]}
