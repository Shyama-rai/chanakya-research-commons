"""F1: profiles, member directory, following members and topics."""
from flask import Blueprint, abort, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from sqlalchemy import func

from constants import DEPARTMENTS
from models import (FollowTag, FollowUser, Paper, Post, SavedPaper, Tag, User, db,
                    paper_tags, post_tags, user_tags)
from modules.activity import log_event
from modules.utils import clean_text, get_or_create_tags, is_valid_url, normalize_tag, parse_tags
from routes import safe_next

bp = Blueprint("profiles", __name__)


# ---------------------------------------------------------------------------
# Members
# ---------------------------------------------------------------------------
@bp.route("/members")
@login_required
def members():
    q = clean_text(request.args.get("q"), 100)
    department = clean_text(request.args.get("department"))
    tag = normalize_tag(request.args.get("tag"))
    page = request.args.get("page", 1, type=int)

    query = User.query.filter(User.active.is_(True))
    if q:
        like = f"%{q}%"
        query = query.filter((User.name.ilike(like)) | (User.research_interests.ilike(like)))
    if department:
        query = query.filter(User.department == department)
    if tag:
        query = query.join(user_tags).join(Tag).filter(Tag.name == tag)
    pagination = query.order_by(User.name).paginate(page=page, per_page=24, error_out=False)

    following = {f.followed_id for f in FollowUser.query.filter_by(follower_id=current_user.id)}
    return render_template("members.html", pagination=pagination, q=q, department=department, tag=tag,
                           departments=DEPARTMENTS, following=following)


@bp.route("/u/<int:user_id>")
@login_required
def view_profile(user_id):
    user = db.session.get(User, user_id) or abort(404)
    if not user.is_active and not current_user.is_admin:
        abort(404)

    stats = {
        "followers": FollowUser.query.filter_by(followed_id=user.id).count(),
        "following": FollowUser.query.filter_by(follower_id=user.id).count(),
        "posts": user.posts.count(),
        "saved": SavedPaper.query.filter_by(user_id=user.id).count(),
    }
    posts = user.posts.order_by(Post.created_at.desc()).limit(10).all()
    followed_topics = (Tag.query.join(FollowTag, FollowTag.tag_id == Tag.id)
                       .filter(FollowTag.user_id == user.id).order_by(Tag.name).all())
    # most recent 12 follows (before: an arbitrary 12, since LIMIT without ORDER BY is unspecified)
    followers = (User.query.join(FollowUser, FollowUser.follower_id == User.id)
                 .filter(FollowUser.followed_id == user.id).order_by(FollowUser.id.desc()).limit(12).all())
    following_users = (User.query.join(FollowUser, FollowUser.followed_id == User.id)
                       .filter(FollowUser.follower_id == user.id).order_by(FollowUser.id.desc()).limit(12).all())
    is_following = FollowUser.query.filter_by(follower_id=current_user.id, followed_id=user.id).first() is not None
    if user.id != current_user.id:
        log_event(current_user.id, "view", "user", user.id)
    return render_template("profile.html", user=user, stats=stats, posts=posts, followed_topics=followed_topics,
                           followers=followers, following_users=following_users, is_following=is_following)


@bp.route("/profile/edit", methods=["GET", "POST"])
@login_required
def edit_profile():
    user = current_user
    if request.method == "POST":
        name = clean_text(request.form.get("name"), 100)
        department = clean_text(request.form.get("department"))
        homepage = clean_text(request.form.get("homepage_url"), 500)
        publications = clean_text(request.form.get("publications_url"), 500)
        errors = []
        if len(name) < 2:
            errors.append("Please enter your full name.")
        if department not in DEPARTMENTS:
            errors.append("Please choose your department from the list.")
        for label, url in (("Personal page", homepage), ("Publications", publications)):
            if url and not is_valid_url(url):
                errors.append(f"{label} link must start with http:// or https://")

        new_password = request.form.get("new_password") or ""
        if new_password:
            if not user.check_password(request.form.get("current_password") or ""):
                errors.append("Current password is incorrect, so the password was not changed.")
            elif len(new_password) < 8:
                errors.append("New password must be at least 8 characters.")

        if errors:
            for e in errors:
                flash(e, "error")
            return render_template("profile_edit.html", user=user, departments=DEPARTMENTS,
                                   tags_text=request.form.get("interest_tags", "")), 400

        user.name = name
        user.department = department
        user.research_interests = clean_text(request.form.get("research_interests"), 2000)
        user.bio = clean_text(request.form.get("bio"), 2000)
        user.homepage_url = homepage or None
        user.publications_url = publications or None
        user.tags = get_or_create_tags(parse_tags(request.form.get("interest_tags")))
        if new_password:
            user.set_password(new_password)
        db.session.commit()
        flash("Profile updated.", "success")
        return redirect(url_for("profiles.view_profile", user_id=user.id))

    return render_template("profile_edit.html", user=user, departments=DEPARTMENTS,
                           tags_text=", ".join(t.name for t in user.tags))


@bp.route("/u/<int:user_id>/follow", methods=["POST"])
@login_required
def toggle_follow_user(user_id):
    target = db.session.get(User, user_id) or abort(404)
    if target.id == current_user.id:
        flash("You cannot follow yourself.", "error")
        return redirect(safe_next(url_for("profiles.view_profile", user_id=user_id)))

    existing = FollowUser.query.filter_by(follower_id=current_user.id, followed_id=target.id).first()
    if existing:
        db.session.delete(existing)
        db.session.commit()
        log_event(current_user.id, "unfollow", "user", target.id)
        flash(f"You unfollowed {target.name}.", "info")
    else:
        db.session.add(FollowUser(follower_id=current_user.id, followed_id=target.id))
        db.session.commit()
        log_event(current_user.id, "follow", "user", target.id)
        flash(f"You are now following {target.name}.", "success")
    return redirect(safe_next(url_for("profiles.view_profile", user_id=user_id)))


# ---------------------------------------------------------------------------
# Topics (tags)
# ---------------------------------------------------------------------------
@bp.route("/topics")
@login_required
def topics():
    q = normalize_tag(request.args.get("q"))
    post_count = (db.session.query(post_tags.c.tag_id, func.count().label("n"))
                  .group_by(post_tags.c.tag_id).subquery())
    member_count = (db.session.query(user_tags.c.tag_id, func.count().label("n"))
                    .group_by(user_tags.c.tag_id).subquery())
    query = (db.session.query(Tag, func.coalesce(post_count.c.n, 0), func.coalesce(member_count.c.n, 0))
             .outerjoin(post_count, post_count.c.tag_id == Tag.id)
             .outerjoin(member_count, member_count.c.tag_id == Tag.id))
    if q:
        query = query.filter(Tag.name.contains(q))
    rows = query.order_by((func.coalesce(post_count.c.n, 0) + func.coalesce(member_count.c.n, 0)).desc(),
                          Tag.name).limit(200).all()
    followed = {f.tag_id for f in FollowTag.query.filter_by(user_id=current_user.id)}
    return render_template("topics.html", rows=rows, followed=followed, q=q)


@bp.route("/topics/<name>")
@login_required
def topic(name):
    tag = Tag.query.filter_by(name=normalize_tag(name)).first_or_404()
    posts = tag.posts.order_by(Post.created_at.desc()).limit(20).all()
    members = tag.users.filter(User.active.is_(True)).order_by(User.name).limit(30).all()
    papers = (Paper.query.join(paper_tags).filter(paper_tags.c.tag_id == tag.id)
              .order_by(Paper.publication_year.desc().nullslast(), Paper.id.desc()).limit(20).all())
    followers = FollowTag.query.filter_by(tag_id=tag.id).count()
    is_following = FollowTag.query.filter_by(user_id=current_user.id, tag_id=tag.id).first() is not None
    log_event(current_user.id, "view", "tag", tag.id)
    return render_template("topic.html", tag=tag, posts=posts, members=members, papers=papers,
                           followers=followers, is_following=is_following)


@bp.route("/topics/<name>/follow", methods=["POST"])
@login_required
def toggle_follow_topic(name):
    tag_name = normalize_tag(name)
    if not tag_name:
        abort(404)
    tag = Tag.query.filter_by(name=tag_name).first()
    if tag is None:  # allow following a brand-new topic typed by the user
        tag = get_or_create_tags([tag_name])[0]
        db.session.flush()
    existing = FollowTag.query.filter_by(user_id=current_user.id, tag_id=tag.id).first()
    if existing:
        db.session.delete(existing)
        db.session.commit()
        log_event(current_user.id, "unfollow", "tag", tag.id)
        flash(f"You unfollowed #{tag.name}.", "info")
    else:
        db.session.add(FollowTag(user_id=current_user.id, tag_id=tag.id))
        db.session.commit()
        log_event(current_user.id, "follow", "tag", tag.id)
        flash(f"You are now following #{tag.name}.", "success")
    return redirect(safe_next(url_for("profiles.topic", name=tag.name)))
