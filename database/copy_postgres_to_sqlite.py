"""
Rollback helper: copy the WHOLE PostgreSQL app database into a NEW SQLite file, then verify it.

    python database/copy_postgres_to_sqlite.py --source postgresql://chanakya_migrator@HOST:5432/DB \
        --out database/chanakya_rollback_YYYYMMDD_HHMM.db [--report path.json]

Purpose: after the cutover, members write to PostgreSQL. If the site ever has to go back to SQLite, this creates a
SQLite database that contains everything PostgreSQL contains at that moment (new members, posts, edits and
deletions included), so no data written on PostgreSQL is lost. See docs/DEPLOYMENT.md ("Rollback").

Safety
  * It never writes to an existing file. --out must not exist and must not be the app's SQLite database
    (database/chanakya.db or the SQLite file configured in .env). The result is a NEW file; switching the app to
    it is a separate, deliberate step.
  * The copy is built in "<out>.partial" and gets its final name only after every check passed. On any error or
    failed check the partial file is renamed "<out>.failed-<time>" (kept for diagnosis) and the exit code is non-zero:
    an incomplete copy can never appear under the final name.
  * PostgreSQL is only read, in ONE read-only REPEATABLE READ transaction: every table comes from the same instant
    even if the site were still running. If rows changed during the copy, the result is refused (exit 3): stop the
    website first (see the runbook).
  * The source must be at the newest Alembic migration (same schema as the code that creates the SQLite tables).

What is preserved, and how it is checked (independently of the copy path: raw drivers, as for the forward copy)
  * Every row with its id. Values are written in SQLite's own format, exactly as the app writes them: timestamps
    'YYYY-MM-DD HH:MM:SS.ffffff', booleans 0/1, dates 'YYYY-MM-DD', JSON as the original text (NULL stays NULL).
  * Row count and SHA-256 checksum of every table compared with PostgreSQL inside the copy's own snapshot;
    SQLite integrity_check and foreign_key_check; the schema compared with the existing SQLite database.
  * New ids never reuse an id used before: the id tables are created with AUTOINCREMENT and SQLite's counter
    (sqlite_sequence) starts at the highest id ever used on PostgreSQL - the larger of MAX(id), the last value
    the sequence handed out (deleted / rolled-back rows) and any id the activity log or upvotes still reference.
    Without this, plain SQLite would give a new row the id of the newest deleted row, and old activity records
    about that deleted row would silently count for the new one.
"""
import argparse
import json
import os
import sqlite3
import sys
from datetime import datetime, timezone

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "database"))

import psycopg  # noqa: E402
import sqlalchemy as sa  # noqa: E402
from alembic.migration import MigrationContext  # noqa: E402
from alembic.script import ScriptDirectory  # noqa: E402
from psycopg import sql as pgsql  # noqa: E402
from sqlalchemy import event  # noqa: E402

import copy_sqlite_to_postgres as fwd  # noqa: E402  (shared helpers and the independent checksum code)
from config import Config, normalize_database_url  # noqa: E402  (reads .env; changes nothing)
from models import db  # noqa: E402

METADATA = db.metadata
MIGRATIONS = os.path.join(ROOT, "migrations")


def _autoincrement_metadata():
    """The app's tables, but every `id` table declared INTEGER PRIMARY KEY AUTOINCREMENT for SQLite.

    Plain SQLite gives a new row MAX(id)+1, so it reuses the ids of the newest deleted rows; AUTOINCREMENT makes
    SQLite remember the highest id ever used (in sqlite_sequence) and never hand it out again - like PostgreSQL's
    sequences. Only the rollback file gets this; models.py and database/chanakya.db are not changed.
    """
    md = sa.MetaData()
    for table in METADATA.sorted_tables:
        copy = table.to_metadata(md)
        if list(copy.primary_key.columns.keys()) == ["id"]:
            copy.dialect_options["sqlite"]["autoincrement"] = True
    return md


SQLITE_METADATA = _autoincrement_metadata()
ID_TABLES = [t.name for t in SQLITE_METADATA.sorted_tables if t.dialect_options["sqlite"]["autoincrement"]]
BATCH = 2000
REFUSED, FAILED, STALE = 2, 1, 3


class ReverseCopyError(RuntimeError):
    def __init__(self, message, code=FAILED):
        super().__init__(message)
        self.code = code


# ---------------------------------------------------------------------------
# Output path guards
# ---------------------------------------------------------------------------
def protected_paths():
    """SQLite files that must never be written: the default app database and the one configured in .env."""
    paths = {os.path.realpath(os.path.join(ROOT, "database", "chanakya.db"))}
    uri = Config.SQLALCHEMY_DATABASE_URI
    if uri.startswith("sqlite:///") and ":memory:" not in uri:
        paths.add(os.path.realpath(uri[len("sqlite:///"):].split("?")[0].replace("file:", "")))
    return paths


def check_output_path(out):
    out = os.path.abspath(out)
    if not out.lower().endswith(".db"):
        raise ReverseCopyError(f"--out must end with .db: {out}", REFUSED)
    if not os.path.isdir(os.path.dirname(out)):
        raise ReverseCopyError(f"folder does not exist: {os.path.dirname(out)}", REFUSED)
    if os.path.realpath(out) in protected_paths():
        raise ReverseCopyError(f"refusing to write the app's SQLite database itself: {out}", REFUSED)
    if os.path.exists(out):
        raise ReverseCopyError(f"{out} already exists; existing files are never overwritten", REFUSED)
    if os.path.exists(out + ".partial"):
        raise ReverseCopyError(f"{out}.partial exists (an earlier run?); move it away first", REFUSED)
    return out


# ---------------------------------------------------------------------------
# Copy (PostgreSQL snapshot -> new SQLite file)
# ---------------------------------------------------------------------------
def _source_stats(conn):
    """{table: (rows, max id)} as seen by conn."""
    stats = {}
    for t in METADATA.sorted_tables:
        max_id = conn.execute(sa.text(f'SELECT MAX(id) FROM "{t.name}"')).scalar() if "id" in t.c else None
        stats[t.name] = (conn.execute(sa.select(sa.func.count()).select_from(t)).scalar(), max_id)
    return stats


def copy_rows(src, dst, log=print, fail_after=None):
    copied = {}
    for table in METADATA.sorted_tables:
        json_cols, self_refs = fwd._json_columns(table), fwd._self_ref_columns(table)
        # JSON: a real SQL CAST to text, so PostgreSQL returns the original JSON text (with only a Python-side type
        # change, psycopg would still parse it into a dict, and the exact text would be lost)
        select = sa.select(*[sa.cast(c, sa.Text).label(c.name) if c.name in json_cols else c
                             for c in table.columns]).order_by(*table.primary_key.columns)
        # JSON is written as its original text (a Text parameter): SQL NULL stays NULL, the JSON value null stays 'null'
        insert = table.insert().values({c.name: sa.bindparam("p_" + c.name,
                                                             type_=sa.Text if c.name in json_cols else c.type)
                                        for c in table.columns})
        pending, batch, total = [], [], 0
        for row in src.execute(select).mappings():
            params = {"p_" + k: v for k, v in row.items()}
            for col in self_refs:  # second pass, so the order of rows never breaks a foreign key
                if row[col] is not None:
                    pending.append((col, row[col], row["id"]))
                    params["p_" + col] = None
            batch.append(params)
            total += 1
            if len(batch) >= BATCH:
                dst.execute(insert, batch)
                batch.clear()
        if batch:
            dst.execute(insert, batch)
        for col in self_refs:
            pairs = [{"v": v, "i": i} for c, v, i in pending if c == col]
            if pairs:  # plain SQL: a Core UPDATE would also fire `onupdate` (e.g. paper.updated_at)
                dst.execute(sa.text(f'UPDATE "{table.name}" SET "{col}" = :v WHERE id = :i'), pairs)
        copied[table.name] = total
        log(f"  {table.name:22s} {total:>7d} rows" + (f"  (+{len(pending)} self-references)" if pending else ""))
        if fail_after == table.name:  # test hook: simulate a crash in the middle of the copy
            raise RuntimeError(f"injected failure after table {table.name}")
    return copied


def describe_schema(engine):
    insp = sa.inspect(engine)
    out = {}
    for t in sorted(insp.get_table_names()):
        if t in ("alembic_version", "sqlite_sequence"):
            continue
        out[t] = {
            "cols": [(c["name"], str(c["type"]), c["nullable"]) for c in insp.get_columns(t)],
            "pk": insp.get_pk_constraint(t)["constrained_columns"],
            "fks": sorted((tuple(f["constrained_columns"]), f["referred_table"], (f.get("options") or {}).get("ondelete"))
                          for f in insp.get_foreign_keys(t)),
            "uniq": sorted(tuple(u["column_names"]) for u in insp.get_unique_constraints(t)),
            "idx": sorted((i["name"], tuple(i["column_names"]), bool(i["unique"])) for i in insp.get_indexes(t)),
            "checks": sorted((c["name"], c["sqltext"]) for c in insp.get_check_constraints(t)),
        }
    return out


def sqlite_checks(path, reference=None, expected_seq=None):
    """Problems in the new SQLite file (empty list = fine).

    expected_seq: {table: highest id ever used} that sqlite_sequence must hold (no id may ever be handed out again).
    """
    problems = []
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        if con.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            problems.append("SQLite integrity_check failed")
        fk = con.execute("PRAGMA foreign_key_check").fetchall()
        if fk:
            problems.append(f"foreign key problems: {fk[:5]}")
        seq = dict(con.execute("SELECT name, seq FROM sqlite_sequence").fetchall()) if con.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE name = 'sqlite_sequence'").fetchone()[0] else {}
        for name in ID_TABLES:
            ddl = con.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)).fetchone()[0]
            if "AUTOINCREMENT" not in ddl.upper():
                problems.append(f"{name}: id is not AUTOINCREMENT (SQLite could reuse deleted ids)")
            if expected_seq is not None and (seq.get(name) or 0) != (expected_seq.get(name) or 0):
                problems.append(f"{name}: sqlite_sequence is {seq.get(name)}, expected {expected_seq.get(name)}")
    finally:
        con.close()
    if reference and os.path.exists(reference):
        schemas = []
        for p in (path, reference):
            engine = sa.create_engine(fwd.sqlite_url_readonly(p))
            try:
                schemas.append(describe_schema(engine))
            finally:
                engine.dispose()  # close the file: Windows cannot rename a file that is still open
        new, ref = schemas
        diff = sorted(t for t in set(new) | set(ref) if new.get(t) != ref.get(t))
        if diff:
            problems.append(f"schema differs from {os.path.basename(reference)} in: {diff}")
    return problems


def high_water_marks(src, stats):
    """{table: highest id ever used} on PostgreSQL: the larger of MAX(id), the last value its sequence handed out
    (covers deleted and rolled-back rows) and any id still referenced by the activity log / upvotes."""
    refs = fwd.referenced_ids(lambda q: src.execute(sa.text(q)).scalar())
    marks = {}
    for name in ID_TABLES:
        seq = src.execute(sa.text("SELECT pg_get_serial_sequence(:t, 'id')"), {"t": f'"{name}"'}).scalar()
        used = None
        if seq:
            last, called = src.execute(sa.text(f"SELECT last_value, is_called FROM {seq}")).one()
            used = last if called else last - 1  # is_called false: last_value has not been handed out yet
        marks[name] = fwd.high_water(stats[name][1], used if used and used > 0 else None, refs.get(name))
    return marks


def seed_sqlite_sequence(dst, marks):
    """Make SQLite continue after the highest id ever used (also for tables that are empty now)."""
    for name, mark in marks.items():
        if mark is None:
            continue
        updated = dst.execute(sa.text("UPDATE sqlite_sequence SET seq = :s WHERE name = :n"), {"s": mark, "n": name})
        if updated.rowcount == 0:
            dst.execute(sa.text("INSERT INTO sqlite_sequence (name, seq) VALUES (:n, :s)"), {"s": mark, "n": name})


def reverse_copy(source_url, out, log=print, reference=None, fail_after=None, tamper=None, drift_hook=None):
    """Copy PostgreSQL -> new SQLite file `out`. Returns a report dict; raises ReverseCopyError if refused/failed.

    fail_after / tamper / drift_hook are test hooks (simulate a crash, a wrong value, writes during the copy).
    """
    out = check_output_path(out)
    reference = reference if reference is not None else os.path.join(ROOT, "database", "chanakya.db")
    partial = out + ".partial"
    started = datetime.now(timezone.utc).isoformat(timespec="seconds")
    pg_url = normalize_database_url(source_url)
    pg_plain = pg_url.replace("postgresql+psycopg://", "postgresql://")
    pg_engine = sa.create_engine(pg_url)
    if pg_engine.dialect.name != "postgresql":
        raise ReverseCopyError(f"source must be PostgreSQL (got {pg_engine.dialect.name})", REFUSED)
    lite_engine = sa.create_engine("sqlite:///" + partial.replace("\\", "/"))

    @event.listens_for(lite_engine, "connect")
    def _fk_on(dbapi_conn, _record):
        dbapi_conn.execute("PRAGMA foreign_keys = ON")

    try:
        src = pg_engine.connect().execution_options(isolation_level="REPEATABLE READ", postgresql_readonly=True)
        try:
            with src.begin():
                # One snapshot for everything: export it so the verification below sees exactly the same data.
                snapshot_id = src.exec_driver_sql("SELECT pg_export_snapshot()").scalar()
                heads = set(ScriptDirectory(MIGRATIONS).get_heads())
                current = set(MigrationContext.configure(src).get_current_heads())
                if current != heads:
                    raise ReverseCopyError(f"source is at migration {sorted(current) or 'none'}, the code expects "
                                           f"{sorted(heads)}: schemas would differ", REFUSED)
                stats = _source_stats(src)
                log(f"Source snapshot: {sum(n for n, _ in stats.values())} rows in {len(stats)} tables "
                    f"(migration {', '.join(sorted(heads))})")
                marks = high_water_marks(src, stats)  # highest id ever used per table, in the same snapshot
                SQLITE_METADATA.create_all(lite_engine)  # id tables with AUTOINCREMENT (see _autoincrement_metadata)
                log(f"Copying into {os.path.basename(partial)} (one transaction)...")
                with lite_engine.begin() as dst:
                    copied = copy_rows(src, dst, log, fail_after)
                    seed_sqlite_sequence(dst, marks)  # SQLite continues after PostgreSQL: no id is ever reused
                    if tamper:
                        tamper(dst)
                lite_engine.dispose()
                with psycopg.connect(pg_plain) as vconn:  # independent check, inside the copy's own snapshot
                    vconn.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
                    vconn.read_only = True
                    vconn.execute(pgsql.SQL("SET TRANSACTION SNAPSHOT {}").format(pgsql.Literal(snapshot_id)))
                    digests = fwd.table_digests(partial, pg_conn=vconn)
                    vconn.rollback()
        finally:
            src.close()
        if drift_hook:
            drift_hook()
        # Did PostgreSQL change while we copied (site not stopped)? Every table's checksum NOW vs in the snapshot:
        # catches inserts, deletions AND edits of existing rows.
        now = fwd.table_digests(partial, pg_plain)
        changed = sorted(t for t in digests if digests[t]["pg_sha256"] != now[t]["pg_sha256"])
        problems = [f"{t}: {d['sqlite_rows']} vs {d['pg_rows']} rows, checksum match={d['match']}"
                    for t, d in digests.items() if not d["match"]]
        problems += sqlite_checks(partial, reference, expected_seq=marks)
        if problems:
            raise ReverseCopyError("verification failed: " + "; ".join(problems))
        if changed:
            raise ReverseCopyError("PostgreSQL changed during the copy (the website or scheduler is still writing): "
                                   f"{changed}. Stop all writers and run again.", STALE)
        next_ids = {name: (mark or 0) + 1 for name, mark in marks.items()}
        above = {n: {"next_id": next_ids[n], "max_id": stats[n][1]} for n in ID_TABLES
                 if next_ids[n] != (stats[n][1] or 0) + 1}
        os.rename(partial, out)  # final name only now (on Windows rename never replaces an existing file)
    except BaseException as exc:
        lite_engine.dispose()
        if os.path.exists(partial):
            failed = f"{out}.failed-{datetime.now():%Y%m%d_%H%M%S}"
            try:
                os.rename(partial, failed)
                log(f"Incomplete copy kept for diagnosis as {failed}; nothing else was changed.")
            except OSError as rename_error:  # still never under the final name
                log(f"Incomplete copy left as {partial} (could not rename it: {rename_error}); "
                    "it is NOT under the final name, and nothing else was changed.")
        if isinstance(exc, ReverseCopyError):
            raise
        raise ReverseCopyError(f"copy failed: {exc!r}") from exc
    total = sum(d["sqlite_rows"] for d in digests.values())
    log(f"Verified {len(digests)} tables, {total} rows: ALL MATCH. Written: {out}")
    log(f"New ids continue after the highest id ever used (AUTOINCREMENT); no deleted id is handed out again."
        + (f" Above MAX(id)+1 in {len(above)} table(s): {above}" if above else ""))
    return {"source": pg_engine.url.render_as_string(hide_password=True), "output": out,
            "output_sha256": fwd.sha256_file(out), "started_utc": started,
            "finished_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"), "rows_copied": copied,
            "tables": digests, "total_rows": total, "next_ids": next_ids, "next_ids_above_max": above, "ok": True}


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--source", required=True, help="PostgreSQL URL (password via pgpass.conf)")
    p.add_argument("--out", required=True, help="NEW SQLite file to create (must not exist)")
    p.add_argument("--report", help="write a JSON report to this path")
    args = p.parse_args(argv)
    try:
        report = reverse_copy(args.source, args.out)
    except ReverseCopyError as exc:
        print(f"STOPPED: {exc}")
        return exc.code
    if args.report:
        with open(args.report, "w", encoding="utf-8") as fh:
            json.dump(report, fh, indent=2, default=str)
        print(f"Report: {args.report}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
