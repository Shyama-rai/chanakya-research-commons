"""
Central configuration for Chanakya Research Commons.

All settings are read from environment variables, which are loaded from the
`.env` file (never committed to Git). `.env.example` documents every setting.
"""
import os

from dotenv import load_dotenv

BASE_DIR = os.path.abspath(os.path.dirname(__file__))

# Load settings from a .env-style file into the environment (does nothing if the file is missing).
# * Default: the project's .env; variables already set in the environment win (that is how a cloud host passes
#   its settings).
# * CHANAKYA_ENV_FILE=<path>: load THAT file instead, so a separate configuration (e.g. a production database and data
#   folder) runs without touching .env. Its values win over values already in the environment, because the `flask`
#   command preloads the project's .env (e.g. an empty DATABASE_URL) and would otherwise silently fall back to SQLite.
ENV_FILE = os.getenv("CHANAKYA_ENV_FILE") or os.path.join(BASE_DIR, ".env")
load_dotenv(ENV_FILE, override=bool(os.getenv("CHANAKYA_ENV_FILE")))
if os.getenv("CHANAKYA_ENV_FILE") and not os.path.exists(ENV_FILE):
    raise SystemExit(f"CHANAKYA_ENV_FILE not found: {ENV_FILE}")  # never fall back to another database silently


def _default_sqlite_uri():
    path = os.path.join(BASE_DIR, "database", "chanakya.db")
    return "sqlite:///" + path.replace("\\", "/")


def _env_bool(name, default=False):
    return os.getenv(name, str(default)).strip().lower() in ("1", "true", "yes", "on")


def _env_path(name, default):
    """A folder setting; a relative path counts from the project folder (works whatever the working directory)."""
    value = os.getenv(name, "").strip()
    if not value:
        return default
    return value if os.path.isabs(value) else os.path.join(BASE_DIR, value)


def _env_int(name, default):
    value = os.getenv(name, "").strip()
    return int(value) if value else default


def normalize_database_url(url):
    """Use the psycopg 3 driver for PostgreSQL URLs.

    Hosting providers hand out 'postgres://...' or 'postgresql://...'; SQLAlchemy would read the first as an
    unknown dialect and the second as psycopg2 (not installed). Both become 'postgresql+psycopg://...'.
    SQLite and URLs that already name a driver are returned unchanged.
    """
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://"):]
    if url.startswith("postgresql://"):
        url = "postgresql+psycopg://" + url[len("postgresql://"):]
    return url


def is_sqlite(url):
    return url.startswith("sqlite")


def engine_options(url):
    """SQLAlchemy engine/pool settings. SQLite keeps SQLAlchemy's defaults (a file: no network, no pool tuning)."""
    if is_sqlite(url):
        return {}
    options = {
        "pool_pre_ping": True,                                 # test a pooled connection before use (server restarts)
        "pool_recycle": _env_int("DB_POOL_RECYCLE", 1800),     # renew connections every 30 min (cloud idle timeouts)
        "pool_size": _env_int("DB_POOL_SIZE", 5),              # connections kept open per app process
        "max_overflow": _env_int("DB_MAX_OVERFLOW", 10),       # extra connections allowed during bursts
        "pool_timeout": _env_int("DB_POOL_TIMEOUT", 30),       # seconds to wait for a free connection
    }
    if url.startswith("postgresql"):
        options["connect_args"] = {"connect_timeout": _env_int("DB_CONNECT_TIMEOUT", 10),
                                   "application_name": "chanakya-research-commons"}
    return options


UNIVERSITY_EMAIL_DOMAIN = "chanakyauniversity.edu.in"


def allowed_email_domains():
    """Email domains allowed to self-register (comma-separated ALLOWED_EMAIL_DOMAINS).

    Default: only the university domain, so every installation (including a new cloud one) is restricted unless
    someone deliberately opens it. An empty value also means the default; only the explicit value "*" allows any
    domain (tests / local development).
    """
    raw = os.getenv("ALLOWED_EMAIL_DOMAINS", "").strip()
    domains = [d.strip().lower() for d in raw.split(",") if d.strip()]
    return domains or [UNIVERSITY_EMAIL_DOMAIN]


def auto_create_tables(url):
    """Create missing tables at start-up? Only ever on SQLite (as before). PostgreSQL schemas are managed by
    migrations ('flask --app app db upgrade'), never by create_all(). AUTO_CREATE_TABLES=0 also turns it off
    on SQLite (needed when generating a migration against an empty database)."""
    return is_sqlite(url) and _env_bool("AUTO_CREATE_TABLES", True)


_DATABASE_URL = normalize_database_url(os.getenv("DATABASE_URL") or _default_sqlite_uri())


class Config:
    # Used by Flask to sign session cookies. Must be secret and random.
    SECRET_KEY = os.getenv("SECRET_KEY") or "dev-only-insecure-key-change-me"

    SQLALCHEMY_DATABASE_URI = _DATABASE_URL
    SQLALCHEMY_ENGINE_OPTIONS = engine_options(_DATABASE_URL)
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    AUTO_CREATE_TABLES = auto_create_tables(_DATABASE_URL)
    MIGRATIONS_DIR = os.path.join(BASE_DIR, "migrations")  # Alembic migration scripts (Flask-Migrate)

    DEBUG = _env_bool("FLASK_DEBUG", False)

    # Data lake / warehouse folders (bronze -> silver -> gold). DATA_DIR=<path> moves all of them (search index,
    # warehouse, processed and raw files) to another folder, e.g. for a production configuration or a cloud volume.
    DATA_DIR = _env_path("DATA_DIR", os.path.join(BASE_DIR, "data"))
    RAW_DIR = os.path.join(DATA_DIR, "raw")
    PROCESSED_DIR = os.path.join(DATA_DIR, "processed")
    WAREHOUSE_DIR = os.path.join(DATA_DIR, "warehouse")
    INDEX_DIR = os.path.join(DATA_DIR, "index")  # search index + learned models (regenerable)
    DUCKDB_PATH =os.getenv("DUCKDB_PATH") or os.path.join(WAREHOUSE_DIR, "warehouse.duckdb")

    # Ground-truth labels for evaluation. Kept OUTSIDE the app database on purpose.
    GROUND_TRUTH_DIR = _env_path("GROUND_TRUTH_DIR", os.path.join(DATA_DIR, "ground_truth"))

    # External sources. OpenAlex asks (optionally) for a contact email.
    OPENALEX_MAILTO = os.getenv("OPENALEX_MAILTO", "")
    OPENALEX_API_KEY = os.getenv("OPENALEX_API_KEY", "")
    SEMANTIC_SCHOLAR_API_KEY = os.getenv("SEMANTIC_SCHOLAR_API_KEY", "")

    # Login password given to every synthetic (generated) member, for demos.
    SYNTHETIC_PASSWORD = os.getenv("SYNTHETIC_PASSWORD", "")

    # Who may register on the website: exact email domains (default: the university's only). See allowed_email_domains.
    ALLOWED_EMAIL_DOMAINS = allowed_email_domains()

    # Optional local LLM for the research assistant (F8). Off by default.
    OLLAMA_ENABLED = _env_bool("OLLAMA_ENABLED", False)
    OLLAMA_URL = os.getenv("OLLAMA_URL", "http://localhost:11434")
    OLLAMA_MODEL = os.getenv("OLLAMA_MODEL", "qwen2.5:1.5b")


class TestConfig(Config):
    TESTING = True
    SQLALCHEMY_DATABASE_URI = "sqlite:///:memory:"
    SQLALCHEMY_ENGINE_OPTIONS = {}
    AUTO_CREATE_TABLES = True
    WTF_CSRF_ENABLED = False
