"""
Duplicate and simultaneous upvote clicks.

A double click (or a slow page clicked twice) used to send two requests that each checked "has this member upvoted?"
and then acted: both inserted (the second hit the unique constraint -> error page) or both deleted (the second
deleted nothing -> error page). The button now says what it wants ("add" / "remove"), the database applies it
atomically (INSERT ... ON CONFLICT DO NOTHING / DELETE) and the counter changes only when a row really changed, in
the same transaction. These tests run real simultaneous requests (threads) on SQLite and on PostgreSQL.
"""
import random
import threading

import pytest

from conftest import PASSWORD
from models import ActivityEvent, Comment, Post, Upvote, db

THREADS = 8


def _client(app, user):
    """A separate logged-in browser session. Each login runs in its own app context: requests made from the test's
    main thread would otherwise share Flask-Login's cached current_user, so only the first login would happen."""
    email = user.email
    c = app.test_client()
    with app.app_context():
        r = c.post("/login", data={"email": email, "password": PASSWORD})
    assert r.status_code == 302 and "/login" not in r.headers["Location"], "login failed"
    return c


def _post(user, title="P"):
    post = Post(user_id=user.id, title=title, content="Body")
    db.session.add(post)
    db.session.commit()
    return post.id


def _as_logged_in(logged_in):
    """(client, user_id) from the logged_in fixture, without keeping an ORM object that later becomes detached."""
    client, user = logged_in
    return client, user.id, user


def _new_post(user_id):
    post = Post(user_id=user_id, title="P", content="Body")
    db.session.add(post)
    db.session.commit()
    return post.id


def fire_together(clients, url, actions):
    """Send one POST per client at the same moment; return the status codes."""
    db.session.remove()  # no open transaction of the test itself may block the writers (SQLite / PostgreSQL)
    barrier = threading.Barrier(len(clients))
    statuses, errors = [None] * len(clients), []

    def run(i):
        try:
            barrier.wait(timeout=30)
            data = {"action": actions[i]} if actions[i] else {}
            statuses[i] = clients[i].post(url, data=data).status_code
        except Exception as exc:  # pragma: no cover - reported below
            errors.append(repr(exc))

    threads = [threading.Thread(target=run, args=(i,)) for i in range(len(clients))]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert not errors, errors
    return statuses


def votes(target_type, target_id):
    db.session.expire_all()  # re-read from the database (remove() would also detach the cached current_user)
    rows = Upvote.query.filter_by(target_type=target_type, target_id=target_id).count()
    model = Post if target_type == "post" else Comment
    return rows, db.session.get(model, target_id).upvote_count


def test_simultaneous_duplicate_upvotes_give_no_error_and_one_vote(app, make_user):
    alice = make_user("alice")
    pid = _post(alice)
    clients = [_client(app, alice) for _ in range(THREADS)]
    for _round in range(3):  # several rounds: the race is timing-dependent
        statuses = fire_together(clients, f"/upvote/post/{pid}", ["add"] * THREADS)
        assert statuses == [302] * THREADS  # no error page for any of the duplicate clicks
        assert votes("post", pid) == (1, 1)  # exactly one upvote row, counter 1
        statuses = fire_together(clients, f"/upvote/post/{pid}", ["remove"] * THREADS)
        assert statuses == [302] * THREADS
        assert votes("post", pid) == (0, 0)


def test_simultaneous_upvotes_on_a_comment(app, make_user):
    alice = make_user("alice")
    pid = _post(alice)
    comment = Comment(post_id=pid, user_id=alice.id, content="c")
    db.session.add(comment)
    db.session.commit()
    cid = comment.id
    clients = [_client(app, alice) for _ in range(THREADS)]
    assert fire_together(clients, f"/upvote/comment/{cid}", ["add"] * THREADS) == [302] * THREADS
    assert votes("comment", cid) == (1, 1)


def test_many_members_and_mixed_clicks_keep_the_counter_exact(app, make_user):
    """Members click add/remove/toggle in random order, all at once: counter == number of upvote rows."""
    members = [make_user(f"m{i}") for i in range(THREADS)]
    pid = _post(members[0])
    clients = [_client(app, m) for m in members]
    rng = random.Random(7)
    for _round in range(4):
        actions = [rng.choice(["add", "remove", None]) for _ in clients]  # None = old-style toggle
        assert fire_together(clients, f"/upvote/post/{pid}", actions) == [302] * THREADS
        rows, counter = votes("post", pid)
        assert rows == counter and 0 <= rows <= THREADS


def test_duplicate_add_and_remove_are_idempotent(logged_in):
    """Sequential duplicates: the second 'add' does not undo the first (it used to toggle the vote off again)."""
    client, uid, _user = _as_logged_in(logged_in)
    pid = _new_post(uid)
    client.post(f"/upvote/post/{pid}", data={"action": "add"})
    client.post(f"/upvote/post/{pid}", data={"action": "add"})
    assert votes("post", pid) == (1, 1)
    client.post(f"/upvote/post/{pid}", data={"action": "remove"})
    client.post(f"/upvote/post/{pid}", data={"action": "remove"})
    assert votes("post", pid) == (0, 0)  # never below zero


def test_add_when_the_row_already_exists_changes_nothing(logged_in):
    """The row was inserted by a request that committed first: 'add' must neither fail nor count it twice."""
    client, uid, _user = _as_logged_in(logged_in)
    pid = _new_post(uid)
    db.session.add(Upvote(user_id=uid, target_type="post", target_id=pid))
    db.session.execute(db.update(Post).where(Post.id == pid).values(upvote_count=1))
    db.session.commit()
    assert client.post(f"/upvote/post/{pid}", data={"action": "add"}).status_code == 302
    assert votes("post", pid) == (1, 1)


def test_only_a_real_new_upvote_is_logged_as_activity(logged_in):
    client, uid, _user = _as_logged_in(logged_in)
    pid = _new_post(uid)
    for _ in range(3):
        client.post(f"/upvote/post/{pid}", data={"action": "add"})
    db.session.expire_all()
    assert ActivityEvent.query.filter_by(event_type="upvote", target_id=pid).count() == 1


def test_toggle_without_action_still_works(logged_in):
    """Old pages / clients that send no action keep the toggle behaviour."""
    client, uid, _user = _as_logged_in(logged_in)
    pid = _new_post(uid)
    client.post(f"/upvote/post/{pid}")
    assert votes("post", pid) == (1, 1)
    client.post(f"/upvote/post/{pid}")
    assert votes("post", pid) == (0, 0)


def test_unknown_action_is_rejected(logged_in):
    client, uid, _user = _as_logged_in(logged_in)
    pid = _new_post(uid)
    assert client.post(f"/upvote/post/{pid}", data={"action": "explode"}).status_code == 400
    assert votes("post", pid) == (0, 0)


def test_button_sends_its_intent(logged_in):
    client, uid, _user = _as_logged_in(logged_in)
    pid = _new_post(uid)
    page = client.get(f"/posts/{pid}").get_data(as_text=True)
    assert 'name="action" value="add"' in page
    client.post(f"/upvote/post/{pid}", data={"action": "add"})
    page = client.get(f"/posts/{pid}").get_data(as_text=True)
    assert 'name="action" value="remove"' in page
