"""
Activity logging.

Every meaningful action (view, save, search, post, comment, upvote, follow,
login...) is stored in the activity_event table. This history is the raw
material for trends (F7), recommendations (F6) and analytics (F9).
"""
from flask import current_app

from models import ActivityEvent, db

EVENT_TYPES = {
    "login", "view", "save", "unsave", "search", "post", "comment",
    "upvote", "follow", "unfollow", "ask",
}


def log_event(user_id, event_type, target_type=None, target_id=None, query_text=None, extra=None, commit=True):
    """Record one event. Logging must never break the page, so errors are only logged."""
    if event_type not in EVENT_TYPES:
        raise ValueError(f"Unknown event type: {event_type}")
    try:
        db.session.add(ActivityEvent(
            user_id=user_id,
            event_type=event_type,
            target_type=target_type,
            target_id=target_id,
            query_text=(query_text or None) and query_text[:500],
            extra=extra,
        ))
        if commit:
            db.session.commit()
    except Exception:  # pragma: no cover - defensive
        db.session.rollback()
        current_app.logger.exception("Could not log activity event")
