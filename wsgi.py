"""WSGI entry point for Linux production servers, e.g.:  gunicorn --workers 3 wsgi:app
(On Windows use serve.py, which runs the same app with Waitress.)"""
from app import app  # noqa: F401
