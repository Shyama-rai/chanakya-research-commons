"""
F9 data warehouse: a star schema stored as Parquet files and queried with DuckDB.

Plain-language overview
-----------------------
The app database (SQLite) is designed for the website: many small reads and writes. Analytics asks
different questions ("activity per department per topic per month") that scan everything. So we copy the
data into a *star schema* - the classic data-warehouse layout:

    facts      = things that happened, one row each, with numbers and keys
                 fact_activity, fact_topic_activity, fact_interaction, fact_save, fact_discussion
    dimensions = descriptions the facts point to
                 dim_date, dim_member, dim_department, dim_topic, dim_paper
    bridge     = bridge_paper_topic links papers to their (possibly several) topics

          dim_date      dim_member ── dim_department
               \\          |
                fact_topic_activity ── dim_topic
                          |
                      dim_paper

Facts are stored as Parquet (a compressed, column-oriented file format) in data/warehouse/, the
"gold" layer after raw (bronze) and processed (silver). DuckDB, an embedded analytical database,
queries the Parquet files directly; because it reads only the columns a query needs, dashboard queries
stay fast as the data grows. The warehouse is rebuilt in a few seconds by `scripts/build_warehouse.py`,
the scheduler, or the admin "Refresh" button.
"""
import json
import os
import time
from datetime import datetime

import duckdb
import pandas as pd
from flask import current_app

from constants import DEPARTMENTS
from models import db, utcnow
from modules.catalog import topic_department

TABLES = ["dim_date", "dim_member", "dim_department", "dim_topic", "dim_paper", "bridge_paper_topic", "fact_activity",
          "fact_topic_activity", "fact_interaction", "fact_save", "fact_discussion"]


def warehouse_dir():
    return current_app.config["WAREHOUSE_DIR"]


def _sql(query, **params):
    # Every query passed here has an ORDER BY, so the Parquet files get the same row order on SQLite and
    # PostgreSQL (without it each database returns rows in its own, unspecified order).
    return pd.read_sql_query(db.text(query), db.engine, params=params or None)


def _date_key(ts):
    return ts.dt.strftime("%Y%m%d").astype("int64")


def build_frames():
    """Read the app database and return {table_name: DataFrame} for the star schema."""
    from modules.trends import build_topic_activity

    # "user" is quoted: it is a reserved word in PostgreSQL (unquoted it would mean CURRENT_USER)
    users = _sql('SELECT id, name, role, department, created_at, active FROM "user" ORDER BY id')
    flagged = _sql("SELECT user_id, status FROM spam_flag ORDER BY id")
    flag_status = dict(zip(flagged["user_id"], flagged["status"]))
    dim_member = pd.DataFrame({
        "member_key": users["id"], "name": users["name"], "role": users["role"],
        "department": users["department"].fillna("Unknown"),
        "joined_date": pd.to_datetime(users["created_at"]).dt.date,
        "is_active": users["active"].astype(bool),
        "flag_status": [flag_status.get(u, "") for u in users["id"]],
    })
    # 'excluded' = activity left out of analytics by default: open or confirmed spam flags, and admins
    dim_member["excluded"] = dim_member["flag_status"].isin(["open", "confirmed"]) | (dim_member["role"] == "admin")
    depts = list(DEPARTMENTS) + sorted(set(dim_member["department"]) - set(DEPARTMENTS))
    dim_department = pd.DataFrame({"department_key": range(1, len(depts) + 1), "department": depts})

    tags = _sql("SELECT id, name FROM tag ORDER BY id")
    home = topic_department()
    dim_topic = pd.DataFrame({"topic_key": tags["id"], "topic": tags["name"],
                              "home_department": [home.get(n, "") for n in tags["name"]],
                              "is_catalog": [n in home for n in tags["name"]]})
    topic_key = dict(zip(dim_topic["topic"], dim_topic["topic_key"]))

    papers = _sql("SELECT id, canonical_id, title, publication_year, item_type, source, pagerank, cited_by_count "
                  "FROM paper ORDER BY id")
    canonical = dict(zip(papers["id"], papers["canonical_id"].fillna(papers["id"]).astype("int64")))
    canon_rows = papers[papers["canonical_id"].isna()]
    dim_paper = pd.DataFrame({"paper_key": canon_rows["id"], "title": canon_rows["title"],
                              "year": canon_rows["publication_year"], "item_type": canon_rows["item_type"],
                              "source": canon_rows["source"], "pagerank": canon_rows["pagerank"].fillna(0.0),
                              "cited_by_count": canon_rows["cited_by_count"].fillna(0).astype("int64")})

    pt = _sql("SELECT paper_id, tag_id FROM paper_tag ORDER BY paper_id, tag_id")
    bridge_paper_topic = pd.DataFrame({"paper_key": pt["paper_id"].map(lambda v: canonical.get(int(v), int(v))),
                                       "topic_key": pt["tag_id"]}).drop_duplicates()

    ev = _sql("SELECT id, user_id, event_type, target_type, target_id, created_at FROM activity_event "
              "WHERE user_id IS NOT NULL ORDER BY id")
    ev["created_at"] = pd.to_datetime(ev["created_at"], format="mixed")
    is_paper = ev["target_type"] == "paper"
    fact_activity = pd.DataFrame({
        "event_id": ev["id"], "date_key": _date_key(ev["created_at"]), "hour": ev["created_at"].dt.hour,
        "member_key": ev["user_id"], "event_type": ev["event_type"],
        "paper_key": ev["target_id"].where(is_paper).map(lambda v: canonical.get(int(v)) if v == v else None)
                                     .astype("Int64"),
        "post_id": ev["target_id"].where(ev["target_type"] == "post").astype("Int64"),
    })

    ta = build_topic_activity(use_index=True)
    if len(ta):
        n_topics = ta.groupby("event_id")["topic"].transform("size")
        fact_topic_activity = pd.DataFrame({
            "event_id": ta["event_id"], "date_key": _date_key(ta["created_at"]), "member_key": ta["user_id"],
            "topic_key": ta["topic"].map(topic_key).astype("Int64"), "event_type": ta["event_type"],
            "weight": 1.0 / n_topics})
    else:
        fact_topic_activity = pd.DataFrame(columns=["event_id", "date_key", "member_key", "topic_key", "event_type",
                                                    "weight"])

    # Interactions between members: who responded to whom (collaboration network)
    inter = pd.concat([
        _sql("SELECT c.created_at, c.user_id AS src, p.user_id AS dst, 'comment' AS kind "
             "FROM comment c JOIN post p ON p.id = c.post_id WHERE c.parent_id IS NULL ORDER BY c.id"),
        _sql("SELECT c.created_at, c.user_id AS src, pc.user_id AS dst, 'reply' AS kind "
             "FROM comment c JOIN comment pc ON pc.id = c.parent_id ORDER BY c.id"),
        _sql("SELECT u.created_at, u.user_id AS src, p.user_id AS dst, 'upvote' AS kind "
             "FROM upvote u JOIN post p ON u.target_type = 'post' AND p.id = u.target_id ORDER BY u.id"),
        _sql("SELECT u.created_at, u.user_id AS src, c.user_id AS dst, 'upvote' AS kind "
             "FROM upvote u JOIN comment c ON u.target_type = 'comment' AND c.id = u.target_id ORDER BY u.id"),
        _sql("SELECT created_at, follower_id AS src, followed_id AS dst, 'follow' AS kind FROM follow_user ORDER BY id"),
    ], ignore_index=True)
    inter = inter[inter["src"] != inter["dst"]]
    inter["created_at"] = pd.to_datetime(inter["created_at"], format="mixed")
    fact_interaction = pd.DataFrame({"date_key": _date_key(inter["created_at"]), "src_member_key": inter["src"],
                                     "dst_member_key": inter["dst"], "kind": inter["kind"]})

    saves = _sql("SELECT id, user_id, paper_id, saved_at FROM saved_paper ORDER BY id")
    saves["saved_at"] = pd.to_datetime(saves["saved_at"], format="mixed")
    fact_save = pd.DataFrame({"save_id": saves["id"], "date_key": _date_key(saves["saved_at"]),
                              "member_key": saves["user_id"],
                              "paper_key": saves["paper_id"].map(lambda v: canonical.get(int(v), int(v)))})

    disc = pd.concat([
        _sql("SELECT pa.paper_id, p.id AS post_id, p.user_id, p.created_at, 'post' AS kind "
             "FROM post_attachment pa JOIN post p ON p.id = pa.post_id WHERE pa.paper_id IS NOT NULL ORDER BY pa.id"),
        _sql("SELECT pa.paper_id, p.id AS post_id, c.user_id, c.created_at, 'comment' AS kind "
             "FROM post_attachment pa JOIN post p ON p.id = pa.post_id JOIN comment c ON c.post_id = p.id "
             "WHERE pa.paper_id IS NOT NULL ORDER BY pa.id, c.id"),
    ], ignore_index=True)
    disc["created_at"] = pd.to_datetime(disc["created_at"], format="mixed")
    fact_discussion = pd.DataFrame({"paper_key": disc["paper_id"].map(lambda v: canonical.get(int(v), int(v))),
                                    "post_id": disc["post_id"], "member_key": disc["user_id"],
                                    "date_key": _date_key(disc["created_at"]), "kind": disc["kind"]})

    all_dates = pd.concat([ev["created_at"], saves["saved_at"], inter["created_at"]]).dropna()
    if len(all_dates):
        days = pd.date_range(all_dates.min().normalize(), all_dates.max().normalize(), freq="D")
    else:
        days = pd.date_range(utcnow().date(), utcnow().date(), freq="D")
    dim_date = pd.DataFrame({"date_key": days.strftime("%Y%m%d").astype("int64"), "date": days.date,
                             "year": days.year, "month": days.strftime("%Y-%m"),
                             "week_start": (days - pd.to_timedelta(days.day_of_week, unit="D")).date,
                             "weekday": days.day_name(), "is_weekend": days.day_of_week >= 5})

    return {"dim_date": dim_date, "dim_member": dim_member, "dim_department": dim_department,
            "dim_topic": dim_topic, "dim_paper": dim_paper, "bridge_paper_topic": bridge_paper_topic,
            "fact_activity": fact_activity,
            "fact_topic_activity": fact_topic_activity, "fact_interaction": fact_interaction,
            "fact_save": fact_save, "fact_discussion": fact_discussion}


def build_warehouse(log=print):
    """Rebuild every Parquet table (written to temporary files, then swapped in) and the DuckDB catalogue."""
    start = time.time()
    out = warehouse_dir()
    os.makedirs(out, exist_ok=True)
    frames = build_frames()
    counts = {}
    for name, df in frames.items():
        path = os.path.join(out, f"{name}.parquet")
        df.to_parquet(path + ".tmp", index=False)
        os.replace(path + ".tmp", path)
        counts[name] = len(df)
    meta = {"built_at": datetime.now().isoformat(timespec="seconds"), "rows": counts,
            "seconds": round(time.time() - start, 2)}
    with open(os.path.join(out, "warehouse_meta.json"), "w", encoding="utf-8") as fh:
        json.dump(meta, fh, indent=2)
    _write_duckdb_catalogue(out, log)
    log(f"  warehouse: {sum(counts.values())} rows in {len(counts)} tables ({meta['seconds']}s)")
    return meta


def _write_duckdb_catalogue(out, log):
    """warehouse.duckdb holds views over the Parquet files, for exploring with the DuckDB CLI or Python."""
    path = current_app.config["DUCKDB_PATH"]
    try:
        con = duckdb.connect(path)
        for t in TABLES:
            con.execute(f"CREATE OR REPLACE VIEW {t} AS SELECT * FROM read_parquet('{_pq(out, t)}')")
        con.close()
    except duckdb.Error as exc:  # e.g. the file is open in another program; the app does not need it
        log(f"  (warehouse.duckdb not updated: {exc})")


def _pq(out, table):
    return os.path.join(out, f"{table}.parquet").replace("\\", "/").replace("'", "''")


def warehouse_meta():
    path = os.path.join(warehouse_dir(), "warehouse_meta.json")
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def is_built():
    return all(os.path.exists(os.path.join(warehouse_dir(), f"{t}.parquet")) for t in TABLES)


def connect():
    """In-memory DuckDB connection with one view per Parquet table (no file locks, safe per request)."""
    out = warehouse_dir()
    con = duckdb.connect(":memory:")
    for t in TABLES:
        con.execute(f"CREATE VIEW {t} AS SELECT * FROM read_parquet('{_pq(out, t)}')")
    return con
