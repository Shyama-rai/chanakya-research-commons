"""WSGI entry point for Linux production servers, e.g.:  gunicorn --workers 1 --threads 4 wsgi:app
(On Windows use serve.py, which runs the same app with Waitress.)

Like serve.py, this starts loading the search index in a background thread as soon as a worker imports the app,
so the first search does not have to build it inside a request (which could exceed the server's request timeout).
The warm-up never stops the server: errors are only logged. SEARCH_WARMUP=0 turns it off.
"""
import os

from app import app, warm_up_search_index  # noqa: F401

if os.getenv("SEARCH_WARMUP", "1").strip().lower() not in ("0", "false", "no", "off"):
    warm_up_search_index()
