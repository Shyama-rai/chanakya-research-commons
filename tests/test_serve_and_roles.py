"""
Production pieces: the Waitress server entry point (serve.py) and the PostgreSQL login scripts (database/sql/).
Runs without PostgreSQL. (The login's real rights are checked against a database with database/check_app_role.py.)
"""
import os
import re
import threading
import urllib.request

import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
SQL_DIR = os.path.join(ROOT, "database", "sql")


def test_serve_never_logs_a_password():
    import serve
    shown = serve.describe_database("postgresql+psycopg://chanakya_app:S3cret-pw@db.example.com:5432/chanakya")
    assert "S3cret-pw" not in shown and "chanakya_app" in shown and "db.example.com" in shown


def test_waitress_serves_the_app(app):
    """The real Waitress server (not Flask's development server) answers HTTP requests for the app."""
    from waitress.server import create_server
    server = create_server(app, host="127.0.0.1", port=0, threads=2)  # port 0: any free port
    port = server.effective_port
    closing, crashed = threading.Event(), []

    def run():
        try:
            server.run()
        except OSError:  # closing the socket while select() waits on it raises this on Windows: expected then only
            if not closing.is_set():
                crashed.append("server loop failed before shutdown")
    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=20) as resp:
            body = resp.read().decode("utf-8")
            assert resp.status == 200 and "Chanakya Research Commons" in body
            assert resp.headers.get("Server") == "waitress"
        with pytest.raises(urllib.error.HTTPError) as err:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/no-such-page", timeout=20)
        assert err.value.code == 404
        err.value.close()  # the error response holds the connection open until closed
    finally:
        closing.set()
        server.close()
        thread.join(timeout=10)
    assert not crashed, crashed


def _sql(name):
    with open(os.path.join(SQL_DIR, name), encoding="utf-8") as fh:
        return fh.read()


def _statements(text):
    return " ".join(line for line in text.splitlines() if not line.strip().startswith("--")).upper()


def test_role_script_creates_a_login_without_powers_or_password():
    s = _statements(_sql("01_create_app_role.sql"))
    assert "CREATE ROLE CHANAKYA_APP" in s
    for flag in ("NOSUPERUSER", "NOCREATEDB", "NOCREATEROLE", "NOREPLICATION", "NOBYPASSRLS"):
        assert flag in s
    assert "PASSWORD" not in s  # set interactively with \password, never stored in a file
    assert "STATEMENT_TIMEOUT" in s and "IDLE_IN_TRANSACTION_SESSION_TIMEOUT" in s


def test_grant_script_gives_data_rights_only():
    s = _statements(_sql("02_grant_app_privileges.sql"))
    assert "GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA PUBLIC TO CHANAKYA_APP" in s
    assert "GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA PUBLIC TO CHANAKYA_APP" in s
    assert "REVOKE INSERT, UPDATE, DELETE ON TABLE ALEMBIC_VERSION FROM CHANAKYA_APP" in s
    assert "REVOKE CONNECT, TEMPORARY ON DATABASE" in s
    for forbidden in ("ALL PRIVILEGES", "TRUNCATE", "CREATE ON SCHEMA", "SUPERUSER", "OWNER TO", "GRANT CHANAKYA_MIGRATOR"):
        assert forbidden not in s, forbidden
    assert not re.search(r"GRANT[^;]*\bUPDATE\b[^;]*ON ALL SEQUENCES", s)  # no setval


def test_role_checker_refuses_live_mode_on_production(monkeypatch, capsys):
    import importlib.util
    spec = importlib.util.spec_from_file_location("check_app_role", os.path.join(ROOT, "database", "check_app_role.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    class FakeConn:  # stands in for a connection to a production database; no server needed
        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def execute(self, sql, *a):
            class R:
                def fetchone(self):
                    return ("chanakya_app", "chanakya_production_20270101")
            return R()

    monkeypatch.setattr(mod.psycopg, "connect", FakeConn)
    monkeypatch.setattr(mod, "introspect", lambda conn, role: ([], {}))
    monkeypatch.setattr(mod, "live", lambda conn: pytest.fail("live checks must never run on production"))
    assert mod.main(["--url", "postgresql://chanakya_app@h/chanakya_production_20270101", "--live"]) == 2
    assert "REFUSED" in capsys.readouterr().out
