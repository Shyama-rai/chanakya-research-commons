"""
PostgreSQL migration Phase 2: driver URLs, connection pool, Alembic migrations, start-up schema behaviour.

Runs on the default SQLite test database. With TEST_DATABASE_URL pointing at PostgreSQL, the migration test
below runs the real migration on PostgreSQL too.
"""
import logging

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from flask_migrate import downgrade, upgrade
from sqlalchemy import inspect

import config
from app import create_app
from models import db

UNREACHABLE_PG = "postgresql+psycopg://nobody@127.0.0.1:1/chanakya_test"  # port 1: connection refused at once


# ---------------------------------------------------------------------------
# Configuration helpers
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("given, expected", [
    ("postgres://u:p@host:5432/db", "postgresql+psycopg://u:p@host:5432/db"),
    ("postgresql://u:p@host/db", "postgresql+psycopg://u:p@host/db"),
    ("postgresql+psycopg://u@host/db", "postgresql+psycopg://u@host/db"),
    ("sqlite:///C:/x/chanakya.db", "sqlite:///C:/x/chanakya.db"),
])
def test_normalize_database_url(given, expected):
    assert config.normalize_database_url(given) == expected


def test_engine_options_sqlite_keeps_defaults():
    assert config.engine_options("sqlite:///x.db") == {}
    assert config.engine_options("sqlite:///:memory:") == {}


def test_engine_options_postgresql_pool(monkeypatch):
    opts = config.engine_options("postgresql+psycopg://u@h/db")
    assert opts["pool_pre_ping"] is True
    assert (opts["pool_size"], opts["max_overflow"], opts["pool_recycle"], opts["pool_timeout"]) == (5, 10, 1800, 30)
    assert opts["connect_args"] == {"connect_timeout": 10, "application_name": "chanakya-research-commons"}
    monkeypatch.setenv("DB_POOL_SIZE", "12")
    monkeypatch.setenv("DB_MAX_OVERFLOW", "0")
    opts = config.engine_options("postgresql+psycopg://u@h/db")
    assert (opts["pool_size"], opts["max_overflow"]) == (12, 0)


def test_auto_create_tables_only_ever_on_sqlite(monkeypatch):
    monkeypatch.delenv("AUTO_CREATE_TABLES", raising=False)
    assert config.auto_create_tables("sqlite:///x.db") is True
    assert config.auto_create_tables("postgresql+psycopg://u@h/db") is False
    monkeypatch.setenv("AUTO_CREATE_TABLES", "1")  # cannot be forced on for PostgreSQL
    assert config.auto_create_tables("postgresql+psycopg://u@h/db") is False
    monkeypatch.setenv("AUTO_CREATE_TABLES", "0")  # can be switched off for SQLite (generating migrations)
    assert config.auto_create_tables("sqlite:///x.db") is False


# ---------------------------------------------------------------------------
# Start-up: create_all() on SQLite only
# ---------------------------------------------------------------------------
class _PgConfig(config.Config):
    TESTING = True
    SQLALCHEMY_DATABASE_URI = UNREACHABLE_PG
    # 1 s connect timeout: Windows retries a refused connection until the (default 10 s) timeout runs out
    SQLALCHEMY_ENGINE_OPTIONS = {**config.engine_options(UNREACHABLE_PG), "connect_args": {"connect_timeout": 1}}
    AUTO_CREATE_TABLES = config.auto_create_tables(UNREACHABLE_PG)


@pytest.fixture
def no_create_all(monkeypatch):
    calls = []
    monkeypatch.setattr(db, "create_all", lambda *a, **k: calls.append(1))
    return calls


def test_postgresql_startup_never_runs_create_all(no_create_all, caplog):
    with caplog.at_level(logging.WARNING):
        pg_app = create_app(_PgConfig)  # database unreachable: the app must still start
    assert no_create_all == []
    assert pg_app.config["SQLALCHEMY_ENGINE_OPTIONS"]["pool_pre_ping"] is True
    assert "Could not check the database migration state" in caplog.text


def test_sqlite_startup_still_runs_create_all(no_create_all):
    create_app(config.TestConfig)
    assert no_create_all == [1]


def test_startup_warns_when_migrations_are_pending(app, caplog):
    """On a migration-managed database that is behind (here: empty, no alembic_version) a warning is logged."""
    from app import _warn_if_migrations_pending
    with caplog.at_level(logging.WARNING):
        _warn_if_migrations_pending(app)
    assert "not at the latest migration" in caplog.text and "flask --app app db upgrade" in caplog.text


# ---------------------------------------------------------------------------
# The initial migration
# ---------------------------------------------------------------------------
def _db_revision():
    with db.engine.connect() as conn:
        return MigrationContext.configure(conn).get_current_revision()


def _drop_alembic_version():
    with db.engine.begin() as conn:
        conn.exec_driver_sql("DROP TABLE IF EXISTS alembic_version")


def test_initial_migration_matches_models(app):
    """upgrade() on an empty test database builds exactly the schema of models.py; downgrade() removes it."""
    heads = ScriptDirectory(app.config["MIGRATIONS_DIR"]).get_heads()
    assert heads == ["0001_initial"]
    db.session.remove()
    db.drop_all()
    _drop_alembic_version()
    try:
        upgrade()
        assert _db_revision() == "0001_initial"
        assert set(inspect(db.engine).get_table_names()) == set(db.metadata.tables) | {"alembic_version"}
        with db.engine.connect() as conn:
            diff = compare_metadata(MigrationContext.configure(conn, opts={"compare_type": True}), db.metadata)
        assert diff == [], f"migration and models.py differ: {diff}"
        downgrade(revision="base")
        assert set(inspect(db.engine).get_table_names()) <= {"alembic_version"}
    finally:
        _drop_alembic_version()
        db.create_all()  # leave the usual test schema behind


def test_reset_schema_after_reading_does_not_block(app, make_user):
    """reset_schema() (db_setup reset, build_dataset) right after the session has read a table: must not wait on
    its own open transaction (on PostgreSQL DROP TABLE would block forever) and must leave an empty schema."""
    from models import User
    from modules.schema import reset_schema, uses_migrations
    make_user("ann")
    assert User.query.count() == 1  # opens a read transaction on "user"
    try:
        reset_schema()
        assert User.query.count() == 0
        assert set(db.metadata.tables) <= set(inspect(db.engine).get_table_names())
        assert _db_revision() == ("0001_initial" if uses_migrations() else None)
    finally:
        db.session.remove()
        _drop_alembic_version()


def test_initial_migration_renders_postgresql_sql(capsys):
    """Offline mode: the PostgreSQL DDL is generated without any server (what `db upgrade --sql` prints)."""
    pg_app = create_app(_PgConfig)
    with pg_app.app_context():
        upgrade(sql=True)
    sql = capsys.readouterr().out
    assert sql.count("CREATE TABLE ") == 27  # 26 app tables + alembic_version
    assert 'CREATE TABLE "user"' in sql  # reserved word: quoted
    assert "CONSTRAINT ck_no_self_follow CHECK (follower_id <> followed_id)" in sql
    assert "FOREIGN KEY(user_id) REFERENCES \"user\" (id) ON DELETE SET NULL" in sql
    assert "active BOOLEAN NOT NULL" in sql and "extra JSON" in sql and "created_at TIMESTAMP WITHOUT TIME ZONE" in sql
    assert "INSERT INTO alembic_version (version_num) VALUES ('0001_initial')" in sql
