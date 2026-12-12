"""
database/copy_sqlite_to_postgres.py: the SQLite -> PostgreSQL data copy and its verification.

The normalisation / safety tests run everywhere. The copy itself needs PostgreSQL and runs only when the suite is
started with TEST_DATABASE_URL=postgresql://... (it uses that empty test database as the copy target).
"""
import hashlib
import importlib.util
import os
import sqlite3
from datetime import date, datetime

import pytest
import sqlalchemy as sa

from models import db

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
_spec = importlib.util.spec_from_file_location("copy_pg", os.path.join(ROOT, "database", "copy_sqlite_to_postgres.py"))
copy_pg = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(copy_pg)


def quiet(*_a, **_k):
    pass


# ---------------------------------------------------------------------------
# Normalisation used by the checksums (no database needed)
# ---------------------------------------------------------------------------
def test_normalisation_gives_one_form_for_both_databases():
    n = copy_pg._norm
    assert n("datetime", "2026-05-15 05:14:26.000000", "sqlite", "x") == \
        n("datetime", datetime(2026, 5, 15, 5, 14, 26), "postgresql", "x") == "2026-05-15 05:14:26.000000"
    assert n("datetime", "2026-05-15 05:14:26.123456", "sqlite", "x") == "2026-05-15 05:14:26.123456"
    assert n("date", "2021-04-08", "sqlite", "x") == n("date", date(2021, 4, 8), "postgresql", "x")
    assert n("bool", 1, "sqlite", "x") == n("bool", True, "postgresql", "x") == "true"
    assert n("bool", 0, "sqlite", "x") == n("bool", False, "postgresql", "x") == "false"
    assert n("float", 0.30000000000000004, "sqlite", "x") == n("float", 0.30000000000000004, "postgresql", "x")
    assert n("float", 0.3, "sqlite", "x") != n("float", 0.30000000000000004, "postgresql", "x")  # exact, no rounding
    assert n("json", '{"a": 1}', "sqlite", "x") == '{"a": 1}' and n("json", None, "sqlite", "x") is None
    assert n("json", "null", "sqlite", "x") == "null"  # JSON null and SQL NULL stay different


@pytest.mark.parametrize("kind, value", [("bool", 2), ("int", "12"), ("int", 1.5), ("text", 5),
                                         ("datetime", "yesterday")])
def test_normalisation_refuses_values_of_the_wrong_type(kind, value):
    with pytest.raises(copy_pg.CopyError):
        copy_pg._norm(kind, value, "sqlite", "t.c")


def test_snapshot_never_changes_the_source(tmp_path):
    src = tmp_path / "src.db"
    con = sqlite3.connect(src)
    con.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT)")
    con.execute("INSERT INTO t VALUES (1, 'x')")
    con.commit()
    con.close()
    before = hashlib.sha256(src.read_bytes()).hexdigest()
    snap = copy_pg.snapshot_source(str(src), quiet, str(tmp_path / "snaps"))
    assert hashlib.sha256(src.read_bytes()).hexdigest() == before
    assert sqlite3.connect(snap).execute("SELECT v FROM t").fetchone() == ("x",)
    with pytest.raises(copy_pg.CopyError):
        copy_pg.snapshot_source(str(tmp_path / "missing.db"), quiet, str(tmp_path))


def test_target_must_be_postgresql(tmp_path):
    with pytest.raises(copy_pg.CopyError, match="must be PostgreSQL"):
        copy_pg.check_target(sa.create_engine(f"sqlite:///{tmp_path / 'x.db'}"), quiet)


# ---------------------------------------------------------------------------
# The real copy (PostgreSQL only)
# ---------------------------------------------------------------------------
TRICKY_ROWS = [
    # users: inactive account, microseconds, non-ASCII text, empty string vs NULL
    """INSERT INTO "user" (id, name, email, password, role, department, research_interests, bio, created_at, active)
       VALUES (3, 'Zoë Ångström', 'zoe@example.com', 'h', 'faculty', 'Law', '', NULL,
               '2026-05-15 05:14:26.123456', 0),
              (7, 'Ravi', 'ravi@example.com', 'h', 'student', NULL, 'NLP ☕', 'bio', '2026-06-01 00:00:00.000000', 1)""",
    # paper 1 is a duplicate of paper 2: a FORWARD self-reference; updated_at must survive the second pass
    """INSERT INTO paper (id, title, item_type, canonical_id, pagerank, published_date, created_at, updated_at,
                          cited_by_count)
       VALUES (1, 'Duplicate', 'paper', 2, 0.30000000000000004, '2021-04-08', '2026-01-01 10:00:00.000000',
               '2026-02-02 02:02:02.222222', 0),
              (2, 'Original', 'paper', NULL, 1e-300, NULL, '2026-01-01 09:00:00.000000',
               '2026-01-01 09:00:00.000000', NULL)""",
    "INSERT INTO post (id, user_id, content, created_at, upvote_count) VALUES (5, 7, 'Hi', NULL, 2)",
    # comment 10 replies to comment 11 (forward self-reference)
    """INSERT INTO comment (id, post_id, user_id, content, created_at, parent_id, upvote_count)
       VALUES (10, 5, 3, 'reply', '2026-07-01 00:00:00.000000', 11, 0),
              (11, 5, 7, 'first', '2026-06-30 00:00:00.000000', NULL, 1)""",
    # JSON: SQL NULL, the JSON value null, and an object with non-ASCII text
    """INSERT INTO activity_event (id, user_id, event_type, extra, created_at)
       VALUES (1, 7, 'view', NULL, '2026-07-01 00:00:00.000000'),
              (2, 7, 'view', 'null', '2026-07-01 00:00:01.000000'),
              (3, NULL, 'search', '{"q": "café ☕", "n": [1, 2.5]}', '2026-07-01 00:00:02.000000')""",
    "INSERT INTO user_tag (user_id, tag_id) SELECT 7, id FROM tag",
]


@pytest.fixture
def pg_target(app):
    """The (PostgreSQL) test database, emptied and migrated: a valid copy target. Restored afterwards."""
    if db.engine.dialect.name != "postgresql":
        pytest.skip("needs PostgreSQL: run with TEST_DATABASE_URL=postgresql://.../<name>_test")
    from flask_migrate import upgrade

    def wipe():
        db.session.remove()
        db.drop_all()
        with db.engine.begin() as conn:
            conn.exec_driver_sql("DROP TABLE IF EXISTS alembic_version")
    wipe()
    upgrade()
    yield os.environ["DATABASE_URL"]
    wipe()
    db.create_all()


@pytest.fixture
def tricky_sqlite(tmp_path):
    path = tmp_path / "source.db"
    engine = sa.create_engine(f"sqlite:///{path}")
    db.metadata.create_all(engine)
    engine.dispose()
    con = sqlite3.connect(path)
    con.execute("INSERT INTO tag (id, name, created_at) VALUES (4, 'nlp', '2026-01-01 00:00:00.000000')")
    for sql in TRICKY_ROWS:
        con.execute(sql)
    # floats are bound, not written as SQL literals: SQLite's literal parser is not correctly rounded for extreme
    # values (the literal 1e-300 is stored as 9.999999999999999e-301), while a bound Python float is exact
    con.executemany("UPDATE paper SET pagerank = ? WHERE id = ?", [(0.30000000000000004, 1), (1e-300, 2)])
    con.commit()
    con.close()
    return str(path)


def test_copy_preserves_everything_and_verifies(pg_target, tricky_sqlite, tmp_path):
    result = copy_pg.copy_database(tricky_sqlite, pg_target, quiet, str(tmp_path / "snaps"))
    assert result["rows_copied"]["paper"] == 2 and result["rows_copied"]["activity_event"] == 3
    report = copy_pg.verify(result["snapshot"], pg_target, quiet)
    assert report["ok"], report["problems"]
    assert all(t["match"] for t in report["tables"].values())

    with db.engine.connect() as conn:
        q = lambda sql: conn.exec_driver_sql(sql).fetchall()  # noqa: E731
        assert q('SELECT id, active, created_at FROM "user" ORDER BY id') == [
            (3, False, datetime(2026, 5, 15, 5, 14, 26, 123456)), (7, True, datetime(2026, 6, 1))]
        assert q('SELECT name, research_interests, bio FROM "user" WHERE id = 3') == [("Zoë Ångström", "", None)]
        assert q("SELECT id, canonical_id, updated_at, pagerank FROM paper ORDER BY id") == [
            (1, 2, datetime(2026, 2, 2, 2, 2, 2, 222222), 0.30000000000000004),
            (2, None, datetime(2026, 1, 1, 9), 1e-300)]
        assert q("SELECT id, parent_id FROM comment ORDER BY id") == [(10, 11), (11, None)]
        assert q("SELECT id, extra IS NULL, extra::text FROM activity_event ORDER BY id") == [
            (1, True, None), (2, False, "null"), (3, False, '{"q": "café ☕", "n": [1, 2.5]}')]
        # sequences continue after the copied ids; an empty table starts at 1
        assert q("SELECT nextval(pg_get_serial_sequence('\"user\"', 'id'))") == [(8,)]
        assert q("SELECT nextval(pg_get_serial_sequence('rss_feed', 'id'))") == [(1,)]


def test_copy_refuses_a_target_that_is_not_empty(pg_target, tricky_sqlite, tmp_path):
    copy_pg.copy_database(tricky_sqlite, pg_target, quiet, str(tmp_path / "s1"))
    with pytest.raises(copy_pg.CopyError, match="NOT empty"):
        copy_pg.copy_database(tricky_sqlite, pg_target, quiet, str(tmp_path / "s2"))
    with db.engine.connect() as conn:
        assert conn.exec_driver_sql('SELECT COUNT(*) FROM "user"').scalar() == 2  # unchanged, not doubled


def test_verification_detects_a_changed_value(pg_target, tricky_sqlite, tmp_path):
    result = copy_pg.copy_database(tricky_sqlite, pg_target, quiet, str(tmp_path / "snaps"))
    with db.engine.begin() as conn:  # one microsecond off in one row
        conn.exec_driver_sql("UPDATE comment SET created_at = created_at + interval '1 microsecond' WHERE id = 11")
    report = copy_pg.verify(result["snapshot"], pg_target, quiet)
    assert not report["ok"] and not report["tables"]["comment"]["match"]
    assert all(v["match"] for k, v in report["tables"].items() if k != "comment")


def test_copy_refuses_a_target_that_is_not_migrated(app, tricky_sqlite, tmp_path):
    if db.engine.dialect.name != "postgresql":
        pytest.skip("needs PostgreSQL")
    with db.engine.begin() as conn:
        conn.exec_driver_sql("DROP TABLE IF EXISTS alembic_version")
    with pytest.raises(copy_pg.CopyError, match="migration"):
        copy_pg.copy_database(tricky_sqlite, os.environ["DATABASE_URL"], quiet, str(tmp_path))
