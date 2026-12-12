"""
F3: the library.

* Personal library: a member saves papers/articles/links, adds private notes,
  and organises them into collections.
* University-wide Chanakya library: every saved item automatically appears
  here, with a count of how many members saved it.
"""
from flask import Blueprint, abort, current_app, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from sqlalchemy import func

from models import (Collection, CollectionItem, Paper, PaperSource, PostAttachment, SavedPaper, Tag,
                    db, paper_tags)
from modules.activity import log_event
from modules.metadata import LookupError_, resolve_identifier
from modules.recommendations import also_saved_for
from modules.utils import clean_text, normalize_tag
from routes import safe_next

bp = Blueprint("library", __name__)

MAX_NOTE = 5000


def canonical_expr():
    """A saved duplicate record counts towards its canonical paper (F5 deduplication)."""
    return func.coalesce(Paper.canonical_id, Paper.id)


def save_count_subquery():
    """Members who saved each canonical paper (saves of merged duplicates included, each member once)."""
    canon = canonical_expr()
    return (db.session.query(canon.label("paper_id"), func.count(func.distinct(SavedPaper.user_id)).label("save_count"))
            .join(Paper, Paper.id == SavedPaper.paper_id).group_by(canon).subquery())


def my_saved_ids(user):
    """Ids of papers the user saved, plus the canonical ids of those papers."""
    ids = set()
    for pid, cid in db.session.query(SavedPaper.paper_id, Paper.canonical_id).join(
            Paper, Paper.id == SavedPaper.paper_id).filter(SavedPaper.user_id == user.id):
        ids.add(pid)
        if cid:
            ids.add(cid)
    return ids


def save_for_user(paper, user, note=None, collection=None):
    """Save `paper` for `user` (idempotent). Returns (saved_paper, created_bool)."""
    saved = SavedPaper.query.filter_by(user_id=user.id, paper_id=paper.id).first()
    created = saved is None
    if created:
        saved = SavedPaper(user_id=user.id, paper_id=paper.id, note=note or None)
        db.session.add(saved)
        db.session.flush()
    elif note:
        saved.note = note
    if collection is not None and not CollectionItem.query.filter_by(
            collection_id=collection.id, saved_paper_id=saved.id).first():
        db.session.add(CollectionItem(collection_id=collection.id, saved_paper_id=saved.id))
    db.session.commit()
    if created:
        log_event(user.id, "save", "paper", paper.id)
    return saved, created


def own_collection_or_404(collection_id):
    collection = db.session.get(Collection, collection_id)
    if collection is None or collection.user_id != current_user.id:
        abort(404)  # 404 (not 403) so others cannot even tell the collection exists
    return collection


# ---------------------------------------------------------------------------
# University-wide library
# ---------------------------------------------------------------------------
@bp.route("/library")
@login_required
def university_library():
    q = clean_text(request.args.get("q"), 200)
    tag = normalize_tag(request.args.get("tag"))
    item_type = request.args.get("type", "")
    sort = request.args.get("sort", "popular")
    page = request.args.get("page", 1, type=int)

    counts = save_count_subquery()
    query = db.session.query(Paper, counts.c.save_count).join(counts, counts.c.paper_id == Paper.id)
    if q:
        like = f"%{q}%"
        query = query.filter((Paper.title.ilike(like)) | (Paper.authors.ilike(like)) | (Paper.abstract.ilike(like)))
    if tag:
        query = query.join(paper_tags, paper_tags.c.paper_id == Paper.id).join(Tag).filter(Tag.name == tag)
    if item_type in ("paper", "article", "link"):
        query = query.filter(Paper.item_type == item_type)
    if sort == "recent":
        canon = canonical_expr()
        latest = (db.session.query(canon.label("paper_id"), func.max(SavedPaper.saved_at).label("last"))
                  .join(Paper, Paper.id == SavedPaper.paper_id).group_by(canon).subquery())
        query = query.join(latest, latest.c.paper_id == Paper.id).order_by(latest.c.last.desc())
    else:
        query = query.order_by(counts.c.save_count.desc(), Paper.title)

    pagination = query.paginate(page=page, per_page=20, error_out=False)
    mine = my_saved_ids(current_user)
    total_items = db.session.query(func.count(counts.c.paper_id)).scalar()
    return render_template("library.html", pagination=pagination, q=q, tag=tag, item_type=item_type,
                           sort=sort, mine=mine, total_items=total_items)


@bp.route("/papers")
@login_required
def browse_papers():
    """All papers known to the platform (ingested + added). Unified search (F5) will extend this."""
    q = clean_text(request.args.get("q"), 200)
    page = request.args.get("page", 1, type=int)
    counts = save_count_subquery()
    query = (db.session.query(Paper, func.coalesce(counts.c.save_count, 0))
             .outerjoin(counts, counts.c.paper_id == Paper.id)
             .filter(Paper.canonical_id.is_(None)))
    if q:
        like = f"%{q}%"
        query = query.filter((Paper.title.ilike(like)) | (Paper.authors.ilike(like)) | (Paper.abstract.ilike(like)))
    pagination = query.order_by(Paper.publication_year.desc().nullslast(), Paper.id.desc()).paginate(
        page=page, per_page=20, error_out=False)
    mine = my_saved_ids(current_user)
    return render_template("papers.html", pagination=pagination, q=q, mine=mine)


@bp.route("/papers/<int:paper_id>")
@login_required
def view_paper(paper_id):
    paper = db.session.get(Paper, paper_id) or abort(404)
    if paper.canonical_id:  # duplicates redirect to their master record
        return redirect(url_for("library.view_paper", paper_id=paper.canonical_id))

    # This paper plus any near-duplicate records merged into it (F5).
    cluster = [paper.id] + [pid for (pid,) in db.session.query(Paper.id).filter(Paper.canonical_id == paper.id)]
    save_count = (db.session.query(func.count(func.distinct(SavedPaper.user_id)))
                  .filter(SavedPaper.paper_id.in_(cluster)).scalar())
    my_save = (SavedPaper.query.filter(SavedPaper.user_id == current_user.id, SavedPaper.paper_id.in_(cluster))
               .order_by(SavedPaper.paper_id != paper.id).first())
    sources = sorted({s for (s,) in db.session.query(PaperSource.source).filter(PaperSource.paper_id.in_(cluster))})
    my_collections = Collection.query.filter_by(user_id=current_user.id).order_by(Collection.name).all()
    in_collections = set()
    if my_save:
        in_collections = {ci.collection_id for ci in CollectionItem.query.filter_by(saved_paper_id=my_save.id)}
    # newest 10 discussions (before: an arbitrary 10, since LIMIT without ORDER BY is unspecified)
    discussed_in = [a.post for a in PostAttachment.query.filter(PostAttachment.paper_id.in_(cluster))
                    .order_by(PostAttachment.id.desc()).limit(10)]
    log_event(current_user.id, "view", "paper", paper.id)
    try:
        related = also_saved_for(paper.id)
    except Exception:  # recommendations must never break the paper page
        current_app.logger.exception("also-saved recommendations failed")
        related = []
    return render_template("paper_detail.html", paper=paper, save_count=save_count, my_save=my_save,
                           my_collections=my_collections, in_collections=in_collections, sources=sources,
                           duplicates=len(cluster) - 1, discussed_in=discussed_in, also_saved=related)


# ---------------------------------------------------------------------------
# Saving and removing
# ---------------------------------------------------------------------------
@bp.route("/papers/<int:paper_id>/save", methods=["POST"])
@login_required
def save_paper(paper_id):
    paper = db.session.get(Paper, paper_id) or abort(404)
    collection = None
    collection_id = request.form.get("collection_id", type=int)
    if collection_id:
        collection = own_collection_or_404(collection_id)
    _, created = save_for_user(paper, current_user, collection=collection)
    if collection is not None:
        flash(f"Saved to your library and added to \"{collection.name}\".", "success")
    else:
        flash("Saved to your library." if created else "Already in your library.", "success" if created else "info")
    return redirect(safe_next(url_for("library.view_paper", paper_id=paper.id)))


@bp.route("/papers/<int:paper_id>/unsave", methods=["POST"])
@login_required
def unsave_paper(paper_id):
    saved = SavedPaper.query.filter_by(user_id=current_user.id, paper_id=paper_id).first()
    if saved:
        CollectionItem.query.filter_by(saved_paper_id=saved.id).delete(synchronize_session=False)
        db.session.delete(saved)
        db.session.commit()
        log_event(current_user.id, "unsave", "paper", paper_id)
        flash("Removed from your library.", "info")
    return redirect(safe_next(url_for("library.my_library")))


@bp.route("/library/add", methods=["GET", "POST"])
@login_required
def add_item():
    """Add to the library by DOI, arXiv ID or URL. Metadata is fetched automatically."""
    collections = Collection.query.filter_by(user_id=current_user.id).order_by(Collection.name).all()
    if request.method == "POST":
        identifier = clean_text(request.form.get("identifier"), 1000)
        manual_title = clean_text(request.form.get("title"), 300) or None
        note = clean_text(request.form.get("note"), MAX_NOTE) or None
        collection_id = request.form.get("collection_id", type=int)
        collection = own_collection_or_404(collection_id) if collection_id else None
        try:
            paper = resolve_identifier(identifier, added_by_id=current_user.id, manual_title=manual_title)
            db.session.commit()
        except LookupError_ as exc:
            db.session.rollback()
            flash(str(exc), "error")
            return render_template("library_add.html", collections=collections, form=request.form), 400
        _, created = save_for_user(paper, current_user, note=note, collection=collection)
        flash(f"\"{paper.title}\" was {'added to' if created else 'already in'} your library.",
              "success" if created else "info")
        return redirect(url_for("library.view_paper", paper_id=paper.id))
    return render_template("library_add.html", collections=collections, form={})


@bp.route("/saved/<int:saved_id>/note", methods=["POST"])
@login_required
def update_note(saved_id):
    saved = db.session.get(SavedPaper, saved_id)
    if saved is None or saved.user_id != current_user.id:
        abort(404)
    saved.note = clean_text(request.form.get("note"), MAX_NOTE) or None
    db.session.commit()
    flash("Private note saved.", "success")
    return redirect(safe_next(url_for("library.view_paper", paper_id=saved.paper_id)))


# ---------------------------------------------------------------------------
# Personal library and collections
# ---------------------------------------------------------------------------
@bp.route("/my-library")
@login_required
def my_library():
    collection_id = request.args.get("collection", type=int)
    active = own_collection_or_404(collection_id) if collection_id else None
    query = SavedPaper.query.filter_by(user_id=current_user.id)
    if active:
        query = query.join(CollectionItem, CollectionItem.saved_paper_id == SavedPaper.id).filter(
            CollectionItem.collection_id == active.id)
    saved = query.order_by(SavedPaper.saved_at.desc()).all()
    collections = Collection.query.filter_by(user_id=current_user.id).order_by(Collection.name).all()
    return render_template("my_library.html", saved=saved, collections=collections, active=active)


@bp.route("/collections/new", methods=["POST"])
@login_required
def new_collection():
    name = clean_text(request.form.get("name"), 100)
    if len(name) < 1:
        flash("Collection name cannot be empty.", "error")
    elif Collection.query.filter_by(user_id=current_user.id, name=name).first():
        flash("You already have a collection with that name.", "error")
    else:
        c = Collection(user_id=current_user.id, name=name,
                       description=clean_text(request.form.get("description"), 1000) or None)
        db.session.add(c)
        db.session.commit()
        flash(f"Collection \"{name}\" created.", "success")
        return redirect(url_for("library.my_library", collection=c.id))
    return redirect(url_for("library.my_library"))


@bp.route("/collections/<int:collection_id>/add", methods=["POST"])
@login_required
def add_to_collection(collection_id):
    collection = own_collection_or_404(collection_id)
    paper_id = request.form.get("paper_id", type=int)
    paper = db.session.get(Paper, paper_id) if paper_id else None
    if paper is None:
        abort(404)
    save_for_user(paper, current_user, collection=collection)
    flash(f"Added to \"{collection.name}\".", "success")
    return redirect(safe_next(url_for("library.view_paper", paper_id=paper.id)))


@bp.route("/collections/<int:collection_id>/remove/<int:paper_id>", methods=["POST"])
@login_required
def remove_from_collection(collection_id, paper_id):
    collection = own_collection_or_404(collection_id)
    saved = SavedPaper.query.filter_by(user_id=current_user.id, paper_id=paper_id).first()
    if saved:
        CollectionItem.query.filter_by(collection_id=collection.id, saved_paper_id=saved.id).delete(
            synchronize_session=False)
        db.session.commit()
        flash(f"Removed from \"{collection.name}\" (still in your library).", "info")
    return redirect(safe_next(url_for("library.my_library", collection=collection.id)))


@bp.route("/collections/<int:collection_id>/delete", methods=["POST"])
@login_required
def delete_collection(collection_id):
    collection = own_collection_or_404(collection_id)
    db.session.delete(collection)
    db.session.commit()
    flash("Collection deleted. The saved items are still in your library.", "info")
    return redirect(url_for("library.my_library"))
