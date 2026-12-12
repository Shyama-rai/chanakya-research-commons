"""F1: profiles, follows (members and topics), member directory."""
from models import FollowTag, FollowUser, Tag, User, db


def test_view_and_edit_profile(logged_in):
    client, user = logged_in
    resp = client.get(f"/u/{user.id}")
    assert resp.status_code == 200 and b"Alice" in resp.data

    resp = client.post("/profile/edit", data={
        "name": "Alice Kumar",
        "department": "Economics",
        "bio": "PhD student",
        "research_interests": "Behavioural economics",
        "interest_tags": "game theory, Econometrics",
        "homepage_url": "https://alice.example.com",
        "publications_url": "https://scholar.example.com/alice",
    })
    assert resp.status_code == 302
    db.session.refresh(user)
    assert user.name == "Alice Kumar" and user.department == "Economics"
    assert {t.name for t in user.tags} == {"game-theory", "econometrics"}
    assert user.homepage_url == "https://alice.example.com"


def test_profile_rejects_bad_links(logged_in):
    client, user = logged_in
    resp = client.post("/profile/edit", data={
        "name": "Alice", "department": "Economics", "homepage_url": "javascript:alert(1)"})
    assert resp.status_code == 400
    db.session.refresh(user)
    assert user.homepage_url is None


def test_change_password_requires_current(logged_in):
    client, user = logged_in
    base = {"name": "Alice", "department": user.department}
    resp = client.post("/profile/edit", data=dict(base, current_password="wrong", new_password="newpass123"))
    assert resp.status_code == 400
    resp = client.post("/profile/edit", data=dict(base, current_password="password123", new_password="newpass123"))
    assert resp.status_code == 302
    db.session.refresh(user)
    assert user.check_password("newpass123")


def test_follow_and_unfollow_member(logged_in, make_user):
    client, alice = logged_in
    bob = make_user("bob")
    client.post(f"/u/{bob.id}/follow")
    assert FollowUser.query.filter_by(follower_id=alice.id, followed_id=bob.id).count() == 1
    client.post(f"/u/{bob.id}/follow")  # toggles off
    assert FollowUser.query.count() == 0


def test_cannot_follow_self(logged_in):
    client, alice = logged_in
    resp = client.post(f"/u/{alice.id}/follow", follow_redirects=True)
    assert b"cannot follow yourself" in resp.data
    assert FollowUser.query.count() == 0


def test_follow_topic(logged_in):
    client, alice = logged_in
    client.post("/topics/Machine Learning/follow")
    tag = Tag.query.filter_by(name="machine-learning").one()
    assert FollowTag.query.filter_by(user_id=alice.id, tag_id=tag.id).count() == 1
    assert client.get("/topics/machine-learning").status_code == 200
    assert b"machine-learning" in client.get("/topics").data
    client.post("/topics/machine-learning/follow")
    assert FollowTag.query.count() == 0


def test_member_directory_filters(logged_in, make_user):
    client, _ = logged_in
    make_user("bob", department="Law")
    make_user("carol", department="Economics")
    resp = client.get("/members?department=Law")
    assert b"Bob" in resp.data and b"Carol" not in resp.data


def test_unknown_profile_404(logged_in):
    client, _ = logged_in
    assert client.get("/u/9999").status_code == 404
    assert User.query.count() == 1
