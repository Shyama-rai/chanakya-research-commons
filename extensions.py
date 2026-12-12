"""Flask extensions, created once and attached to the app in app.py."""
from functools import wraps

from flask import abort
from flask_login import LoginManager, current_user
from flask_migrate import Migrate
from flask_wtf.csrf import CSRFProtect

login_manager = LoginManager()
login_manager.login_view = "auth.login"
login_manager.login_message = "Please log in to continue."
login_manager.login_message_category = "info"

# CSRF protection: every POST form must carry a secret token, so other websites
# cannot submit forms on a logged-in user's behalf.
csrf = CSRFProtect()

# Database migrations (Alembic via Flask-Migrate): `flask --app app db upgrade` etc. Scripts live in migrations/.
migrate = Migrate()


def role_required(*roles):
    """Decorator: only users whose role is in `roles` may open the page (others get 403)."""
    def decorator(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            if not current_user.is_authenticated:
                return login_manager.unauthorized()
            if current_user.role not in roles:
                abort(403)
            return view(*args, **kwargs)
        return wrapped
    return decorator
