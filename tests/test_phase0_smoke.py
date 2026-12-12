"""Phase 0 smoke tests: configuration loads and the original pages still work."""
from sqlalchemy.engine import make_url

from models import User


def test_config_loaded(app):
    assert app.config["SECRET_KEY"]
    uri = app.config["SQLALCHEMY_DATABASE_URI"]
    if uri.startswith("sqlite"):
        assert "test.db" in uri  # never the real DB
    else:  # PostgreSQL run via TEST_DATABASE_URL: conftest only accepts a database named *test*
        assert "test" in make_url(uri).database.lower()


def test_home_page(client):
    resp = client.get("/")
    assert resp.status_code == 200
    assert b"Chanakya Research Commons" in resp.data
    assert b"Explore. Connect. Research." in resp.data


def test_register_page_and_submit(client, app):
    assert client.get("/register").status_code == 200

    form = {
        "name": "Test Student",
        "email": "student@chanakyauniversity.edu.in",
        "password": "password123",
        "confirm_password": "password123",
        "role": "student",
        "department": "Computer Science and Engineering",
        "research_interests": "Machine Learning",
    }
    resp = client.post("/register", data=form)
    assert resp.status_code == 302  # redirected to the new profile

    user = User.query.filter_by(email="student@chanakyauniversity.edu.in").first()
    assert user is not None
    assert user.password != "password123"  # stored hashed, never plain text

    # Registering the same email again must be rejected.
    client.post("/logout")
    resp = client.post("/register", data=form)
    assert resp.status_code == 400
    assert b"already registered" in resp.data
    assert User.query.filter_by(email="student@chanakyauniversity.edu.in").count() == 1
