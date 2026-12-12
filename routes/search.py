"""F5 unified search page: one box, four panels (external sources, Chanakya library, people, posts)."""
import time

from flask import Blueprint, flash, redirect, render_template, request, session, url_for
from flask_login import current_user, login_required

from modules.activity import log_event
from modules.catalog import topic_slugs
from modules.ingestion import FetchError
from modules.search import SORTS, live_search, unified_search
from modules.utils import clean_text

bp = Blueprint("search", __name__)

MODES = {"hybrid": "Hybrid (recommended)", "keyword": "Keyword (BM25)", "semantic": "Meaning (LSA)"}
SOURCES = ["openalex", "arxiv", "semantic_scholar", "rss", "user", "partner_repository"]
PANELS = ("external", "library", "people", "posts")
LIVE_SEARCH_COOLDOWN = 30  # seconds per member, protects the free API budgets


def read_filters(args):
    filters = {}
    for key in ("year_from", "year_to"):
        value = args.get(key, type=int)
        if value and 1900 <= value <= 2100:
            filters[key] = value
    if args.get("type") in ("paper", "article", "link"):
        filters["item_type"] = args["type"]
    if args.get("source") in SOURCES:
        filters["source"] = args["source"]
    if args.get("topic") in topic_slugs():
        filters["topic"] = args["topic"]
    return filters


@bp.route("/search")
@login_required
def search():
    q = clean_text(request.args.get("q"), 200)
    mode = request.args.get("mode", "hybrid")
    mode = mode if mode in MODES else "hybrid"
    sort = request.args.get("sort", "relevance")
    sort = sort if sort in SORTS else "relevance"
    panel = request.args.get("panel")
    panel = panel if panel in PANELS else None
    filters = read_filters(request.args)

    results, elapsed = None, None
    if q:
        start = time.perf_counter()
        results = unified_search(q, mode=mode, filters=filters, per_panel=40 if panel else 6, sort=sort)
        elapsed = (time.perf_counter() - start) * 1000
        if not panel and not request.args.get("page"):
            log_event(current_user.id, "search", query_text=q, extra={"mode": mode, "filters": filters})
    return render_template("search.html", q=q, mode=mode, modes=MODES, sort=sort, sorts=SORTS, panel=panel,
                           filters=filters, results=results, elapsed=elapsed, topics=topic_slugs(), sources=SOURCES)


@bp.route("/search/live", methods=["POST"])
@login_required
def search_live():
    q = clean_text(request.form.get("q"), 200)
    if not q:
        return redirect(url_for("search.search"))
    last = session.get("last_live_search", 0)
    if time.time() - last < LIVE_SEARCH_COOLDOWN:
        flash(f"Please wait {LIVE_SEARCH_COOLDOWN} seconds between live searches (free APIs have limits).", "info")
        return redirect(url_for("search.search", q=q))
    session["last_live_search"] = time.time()
    try:
        stats = live_search(q)
    except FetchError as exc:
        flash(f"Live search failed: {exc}", "error")
        return redirect(url_for("search.search", q=q))
    errors = [s.split("_")[0] for s in stats if s.endswith("_error")]
    msg = (f"Live search: {stats.get('openalex_fetched', 0)} results from OpenAlex, "
           f"{stats.get('arxiv_fetched', 0)} from arXiv, {stats.get('new', 0)} new to Chanakya.")
    if errors:
        msg += " Unavailable right now: " + ", ".join(errors) + "."
    flash(msg, "success" if not errors else "info")
    return redirect(url_for("search.search", q=q))
