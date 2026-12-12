"""
Creating / resetting the database schema, the same way for every tool.

  * SQLite (default): db.create_all(), exactly as before.
  * PostgreSQL: the schema belongs to the Alembic migrations in migrations/ ("flask --app app db upgrade"),
    so it is created with upgrade() and Alembic records which migration the database is at.

Used by database/db_setup.py (init / reset) and scripts/build_dataset.py. Call inside an app context.
"""
from flask import current_app

from config import is_sqlite
from models import db


def uses_migrations():
    """True when the schema is owned by Alembic migrations (any non-SQLite database)."""
    return not is_sqlite(current_app.config["SQLALCHEMY_DATABASE_URI"])


def create_schema():
    """Create every missing table. Never deletes anything."""
    if uses_migrations():
        from flask_migrate import upgrade
        upgrade()
    else:
        db.create_all()


def reset_schema():
    """DELETE all tables and data, then create an empty schema."""
    # End this process's own open transaction first: on PostgreSQL, DROP TABLE waits for every transaction
    # that has read the table - including our own session's - and would wait forever.
    db.session.remove()
    db.drop_all()
    if uses_migrations():
        with db.engine.begin() as conn:  # forget applied migrations, so upgrade() starts from scratch
            conn.exec_driver_sql("DROP TABLE IF EXISTS alembic_version")
    create_schema()
