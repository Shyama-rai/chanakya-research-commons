"""
Production web server: Waitress (multi-threaded WSGI server; works on Windows and Linux).

    python serve.py                                                    # the normal .env (SQLite), port 8080
    CHANAKYA_ENV_FILE=instance/production-local.env python serve.py    # another configuration (see README)

Settings (environment or the configuration file):
    HOST              interface to listen on (default 127.0.0.1 = this computer only; 0.0.0.0 = all interfaces)
    PORT              default 8080
    WAITRESS_THREADS  worker threads (default 8). With PostgreSQL keep DB_POOL_SIZE + DB_MAX_OVERFLOW >= this.

`python app.py` / `flask run` start Flask's development server, which is not meant for production use.
For Linux hosts the same app object is available to gunicorn as `wsgi:app` (see wsgi.py).
"""
import logging
import os

from waitress import serve

from app import app, warm_up_search_index


def describe_database(uri):
    """Database URL for the log, never with a password."""
    from sqlalchemy.engine import make_url
    return make_url(uri).render_as_string(hide_password=True)


def main():
    host = os.getenv("HOST", "127.0.0.1")
    port = int(os.getenv("PORT", "8080"))
    threads = int(os.getenv("WAITRESS_THREADS", "8"))
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    log = logging.getLogger("serve")
    if app.config.get("DEBUG"):
        log.warning("FLASK_DEBUG is on; set FLASK_DEBUG=0 for production (Waitress itself never runs the debugger)")
    if app.config["SECRET_KEY"].startswith("dev-only"):
        log.warning("SECRET_KEY is the insecure development default; set a random SECRET_KEY for production")
    log.info("database: %s", describe_database(app.config["SQLALCHEMY_DATABASE_URI"]))
    log.info("data folder: %s", app.config["DATA_DIR"])
    log.info("serving on http://%s:%d with %d threads (Waitress)", host, port, threads)
    warm_up_search_index()
    serve(app, host=host, port=port, threads=threads, ident="chanakya")


if __name__ == "__main__":
    main()
