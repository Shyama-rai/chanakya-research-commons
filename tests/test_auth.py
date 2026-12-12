"""F1: registration, login, logout, roles and access control."""
import pytest

from conftest import login
from models import ActivityEvent, User, db

VALID = {
    "name": "Priya Rao",
    "email": "Priya@ChanakyaUniversity.EDU.IN",  # upper case: stored lower-case
    "password": "secret-pass-1",
    "confirm_password": "secret-pass-1",
    "role": "researcher",
    "department": "Biotechnology",
    "research_interests": "Protein folding and drug discovery",
    "interest_tags": "Protein Folding, drug discovery, #Bioinformatics",
}


def test_register_creates_user_with_tags_and_logs_in(client):
    resp = client.post("/register", data=VALID, follow_redirects=True)
    assert resp.status_code == 200
    assert b"Registration successful" in resp.data

    user = User.query.filter_by(email="priya@chanakyauniversity.edu.in").one()  # email lower-cased
    assert user.role == "researcher"
    assert sorted(t.name for t in user.tags) == ["bioinformatics", "drug-discovery", "protein-folding"]
    assert client.get("/feed").status_code == 200  # logged in


def test_tags_fall_back_to_free_text_interests(client):
    data = dict(VALID, interest_tags="", research_interests="Robotics, Control systems")
    client.post("/register", data=data)
    user = User.query.filter_by(email="priya@chanakyauniversity.edu.in").one()
    assert {t.name for t in user.tags} == {"robotics", "control-systems"}


@pytest.mark.parametrize("field,value,message", [
    ("email", "not-an-email", b"valid email"),
    ("password", "short", b"at least 8"),
    ("confirm_password", "different-pass", b"do not match"),
    ("role", "admin", b"valid role"),          # admins cannot self-register
    ("department", "Astrology", b"department"),
    ("name", "", b"full name"),
])
def test_register_validation(client, field, value, message):
    resp = client.post("/register", data=dict(VALID, **{field: value}))
    assert resp.status_code == 400
    assert message in resp.data
    assert User.query.count() == 0


def test_login_logout(client, make_user):
    user = make_user("bob")
    resp = login(client, user)
    assert resp.status_code == 302
    assert ActivityEvent.query.filter_by(user_id=user.id, event_type="login").count() == 1

    client.post("/logout")
    resp = client.get("/feed")
    assert resp.status_code == 302 and "/login" in resp.headers["Location"]


def test_login_wrong_password(client, make_user):
    make_user("bob")
    resp = login(client, "bob@example.com", "wrong-password")
    assert resp.status_code == 401
    assert b"Incorrect email or password" in resp.data


def test_login_unknown_email_same_message(client):
    resp = login(client, "nobody@example.com", "whatever123")
    assert resp.status_code == 401
    assert b"Incorrect email or password" in resp.data


def test_deactivated_user_cannot_login(client, make_user):
    make_user("spammer", active=False)
    resp = login(client, "spammer@example.com")
    assert resp.status_code == 403


def test_protected_pages_require_login(client):
    for url in ["/feed", "/posts", "/posts/new", "/library", "/my-library", "/members", "/topics", "/papers"]:
        resp = client.get(url)
        assert resp.status_code == 302, url
        assert "/login" in resp.headers["Location"]


def test_login_next_redirect_is_safe(client, make_user):
    user = make_user("carol")
    resp = client.post("/login?next=https://evil.example.com/", data={"email": user.email, "password": "password123"})
    assert "evil.example.com" not in resp.headers["Location"]

    client.post("/logout")
    resp = client.post("/login?next=/members", data={"email": user.email, "password": "password123"})
    assert resp.headers["Location"].endswith("/members")


def test_admin_role_and_cli(app, monkeypatch):
    # --password no longer exists (it would be saved in the shell history); non-interactive use goes through
    # ADMIN_PASSWORD (automated environments). Interactive use is tested in test_create_admin.py.
    from database.db_setup import main
    monkeypatch.setenv("ADMIN_PASSWORD", "admin-pass-123")
    assert main(["create-admin", "--name", "Root", "--email", "root@example.com"]) == 0
    db.session.remove()
    admin = User.query.filter_by(email="root@example.com").one()
    assert admin.role == "admin" and admin.is_admin
    assert admin.check_password("admin-pass-123")
