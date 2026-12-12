"""
Copy every row of the SQLite app database into an EMPTY PostgreSQL database, then verify the copy.

    python database/copy_sqlite_to_postgres.py --target postgresql://USER@HOST:5432/DBNAME
    python database/copy_sqlite_to_postgres.py --target ... --verify-only --snapshot database/backups/<file>.db

Safety
  * The source is never written: a consistent snapshot is taken with SQLite's online-backup API (source opened
    READ-ONLY) into database/backups/, and all data is read from that snapshot.
  * The target must be PostgreSQL, at the newest Alembic migration, and EMPTY (every app table 0 rows);
    otherwise nothing is written. The schema itself comes from the migrations (flask --app app db upgrade).
  * The whole copy (rows, self-references, sequence reset) is ONE transaction: on any error nothing is kept.
  * Nothing here reads or changes DATABASE_URL / .env; source and target are given explicitly.

What is preserved
  * Every row with its original primary key; tables are filled parents-first (foreign-key order).
  * Self-references (paper.canonical_id, comment.parent_id) are written in a second pass, so the order of rows
    can never break a foreign key; the second pass uses plain SQL so no `onupdate` timestamp is touched.
  * Types are converted by the model column types: SQLite 0/1 -> boolean, ISO text -> timestamp/date
    (microseconds kept), REAL -> double precision. JSON columns are copied as their exact original text
    (SQL NULL stays SQL NULL, it does not become the JSON value null).
  * Afterwards each id sequence is set to MAX(id), so new rows continue after the copied ones.

Verification (independent of the copy path: raw sqlite3 and psycopg drivers, not SQLAlchemy types)
  * row count of every table; a SHA-256 checksum of every table (rows in primary-key order, each value
    normalised to one canonical text form); orphan check for every foreign key; references without a foreign key
    (upvote / activity targets) compared with the source; every constraint validated; sequences at MAX(id).
"""
import argparse
import hashlib
import json
import os
import sqlite3
import sys
from datetime import date, datetime

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)

import sqlalchemy as sa  # noqa: E402
from alembic.migration import MigrationContext  # noqa: E402
from alembic.script import ScriptDirectory  # noqa: E402

from config import normalize_database_url  # noqa: E402  (config only reads .env; nothing is changed)
from models import db  # noqa: E402

METADATA = db.metadata
BATCH = 2000
DEFAULT_SOURCE = os.path.join(ROOT, "database", "chanakya.db")
MIGRATIONS = os.path.join(ROOT, "migrations")


class CopyError(RuntimeError):
    pass


# ---------------------------------------------------------------------------
# Source snapshot
# ---------------------------------------------------------------------------
def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def snapshot_source(source, log=print, folder=None):
    """Consistent copy of the source via the online-backup API; the source is opened read-only."""
    if not os.path.exists(source):
        raise CopyError(f"source database not found: {source}")
    folder = folder or os.path.join(ROOT, "database", "backups")
    os.makedirs(folder, exist_ok=True)
    target = os.path.join(folder, f"pg_copy_source_{datetime.now():%Y%m%d_%H%M%S}.db")
    src = sqlite3.connect(f"file:{source}?mode=ro", uri=True)
    dst = sqlite3.connect(target)
    with dst:
        src.backup(dst)
    src.close()
    dst.close()
    check = sqlite3.connect(f"file:{target}?mode=ro", uri=True)
    ok = check.execute("PRAGMA integrity_check").fetchone()[0]
    fk = check.execute("PRAGMA foreign_key_check").fetchall()
    check.close()
    if ok != "ok" or fk:
        raise CopyError(f"source snapshot failed SQLite checks: integrity={ok}, foreign key problems={fk[:5]}")
    log(f"Source snapshot: {target} (integrity ok, no foreign-key problems)")
    return target


def sqlite_url_readonly(path):
    return "sqlite:///file:" + path.replace("\\", "/") + "?mode=ro&uri=true"


# ---------------------------------------------------------------------------
# Target checks
# ---------------------------------------------------------------------------
def check_target(engine, log=print):
    if engine.dialect.name != "postgresql":
        raise CopyError(f"target must be PostgreSQL (got {engine.dialect.name})")
    heads = set(ScriptDirectory(MIGRATIONS).get_heads())
    with engine.connect() as conn:
        current = set(MigrationContext.configure(conn).get_current_heads())
        if current != heads:
            raise CopyError(f"target is at migration {sorted(current) or 'none'}, expected {sorted(heads)}. "
                            "Run: flask --app app db upgrade (with DATABASE_URL set to the target, for that command only)")
        existing = set(sa.inspect(conn).get_table_names())
        missing = sorted(set(METADATA.tables) - existing)
        if missing:
            raise CopyError(f"target is missing tables: {missing}")
        not_empty = {t.name: n for t in METADATA.sorted_tables
                     if (n := conn.execute(sa.select(sa.func.count()).select_from(t)).scalar())}
        if not_empty:
            raise CopyError(f"target is NOT empty, nothing was copied: {not_empty}")
    log(f"Target ok: PostgreSQL, migration {', '.join(sorted(heads))}, {len(METADATA.tables)} empty tables")


# ---------------------------------------------------------------------------
# Copy
# ---------------------------------------------------------------------------
def _self_ref_columns(table):
    return [fk.parent.name for fk in table.foreign_keys if fk.column.table is table]


def _json_columns(table):
    return {c.name for c in table.columns if isinstance(c.type, sa.JSON)}


def _insert_statement(table, json_cols):
    """INSERT with one bind parameter per column; JSON columns get their raw text, cast to JSON."""
    values = {}
    for col in table.columns:
        param = sa.bindparam("p_" + col.name, type_=sa.Text if col.name in json_cols else col.type)
        values[col.name] = sa.cast(param, col.type) if col.name in json_cols else param
    return table.insert().values(values)


def _source_select(table, json_cols):
    cols = [sa.type_coerce(c, sa.Text).label(c.name) if c.name in json_cols else c for c in table.columns]
    return sa.select(*cols).order_by(*table.primary_key.columns)


def copy_rows(src_conn, tgt_conn, log=print):
    copied = {}
    for table in METADATA.sorted_tables:
        json_cols, self_refs = _json_columns(table), _self_ref_columns(table)
        insert = _insert_statement(table, json_cols)
        pending_refs, total, batch = [], 0, []
        pk = table.primary_key.columns.keys()

        def flush():
            if batch:
                tgt_conn.execute(insert, batch)
                batch.clear()

        for row in src_conn.execute(_source_select(table, json_cols)).mappings():
            params = {"p_" + k: v for k, v in row.items()}
            for col in self_refs:  # second pass: write self-references once every row exists
                if row[col] is not None:
                    pending_refs.append((col, row[col], row["id"]))
                    params["p_" + col] = None
            batch.append(params)
            total += 1
            if len(batch) >= BATCH:
                flush()
        flush()
        for col in self_refs:
            pairs = [{"v": v, "i": i} for c, v, i in pending_refs if c == col]
            if pairs:  # plain SQL: an ORM/Core UPDATE would also fire `onupdate` (e.g. paper.updated_at)
                tgt_conn.execute(sa.text(f'UPDATE "{table.name}" SET "{col}" = :v WHERE id = :i'), pairs)
        copied[table.name] = total
        log(f"  {table.name:22s} {total:>7d} rows" + (f"  (+{len(pending_refs)} self-references)" if pending_refs
                                                      else "") + (f"  (pk {', '.join(pk)})" if pk != ["id"] else ""))
    return copied


# Ids referenced WITHOUT a foreign key: a type column plus an id column ("polymorphic"). When the referenced row is
# deleted these references stay (the activity log is history), so a new row must never be given such an id again,
# or the old reference would silently point to the new row (e.g. a deleted post's views credited to a new post).
POLYMORPHIC_REFERENCES = [("activity_event", "target_type", "target_id"), ("upvote", "target_type", "target_id")]
POLYMORPHIC_TARGETS = {"paper": "paper", "post": "post", "comment": "comment", "user": "user", "tag": "tag"}


def referenced_ids(scalar):
    """{table: highest id still referenced by the activity log / upvotes}. scalar(sql) runs a query -> one value."""
    out = {}
    for src, type_col, id_col in POLYMORPHIC_REFERENCES:
        for kind, table in POLYMORPHIC_TARGETS.items():
            value = scalar(f"SELECT MAX({id_col}) FROM {src} WHERE {type_col} = '{kind}'")
            if value is not None:
                out[table] = max(out.get(table, 0), int(value))
    return out


def sqlite_sequence_values(scalar_rows):
    """{table: seq} from SQLite's sqlite_sequence (only files with AUTOINCREMENT tables, e.g. rollback copies)."""
    if not scalar_rows("SELECT COUNT(*) FROM sqlite_master WHERE name = 'sqlite_sequence'")[0][0]:
        return {}
    return {name: int(seq) for name, seq in scalar_rows("SELECT name, seq FROM sqlite_sequence")}


def high_water(*values):
    """Highest id ever used, from several sources (None = no information)."""
    known = [int(v) for v in values if v is not None]
    return max(known) if known else None


def reset_sequences(tgt_conn, log=print, src_conn=None):
    """Set every id sequence so the next id comes after the highest id ever used: the highest existing id, any id the
    activity log / upvotes still reference, and (rollback copies) SQLite's own AUTOINCREMENT counter. A new row can
    therefore never get the id of an earlier, deleted row. Empty table without history: next value 1."""
    refs = referenced_ids(lambda q: tgt_conn.execute(sa.text(q)).scalar())
    lite_seq = sqlite_sequence_values(lambda q: src_conn.execute(sa.text(q)).fetchall()) if src_conn is not None else {}
    done = {}
    for table in METADATA.sorted_tables:
        seq = tgt_conn.execute(sa.text("SELECT pg_get_serial_sequence(:t, 'id')"),
                               {"t": f'"{table.name}"'}).scalar() if "id" in table.c else None
        if not seq:
            continue
        max_id = tgt_conn.execute(sa.text(f'SELECT MAX(id) FROM "{table.name}"')).scalar()
        hw = high_water(max_id, refs.get(table.name), lite_seq.get(table.name))
        tgt_conn.execute(sa.text("SELECT setval(:s, :v, :called)"),
                         {"s": seq, "v": hw or 1, "called": hw is not None})
        done[table.name] = {"max_id": max_id, "next_id": (hw or 0) + 1}
    raised = {t: d for t, d in done.items() if d["next_id"] != (d["max_id"] or 0) + 1}
    log(f"Sequences reset: {len(done)}" + (f" ({len(raised)} start above MAX(id)+1, so referenced or earlier ids are "
                                           f"never reused: {raised})" if raised else ""))
    return done


def copy_database(source, target_url, log=print, snapshot_dir=None):
    snapshot = snapshot_source(source, log, snapshot_dir)
    source_hash_before = sha256_file(source)
    src_engine = sa.create_engine(sqlite_url_readonly(snapshot))
    tgt_engine = sa.create_engine(normalize_database_url(target_url))
    check_target(tgt_engine, log)
    log("Copying (one transaction)...")
    with src_engine.connect() as src_conn, tgt_engine.begin() as tgt_conn:
        copied = copy_rows(src_conn, tgt_conn, log)
        sequences = reset_sequences(tgt_conn, log, src_conn)
        if len(sequences) != 23:
            raise CopyError(f"expected 23 id sequences, found {len(sequences)}; rolled back")
    if sha256_file(source) != source_hash_before:
        log("NOTE: the source file changed while copying (the app wrote to it); the copy is of the snapshot.")
    log("Committed.")
    return {"snapshot": snapshot, "snapshot_sha256": sha256_file(snapshot), "rows_copied": copied,
            "sequences": sequences}


# ---------------------------------------------------------------------------
# Independent verification (raw drivers)
# ---------------------------------------------------------------------------
def _kind(col):
    t = col.type
    if isinstance(t, sa.JSON):
        return "json"
    if isinstance(t, sa.Boolean):
        return "bool"
    if isinstance(t, sa.DateTime):
        return "datetime"
    if isinstance(t, sa.Date):
        return "date"
    if isinstance(t, sa.Float):
        return "float"
    if isinstance(t, sa.Integer):
        return "int"
    return "text"


def _norm(kind, v, side, where):
    """One canonical text form per value, so SQLite and PostgreSQL rows can be compared exactly."""
    if v is None:
        return None
    try:
        if kind == "datetime":
            d = datetime.fromisoformat(v) if side == "sqlite" else v
            return d.strftime("%Y-%m-%d %H:%M:%S.%f")
        if kind == "date":
            return (date.fromisoformat(v) if side == "sqlite" else v).isoformat()
        if kind == "bool":
            if side == "sqlite" and v not in (0, 1):
                raise ValueError(f"not 0/1: {v!r}")
            return "true" if v else "false"
        if kind == "float":
            return repr(float(v))
        if kind == "int":
            if isinstance(v, float) or isinstance(v, str):
                raise ValueError(f"not an integer: {v!r}")
            return str(int(v))
        if not isinstance(v, str):
            raise ValueError(f"not text: {v!r}")
        return v
    except (TypeError, ValueError) as exc:
        raise CopyError(f"{side} {where}: cannot normalise {kind} value {v!r} ({exc})") from exc


def _table_digest(rows, kinds, names, side, table):
    h, count = hashlib.sha256(), 0
    for row in rows:
        norm = tuple(_norm(k, v, side, f"{table}.{n}") for k, v, n in zip(kinds, row, names))
        h.update(repr(norm).encode("utf-8"))
        h.update(b"\n")
        count += 1
    return count, h.hexdigest()


def table_digests(snapshot, target_url=None, pg_conn=None):
    """Per-table row counts and checksums of a SQLite file and a PostgreSQL database.

    pg_conn: an open psycopg connection to use instead of target_url (e.g. one that has imported a transaction
    snapshot, so the comparison sees exactly the data another transaction copied: see copy_postgres_to_sqlite.py).
    """
    import psycopg
    lite = sqlite3.connect(f"file:{snapshot}?mode=ro", uri=True)
    try:
        if pg_conn is not None:
            return _digests(lite, pg_conn)
        pg_url = normalize_database_url(target_url).replace("postgresql+psycopg://", "postgresql://")
        with psycopg.connect(pg_url) as pg:
            pg.read_only = True
            return _digests(lite, pg)
    finally:
        lite.close()


def _digests(lite, pg):
    out = {}
    for table in METADATA.sorted_tables:
        names = [c.name for c in table.columns]
        kinds = [_kind(c) for c in table.columns]
        order = ", ".join(f'"{c}"' for c in table.primary_key.columns.keys())
        lite_cols = ", ".join(f'"{n}"' for n in names)
        pg_cols = ", ".join(f'"{n}"::text' if k == "json" else f'"{n}"' for n, k in zip(names, kinds))
        s = _table_digest(lite.execute(f'SELECT {lite_cols} FROM "{table.name}" ORDER BY {order}'),
                          kinds, names, "sqlite", table.name)
        p = _table_digest(pg.execute(f'SELECT {pg_cols} FROM "{table.name}" ORDER BY {order}'),
                          kinds, names, "postgresql", table.name)
        out[table.name] = {"sqlite_rows": s[0], "pg_rows": p[0], "sqlite_sha256": s[1], "pg_sha256": p[1],
                           "match": s == p}
    return out


# references that have no database foreign key (one column points to several tables)
POLYMORPHIC = {
    "upvote -> post": "SELECT COUNT(*) FROM upvote u LEFT JOIN post p ON p.id = u.target_id "
                      "WHERE u.target_type = 'post' AND p.id IS NULL",
    "upvote -> comment": "SELECT COUNT(*) FROM upvote u LEFT JOIN comment c ON c.id = u.target_id "
                         "WHERE u.target_type = 'comment' AND c.id IS NULL",
    "activity -> paper": "SELECT COUNT(*) FROM activity_event e LEFT JOIN paper p ON p.id = e.target_id "
                         "WHERE e.target_type = 'paper' AND p.id IS NULL",
    "activity -> post": "SELECT COUNT(*) FROM activity_event e LEFT JOIN post p ON p.id = e.target_id "
                        "WHERE e.target_type = 'post' AND p.id IS NULL",
    "activity -> user": 'SELECT COUNT(*) FROM activity_event e LEFT JOIN "user" p ON p.id = e.target_id '
                        "WHERE e.target_type = 'user' AND p.id IS NULL",
    "activity -> tag": "SELECT COUNT(*) FROM activity_event e LEFT JOIN tag p ON p.id = e.target_id "
                       "WHERE e.target_type = 'tag' AND p.id IS NULL",
}


def integrity_checks(snapshot, target_url):
    import psycopg
    pg_url = normalize_database_url(target_url).replace("postgresql+psycopg://", "postgresql://")
    lite = sqlite3.connect(f"file:{snapshot}?mode=ro", uri=True)
    result = {"fk_orphans": {}, "polymorphic_dangling": {}, "unvalidated_constraints": None, "sequences": {}}
    with psycopg.connect(pg_url) as pg:
        pg.read_only = True
        for table in METADATA.sorted_tables:
            for fk in table.foreign_keys:
                child, parent = fk.parent, fk.column
                sql = (f'SELECT COUNT(*) FROM "{table.name}" c LEFT JOIN "{parent.table.name}" p '
                       f'ON p."{parent.name}" = c."{child.name}" WHERE c."{child.name}" IS NOT NULL '
                       f'AND p."{parent.name}" IS NULL')
                result["fk_orphans"][f"{table.name}.{child.name} -> {parent.table.name}"] = \
                    pg.execute(sql).fetchone()[0]
        for name, sql in POLYMORPHIC.items():
            result["polymorphic_dangling"][name] = {"sqlite": lite.execute(sql).fetchone()[0],
                                                    "postgresql": pg.execute(sql).fetchone()[0]}
        result["unvalidated_constraints"] = pg.execute(
            "SELECT COUNT(*) FROM pg_constraint c JOIN pg_namespace n ON n.oid = c.connamespace "
            "WHERE n.nspname = 'public' AND NOT c.convalidated").fetchone()[0]
        result["constraints"] = dict(pg.execute(
            "SELECT contype::text, COUNT(*) FROM pg_constraint c JOIN pg_namespace n ON n.oid = c.connamespace "
            "WHERE n.nspname = 'public' GROUP BY contype ORDER BY contype").fetchall())
        refs = referenced_ids(lambda q: pg.execute(q).fetchone()[0])
        lite_seq = sqlite_sequence_values(lambda q: lite.execute(q).fetchall())
        for table in METADATA.sorted_tables:
            if "id" not in table.c:
                continue
            seq = pg.execute("SELECT pg_get_serial_sequence(%s, 'id')", (f'"{table.name}"',)).fetchone()[0]
            if not seq:
                continue
            last, called = pg.execute(f"SELECT last_value, is_called FROM {seq}").fetchone()
            max_id = pg.execute(f'SELECT MAX(id) FROM "{table.name}"').fetchone()[0]
            next_id = last + 1 if called else last
            expected = (high_water(max_id, refs.get(table.name), lite_seq.get(table.name)) or 0) + 1
            result["sequences"][table.name] = {"max_id": max_id, "next_id": next_id, "expected_next_id": expected,
                                               "ok": next_id == expected}
    lite.close()
    return result


def verify(snapshot, target_url, log=print):
    digests = table_digests(snapshot, target_url)
    integ = integrity_checks(snapshot, target_url)
    problems = [f"{t}: rows {d['sqlite_rows']} vs {d['pg_rows']}, checksum match={d['match']}"
                for t, d in digests.items() if not d["match"]]
    problems += [f"orphans {k}: {v}" for k, v in integ["fk_orphans"].items() if v]
    problems += [f"dangling {k} differs: {v}" for k, v in integ["polymorphic_dangling"].items()
                 if v["sqlite"] != v["postgresql"]]
    if integ["unvalidated_constraints"]:
        problems.append(f"{integ['unvalidated_constraints']} constraints not validated")
    problems += [f"sequence {t}: {s}" for t, s in integ["sequences"].items() if not s["ok"]]
    if len(integ["sequences"]) != 23:
        problems.append(f"expected 23 sequences, found {len(integ['sequences'])}")
    total = sum(d["sqlite_rows"] for d in digests.values())
    log(f"Verified {len(digests)} tables, {total} rows: "
        + ("ALL MATCH" if not problems else f"{len(problems)} PROBLEM(S)"))
    for p in problems:
        log("  PROBLEM: " + p)
    return {"tables": digests, "integrity": integ, "total_rows": total, "problems": problems,
            "ok": not problems}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--target", required=True, help="PostgreSQL URL of an EMPTY, migrated database")
    parser.add_argument("--source", default=DEFAULT_SOURCE, help="SQLite database (only read, via a snapshot)")
    parser.add_argument("--verify-only", action="store_true", help="only compare --snapshot with the target")
    parser.add_argument("--snapshot", help="snapshot file to verify against (with --verify-only)")
    parser.add_argument("--report", help="write a JSON report to this path")
    args = parser.parse_args(argv)
    try:
        if args.verify_only:
            if not args.snapshot:
                parser.error("--verify-only needs --snapshot")
            report = {"snapshot": args.snapshot, "snapshot_sha256": sha256_file(args.snapshot)}
        else:
            report = copy_database(args.source, args.target)
        report["verification"] = verify(report["snapshot"], args.target)
    except CopyError as exc:
        print(f"STOPPED: {exc}")
        return 2
    if args.report:
        os.makedirs(os.path.dirname(os.path.abspath(args.report)), exist_ok=True)
        with open(args.report, "w", encoding="utf-8") as fh:
            json.dump(report, fh, indent=2, default=str)
        print(f"Report: {args.report}")
    return 0 if report["verification"]["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
