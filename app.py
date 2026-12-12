"""
Chanakya Research Commons - application entry point.

Run with:  python app.py   (then open http://127.0.0.1:5000)

`create_app()` is an "application factory": it builds and configures the
Flask app. Routes live in the routes/ package, grouped by feature
("blueprints"), so team members can work on separate files.
"""
import os
import sqlite3
import sys
from datetime import datetime

# Make the project's own packages (routes/, modules/, models.py ...) importable however the app is started:
# from another folder, an IDE "Run" button, a debugger or a different working directory.
PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

from flask import Flask, render_template  # noqa: E402
from sqlalchemy import event
from sqlalchemy.engine import Engine

from config import Config
from extensions import csrf, login_manager, migrate
from models import User, db, utcnow


@event.listens_for(Engine, "connect")
def _enable_sqlite_foreign_keys(dbapi_connection, _record):
    """SQLite ignores foreign keys unless told otherwise; switch them on for every connection."""
    if isinstance(dbapi_connection, sqlite3.Connection):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()


def timeago(value):
    """Jinja filter: datetime -> '3 days ago'."""
    if not value:
        return ""
    if not isinstance(value, datetime):
        return str(value)
    seconds = int((utcnow() - value).total_seconds())
    if seconds < 60:
        return "just now"
    for unit, size in (("year", 31536000), ("month", 2592000), ("week", 604800),
                       ("day", 86400), ("hour", 3600), ("minute", 60)):
        if seconds >= size:
            n = seconds // size
            return f"{n} {unit}{'s' if n > 1 else ''} ago"
    return "just now"


def create_app(config_class=Config):
    app = Flask(__name__)
    app.config.from_object(config_class)

    # Connect extensions (database, login sessions, CSRF protection) to Flask
    db.init_app(app)
    # render_as_batch: future migrations also work on SQLite, which cannot ALTER most things in place
    migrate.init_app(app, db, directory=app.config["MIGRATIONS_DIR"], render_as_batch=True, compare_type=True)
    login_manager.init_app(app)
    csrf.init_app(app)

    @login_manager.user_loader
    def load_user(user_id):
        return db.session.get(User, int(user_id))

    # Register feature blueprints
    from routes.admin import bp as admin_bp
    from routes.assistant import bp as assistant_bp
    from routes.auth import bp as auth_bp
    from routes.library import bp as library_bp
    from routes.main import bp as main_bp
    from routes.posts import bp as posts_bp
    from routes.profiles import bp as profiles_bp
    from routes.recommend import bp as recommend_bp
    from routes.search import bp as search_bp
    from routes.trends import bp as trends_bp

    for blueprint in (main_bp, auth_bp, profiles_bp, posts_bp, library_bp, search_bp, recommend_bp, trends_bp,
                      assistant_bp, admin_bp):
        app.register_blueprint(blueprint)

    app.add_template_filter(timeago, "timeago")

    @app.errorhandler(403)
    def forbidden(_e):
        return render_template("error.html", code=403, message="You do not have permission to view this page."), 403

    @app.errorhandler(404)
    def not_found(_e):
        return render_template("error.html", code=404, message="The page you are looking for does not exist."), 404

    @app.errorhandler(500)
    def server_error(_e):
        db.session.rollback()
        return render_template("error.html", code=500, message="Something went wrong on our side."), 500

    with app.app_context():
        if app.config.get("AUTO_CREATE_TABLES"):
            # SQLite (unchanged behaviour): make sure all tables exist, whether started with `python app.py`
            # or `flask run`.
            db.create_all()
            _warn_if_schema_outdated(app)
        else:
            # PostgreSQL: the schema is owned by Alembic migrations and is never changed at start-up
            # (several web workers starting together must not race to create tables).
            _warn_if_migrations_pending(app)

    return app


def _warn_if_migrations_pending(app):
    """Log a warning when the database is not at the newest migration. Never stops the app from starting."""
    from alembic.migration import MigrationContext
    from alembic.script import ScriptDirectory

    try:
        code_heads = set(ScriptDirectory(app.config["MIGRATIONS_DIR"]).get_heads())
        with db.engine.connect() as conn:
            db_heads = set(MigrationContext.configure(conn).get_current_heads())
    except Exception as exc:  # database unreachable at start-up, no migrations folder ...
        app.logger.warning("Could not check the database migration state: %s", exc)
        return
    if db_heads != code_heads:
        app.logger.warning(
            "Database schema is not at the latest migration (database: %s, code: %s). "
            "Apply it with:  flask --app app db upgrade",
            ", ".join(sorted(db_heads)) or "empty", ", ".join(sorted(code_heads)) or "none")


def _warn_if_schema_outdated(app):
    """create_all() adds missing tables but cannot add new columns to existing ones, so check every table."""
    from sqlalchemy import inspect

    inspector = inspect(db.engine)
    outdated = []
    for table in db.metadata.sorted_tables:
        if not inspector.has_table(table.name):
            continue
        existing = {c["name"] for c in inspector.get_columns(table.name)}
        missing = [c.name for c in table.columns if c.name not in existing]
        if missing:
            outdated.append(f"{table.name}: {', '.join(missing)}")
    if outdated:
        app.logger.warning(
            "Database schema is out of date (missing columns - %s). Pages using them will fail. "
            "Fix it safely, keeping all data:  python database/migrate.py --apply", "; ".join(outdated))


app = create_app()


def warm_up_search_index():
    """Load the search index in the background so the first search is fast."""
    import threading

    def run():
        with app.app_context():
            try:
                from modules.search import get_index
                get_index()
                app.logger.info("Search index ready.")
            except Exception:  # never stop the server because of the warm-up
                app.logger.exception("Search index warm-up failed")

    threading.Thread(target=run, daemon=True).start()


if __name__ == "__main__":
    print("Database connected and tables ready.")
    import os
    # With debug auto-reload, Flask runs the app in a child process; warm up only there.
    if not app.config["DEBUG"] or os.environ.get("WERKZEUG_RUN_MAIN") == "true":
        warm_up_search_index()
    app.run(debug=app.config["DEBUG"])
