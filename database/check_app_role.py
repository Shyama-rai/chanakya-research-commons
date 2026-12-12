"""
Check that the application login (chanakya_app) has exactly the rights the website needs, and no more.

    python database/check_app_role.py --url postgresql://chanakya_app@HOST:5432/DATABASE          # safe anywhere
    python database/check_app_role.py --url ... --live     # ALSO tries the operations (disposable databases only)

Default mode only ASKS PostgreSQL (has_table_privilege(), pg_roles ...): it reads nothing from the app tables and
writes nothing, so it is safe on production. --live really performs each allowed operation inside a transaction that
is rolled back (only id sequences advance, as they do for any rolled-back insert) and confirms every forbidden one
fails; it refuses to run on a database whose name contains "production".
The password comes from pgpass.conf (or PGPASSWORD); it is never printed.
"""
import argparse
import os
import sys

import psycopg
from psycopg import errors

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)

from models import db  # noqa: E402

APP_TABLES = sorted(db.metadata.tables)
TABLE_RIGHTS_NEEDED = ("SELECT", "INSERT", "UPDATE", "DELETE")
TABLE_RIGHTS_FORBIDDEN = ("TRUNCATE", "REFERENCES", "TRIGGER")


def introspect(conn, role):
    """Problems found by asking PostgreSQL about the role's rights (no table data is read or written)."""
    q = lambda sql, *a: conn.execute(sql, a).fetchone()[0]  # noqa: E731
    problems, facts = [], {}
    attrs = conn.execute("SELECT rolsuper, rolcreatedb, rolcreaterole, rolreplication, rolbypassrls, rolconnlimit "
                         "FROM pg_roles WHERE rolname = %s", (role,)).fetchone()
    if attrs is None:
        return [f"role {role} does not exist"], facts
    for name, value in zip(("superuser", "createdb", "createrole", "replication", "bypassrls"), attrs[:5]):
        if value:
            problems.append(f"role has {name}")
    facts["connection_limit"] = attrs[5]
    owned = q("SELECT COUNT(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
              "WHERE n.nspname = 'public' AND pg_get_userbyid(c.relowner) = %s", role)
    if owned:
        problems.append(f"role owns {owned} objects (owners can alter/drop them)")
    if q("SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname = current_database()") == role:
        problems.append("role owns the database")
    if not q("SELECT has_database_privilege(%s, current_database(), 'CONNECT')", role):
        problems.append("no CONNECT on the database")
    if q("SELECT has_database_privilege(%s, current_database(), 'CREATE')", role):
        problems.append("may CREATE schemas in the database")
    if q("SELECT has_database_privilege(%s, current_database(), 'TEMPORARY')", role):
        problems.append("may create TEMPORARY tables")
    if not q("SELECT has_schema_privilege(%s, 'public', 'USAGE')", role):
        problems.append("no USAGE on schema public")
    if q("SELECT has_schema_privilege(%s, 'public', 'CREATE')", role):
        problems.append("may CREATE objects in schema public")
    for t in APP_TABLES:
        for right in TABLE_RIGHTS_NEEDED:
            if not q("SELECT has_table_privilege(%s, %s, %s)", role, f'public."{t}"', right):
                problems.append(f"missing {right} on {t}")
        for right in TABLE_RIGHTS_FORBIDDEN:
            if q("SELECT has_table_privilege(%s, %s, %s)", role, f'public."{t}"', right):
                problems.append(f"has forbidden {right} on {t}")
    if not q("SELECT has_table_privilege(%s, 'public.alembic_version', 'SELECT')", role):
        problems.append("cannot read alembic_version (start-up migration check)")
    for right in ("INSERT", "UPDATE", "DELETE", "TRUNCATE"):
        if q("SELECT has_table_privilege(%s, 'public.alembic_version', %s)", role, right):
            problems.append(f"may {right} alembic_version")
    seqs = [r[0] for r in conn.execute("SELECT sequencename FROM pg_sequences WHERE schemaname = 'public' ORDER BY 1")]
    facts["sequences"] = len(seqs)
    for s in seqs:
        if not q("SELECT has_sequence_privilege(%s, %s, 'USAGE')", role, f"public.{s}"):
            problems.append(f"no USAGE (nextval) on sequence {s}")
        if q("SELECT has_sequence_privilege(%s, %s, 'UPDATE')", role, f"public.{s}"):
            problems.append(f"may setval sequence {s}")
    defaults = q("SELECT COUNT(*) FROM pg_default_acl d JOIN pg_namespace n ON n.oid = d.defaclnamespace "
                 "WHERE n.nspname = 'public' AND d.defaclacl::text LIKE %s", f"%{role}=%")
    if defaults < 2:
        problems.append("default privileges for future tables/sequences are not set")
    facts["settings"] = {k: q("SELECT current_setting(%s)", k)
                         for k in ("statement_timeout", "lock_timeout", "idle_in_transaction_session_timeout")}
    facts["checked_tables"] = len(APP_TABLES)
    return problems, facts


LIVE_ALLOWED = [
    ("read every app table", lambda c: [c.execute(f'SELECT COUNT(*) FROM "{t}"') for t in APP_TABLES]),
    ("insert + update + delete a row (rolled back)", lambda c: (
        c.execute("INSERT INTO tag (name, created_at) VALUES ('zz-app-role-check', now()) RETURNING id"),
        c.execute("UPDATE tag SET name = 'zz-app-role-check-2' WHERE name = 'zz-app-role-check'"),
        c.execute("DELETE FROM tag WHERE name = 'zz-app-role-check-2'"))),
    ("read alembic_version", lambda c: c.execute("SELECT version_num FROM alembic_version")),
]
LIVE_FORBIDDEN = [
    ("CREATE TABLE", "CREATE TABLE zz_forbidden (id int)"),
    ("CREATE TEMP TABLE", "CREATE TEMP TABLE zz_forbidden (id int)"),
    ("ALTER TABLE", "ALTER TABLE tag ADD COLUMN zz int"),
    ("DROP TABLE", "DROP TABLE citation"),
    ("TRUNCATE", "TRUNCATE tag CASCADE"),
    ("change alembic_version", "UPDATE alembic_version SET version_num = version_num"),
    ("reset a sequence (setval)", "SELECT setval(pg_get_serial_sequence('tag', 'id'), 1)"),
    ("CREATE ROLE", "CREATE ROLE zz_forbidden"),
]


def live(conn):
    """Perform each allowed operation and each forbidden one; everything is rolled back."""
    results = []
    with conn.transaction(force_rollback=True):
        for name, fn in LIVE_ALLOWED:
            with conn.transaction():
                fn(conn)
            results.append((f"allowed:   {name}", True))
        for name, sql in LIVE_FORBIDDEN:
            try:
                with conn.transaction():  # savepoint: a refused statement does not end the outer transaction
                    conn.execute(sql)
                results.append((f"forbidden: {name} -- WAS ALLOWED", False))
            except (errors.InsufficientPrivilege, errors.ObjectNotInPrerequisiteState):
                results.append((f"forbidden: {name} (refused)", True))
    return results


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--url", required=True, help="postgresql://chanakya_app@HOST:PORT/DATABASE (password via pgpass)")
    p.add_argument("--live", action="store_true", help="also try every operation (never on production)")
    args = p.parse_args(argv)
    url = args.url.replace("postgresql+psycopg://", "postgresql://").replace("postgres://", "postgresql://", 1)
    with psycopg.connect(url, autocommit=True) as conn:
        role, dbname = conn.execute("SELECT current_user, current_database()").fetchone()
        print(f"connected as {role} to {dbname}")
        problems, facts = introspect(conn, role)
        print(f"rights checked on {facts.get('checked_tables', 0)} tables and {facts.get('sequences', 0)} sequences; "
              f"connection limit {facts.get('connection_limit')}; session limits {facts.get('settings')}")
        ok = not problems
        for prob in problems:
            print("  PROBLEM:", prob)
        if args.live:
            if "production" in dbname:
                print("REFUSED: --live never runs on a production database")
                return 2
            for line, good in live(conn):
                print(("  ok   " if good else "  FAIL ") + line)
                ok &= good
    print("RESULT:", "all checks passed" if ok else "PROBLEMS FOUND")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
