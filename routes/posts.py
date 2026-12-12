"""F2: posts, discussions (comments + replies), upvotes and the personal feed."""
from flask import Blueprint, abort, current_app, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from sqlalchemy import delete, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError

from models import Comment, Paper, Post, PostAttachment, SavedPaper, Tag, Upvote, db, post_tags, utcnow
from modules.activity import log_event
from modules.feed import build_feed
from modules.recommendations import recommend_posts_for
from modules.utils import clean_text, get_or_create_tags, is_valid_url, normalize_tag, parse_tags
from constants import POSTS_PER_PAGE
from routes import safe_next

bp = Blueprint("posts", __name__)

MAX_POST_LENGTH = 10000
MAX_COMMENT_LENGTH = 3000
MAX_ATTACHMENTS = 10


def upvoted_ids(target_type, ids):
    """Which of these posts/comments has the current user already upvoted?"""
    if not ids or not current_user.is_authenticated:
        return set()
    rows = Upvote.query.filter(Upvote.user_id == current_user.id, Upvote.target_type == target_type,
                               Upvote.target_id.in_(list(ids))).all()
    return {r.target_id for r in rows}


def comment_counts(post_ids):
    from sqlalchemy import func
    if not post_ids:
        return {}
    rows = (db.session.query(Comment.post_id, func.count(Comment.id))
            .filter(Comment.post_id.in_(list(post_ids))).group_by(Comment.post_id).all())
    return dict(rows)


# ---------------------------------------------------------------------------
# Feed and post lists
# ---------------------------------------------------------------------------
@bp.route("/feed")
@login_required
def feed():
    try:  # F6: discussions matching the member's interests and saved papers
        recommended = recommend_posts_for(current_user, k=20)
    except Exception:  # recommendations must never break the feed
        current_app.logger.exception("post recommendations failed")
        recommended = []
    entries = build_feed(current_user, limit=60, extra_candidates=recommended)
    ids = [p.id for p, _, _ in entries]
    no_follows = not current_user.tags and not entries
    return render_template("feed.html", entries=entries, upvoted=upvoted_ids("post", ids),
                           comment_counts=comment_counts(ids), no_follows=no_follows, alerts=my_spike_alerts())


def my_spike_alerts():
    """F7: recent spike alerts on topics the member follows or lists as interests."""
    from models import FollowTag
    from modules.trends import recent_alerts
    try:
        topics = {t.name for t in current_user.tags}
        topics |= {name for (name,) in db.session.query(Tag.name).join(FollowTag, FollowTag.tag_id == Tag.id)
                   .filter(FollowTag.user_id == current_user.id)}
        return recent_alerts(days=14, topics=topics) if topics else []
    except Exception:  # alerts must never break the feed
        current_app.logger.exception("spike alerts failed")
        return []


@bp.route("/posts")
@login_required
def list_posts():
    sort = request.args.get("sort", "new")
    tag = normalize_tag(request.args.get("tag"))
    q = clean_text(request.args.get("q"), 200)
    page = request.args.get("page", 1, type=int)

    query = Post.query
    if tag:
        query = query.join(post_tags).join(Tag).filter(Tag.name == tag)
    if q:
        like = f"%{q}%"
        query = query.filter((Post.title.ilike(like)) | (Post.content.ilike(like)))
    if sort == "top":
        query = query.order_by(Post.upvote_count.desc(), Post.created_at.desc())
    else:
        query = query.order_by(Post.created_at.desc())
    pagination = query.paginate(page=page, per_page=POSTS_PER_PAGE, error_out=False)
    ids = [p.id for p in pagination.items]
    return render_template("posts.html", pagination=pagination, sort=sort, tag=tag, q=q,
                           upvoted=upvoted_ids("post", ids), comment_counts=comment_counts(ids))


# ---------------------------------------------------------------------------
# Create / view / delete posts
# ---------------------------------------------------------------------------
def parse_links(raw):
    """Each line: 'https://...' or 'Label | https://...'. Returns (links, errors)."""
    links, errors = [], []
    for line in (raw or "").splitlines():
        line = line.strip()
        if not line:
            continue
        label, url = (None, line)
        if "|" in line:
            label, url = [p.strip() for p in line.split("|", 1)]
        if not is_valid_url(url):
            errors.append(f"Not a valid link: {line[:80]}")
            continue
        links.append((label or url, url))
    return links, errors


@bp.route("/posts/new", methods=["GET", "POST"])
@login_required
def new_post():
    my_saved = (Paper.query.join(SavedPaper).filter(SavedPaper.user_id == current_user.id)
                .order_by(SavedPaper.saved_at.desc()).all())

    if request.method == "POST":
        title = clean_text(request.form.get("title"), 200)
        content = clean_text(request.form.get("content"), MAX_POST_LENGTH)
        tags = parse_tags(request.form.get("tags"))
        links, errors = parse_links(request.form.get("links"))
        paper_ids = {int(x) for x in request.form.getlist("paper_ids") if x.isdigit()}

        if len(title) < 3:
            errors.append("Please give your post a title (at least 3 characters).")
        if len(content) < 10:
            errors.append("Post content must be at least 10 characters.")
        if len(links) + len(paper_ids) > MAX_ATTACHMENTS:
            errors.append(f"You can attach at most {MAX_ATTACHMENTS} papers and links.")
        papers = Paper.query.filter(Paper.id.in_(paper_ids)).all() if paper_ids else []
        if len(papers) != len(paper_ids):
            errors.append("One of the selected papers no longer exists.")

        if errors:
            for e in errors:
                flash(e, "error")
            return render_template("post_new.html", my_saved=my_saved, form=request.form,
                                   selected=paper_ids), 400

        post = Post(user_id=current_user.id, title=title, content=content,
                    tag=tags[0] if tags else None)
        post.tags = get_or_create_tags(tags)
        for paper in papers:
            post.attachments.append(PostAttachment(paper_id=paper.id, label=paper.title))
        for label, url in links:
            post.attachments.append(PostAttachment(url=url, label=label[:300]))
        db.session.add(post)
        db.session.commit()
        log_event(current_user.id, "post", "post", post.id, extra={"tags": tags})
        flash("Your post has been published.", "success")
        return redirect(url_for("posts.view_post", post_id=post.id))

    preselected = {request.args.get("attach", type=int)} - {None}
    return render_template("post_new.html", my_saved=my_saved, form={}, selected=preselected)


@bp.route("/posts/<int:post_id>")
@login_required
def view_post(post_id):
    post = db.session.get(Post, post_id) or abort(404)
    comments = post.comments.order_by(Comment.created_at.asc()).all()

    # Build the reply tree: top-level comments, each with its replies underneath.
    children = {}
    for c in comments:
        children.setdefault(c.parent_id, []).append(c)

    log_event(current_user.id, "view", "post", post.id)
    return render_template("post_detail.html", post=post, children=children, comment_total=len(comments),
                           post_upvoted=bool(upvoted_ids("post", [post.id])),
                           comment_upvoted=upvoted_ids("comment", [c.id for c in comments]))


@bp.route("/posts/<int:post_id>/delete", methods=["POST"])
@login_required
def delete_post(post_id):
    post = db.session.get(Post, post_id) or abort(404)
    if post.user_id != current_user.id and not current_user.is_admin:
        abort(403)
    comment_ids = [c.id for c in post.comments]
    if comment_ids:
        Upvote.query.filter(Upvote.target_type == "comment", Upvote.target_id.in_(comment_ids)).delete(
            synchronize_session=False)
    Upvote.query.filter_by(target_type="post", target_id=post.id).delete(synchronize_session=False)
    # Delete replies before their parents.
    Comment.query.filter(Comment.post_id == post.id, Comment.parent_id.isnot(None)).delete(synchronize_session=False)
    Comment.query.filter(Comment.post_id == post.id).delete(synchronize_session=False)
    db.session.delete(post)
    db.session.commit()
    flash("Post deleted.", "info")
    return redirect(url_for("posts.feed"))


# ---------------------------------------------------------------------------
# Comments and replies
# ---------------------------------------------------------------------------
@bp.route("/posts/<int:post_id>/comment", methods=["POST"])
@login_required
def add_comment(post_id):
    post = db.session.get(Post, post_id) or abort(404)
    content = clean_text(request.form.get("content"), MAX_COMMENT_LENGTH)
    parent_id = request.form.get("parent_id", type=int)

    if len(content) < 2:
        flash("Comment cannot be empty.", "error")
        return redirect(url_for("posts.view_post", post_id=post.id))
    if parent_id:
        parent = db.session.get(Comment, parent_id)
        if parent is None or parent.post_id != post.id:
            flash("The comment you replied to no longer exists.", "error")
            return redirect(url_for("posts.view_post", post_id=post.id))

    comment = Comment(post_id=post.id, user_id=current_user.id, content=content, parent_id=parent_id or None)
    db.session.add(comment)
    db.session.commit()
    log_event(current_user.id, "comment", "post", post.id, extra={"comment_id": comment.id, "reply": bool(parent_id)})
    flash("Reply posted." if parent_id else "Comment posted.", "success")
    return redirect(url_for("posts.view_post", post_id=post.id) + f"#comment-{comment.id}")


@bp.route("/comments/<int:comment_id>/delete", methods=["POST"])
@login_required
def delete_comment(comment_id):
    comment = db.session.get(Comment, comment_id) or abort(404)
    if comment.user_id != current_user.id and not current_user.is_admin:
        abort(403)
    post_id = comment.post_id
    if comment.replies:
        # Keep the thread readable: hide the text but keep the replies.
        comment.content = "[deleted]"
    else:
        Upvote.query.filter_by(target_type="comment", target_id=comment.id).delete(synchronize_session=False)
        db.session.delete(comment)
    db.session.commit()
    flash("Comment deleted.", "info")
    return redirect(url_for("posts.view_post", post_id=post_id))


# ---------------------------------------------------------------------------
# Upvotes
# ---------------------------------------------------------------------------
UPVOTE_ACTIONS = ("add", "remove")
_UPVOTE_KEY = ["user_id", "target_type", "target_id"]  # the columns of the unique constraint uq_upvote


def _add_upvote_row(key):
    """Insert the upvote unless it already exists. True if a row was inserted.

    INSERT ... ON CONFLICT DO NOTHING (SQLite >= 3.24 and PostgreSQL): a duplicate is skipped inside the database,
    so two simultaneous clicks cannot both insert, and nothing raises. On PostgreSQL the second insert waits for the
    first transaction and then finds the row; on SQLite writes are serialised anyway.
    """
    insert = {"postgresql": pg_insert, "sqlite": sqlite_insert}.get(db.engine.dialect.name)
    if insert is None:  # any other database: let the unique constraint decide, inside a savepoint
        try:
            with db.session.begin_nested():
                db.session.add(Upvote(**key))
            return True
        except IntegrityError:
            return False
    table = Upvote.__table__
    stmt = (insert(table).values(created_at=utcnow(), **key).on_conflict_do_nothing(index_elements=_UPVOTE_KEY)
            .returning(table.c.id))
    # RETURNING gives the new id, or no row when the duplicate was skipped. (rowcount is not usable here: with
    # RETURNING, psycopg reports -1.) Supported by PostgreSQL and SQLite >= 3.35.
    return db.session.execute(stmt).first() is not None


def _remove_upvote_row(key):
    """Delete the upvote if it exists. True if a row was deleted (a duplicate 'remove' deletes nothing)."""
    stmt = delete(Upvote.__table__).where(*(Upvote.__table__.c[k] == v for k, v in key.items()))
    return db.session.execute(stmt).rowcount == 1


@bp.route("/upvote/<target_type>/<int:target_id>", methods=["POST"])
@login_required
def toggle_upvote(target_type, target_id):
    """Add or remove the member's upvote.

    The button sends what it wants ("add" when it showed "Upvote", "remove" when it showed "Remove upvote"), so a
    double click or two simultaneous requests mean the same thing twice and the second one changes nothing. Requests
    without an action (older pages) still toggle. The row change and the counter change happen in ONE transaction,
    and the counter only moves when a row really was inserted or deleted, so upvote_count always equals the number
    of upvote rows - on SQLite and on PostgreSQL, with any number of web workers.
    """
    model = {"post": Post, "comment": Comment}.get(target_type) or abort(404)
    target = db.session.get(model, target_id) or abort(404)
    action = request.form.get("action") or None
    if action is not None and action not in UPVOTE_ACTIONS:
        abort(400)
    key = {"user_id": current_user.id, "target_type": target_type, "target_id": target_id}
    if action is None:  # old-style toggle: decide from the current state (a race here is harmless, see below)
        exists = db.session.query(Upvote.id).filter_by(**key).first() is not None
        action = "remove" if exists else "add"

    # The counter is changed by the database itself (upvote_count = upvote_count +/- 1), never read into Python and
    # written back, so concurrent upvotes from different members are never lost either.
    counter = model.upvote_count
    if action == "add":
        changed = _add_upvote_row(key)
        if changed:
            db.session.execute(update(model).where(model.id == target_id).values(upvote_count=counter + 1))
    else:
        changed = _remove_upvote_row(key)
        if changed:
            db.session.execute(update(model).where(model.id == target_id, counter > 0)
                               .values(upvote_count=counter - 1))
    db.session.commit()
    if changed and action == "add":
        log_event(current_user.id, "upvote", target_type, target_id)

    post_id = target.id if target_type == "post" else target.post_id
    return redirect(safe_next(url_for("posts.view_post", post_id=post_id)))
