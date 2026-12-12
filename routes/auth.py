"""F1: registration, login and logout."""
from flask import Blueprint, current_app, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required, login_user, logout_user

from constants import DEPARTMENTS, SELF_REGISTER_ROLES
from models import User, db
from modules.activity import log_event
from modules.utils import clean_text, email_domain_allowed, get_or_create_tags, is_valid_email, parse_tags
from routes import safe_next

bp = Blueprint("auth", __name__)

MIN_PASSWORD = 8


def allowed_domains():
    return current_app.config.get("ALLOWED_EMAIL_DOMAINS") or []


def domain_message():
    shown = " or ".join("@" + d for d in allowed_domains())
    return f"Registration is open only to university email addresses ending in {shown}."


def email_pattern():
    """HTML `pattern` for the email field (a convenience only; the server always checks). Letters accept both cases."""
    import re
    domains = [d for d in allowed_domains() if d != "*"]
    if not domains or "*" in allowed_domains():
        return None

    def ci(text):
        return "".join(f"[{c.lower()}{c.upper()}]" if c.isalpha() else re.escape(c) for c in text)
    return r"[^@\s]+@(" + "|".join(ci(d) for d in domains) + r")"


def validate_registration(form):
    """Return (cleaned_data, errors)."""
    data = {
        "name": clean_text(form.get("name"), 100),
        "email": clean_text(form.get("email"), 120).lower(),
        "password": form.get("password") or "",
        "confirm_password": form.get("confirm_password") or "",
        "role": clean_text(form.get("role")),
        "department": clean_text(form.get("department")),
        "research_interests": clean_text(form.get("research_interests"), 2000),
        "interest_tags": clean_text(form.get("interest_tags"), 600),
    }
    errors = []
    if len(data["name"]) < 2:
        errors.append("Please enter your full name.")
    if not is_valid_email(data["email"]):
        errors.append("Please enter a valid email address.")
    elif not email_domain_allowed(data["email"], allowed_domains()):
        # The authoritative check: every POST /register passes here, whatever the form did.
        errors.append(domain_message())
    if len(data["password"]) < MIN_PASSWORD:
        errors.append(f"Password must be at least {MIN_PASSWORD} characters.")
    # Older form versions had no confirm field; only check when it was sent.
    if "confirm_password" in form and data["password"] != data["confirm_password"]:
        errors.append("The two passwords do not match.")
    if data["role"] not in SELF_REGISTER_ROLES:
        errors.append("Please choose a valid role (student, faculty or researcher).")
    if data["department"] not in DEPARTMENTS:
        errors.append("Please choose your department from the list.")
    return data, errors


@bp.route("/register", methods=["GET", "POST"])
def register():
    if current_user.is_authenticated:
        return redirect(url_for("posts.feed"))

    form_values = {}
    if request.method == "POST":
        data, errors = validate_registration(request.form)
        form_values = data
        if not errors and User.query.filter_by(email=data["email"]).first():
            errors.append("This email is already registered. Please log in instead.")

        if errors:
            for e in errors:
                flash(e, "error")
            return render_template("register.html", form=form_values, departments=DEPARTMENTS,
                                   roles=SELF_REGISTER_ROLES, email_domains=allowed_domains(),
                                   email_pattern=email_pattern()), 400

        user = User(
            name=data["name"],
            email=data["email"],
            role=data["role"],
            department=data["department"],
            research_interests=data["research_interests"],
        )
        user.set_password(data["password"])
        # Tags typed explicitly, plus tags derived from the free-text interests.
        tag_names = parse_tags(data["interest_tags"]) or parse_tags(data["research_interests"])
        user.tags = get_or_create_tags(tag_names)
        db.session.add(user)
        db.session.commit()

        login_user(user)
        log_event(user.id, "login")
        flash("Registration successful! Your account has been created. Welcome to Chanakya Research Commons.", "success")
        return redirect(url_for("profiles.view_profile", user_id=user.id))

    return render_template("register.html", form=form_values, departments=DEPARTMENTS, roles=SELF_REGISTER_ROLES,
                           email_domains=allowed_domains(), email_pattern=email_pattern())


@bp.route("/login", methods=["GET", "POST"])
def login():
    if current_user.is_authenticated:
        return redirect(url_for("posts.feed"))

    email = ""
    if request.method == "POST":
        email = clean_text(request.form.get("email"), 120).lower()
        password = request.form.get("password") or ""
        user = User.query.filter_by(email=email).first()

        # Same message for "no such user" and "wrong password", so attackers
        # cannot discover which emails are registered.
        if user is None or not user.check_password(password):
            flash("Incorrect email or password.", "error")
            return render_template("login.html", email=email), 401
        if not user.is_active:
            flash("This account has been deactivated. Please contact an administrator.", "error")
            return render_template("login.html", email=email), 403

        login_user(user, remember=bool(request.form.get("remember")))
        log_event(user.id, "login")
        flash(f"Welcome back, {user.name}!", "success")
        return redirect(safe_next(url_for("posts.feed")))

    return render_template("login.html", email=email)


@bp.route("/logout", methods=["POST"])
@login_required
def logout():
    logout_user()
    flash("You have been logged out.", "info")
    return redirect(url_for("main.home"))
