"""F2: posts, attachments, comments, replies, upvotes, feed."""
from conftest import login
from models import Comment, FollowUser, Paper, Post, PostAttachment, SavedPaper, Upvote, db


def create_post(client, **overrides):
    data = {"title": "Graph mining idea", "content": "Has anyone tried PageRank on citation graphs?",
            "tags": "graph mining, PageRank"}
    data.update(overrides)
    return client.post("/posts/new", data=data)


def test_create_post_with_tags_and_attachments(logged_in):
    client, alice = logged_in
    paper = Paper(title="The PageRank Citation Ranking", item_type="paper")
    db.session.add(paper)
    db.session.commit()
    db.session.add(SavedPaper(user_id=alice.id, paper_id=paper.id))
    db.session.commit()

    resp = create_post(client, paper_ids=[str(paper.id)], links="Dataset | https://example.org/data\nhttps://example.org/b")
    assert resp.status_code == 302
    post = Post.query.one()
    assert {t.name for t in post.tags} == {"graph-mining", "pagerank"}
    assert PostAttachment.query.filter_by(post_id=post.id).count() == 3
    page = client.get(f"/posts/{post.id}")
    assert page.status_code == 200
    assert b"The PageRank Citation Ranking" in page.data and b"Dataset" in page.data


def test_post_validation(logged_in):
    client, _ = logged_in
    assert create_post(client, title="").status_code == 400
    assert create_post(client, content="short").status_code == 400
    assert create_post(client, links="not a link").status_code == 400
    assert create_post(client, paper_ids=["999"]).status_code == 400
    assert Post.query.count() == 0


def test_comments_and_replies(logged_in, make_user, client):
    client_, alice = logged_in
    create_post(client_)
    post = Post.query.one()

    client_.post(f"/posts/{post.id}/comment", data={"content": "Great question"})
    top = Comment.query.one()
    client_.post(f"/posts/{post.id}/comment", data={"content": "Replying to myself", "parent_id": top.id})
    reply = Comment.query.filter(Comment.parent_id == top.id).one()
    assert reply.parent_id == top.id

    page = client_.get(f"/posts/{post.id}").data
    assert b"Great question" in page and b"Replying to myself" in page and b"2 comments" in page

    # Empty comment rejected
    client_.post(f"/posts/{post.id}/comment", data={"content": " "})
    assert Comment.query.count() == 2


def test_reply_parent_must_belong_to_same_post(logged_in):
    client, _ = logged_in
    create_post(client)
    create_post(client, title="Second post")
    p1, p2 = Post.query.order_by(Post.id).all()
    client.post(f"/posts/{p1.id}/comment", data={"content": "On post one"})
    c1 = Comment.query.one()
    client.post(f"/posts/{p2.id}/comment", data={"content": "Bad reply", "parent_id": c1.id})
    assert Comment.query.count() == 1


def test_upvote_toggle_and_counts(logged_in, make_user):
    client, _ = logged_in
    create_post(client)
    post = Post.query.one()
    client.post(f"/upvote/post/{post.id}")
    db.session.refresh(post)
    assert post.upvote_count == 1 and Upvote.query.count() == 1
    client.post(f"/upvote/post/{post.id}")  # second click removes it
    db.session.refresh(post)
    assert post.upvote_count == 0 and Upvote.query.count() == 0

    client.post(f"/posts/{post.id}/comment", data={"content": "Nice"})
    comment = Comment.query.one()
    client.post(f"/upvote/comment/{comment.id}")
    db.session.refresh(comment)
    assert comment.upvote_count == 1
    assert client.post("/upvote/banana/1").status_code == 404


def test_only_author_or_admin_can_delete(client, make_user):
    alice, bob, admin = make_user("alice"), make_user("bob"), make_user("root", role="admin")
    login(client, alice)
    create_post(client)
    post_id = Post.query.one().id
    client.post(f"/posts/{post_id}/comment", data={"content": "a comment"})
    client.post("/logout")

    login(client, bob)
    assert client.post(f"/posts/{post_id}/delete").status_code == 403
    client.post("/logout")

    login(client, admin)
    assert client.post(f"/posts/{post_id}/delete").status_code == 302
    assert Post.query.count() == 0 and Comment.query.count() == 0


def test_delete_comment_with_replies_keeps_thread(logged_in):
    client, _ = logged_in
    create_post(client)
    post = Post.query.one()
    client.post(f"/posts/{post.id}/comment", data={"content": "parent"})
    parent = Comment.query.one()
    client.post(f"/posts/{post.id}/comment", data={"content": "child", "parent_id": parent.id})
    client.post(f"/comments/{parent.id}/delete")
    db.session.refresh(parent)
    assert parent.content == "[deleted]" and Comment.query.count() == 2


def test_feed_shows_followed_and_cold_start(client, make_user):
    alice, bob, carol = make_user("alice"), make_user("bob"), make_user("carol")
    login(client, bob)
    create_post(client, title="Bob's research update")
    client.post("/logout")
    login(client, carol)
    create_post(client, title="Carol on quantum sensing", tags="quantum")
    client.post("/logout")

    login(client, alice)
    # Brand-new user follows nobody: popular posts still appear (cold start).
    page = client.get("/feed").data
    assert b"Bob&#39;s research update" in page and b"Popular on Chanakya" in page

    client.post(f"/u/{bob.id}/follow")
    assert FollowUser.query.count() == 1
    page = client.get("/feed").data.decode()
    assert "From someone you follow" in page
    assert page.index("Bob&#39;s research update") < page.index("Carol on quantum sensing")

    client.post("/topics/quantum/follow")
    assert "In a topic you follow" in client.get("/feed").data.decode()


def test_post_list_sort_and_filter(logged_in):
    client, _ = logged_in
    create_post(client, title="Alpha post", tags="alpha")
    create_post(client, title="Beta post", tags="beta")
    page = client.get("/posts?tag=alpha").data
    assert b"Alpha post" in page and b"Beta post" not in page
    assert client.get("/posts?sort=top").status_code == 200
