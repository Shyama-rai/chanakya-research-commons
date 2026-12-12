"""
SQLite -> PostgreSQL readiness (migration Phase 1).

The app still runs on SQLite; these tests make sure the code no longer depends on SQLite-only behaviour:
  * no SQLite-only SQL (unquoted "user" table, strftime/julianday/PRAGMA, SUM over a condition);
  * data-quality checks give correct numbers with the portable implementations;
  * over-long venue/URL values from external sources are shortened to the column size;
  * upvote counters are changed atomically by the database;
  * NULL scores sort last explicitly (PostgreSQL's default would put them first).
"""
import ast
import json
import os
import re
import sys
from datetime import datetime, timedelta

import pytest
from sqlalchemy import event, text
from sqlalchemy.dialects import postgresql

from models import ActivityEvent, Paper, PaperSource, Post, SpamFlag, TrendAlert, Upvote, db
from modules import data_quality, spam, trends
from modules.metadata import fit_text, upsert_paper

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


# ---------------------------------------------------------------------------
# 1. Static guard: no SQLite-only SQL in application code
# ---------------------------------------------------------------------------
# Folders with application SQL. database/migrate.py (an SQLite-only tool by design) and the FTS5 search index
# (a separate SQLite file, not the app database) are intentionally outside this check.
SCANNED = ["modules", "routes", "scripts", "evaluation"]
FORBIDDEN = {
    "unquoted reserved table name user": re.compile(r"\b(FROM|JOIN|INTO|UPDATE)\s+user\b", re.I),
    "SQLite julianday()": re.compile(r"\bjulianday\s*\(", re.I),
    "SQLite strftime() in SQL": re.compile(r"(?<![.\w])strftime\s*\(\s*'"),
    "SQLite PRAGMA": re.compile(r"\bPRAGMA\b"),
    "SUM over a boolean condition": re.compile(r"\bSUM\s*\(\s*[\w.]+\s*(=|<>|!=)", re.I),
}
ALLOW_MARKER = "dialect-specific"  # a line deliberately choosing SQL per database dialect


def _python_files():
    for folder in SCANNED:
        for base, _dirs, files in os.walk(os.path.join(ROOT, folder)):
            for name in files:
                if name.endswith(".py"):
                    yield os.path.join(base, name)


def _string_literals(source):
    """(line, text) of every string literal that is not a docstring (comments are never literals)."""
    tree = ast.parse(source)
    docstrings = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.body:
            first = node.body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
                docstrings.add(id(first.value))
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings:
            yield node.lineno, node.value


def test_no_sqlite_only_sql_in_application_code():
    problems = []
    for path in _python_files():
        with open(path, encoding="utf-8") as fh:
            source = fh.read()
        lines = source.splitlines()
        for lineno, literal in _string_literals(source):
            if ALLOW_MARKER in lines[lineno - 1]:
                continue
            for label, pattern in FORBIDDEN.items():
                if pattern.search(literal):
                    problems.append(f"{os.path.relpath(path, ROOT)}:{lineno}: {label}: {literal.strip()[:100]}")
    assert not problems, "SQLite-only SQL found:\n" + "\n".join(problems)


def test_guard_patterns_catch_the_old_queries():
    """The guard itself must recognise the exact forms that were fixed."""
    old = ["SELECT COUNT(*) FROM user", "JOIN user u ON u.id=e.user_id", "PRAGMA table_info(user)",
           "SELECT julianday(MAX(created_at))", "SELECT strftime('%Y-%W', created_at)", "SUM(role='faculty')"]
    for sql in old:
        assert any(p.search(sql) for p in FORBIDDEN.values()), sql
    ok = ['SELECT COUNT(*) FROM "user"', "ts.dt.strftime('%Y%m%d')", "SUM(CASE WHEN role='faculty' THEN 1 ELSE 0 END)",
          "FROM user_tag", "JOIN user_tag ut"]
    for sql in ok:
        assert not any(p.search(sql) for p in FORBIDDEN.values()), sql


# ---------------------------------------------------------------------------
# 2. Data-quality checks: portable implementations give the right numbers
# ---------------------------------------------------------------------------
def _event(user, kind, when):
    db.session.add(ActivityEvent(user_id=user.id, event_type=kind, created_at=when))


@pytest.fixture
def dq_world(app, make_user):
    a = make_user("ann", role="faculty", department="Law")
    b = make_user("bob", role="student", department="Law")
    c = make_user("cat", role="researcher", department="Biotechnology")
    admin = make_user("root", role="admin", department="Law")
    for u in (a, b, c, admin):  # joined before every event below
        u.created_at = datetime(2026, 1, 1)
    sat, mon = datetime(2026, 9, 5, 10), datetime(2026, 9, 7, 10)  # 5 Sep 2026 is a Saturday
    _event(a, "view", sat)
    _event(a, "save", mon)
    _event(b, "view", mon)
    _event(c, "search", datetime(2026, 10, 12, 18, 30))  # search: not in the weekend-share event types
    db.session.commit()
    return {"users": (a, b, c, admin), "first": sat, "last": datetime(2026, 10, 12, 18, 30)}


def _by_check(rows):
    return {r["check"]: r for r in rows}


def test_run_checks_counts_real_user_table_and_span(dq_world, tmp_path):
    gt = tmp_path / "gt.json"
    gt.write_text(json.dumps({"spam_accounts": [{"user_id": dq_world["users"][2].id}]}), encoding="utf-8")
    rows = _by_check(data_quality.run_checks(str(gt)))
    # Unquoted, PostgreSQL would have answered 1 (CURRENT_USER) here.
    assert rows["Members (excluding planted spam/bots)"]["value"] == 2  # ann + bob (cat is "spam", root is admin)
    assert rows["Departments with members"]["value"] == 2
    expected_span = (dq_world["last"] - dq_world["first"]).total_seconds() / 86400
    assert rows["Activity span in days (6 months = 182)"]["value"] == round(expected_span, 1)
    # view(Sat), save(Mon), view(Mon) -> 1 of 3 engaged events on a weekend
    assert rows["Share of activity on weekends (weekdays busier => well below 2/7=0.286)"]["value"] == round(1 / 3, 3)
    # Monday-based weeks: Sat 5 Sep (week 35) | Mon 7 Sep x2 (week 36) | Mon 12 Oct (week 41) -> counts 1, 2, 1
    counts = [1, 2, 1]
    mean = sum(counts) / 3
    std = (sum((c - mean) ** 2 for c in counts) / 2) ** 0.5  # sample std, as pandas computes it
    assert rows["Weekly activity variation (coefficient of variation)"]["value"] == round(std / mean, 3)
    # column check now uses SQLAlchemy's inspector instead of PRAGMA
    assert rows["No ground-truth label columns in the app database"]["value"] == "yes"


def test_run_checks_on_empty_activity(app, make_user):
    make_user("ann")
    rows = _by_check(data_quality.run_checks())
    assert rows["Activity span in days (6 months = 182)"]["value"] == 0


def test_weekly_buckets_match_sqlite_strftime(dq_world):
    """pandas '%Y-%W' must produce exactly the week labels SQLite's strftime('%Y-%W') produced."""
    if db.engine.dialect.name != "sqlite":
        pytest.skip("compares against SQLite's own strftime(); only meaningful on SQLite")
    sqlite_weeks = sorted(r[0] for r in db.session.execute(text(  # dialect-specific: SQLite reference value
        "SELECT DISTINCT strftime('%Y-%W', created_at) FROM activity_event")))  # dialect-specific
    ev = data_quality._events_frame()
    assert sorted(ev["created_at"].dt.strftime("%Y-%W").unique()) == sqlite_weeks


def test_descriptive_tables(dq_world):
    tables = data_quality.descriptive_tables()
    members = tables["Members by department and role"].set_index("department")
    assert members.loc["Law"].tolist() == [1, 0, 1, 3]  # faculty, researchers, students, total (incl. admin)
    assert members.loc["Biotechnology"].tolist() == [0, 1, 0, 1]
    assert list(members.index) == sorted(members.index)  # explicit ORDER BY department
    monthly = tables["Monthly activity"]
    assert monthly.to_dict("records") == [
        {"month": "2026-09", "events": 3, "views": 2, "searches": 0, "saves": 1},
        {"month": "2026-10", "events": 1, "views": 0, "searches": 1, "saves": 0},
    ]
    by_type = tables["Activity events by type"]
    assert by_type["event_type"].tolist() == ["view", "save", "search"]  # count desc, then name for ties


def test_monthly_activity_with_no_events(app):
    assert list(data_quality._monthly_activity().columns) == ["month", "events", "views", "searches", "saves"]


# ---------------------------------------------------------------------------
# 3. Text length of venue / URL from external sources
# ---------------------------------------------------------------------------
def test_long_venue_and_url_are_shortened_to_column_size(app):
    long_url = "https://example.org/" + "a" * 1500
    paper, status = upsert_paper({"title": "T" * 400, "venue": "V" * 500, "url": long_url,
                                  "source": "openalex", "external_id": "W1"})
    db.session.commit()
    assert status == "new"
    stored = db.session.get(Paper, paper.id)
    assert len(stored.title) == 300 and len(stored.venue) == 300 and len(stored.url) == 1000
    assert stored.url == long_url[:1000]
    assert len(PaperSource.query.one().url) == 1000


def test_fit_text_leaves_short_and_non_text_values_alone():
    assert fit_text("short", Paper, "venue") == "short"
    assert fit_text(None, Paper, "url") is None
    assert fit_text(5, Paper, "venue") == 5
    assert fit_text("x" * 5000, Paper, "abstract") == "x" * 5000  # TEXT column: no limit


# ---------------------------------------------------------------------------
# 4. Upvote counter: atomic UPDATE in the database
# ---------------------------------------------------------------------------
@pytest.fixture
def sql_log(app):
    statements = []

    def record(_conn, _cursor, statement, _params, _context, _many):
        statements.append(" ".join(statement.split()))
    event.listen(db.engine, "before_cursor_execute", record)
    yield statements
    event.remove(db.engine, "before_cursor_execute", record)


def _post(user):
    post = Post(user_id=user.id, title="P", content="Body")
    db.session.add(post)
    db.session.commit()
    return post


def test_upvote_uses_atomic_increment(logged_in, sql_log):
    client, user = logged_in
    post = _post(user)
    # parameter markers differ per driver (SQLite "?", psycopg "%(name)s"), so match up to the marker
    client.post(f"/upvote/post/{post.id}")
    updates = [s for s in sql_log if s.startswith("UPDATE post SET") and "upvote_count" in s]
    assert len(updates) == 1 and "upvote_count=(post.upvote_count + " in updates[0]
    client.post(f"/upvote/post/{post.id}")  # remove it again
    updates = [s for s in sql_log if s.startswith("UPDATE post SET") and "upvote_count" in s]
    assert len(updates) == 2 and "upvote_count=(post.upvote_count - " in updates[1]
    assert "post.upvote_count > " in updates[1]  # never below zero, decided by the database


def test_upvote_keeps_changes_made_by_other_workers(logged_in, make_user):
    """Another worker raised the counter after this request's object was loaded: no update is lost."""
    client, user = logged_in
    post = _post(user)
    db.session.execute(text("UPDATE post SET upvote_count = 5 WHERE id = :i"), {"i": post.id})
    db.session.commit()
    client.post(f"/upvote/post/{post.id}")
    db.session.refresh(post)
    assert post.upvote_count == 6


def test_upvote_counter_never_goes_below_zero(logged_in):
    client, user = logged_in
    post = _post(user)
    db.session.add(Upvote(user_id=user.id, target_type="post", target_id=post.id))  # counter out of sync: 0
    db.session.commit()
    client.post(f"/upvote/post/{post.id}")  # removes the upvote
    db.session.refresh(post)
    assert post.upvote_count == 0 and Upvote.query.count() == 0


# ---------------------------------------------------------------------------
# 5. NULL ordering is explicit
# ---------------------------------------------------------------------------
def test_trend_alerts_sort_null_scores_last(app, sql_log):
    end = datetime(2026, 9, 30)
    for topic, score in [("a", None), ("b", 1.0), ("c", 3.0)]:
        db.session.add(TrendAlert(topic=topic, window_start=end - timedelta(days=3), window_end=end, count=5,
                                  score=score))
    db.session.add(ActivityEvent(event_type="view", created_at=end))
    db.session.commit()
    assert [a.topic for a in trends.recent_alerts(days=30)] == ["c", "b", "a"]
    assert any("FROM trend_alert" in s and "NULLS LAST" in s for s in sql_log)


def test_spam_flags_sort_null_scores_last(app, make_user, client):
    from conftest import login
    admin = make_user("root", role="admin")
    users = [make_user(n) for n in ("ann", "bob", "cat")]
    for u, score in zip(users, [None, 0.4, 0.9]):
        db.session.add(SpamFlag(user_id=u.id, score=score, reason="test"))
    db.session.commit()
    login(client, admin)
    html = client.get("/admin/monitoring").get_data(as_text=True)
    assert html.index("Cat") < html.index("Bob") < html.index("Ann")


def test_nullslast_renders_for_postgresql():
    """The same ORDER BY compiles to NULLS LAST on PostgreSQL (checked without a PostgreSQL server)."""
    stmt = db.select(TrendAlert.id).order_by(TrendAlert.score.desc().nullslast())
    assert "NULLS LAST" in str(stmt.compile(dialect=postgresql.dialect()))


# ---------------------------------------------------------------------------
# 6. Typed date parameter and the benchmark's per-database week expression
# ---------------------------------------------------------------------------
def test_activity_by_hour_uses_typed_datetime(app, make_user):
    u = make_user("ann")
    latest = datetime(2026, 9, 30, 12)
    _event(u, "view", latest)
    _event(u, "view", latest - timedelta(hours=3))
    _event(u, "view", latest - timedelta(days=20))  # outside the 14-day window
    db.session.commit()
    out = spam.activity_by_hour(days=14)
    assert sum(out["values"]) == 2
    assert out["hours"][-1] == "2026-09-30 12:00"


def test_benchmark_week_expression_per_dialect():
    sys.path.insert(0, os.path.join(ROOT, "evaluation"))
    from eval_analytics import week_label_sql
    assert week_label_sql("e.created_at", "sqlite") == "strftime('%Y-%W', e.created_at)"  # dialect-specific
    assert week_label_sql("e.created_at", "postgresql") == "to_char(e.created_at, 'IYYY-IW')"
    with pytest.raises(ValueError):
        week_label_sql("x", "oracle")
