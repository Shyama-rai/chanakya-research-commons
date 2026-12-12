"""Route blueprints, one file per feature area."""
from urllib.parse import urlparse

from flask import request


def safe_next(default):
    """Return the ?next= or form 'next' URL only if it points inside this site (prevents open redirects)."""
    target = request.values.get("next") or ""
    parts = urlparse(target)
    if target.startswith("/") and not target.startswith("//") and not parts.netloc and not parts.scheme:
        return target
    return default
