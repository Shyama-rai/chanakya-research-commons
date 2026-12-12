"""
Shared pytest setup.

Tests must never touch the real database, so we point DATABASE_URL at a test
database BEFORE the app (or config.py, which reads DATABASE_URL on import) is imported.

  * default: a temporary SQLite file (nothing to set up)
  * PostgreSQL: set TEST_DATABASE_URL to an EMPTY, dedicated test database, e.g.
        TEST_DATABASE_URL=postgresql://user:password@localhost:5432/chanakya_test  python -m pytest
    Every test DROPS and recreates all tables in it, so the database name must contain "test" and it may
    not be the DATABASE_URL configured in .env.
"""
import os
import sys
import tempfile

import pytest
from dotenv import dotenv_values
from sqlalchemy.engine import make_url

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, PROJECT_ROOT)

_tmp_dir = tempfile.mkdtemp(prefix="crc_test_")


def _test_database_url():
    url = os.getenv("TEST_DATABASE_URL", "").strip()
    if not url:
        return "sqlite:///" + os.path.join(_tmp_dir, "test.db").replace("\\", "/")
    name = make_url(url.replace("postgres://", "postgresql://", 1)).database or ""
    if "test" not in name.lower():
        raise pytest.UsageError(f"TEST_DATABASE_URL database {name!r} must contain 'test': the tests delete all its "
                                "tables.")
    configured = (dotenv_values(os.path.join(PROJECT_ROOT, ".env")).get("DATABASE_URL") or "").strip()
    if configured and make_url(configured.replace("postgres://", "postgresql://", 1)) == \
            make_url(url.replace("postgres://", "postgresql://", 1)):
        raise pytest.UsageError("TEST_DATABASE_URL must not be the application database configured in .env.")
    return url


os.environ["DATABASE_URL"] = _test_database_url()
os.environ["SECRET_KEY"] = "test-secret-key"
os.environ.pop("AUTO_CREATE_TABLES", None)  # tests always use the default schema behaviour for their database
# Never the real data folders: whatever .env says (e.g. DATA_DIR of the production configuration), tests write search
# indexes, warehouses and raw/processed files only into a temporary folder. (Values already set in the environment
# win over .env, so this also holds after the switch to PostgreSQL.)
os.environ["DATA_DIR"] = os.path.join(_tmp_dir, "data")
os.environ["FLASK_DEBUG"] = "0"
os.environ.pop("CHANAKYA_ENV_FILE", None)  # tests never load a separate (e.g. production) configuration file

from app import app as flask_app  # noqa: E402
from models import User, db  # noqa: E402

PASSWORD = "password123"


@pytest.fixture
def app(tmp_path):
    from modules.search import reset_indexes
    flask_app.config.update(TESTING=True, WTF_CSRF_ENABLED=False,
                            RAW_DIR=os.path.join(_tmp_dir, "raw"),
                            INDEX_DIR=str(tmp_path / "index"))  # fresh search index for every test
    reset_indexes()
    with flask_app.app_context():
        db.session.remove()  # no transaction of ours may hold table locks while DROP TABLE runs (PostgreSQL)
        db.drop_all()
        db.create_all()  # tests build their throwaway schema directly; migrations are tested in test_migrations
        yield flask_app
        db.session.remove()


@pytest.fixture
def client(app):
    return app.test_client()


@pytest.fixture
def make_user(app):
    """Create a user directly in the database: make_user('alice', role='faculty')."""
    def _make(name, role="student", department="Computer Science and Engineering", active=True):
        user = User(name=name.title(), email=f"{name}@example.com", role=role,
                    department=department, research_interests="data mining", active=active)
        user.set_password(PASSWORD)
        db.session.add(user)
        db.session.commit()
        return user
    return _make


def login(client, user_or_email, password=PASSWORD):
    email = user_or_email if isinstance(user_or_email, str) else user_or_email.email
    return client.post("/login", data={"email": email, "password": password})


@pytest.fixture
def logged_in(client, make_user):
    """A client already logged in as a fresh student 'alice'. Returns (client, user)."""
    user = make_user("alice")
    login(client, user)
    return client, user
