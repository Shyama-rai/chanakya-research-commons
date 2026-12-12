"""
Bring an existing SQLite database up to date with models.py WITHOUT losing data.

    python database/migrate.py            # preview: lists what is missing, changes nothing
    python database/migrate.py --apply    # backs up the database, then migrates it

Why is this needed?
    db.create_all() (run at start-up) creates missing TABLES, but it never changes a table that already
    exists. A database created by an older version of the app therefore keeps its old columns, and pages
    fail with errors such as "no such column: user.bio".

How it works (SQLite's recommended "12-step" table rebuild, the same idea Alembic uses for SQLite):
    For every table whose columns differ from the model:
      1. create  <table>__new  exactly as models.py defines it (NOT NULL, UNIQUE, foreign keys...)
      2. copy every row across; columns that exist in both are copied as they are, renamed columns are
         mapped (ingestion_*.query -> scope), new columns get their default value
      3. drop the old table, rename <table>__new to <table>, recreate its indexes
    Everything runs in ONE transaction: if any step fails, nothing changes. Afterwards SQLite's own
    integrity and foreign-key checks are run, and row counts are compared table by table.
    Missing tables are created as well. Old columns that the models no longer use are listed, and their
    data stays in the backup file.
"""
import argparse
import os
import shutil
import sqlite3
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from sqlalchemy.dialects import sqlite as sqlite_dialect  # noqa: E402
from sqlalchemy.schema import CreateIndex, CreateTable  # noqa: E402

# (table, new column) -> old column name it replaces
RENAMED = {("ingestion_run", "scope"): "query", ("ingestion_watermark", "scope"): "query"}


def database_path(app):
    uri = app.config["SQLALCHEMY_DATABASE_URI"]
    if not uri.startswith("sqlite:///"):
        raise SystemExit(f"This migration tool only supports SQLite databases (got {uri.split(':')[0]}). "
                         "PostgreSQL schemas are managed by Alembic:  flask --app app db upgrade")
    return uri[len("sqlite:///"):]


def _fill_value(column, now):
    """Value for a column that the old table does not have."""
    default = column.default
    if default is not None and not callable(getattr(default, "arg", None)):
        return default.arg
    if default is not None:  # callable default such as utcnow -> the migration time
        return now
    return None if column.nullable else ""


def plan(con, metadata):
    """Compare the database with the models. Returns (missing_tables, changes) without modifying anything."""
    existing = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    missing_tables, changes = [], []
    for table in metadata.sorted_tables:
        if table.name not in existing:
            missing_tables.append(table.name)
            continue
        db_cols = [r[1] for r in con.execute(f'PRAGMA table_info("{table.name}")')]
        model_cols = [c.name for c in table.columns]
        added = [c for c in model_cols if c not in db_cols]
        if not added:
            continue
        renamed = {c: RENAMED[(table.name, c)] for c in added
                   if (table.name, c) in RENAMED and RENAMED[(table.name, c)] in db_cols}
        dropped = [c for c in db_cols if c not in model_cols and c not in renamed.values()]
        changes.append({"table": table.name, "added": [c for c in added if c not in renamed],
                        "renamed": renamed, "unused_old_columns": dropped,
                        "rows": con.execute(f'SELECT COUNT(*) FROM "{table.name}"').fetchone()[0]})
    return missing_tables, changes


def rebuild_table(con, table, change, now):
    dialect = sqlite_dialect.dialect()
    tmp = f"{table.name}__new"
    ddl = str(CreateTable(table).compile(dialect=dialect)).strip()
    ddl = ddl.replace(f'CREATE TABLE "{table.name}"', f'CREATE TABLE "{tmp}"', 1).replace(
        f"CREATE TABLE {table.name} ", f'CREATE TABLE "{tmp}" ', 1)
    con.execute(ddl)
    target, source, params = [], [], []
    for col in table.columns:
        target.append(f'"{col.name}"')
        if col.name in change["renamed"]:
            source.append(f'"{change["renamed"][col.name]}"')
        elif col.name in change["added"]:
            value = _fill_value(col, now)
            if value is None:
                source.append("NULL")
            else:
                source.append("?")
                params.append(value)
        else:
            source.append(f'"{col.name}"')
    con.execute(f'INSERT INTO "{tmp}" ({", ".join(target)}) SELECT {", ".join(source)} FROM "{table.name}"', params)
    con.execute(f'DROP TABLE "{table.name}"')
    con.execute(f'ALTER TABLE "{tmp}" RENAME TO "{table.name}"')
    for index in table.indexes:
        con.execute(str(CreateIndex(index).compile(dialect=dialect)))


def backup(path):
    folder = os.path.join(os.path.dirname(path), "backups")
    os.makedirs(folder, exist_ok=True)
    target = os.path.join(folder, f"{os.path.splitext(os.path.basename(path))[0]}_premigrate_"
                                  f"{datetime.now():%Y%m%d_%H%M%S}.db")
    src = sqlite3.connect(path)
    dst = sqlite3.connect(target)
    with dst:
        src.backup(dst)  # consistent copy even if another program has the file open
    src.close()
    dst.close()
    return target


def migrate(app, apply=False, log=print):
    from models import db
    path = database_path(app)
    if not os.path.exists(path):
        log(f"No database at {path}; it will be created with the current schema when the app starts.")
        return {"missing_tables": [], "changes": []}
    con = sqlite3.connect(path)
    missing_tables, changes = plan(con, db.metadata)
    if not missing_tables and not changes:
        log("Database schema is up to date. Nothing to do.")
        con.close()
        return {"missing_tables": [], "changes": []}
    for t in missing_tables:
        log(f"  missing table: {t}")
    for c in changes:
        log(f"  {c['table']} ({c['rows']} rows): add {', '.join(c['added']) or '-'}"
            + (f"; rename {', '.join(f'{o} -> {n}' for n, o in c['renamed'].items())}" if c["renamed"] else "")
            + (f"; old columns not used any more: {', '.join(c['unused_old_columns'])}" if c["unused_old_columns"] else ""))
    if not apply:
        log("Preview only. Run again with --apply to back up and migrate.")
        con.close()
        return {"missing_tables": missing_tables, "changes": changes}

    con.close()
    copy = backup(path)
    log(f"Backup written: {copy}")
    before = {c["table"]: c["rows"] for c in changes}
    now = datetime.now(timezone.utc).replace(tzinfo=None).strftime("%Y-%m-%d %H:%M:%S.%f")
    con = sqlite3.connect(path, isolation_level=None)
    con.execute("PRAGMA foreign_keys=OFF")  # must be set outside the transaction (SQLite rule)
    try:
        con.execute("BEGIN")
        tables = {t.name: t for t in db.metadata.sorted_tables}
        for c in changes:
            rebuild_table(con, tables[c["table"]], c, now)
        dialect = sqlite_dialect.dialect()
        for name in missing_tables:
            con.execute(str(CreateTable(tables[name]).compile(dialect=dialect)))
            for index in tables[name].indexes:
                con.execute(str(CreateIndex(index).compile(dialect=dialect)))
        problems = con.execute("PRAGMA foreign_key_check").fetchall()
        if problems:
            raise RuntimeError(f"foreign key problems after migration: {problems[:5]}")
        for table, rows in before.items():
            after = con.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
            if after != rows:
                raise RuntimeError(f"row count changed for {table}: {rows} -> {after}")
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        con.close()
        log("Migration failed; the database was left unchanged (backup also kept).")
        raise
    con.execute("PRAGMA foreign_keys=ON")
    ok = con.execute("PRAGMA integrity_check").fetchone()[0]
    con.close()
    remaining_tables, remaining = plan(sqlite3.connect(path), db.metadata)
    log(f"Migration complete. Integrity check: {ok}. Row counts preserved: "
        + ", ".join(f"{t}={n}" for t, n in before.items()))
    if remaining_tables or remaining:
        log(f"WARNING: still different: {remaining_tables} {remaining}")
    return {"missing_tables": missing_tables, "changes": changes, "backup": copy}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true", help="back up the database and apply the migration")
    args = parser.parse_args(argv)
    from app import app
    migrate(app, apply=args.apply)
    return 0


if __name__ == "__main__":
    sys.exit(main())
