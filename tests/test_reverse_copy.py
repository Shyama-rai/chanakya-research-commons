"""
database/copy_postgres_to_sqlite.py: the rollback copy (PostgreSQL -> NEW SQLite file).

Path guards run everywhere. The copies need PostgreSQL: run with TEST_DATABASE_URL=postgresql://.../<name>_test
(the test database is filled from a small SQLite file with tricky values by the forward tool, then copied back).
Every failure case must leave NO file under the final name and must not change any existing file.
"""
import hashlib
import importlib.util
import os
import sqlite3

import pytest

from models import db
from test_copy_to_postgres import copy_pg, pg_target, quiet, tricky_sqlite  # noqa: F401  (fixtures)

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
_spec = importlib.util.spec_from_file_location("reverse", os.path.join(ROOT, "database", "copy_postgres_to_sqlite.py"))
reverse = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(reverse)
Err = reverse.ReverseCopyError


def sha(path):
    return hashlib.sha256(open(path, "rb").read()).hexdigest()


def leftovers(folder, name):
    return sorted(f for f in os.listdir(folder) if f.startswith(name))


# ---------------------------------------------------------------------------
# Output path guards (no database needed)
# ---------------------------------------------------------------------------
def test_refuses_to_write_the_apps_sqlite_database():
    with pytest.raises(Err, match="app's SQLite database") as e:
        reverse.check_output_path(os.path.join(ROOT, "database", "chanakya.db"))
    assert e.value.code == reverse.REFUSED


def test_refuses_existing_files_and_bad_paths(tmp_path):
    existing = tmp_path / "existing.db"
    existing.write_bytes(b"precious")
    with pytest.raises(Err, match="never overwritten"):
        reverse.check_output_path(str(existing))
    assert existing.read_bytes() == b"precious"
    with pytest.raises(Err, match=r"\.db"):
        reverse.check_output_path(str(tmp_path / "x.sqlite"))
    with pytest.raises(Err, match="folder does not exist"):
        reverse.check_output_path(str(tmp_path / "missing" / "x.db"))
    (tmp_path / "x.db.partial").write_bytes(b"left over")
    with pytest.raises(Err, match="partial exists"):
        reverse.check_output_path(str(tmp_path / "x.db"))


def test_source_must_be_postgresql(tmp_path):
    with pytest.raises(Err, match="must be PostgreSQL") as e:
        reverse.reverse_copy(f"sqlite:///{tmp_path / 'a.db'}", str(tmp_path / "out.db"), quiet)
    assert e.value.code == reverse.REFUSED and not os.path.exists(tmp_path / "out.db")


# ---------------------------------------------------------------------------
# Real copies (PostgreSQL)
# ---------------------------------------------------------------------------
@pytest.fixture
def pg_source(pg_target, tricky_sqlite, tmp_path):
    """The PostgreSQL test database holding the tricky data (via the forward copy)."""
    copy_pg.copy_database(tricky_sqlite, pg_target, quiet, str(tmp_path / "snaps"))
    db.session.remove()
    return pg_target


def raw_rows(path):
    """Every row of every table with SQLite's storage type of each value."""
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    out = {}
    for (t,) in con.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"):
        cols = [r[1] for r in con.execute(f'PRAGMA table_info("{t}")')]
        sel = ", ".join(f'"{c}", typeof("{c}")' for c in cols)
        out[t] = sorted(con.execute(f'SELECT {sel} FROM "{t}"').fetchall(), key=repr)
    con.close()
    return out


def test_round_trip_reproduces_sqlite_exactly(pg_source, tricky_sqlite, tmp_path):
    """SQLite -> PostgreSQL -> SQLite gives back every value with the same SQLite storage type."""
    out = str(tmp_path / "rollback.db")
    report = reverse.reverse_copy(pg_source, out, quiet, reference=tricky_sqlite)
    assert report["ok"] and all(t["match"] for t in report["tables"].values())
    assert raw_rows(out) == raw_rows(tricky_sqlite)
    con = sqlite3.connect(out)
    # SQLite gives new rows MAX(id)+1, like the original app database
    con.execute("INSERT INTO tag (name, created_at) VALUES ('new', '2026-12-06 00:00:00.000000')")
    assert con.execute("SELECT MAX(id) FROM tag").fetchone()[0] == 5  # tricky data has tag id 4
    con.close()


def test_new_postgresql_writes_reach_the_sqlite_copy(pg_source, tricky_sqlite, tmp_path):
    with db.engine.begin() as conn:  # "after the cutover": new, edited and deleted rows on PostgreSQL
        conn.exec_driver_sql("""INSERT INTO "user" (name, email, password, role, created_at, active)
                                VALUES ('New Member', 'new@example.com', 'h', 'student', now(), true)""")
        conn.exec_driver_sql("""UPDATE "user" SET bio = 'edited on PostgreSQL' WHERE id = 7""")
        conn.exec_driver_sql("DELETE FROM activity_event WHERE id = 2")
    out = str(tmp_path / "rollback.db")
    reverse.reverse_copy(pg_source, out, quiet, reference=tricky_sqlite)
    con = sqlite3.connect(out)
    assert con.execute("""SELECT name, active, typeof(created_at) FROM "user" WHERE email = 'new@example.com'""").fetchone() \
        == ("New Member", 1, "text")
    assert con.execute('SELECT bio FROM "user" WHERE id = 7').fetchone()[0] == "edited on PostgreSQL"
    assert con.execute("SELECT COUNT(*) FROM activity_event WHERE id = 2").fetchone()[0] == 0
    con.close()


def test_crash_in_the_middle_leaves_no_final_file(pg_source, tricky_sqlite, tmp_path):
    before = sha(tricky_sqlite)
    out = str(tmp_path / "rollback.db")
    with pytest.raises(Err, match="injected failure"):
        reverse.reverse_copy(pg_source, out, quiet, reference=tricky_sqlite, fail_after="paper")
    assert not os.path.exists(out)
    assert [f for f in leftovers(str(tmp_path), "rollback.db") if ".failed-" in f]  # kept for diagnosis
    assert not os.path.exists(out + ".partial")
    assert sha(tricky_sqlite) == before  # the SQLite source of the test data was never touched


def test_a_wrong_value_fails_verification(pg_source, tricky_sqlite, tmp_path):
    out = str(tmp_path / "rollback.db")

    def tamper(dst):  # one microsecond off in one row, written before the commit
        dst.exec_driver_sql("UPDATE comment SET created_at = '2026-06-30 00:00:00.000001' WHERE id = 11")
    with pytest.raises(Err, match="verification failed: comment") as e:
        reverse.reverse_copy(pg_source, out, quiet, reference=tricky_sqlite, tamper=tamper)
    assert e.value.code == reverse.FAILED and not os.path.exists(out)


def test_postgresql_edited_during_the_copy_is_refused(pg_source, tricky_sqlite, tmp_path):
    """The website kept writing: even an EDIT (row count unchanged) makes the copy stale -> refused."""
    out = str(tmp_path / "rollback.db")

    def write_during_copy():
        with db.engine.begin() as conn:
            conn.exec_driver_sql("UPDATE tag SET name = 'nlp-edited' WHERE id = 4")
    with pytest.raises(Err, match="changed during the copy") as e:
        reverse.reverse_copy(pg_source, out, quiet, reference=tricky_sqlite, drift_hook=write_during_copy)
    assert e.value.code == reverse.STALE and not os.path.exists(out)


def test_schema_mismatch_is_refused(pg_source, tricky_sqlite, tmp_path):
    with db.engine.begin() as conn:
        conn.exec_driver_sql("UPDATE alembic_version SET version_num = '0000_other'")
    out = str(tmp_path / "rollback.db")
    with pytest.raises(Err, match="migration") as e:
        reverse.reverse_copy(pg_source, out, quiet, reference=tricky_sqlite)
    assert e.value.code == reverse.REFUSED and not os.path.exists(out)


def test_an_existing_rollback_file_is_never_replaced(pg_source, tricky_sqlite, tmp_path):
    out = str(tmp_path / "rollback.db")
    reverse.reverse_copy(pg_source, out, quiet, reference=tricky_sqlite)
    first = sha(out)
    with pytest.raises(Err, match="never overwritten"):
        reverse.reverse_copy(pg_source, out, quiet, reference=tricky_sqlite)
    assert sha(out) == first
