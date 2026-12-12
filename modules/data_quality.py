"""
Data quality checks: verifies the dataset against the PDF's minimum sizes and
checks that the synthetic activity is internally consistent (time never goes
backwards, counters match, every save has an event...).
"""
import json
import os
from collections import Counter
from datetime import timedelta
from decimal import Decimal

import pandas as pd
from sqlalchemy import func, inspect, text

from models import ActivityEvent, db

SYNTHETIC_DOMAIN = "chanakya.test"

# Portability rules for the raw SQL in this file (it must run on SQLite AND PostgreSQL):
#   * the member table is called "user", a reserved word in PostgreSQL -> always write it in double quotes
#     (unquoted, PostgreSQL reads it as CURRENT_USER and e.g. COUNT(*) silently returns 1);
#   * no SQLite-only functions (strftime, julianday, PRAGMA): dates are bucketed in pandas instead;
#   * no SUM(<condition>): PostgreSQL cannot sum booleans, so count with SUM(CASE WHEN ... THEN 1 ELSE 0 END).


def scalar(sql, **params):
    """One value from the app database, with the same Python type on SQLite and PostgreSQL.

    PostgreSQL returns AVG() as an exact NUMERIC (Python Decimal), SQLite as a float. The checks compare and round
    these shares to 3 decimals, so a float (15-17 significant digits) loses nothing that is used. Counts stay int.
    """
    value = db.session.execute(text(sql), params).scalar()
    return float(value) if isinstance(value, Decimal) else value


def _events_frame():
    """[event_type, created_at] of every activity event, with created_at as a real datetime on any database."""
    ev = pd.read_sql_query(text("SELECT event_type, created_at FROM activity_event"), db.engine)
    ev["created_at"] = pd.to_datetime(ev["created_at"], format="mixed")
    return ev


def _activity_span_days():
    """Days between the first and the last activity event (portable replacement for julianday())."""
    first, last = db.session.query(func.min(ActivityEvent.created_at), func.max(ActivityEvent.created_at)).one()
    if first is None or last is None:
        return 0
    return (last - first).total_seconds() / 86400


def run_checks(ground_truth_path=None):
    """Return a list of dicts: {group, check, value, required, ok}."""
    gt = None
    if ground_truth_path and os.path.exists(ground_truth_path):
        with open(ground_truth_path, encoding="utf-8") as fh:
            gt = json.load(fh)
    spam_ids = [a["user_id"] for a in gt.get("spam_accounts", [])] if gt else []
    spam_sql = ",".join(str(i) for i in spam_ids) or "-1"
    rows = []

    def add(group, check, value, required=None, ok=None):
        if ok is None:
            ok = value >= required if required is not None else True
        rows.append({"group": group, "check": check, "value": value, "required": required, "ok": bool(ok)})

    # ---- PDF minimum sizes ------------------------------------------------
    add("PDF minimums", "Paper records with abstracts", scalar(
        "SELECT COUNT(*) FROM paper WHERE item_type='paper' AND LENGTH(abstract) > 100"), 500)
    add("PDF minimums", "Citation links between papers", scalar("SELECT COUNT(*) FROM citation"), 1)
    add("PDF minimums", "Members (excluding planted spam/bots)",
        scalar(f"""SELECT COUNT(*) FROM "user" WHERE role != 'admin' AND id NOT IN ({spam_sql})"""), 50)
    add("PDF minimums", "Departments with members", scalar('SELECT COUNT(DISTINCT department) FROM "user"'), 6)
    add("PDF minimums", "Posts + comments",
        scalar("SELECT (SELECT COUNT(*) FROM post) + (SELECT COUNT(*) FROM comment)"), 2000)
    add("PDF minimums", "Save + view + search events",
        scalar("SELECT COUNT(*) FROM activity_event WHERE event_type IN ('save','view','search')"), 10000)
    add("PDF minimums", "Save + view + search events (excluding spam/bots)",
        scalar(f"SELECT COUNT(*) FROM activity_event WHERE event_type IN ('save','view','search') "
               f"AND user_id NOT IN ({spam_sql})"), 10000)
    span_days = _activity_span_days()
    add("PDF minimums", "Activity span in days (6 months = 182)", round(span_days, 1), 182)
    add("PDF minimums", "Follow links between members", scalar("SELECT COUNT(*) FROM follow_user"), 1)

    # ---- Internal consistency (each should be 0) -----------------------------
    zero_checks = {
        "Comments created before their post":
            "SELECT COUNT(*) FROM comment c JOIN post p ON p.id=c.post_id WHERE c.created_at < p.created_at",
        "Replies created before their parent comment":
            "SELECT COUNT(*) FROM comment c JOIN comment pc ON pc.id=c.parent_id WHERE c.created_at < pc.created_at",
        "Replies attached to a different post than their parent":
            "SELECT COUNT(*) FROM comment c JOIN comment pc ON pc.id=c.parent_id WHERE c.post_id != pc.post_id",
        "Posts created before their author joined":
            'SELECT COUNT(*) FROM post p JOIN "user" u ON u.id=p.user_id WHERE p.created_at < u.created_at',
        "Saves made before the member joined":
            'SELECT COUNT(*) FROM saved_paper s JOIN "user" u ON u.id=s.user_id WHERE s.saved_at < u.created_at',
        "Events before the member joined":
            'SELECT COUNT(*) FROM activity_event e JOIN "user" u ON u.id=e.user_id WHERE e.created_at < u.created_at',
        "Saved items without a matching 'save' event":
            """SELECT COUNT(*) FROM saved_paper s WHERE NOT EXISTS (SELECT 1 FROM activity_event e
               WHERE e.user_id=s.user_id AND e.event_type='save' AND e.target_id=s.paper_id)""",
        "Post upvote counters that disagree with upvote rows":
            """SELECT COUNT(*) FROM post p WHERE p.upvote_count != (SELECT COUNT(*) FROM upvote v
               WHERE v.target_type='post' AND v.target_id=p.id)""",
        "Comment upvote counters that disagree with upvote rows":
            """SELECT COUNT(*) FROM comment c WHERE c.upvote_count != (SELECT COUNT(*) FROM upvote v
               WHERE v.target_type='comment' AND v.target_id=c.id)""",
        "Upvotes before the item was created":
            """SELECT COUNT(*) FROM upvote v JOIN post p ON v.target_type='post' AND p.id=v.target_id
               WHERE v.created_at < p.created_at""",
        "Self-follows": "SELECT COUNT(*) FROM follow_user WHERE follower_id = followed_id",
        "Collection items whose saved paper belongs to another member":
            """SELECT COUNT(*) FROM collection_item ci JOIN collection c ON c.id=ci.collection_id
               JOIN saved_paper s ON s.id=ci.saved_paper_id WHERE s.user_id != c.user_id""",
    }
    for check, sql in zero_checks.items():
        value = scalar(sql)
        add("Consistency (must be 0)", check, value, ok=value == 0)

    # ---- Realism ----------------------------------------------------------------
    own_area = scalar(f"""
        SELECT AVG(CASE WHEN EXISTS (SELECT 1 FROM paper_tag pt JOIN user_tag ut ON ut.tag_id=pt.tag_id
                                     WHERE pt.paper_id=s.paper_id AND ut.user_id=s.user_id) THEN 1.0 ELSE 0 END)
        FROM saved_paper s WHERE s.user_id NOT IN ({spam_sql})""") or 0
    add("Realism", "Share of saves in the member's own interest areas", round(own_area, 3), ok=own_area > 0.6)
    ev = _events_frame()
    # '%Y-%W' = year + Monday-based week number, the same buckets SQLite's strftime('%Y-%W') produced
    weekly = ev.groupby(ev["created_at"].dt.strftime("%Y-%W")).size().sort_index()
    if len(weekly) > 2:
        cv = float(weekly.std() / weekly.mean())
        add("Realism", "Weekly activity variation (coefficient of variation)", round(cv, 3), ok=cv > 0.15)
    engaged = ev[ev["event_type"].isin(["view", "save", "post", "comment"])]
    weekend = float((engaged["created_at"].dt.day_of_week >= 5).mean()) if len(engaged) else 0  # 5, 6 = Sat, Sun
    add("Realism", "Share of activity on weekends (weekdays busier => well below 2/7=0.286)", round(weekend, 3),
        ok=weekend < 0.25)

    # ---- Ground truth -------------------------------------------------------------
    if gt:
        dup_ids = [d["duplicate_id"] for d in gt.get("duplicates", [])] + [d["original_id"] for d in gt.get("duplicates", [])]
        found = scalar(f"SELECT COUNT(*) FROM paper WHERE id IN ({','.join(map(str, dup_ids)) or '-1'})")
        add("Ground truth", "Planted duplicate pairs", len(gt.get("duplicates", [])), 1)
        add("Ground truth", "Duplicate/original paper IDs present in DB", found, ok=found == len(dup_ids))
        add("Ground truth", "Author name variants", sum(v["changed"] for v in gt.get("author_variants", [])), 30)
        add("Ground truth", "Spam / bot accounts", len(spam_ids), 1)
        add("Ground truth", "Topic spikes", len(gt.get("topic_spikes", [])), 1)
        add("Ground truth", "Co-save bundles", len(gt.get("co_save_bundles", [])), 1)
        cols = [c["name"] for c in inspect(db.engine).get_columns("user")]
        add("Ground truth", "No ground-truth label columns in the app database",
            "yes" if not any(c in cols for c in ("is_spam", "is_synthetic", "label")) else "NO",
            ok=not any(c in cols for c in ("is_spam", "is_synthetic", "label")))
    return rows


def _monthly_activity():
    """Events per calendar month, with view/search/save counts (bucketed in pandas: no strftime in SQL)."""
    ev = _events_frame()
    cols = ["month", "events", "views", "searches", "saves"]
    if ev.empty:
        return pd.DataFrame(columns=cols)
    ev["month"] = ev["created_at"].dt.strftime("%Y-%m")
    for col, kind in (("views", "view"), ("searches", "search"), ("saves", "save")):
        ev[col] = (ev["event_type"] == kind).astype("int64")
    out = ev.groupby("month", sort=True).agg(events=("event_type", "size"), views=("views", "sum"),
                                             searches=("searches", "sum"), saves=("saves", "sum"))
    return out.reset_index()[cols]


def descriptive_tables():
    q = lambda sql: pd.read_sql_query(text(sql), db.engine)  # noqa: E731
    return {
        "Members by department and role": q(
            """SELECT department,
                      SUM(CASE WHEN role='faculty' THEN 1 ELSE 0 END) AS faculty,
                      SUM(CASE WHEN role='researcher' THEN 1 ELSE 0 END) AS researchers,
                      SUM(CASE WHEN role='student' THEN 1 ELSE 0 END) AS students,
                      COUNT(*) AS total
               FROM "user" GROUP BY department ORDER BY department"""),
        "Activity events by type": q(
            "SELECT event_type, COUNT(*) AS events FROM activity_event GROUP BY event_type "
            "ORDER BY events DESC, event_type"),
        "Papers by source": q("SELECT source, COUNT(*) AS records FROM paper_source GROUP BY source "
                              "ORDER BY records DESC, source"),
        "Monthly activity": _monthly_activity(),
        "Top 10 topics by posts": q(
            """SELECT t.name AS topic, COUNT(*) AS posts FROM post_tag pt JOIN tag t ON t.id=pt.tag_id
               GROUP BY t.name ORDER BY posts DESC, t.name LIMIT 10"""),
    }


def to_markdown(rows, tables):
    lines = ["# Data summary", "", "Generated by `python scripts/data_report.py`.", ""]
    group = None
    for r in rows:
        if r["group"] != group:
            group = r["group"]
            lines += ["", f"## {group}", "", "| Check | Value | Required | Result |", "|---|---|---|---|"]
        req = "" if r["required"] is None else f">= {r['required']}"
        lines.append(f"| {r['check']} | {r['value']} | {req} | {'PASS' if r['ok'] else 'FAIL'} |")
    for title, df in tables.items():
        lines += ["", f"## {title}", "", df_to_markdown(df)]
    return "\n".join(lines) + "\n"


def df_to_markdown(df):
    header = "| " + " | ".join(map(str, df.columns)) + " |"
    sep = "|" + "---|" * len(df.columns)
    body = ["| " + " | ".join(str(v) for v in row) + " |" for row in df.itertuples(index=False)]
    return "\n".join([header, sep, *body])
