"""
Registration Policy A: only addresses at EXACTLY @chanakyauniversity.edu.in may self-register.

The server is the authoritative check (every POST /register is validated, whatever the form did); the form's hint
and `pattern` are only a convenience. Existing accounts with other domains keep working: the rule applies to new
self-registration only.
"""
import importlib.util
import os
import re

import pytest

import config
from conftest import login
from models import ActivityEvent, User, db
from modules.utils import email_domain_allowed

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
UNI = ["chanakyauniversity.edu.in"]

ACCEPTED = [
    ("priya@chanakyauniversity.edu.in", "priya@chanakyauniversity.edu.in"),
    ("Priya.Sharma@ChanakyaUniversity.EDU.IN", "priya.sharma@chanakyauniversity.edu.in"),   # stored lower-case
    ("  priya.k@chanakyauniversity.edu.in  ", "priya.k@chanakyauniversity.edu.in"),         # spaces trimmed
    ("priya+research@chanakyauniversity.edu.in", "priya+research@chanakyauniversity.edu.in"),
]
REJECTED = [
    "priya@gmail.com",
    "priya@example.com",
    "priya@chanakya.test",                                  # the demo domain
    "priya@student.chanakyauniversity.edu.in",              # subdomain: not allowed (decision 2)
    "priya@chanakyauniversity.edu.in.evil.com",             # suffix
    "priya@evil-chanakyauniversity.edu.in",                 # look-alike prefix
    "priya@xchanakyauniversity.edu.in",                     # look-alike prefix
    "priya@chanakyauniversity.edu.in.",                     # trailing dot
    "priya@сhanakyauniversity.edu.in",                 # Cyrillic 'с' (U+0441) instead of Latin 'c'
    "prіya@chanakyauniversity.edu.in",                 # Cyrillic 'і' in the name part
    "priya@chanakyauniversity.edu.in@evil.com",             # two @
    "@chanakyauniversity.edu.in",                           # no name part
    "pri ya@chanakyauniversity.edu.in",                     # space inside
    "priya@chanakyauniversity",                             # no dot in the domain
    "",                                                     # empty
]


def form(email, **overrides):
    data = {"name": "Priya Rao", "email": email, "password": "secret-pass-1", "confirm_password": "secret-pass-1",
            "role": "student", "department": "Law", "research_interests": "privacy"}
    data.update(overrides)
    return data


def logins():
    return ActivityEvent.query.filter_by(event_type="login").count()


# ---------------------------------------------------------------------------
# The rule itself
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("email, _stored", ACCEPTED)
def test_rule_accepts_university_addresses(email, _stored):
    assert email_domain_allowed(email, UNI)


@pytest.mark.parametrize("email", REJECTED)
def test_rule_rejects_everything_else(email):
    assert not email_domain_allowed(email, UNI)


def test_setting_defaults_to_the_university_domain(monkeypatch):
    monkeypatch.delenv("ALLOWED_EMAIL_DOMAINS", raising=False)
    assert config.allowed_email_domains() == UNI
    monkeypatch.setenv("ALLOWED_EMAIL_DOMAINS", "   ")            # empty: still the safe default, never "open"
    assert config.allowed_email_domains() == UNI
    monkeypatch.setenv("ALLOWED_EMAIL_DOMAINS", " Chanakyauniversity.EDU.in , partner.org ")
    assert config.allowed_email_domains() == ["chanakyauniversity.edu.in", "partner.org"]
    monkeypatch.setenv("ALLOWED_EMAIL_DOMAINS", "*")
    assert config.allowed_email_domains() == ["*"] and email_domain_allowed("x@gmail.com", ["*"])
    assert not email_domain_allowed("x@сhanakyauniversity.edu.in", ["*"])   # still ASCII-only


def test_the_app_uses_the_restricted_default(app):
    assert app.config["ALLOWED_EMAIL_DOMAINS"] == UNI


# ---------------------------------------------------------------------------
# Registration through the website (backend = authoritative)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("email, stored", ACCEPTED)
def test_university_addresses_can_register(client, email, stored):
    resp = client.post("/register", data=form(email))
    assert resp.status_code == 302
    assert User.query.filter_by(email=stored).one().role == "student"


@pytest.mark.parametrize("email", REJECTED)
def test_other_addresses_are_refused_by_the_server(client, email):
    """A crafted POST (no browser, no `pattern` check) is refused: 400, no account, no login."""
    before = (User.query.count(), logins())
    resp = client.post("/register", data=form(email))
    assert resp.status_code == 400
    assert (User.query.count(), logins()) == before
    assert not User.query.filter(User.email.ilike("%priya%")).first()


def test_domain_error_message(client):
    resp = client.post("/register", data=form("priya@gmail.com"))
    assert b"Registration is open only to university email addresses ending in @chanakyauniversity.edu.in" in resp.data


def test_crafted_request_with_a_valid_csrf_token_is_still_refused(app):
    """With CSRF protection ON (as in production), a script that fetches a real token cannot bypass the rule."""
    app.config["WTF_CSRF_ENABLED"] = True
    try:
        c = app.test_client()
        token = re.search(r'name="csrf_token" value="([^"]+)"', c.get("/register").get_data(as_text=True)).group(1)
        resp = c.post("/register", data={**form("attacker@gmail.com"), "csrf_token": token})
        assert resp.status_code == 400 and User.query.filter_by(email="attacker@gmail.com").count() == 0
        resp = c.post("/register", data=form("attacker@gmail.com"))           # and without a token at all
        assert resp.status_code == 400 and User.query.filter_by(email="attacker@gmail.com").count() == 0
    finally:
        app.config["WTF_CSRF_ENABLED"] = False


def test_forged_admin_role_still_refused_with_a_university_address(client):
    resp = client.post("/register", data=form("boss@chanakyauniversity.edu.in", role="admin"))
    assert resp.status_code == 400 and User.query.filter_by(email="boss@chanakyauniversity.edu.in").count() == 0


def test_duplicate_university_address_still_refused(client):
    assert client.post("/register", data=form("dup@chanakyauniversity.edu.in")).status_code == 302
    client.post("/logout")
    resp = client.post("/register", data=form("DUP@ChanakyaUniversity.edu.in"))
    assert resp.status_code == 400 and b"already registered" in resp.data
    assert User.query.filter_by(email="dup@chanakyauniversity.edu.in").count() == 1


def test_outside_address_does_not_reveal_whether_it_is_registered(client, make_user):
    make_user("existing")                                    # existing@example.com
    resp = client.post("/register", data=form("existing@example.com"))
    assert resp.status_code == 400
    assert b"already registered" not in resp.data and b"university email" in resp.data


# ---------------------------------------------------------------------------
# Existing accounts keep working
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("name, email", [("bob", "bob@example.com"), ("demo", "demo@chanakya.test"),
                                         ("old", "old.member@gmail.com")])
def test_existing_outside_domain_accounts_can_still_log_in(client, name, email):
    user = User(name=name.title(), email=email, role="faculty", department="Law")
    user.set_password("password123")
    db.session.add(user)
    db.session.commit()
    resp = login(client, email)
    assert resp.status_code == 302 and "/login" not in resp.headers["Location"]
    assert client.get("/feed").status_code == 200


# ---------------------------------------------------------------------------
# The form (convenience only)
# ---------------------------------------------------------------------------
def test_register_page_shows_the_hint_and_pattern(client):
    html = client.get("/register").get_data(as_text=True)
    assert "Registration is open to university addresses ending in <strong>@chanakyauniversity.edu.in</strong>" in html
    assert 'placeholder="name@chanakyauniversity.edu.in"' in html
    pattern = re.search(r'pattern="([^"]+)"', html).group(1)
    for email, _stored in ACCEPTED:  # the browser pattern agrees with the server for typical input
        assert re.fullmatch(pattern, email.strip())
    for email in ("priya@gmail.com", "priya@student.chanakyauniversity.edu.in", "priya@chanakyauniversity.edu.in.evil.com"):
        assert not re.fullmatch(pattern, email)


# ---------------------------------------------------------------------------
# create-admin: warns for non-university addresses, but does not block (operator-controlled)
# ---------------------------------------------------------------------------
def _db_setup():
    spec = importlib.util.spec_from_file_location("db_setup_dom", os.path.join(ROOT, "database", "db_setup.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.parametrize("email, warned", [("ops@gmail.com", True), ("ops@chanakyauniversity.edu.in", False),
                                           ("ops@student.chanakyauniversity.edu.in", True)])
def test_create_admin_warns_but_allows_other_domains(app, monkeypatch, capsys, email, warned):
    monkeypatch.setenv("ADMIN_PASSWORD", "long-enough-pass-1")
    assert _db_setup().main(["create-admin", "--email", email]) == 0
    out = capsys.readouterr().out
    assert ("WARNING: " + email + " is not a university address") in out if warned else "is not a university address" not in out
    db.session.remove()
    assert User.query.filter_by(email=email).one().role == "admin"
