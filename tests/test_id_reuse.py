"""
No id of a deleted row may ever be handed out again, in either copy direction.

Why: the activity log (activity_event) keeps referring to posts, comments, papers, members and tags by id, without a
foreign key, after they are deleted (it is history). If a NEW row got such an id, those old records would silently
count for the new row (trends, analytics, recommendations). Plain SQLite (no AUTOINCREMENT) gives a new row
MAX(id)+1 and so reuses the ids of the newest deleted rows; PostgreSQL sequences never go back.

* Rollback copy (PostgreSQL -> SQLite): id tables are AUTOINCREMENT and SQLite's counter starts at the highest id
  ever used on PostgreSQL.
* Cutover copy (SQLite -> PostgreSQL): sequences start after the highest existing id, any id still referenced by the
  activity log / upvotes, and the SQLite AUTOINCREMENT counter if the file has one.
The copy tests need PostgreSQL (TEST_DATABASE_URL=postgresql://.../<name>_test); the first test runs everywhere.
"""
import importlib.util
import os
import sqlite3

import pytest
import sqlalchemy as sa

from models import db
from test_copy_to_postgres import copy_pg, pg_target, quiet, tricky_sqlite  # noqa: F401  (fixtures)

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
_spec = importlib.util.spec_from_file_location("reverse_ids", os.path.join(ROOT, "database", "copy_postgres_to_sqlite.py"))
reverse = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(reverse)


def test_plain_sqlite_reuses_the_newest_deleted_id(tmp_path):
    """The original behaviour this work guards against (the app's normal SQLite schema, no AUTOINCREMENT)."""
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'plain.db'}")
    db.metadata.tables["tag"].create(engine)
    with engine.begin() as c:
        for name in ("a", "b", "c"):
            c.exec_driver_sql(f"INSERT INTO tag (name, created_at) VALUES ('{name}', '2026-01-01 00:00:00.000000')")
        c.exec_driver_sql("DELETE FROM tag WHERE id = 3")
        c.exec_driver_sql("INSERT INTO tag (name, created_at) VALUES ('new', '2026-01-02 00:00:00.000000')")
        assert c.exec_driver_sql("SELECT id FROM tag WHERE name = 'new'").scalar() == 3  # id 3 handed out AGAIN
    engine.dispose()


def test_rollback_schema_uses_autoincrement_without_changing_the_models():
    from sqlalchemy.dialects import sqlite as sqlite_dialect
    from sqlalchemy.schema import CreateTable
    rollback_ddl = str(CreateTable(reverse.SQLITE_METADATA.tables["post"]).compile(dialect=sqlite_dialect.dialect()))
    app_ddl = str(CreateTable(db.metadata.tables["post"]).compile(dialect=sqlite_dialect.dialect()))
    assert "AUTOINCREMENT" in rollback_ddl and "AUTOINCREMENT" not in app_ddl
    assert len(reverse.ID_TABLES) == 23


# ---------------------------------------------------------------------------
# PostgreSQL directions
# ---------------------------------------------------------------------------
@pytest.fixture
def pg_source(pg_target, tricky_sqlite, tmp_path):
    copy_pg.copy_database(tricky_sqlite, pg_target, quiet, str(tmp_path / "snaps"))
    db.session.remove()
    return pg_target


def pg(sql):
    with db.engine.begin() as conn:
        return conn.exec_driver_sql(sql)


def test_rollback_never_reuses_a_deleted_postgresql_id(pg_source, tricky_sqlite, tmp_path):
    """After the cutover a member creates post 6 and it is viewed; then post 6 is deleted. On the rollback copy the next
    post must NOT be 6, so the old view of post 6 does not suddenly belong to a new post."""
    pg("""INSERT INTO post (user_id, content, upvote_count) VALUES (7, 'made on PostgreSQL', 0)""")
    new_id = pg("SELECT MAX(id) FROM post").scalar()
    pg(f"""INSERT INTO activity_event (user_id, event_type, target_type, target_id, created_at)
           VALUES (3, 'view', 'post', {new_id}, now())""")
    pg(f"DELETE FROM post WHERE id = {new_id}")
    out = str(tmp_path / "rollback.db")
    report = reverse.reverse_copy(pg_source, out, quiet, reference=tricky_sqlite)
    assert report["next_ids"]["post"] == new_id + 1
    con = sqlite3.connect(out)
    con.execute("PRAGMA foreign_keys = ON")
    con.execute("INSERT INTO post (user_id, content, upvote_count) VALUES (3, 'after rollback', 0)")
    after = con.execute("SELECT id FROM post WHERE content = 'after rollback'").fetchone()[0]
    assert after == new_id + 1  # not the deleted id
    assert con.execute(f"SELECT COUNT(*) FROM activity_event WHERE target_type='post' AND target_id={after}").fetchone()[0] == 0
    con.close()


def test_rollback_counter_also_covers_empty_tables_and_referenced_ids(pg_source, tricky_sqlite, tmp_path):
    pg("INSERT INTO rss_feed (name, url, active) VALUES ('f', 'https://x.example/feed', true)")
    pg("DELETE FROM rss_feed")  # table empty again, but id 1 was used
    pg("""INSERT INTO activity_event (user_id, event_type, target_type, target_id, created_at)
          VALUES (3, 'follow', 'tag', 40, now())""")  # a tag id far above MAX(tag.id) = 4 is still referenced
    out = str(tmp_path / "rollback.db")
    report = reverse.reverse_copy(pg_source, out, quiet, reference=tricky_sqlite)
    assert report["next_ids"]["rss_feed"] == 2 and report["next_ids"]["tag"] == 41
    con = sqlite3.connect(out)
    assert dict(con.execute("SELECT name, seq FROM sqlite_sequence").fetchall())["tag"] == 40
    con.close()


def test_cutover_never_reuses_an_id_still_referenced_by_the_activity_log(pg_target, tmp_path):
    """SQLite before the cutover: post 9 was deleted (plain SQLite would reuse 9), but its views are still logged."""
    src = tmp_path / "src.db"
    engine = sa.create_engine(f"sqlite:///{src}")
    db.metadata.create_all(engine)
    engine.dispose()
    con = sqlite3.connect(src)
    con.execute("""INSERT INTO "user" (id, name, email, password, role, created_at, active)
                   VALUES (1, 'A', 'a@x', 'h', 'student', '2026-01-01 00:00:00.000000', 1)""")
    con.execute("INSERT INTO post (id, user_id, content, upvote_count) VALUES (5, 1, 'kept', 0)")
    con.execute("""INSERT INTO activity_event (user_id, event_type, target_type, target_id, created_at)
                   VALUES (1, 'view', 'post', 9, '2026-01-02 00:00:00.000000')""")
    con.commit()
    con.close()
    report = copy_pg.copy_database(str(src), pg_target, quiet, str(tmp_path / "snaps"))
    assert report["sequences"]["post"] == {"max_id": 5, "next_id": 10}
    assert copy_pg.verify(report["snapshot"], pg_target, quiet)["ok"]
    assert pg("INSERT INTO post (user_id, content, upvote_count) VALUES (1, 'new', 0) RETURNING id").scalar() == 10


def test_full_cycle_keeps_counters_in_both_directions(pg_source, tricky_sqlite, tmp_path):
    """PostgreSQL -> rollback SQLite (AUTOINCREMENT) -> PostgreSQL again: the counters survive both copies."""
    pg("INSERT INTO post (user_id, content, upvote_count) VALUES (7, 'temporary', 0)")
    deleted = pg("SELECT MAX(id) FROM post").scalar()
    pg(f"DELETE FROM post WHERE id = {deleted}")
    rollback = str(tmp_path / "rollback.db")
    reverse.reverse_copy(pg_source, rollback, quiet, reference=tricky_sqlite)
    # back to PostgreSQL: an empty, migrated target again
    from flask_migrate import upgrade
    db.session.remove()
    db.drop_all()
    with db.engine.begin() as c:
        c.exec_driver_sql("DROP TABLE IF EXISTS alembic_version")
    upgrade()
    report = copy_pg.copy_database(rollback, pg_source, quiet, str(tmp_path / "snaps2"))
    assert report["sequences"]["post"]["next_id"] == deleted + 1  # from SQLite's AUTOINCREMENT counter
    assert copy_pg.verify(report["snapshot"], pg_source, quiet)["ok"]
