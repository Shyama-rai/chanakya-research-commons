"""Admin area: F7 monitoring (spam flags, spike alerts, activity) and F9 institutional analytics dashboard."""
from functools import wraps
from urllib.parse import urlencode

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required

from constants import DEPARTMENTS
from models import SpamFlag, TrendAlert, User, db
from modules import analytics, spam, trends, warehouse
from modules.catalog import DEPARTMENT_TOPICS
from modules.monitoring import run_monitoring
from routes import safe_next

bp = Blueprint("admin", __name__, url_prefix="/admin")


def admin_required(view):
    @wraps(view)
    @login_required
    def wrapped(*args, **kwargs):
        if not current_user.is_admin:
            abort(403)
        return view(*args, **kwargs)
    return wrapped


@bp.app_context_processor
def inject_admin_counts():
    """Number of open flags, shown next to the Admin link (admins only)."""
    if current_user.is_authenticated and current_user.is_admin:
        try:
            return {"open_flag_count": SpamFlag.query.filter_by(status="open").count()}
        except Exception:  # pragma: no cover - never break page rendering
            return {"open_flag_count": 0}
    return {}


@bp.route("/")
@admin_required
def index():
    return redirect(url_for("admin.analytics_dashboard"))


# ---------------------------------------------------------------------------
# F7 monitoring
# ---------------------------------------------------------------------------
@bp.route("/monitoring")
@admin_required
def monitoring():
    status = request.args.get("status", "open")
    q = SpamFlag.query.join(User, User.id == SpamFlag.user_id)
    if status in ("open", "confirmed", "dismissed"):
        q = q.filter(SpamFlag.status == status)
    # nullslast(): unscored flags at the bottom on every database (PostgreSQL would otherwise put NULLs first)
    flags = q.order_by(SpamFlag.score.desc().nullslast(), SpamFlag.id).all()
    days = request.args.get("days", 14, type=int)
    days = days if days in (14, 60, 200) else 14
    hourly = spam.activity_by_hour(days=days)
    chart = {"labels": hourly["hours"], "xLabel": "Hour", "title": "Actions per hour",
             "series": [{"name": "Actions per hour (all members)", "values": hourly["values"]}]}
    alerts = TrendAlert.query.order_by(TrendAlert.window_start.desc()).all()
    return render_template("admin_monitoring.html", flags=flags, status=status, counts=spam.flag_counts(),
                           chart=chart, alerts=alerts, as_of=trends.reference_time(), days=days)


@bp.route("/monitoring/run", methods=["POST"])
@admin_required
def run_checks():
    result = run_monitoring(log=lambda *_: None)
    flash(f"Checks finished in {result['seconds']}s: {result['flags']} flagged members, "
          f"{result['alerts']} spike alerts.", "success")
    return redirect(url_for("admin.monitoring"))


@bp.route("/flags/<int:flag_id>/<action>", methods=["POST"])
@admin_required
def review(flag_id, action):
    flag = db.session.get(SpamFlag, flag_id) or abort(404)
    if action not in ("confirm", "dismiss", "reopen"):
        abort(400)
    spam.review_flag(flag, action, current_user)
    trends.clear_cache()
    messages = {"confirm": "Flag confirmed: the account is deactivated and its activity left out of trends.",
                "dismiss": "Flag dismissed.", "reopen": "Flag reopened."}
    flash(messages[action], "success")
    return redirect(safe_next(url_for("admin.monitoring")))


# ---------------------------------------------------------------------------
# F9 analytics dashboard
# ---------------------------------------------------------------------------
def _filters():
    return analytics.Filters(dept=request.args.get("dept", ""), topic=request.args.get("topic", ""),
                             member=request.args.get("member", 0, type=int),
                             start=request.args.get("from", ""), end=request.args.get("to", ""),
                             include_flagged=request.args.get("flagged") == "1")


def _link(f, **changes):
    params = {"dept": f.dept, "topic": f.topic, "member": f.member or "", "from": f.start, "to": f.end,
              "flagged": "1" if f.include_flagged else ""}
    params.update(changes)
    return url_for("admin.analytics_dashboard") + "?" + urlencode({k: v for k, v in params.items() if v})


TOPIC_ORDER = [t[0] for d in DEPARTMENTS for t in DEPARTMENT_TOPICS.get(d, [])]


def _heatmap_topics(f, rows):
    depts = [d for d in DEPARTMENTS if any(r["department"] == d for r in rows)]
    depts += sorted({r["department"] for r in rows} - set(depts))
    topics = [t for t in TOPIC_ORDER if any(r["topic"] == t for r in rows)]
    topics += sorted({r["topic"] for r in rows} - set(topics))
    val = {(r["department"], r["topic"]): r["units"] for r in rows}
    return {"rows": depts, "cols": topics, "unit": "activity units",
            "values": [[round(val.get((d, t), 0)) for t in topics] for d in depts],
            "rowHref": [_link(f, dept=d, topic="", member="") for d in depts],
            "cellHref": [[_link(f, dept=d, topic=t, member="") for t in topics] for d in depts]}


def _heatmap_departments(f, rows):
    depts = [d for d in DEPARTMENTS if any(d in (r["src"], r["dst"]) for r in rows)]
    val = {(r["src"], r["dst"]): r["n"] for r in rows}
    short = analytics.DEPT_SHORT
    return {"rows": [short.get(d, d) for d in depts], "cols": depts, "colLabels": [short.get(d, d) for d in depts],
            "unit": "interactions", "values": [[val.get((a, b), 0) for b in depts] for a in depts],
            "rowHref": [_link(f, dept=d, topic="", member="") for d in depts]}


def _paper_bars(rows, unit, note_fn=None):
    return {"unit": unit, "items": [{"label": r["title"], "value": r["n"],
                                     "href": url_for("library.view_paper", paper_id=int(r["paper_key"])),
                                     "note": note_fn(r) if note_fn else ""} for r in rows]}


@bp.route("/analytics")
@admin_required
def analytics_dashboard():
    if not warehouse.is_built():
        warehouse.build_warehouse(log=lambda *_: None)
    f = _filters()
    data = analytics.dashboard(f)
    charts = {
        "reading": data["reading"], "discussion": data["discussion"],
        "saved": _paper_bars(data["saved"], "members who saved it"),
        "discussed": _paper_bars(data["discussed"], "posts + comments",
                                 lambda r: f"{r['posts']} posts, {r['comments']} comments"),
    }
    if "topics_time" in data:
        charts["topics_time"] = data["topics_time"]
    if data["level"] in ("university", "department") and data.get("matrix"):
        charts["matrix"] = _heatmap_topics(f, data["matrix"])
    if data["level"] == "university":
        charts["interactions"] = _heatmap_departments(f, data["interactions"])
        basis = request.args.get("basis", "content")
        charts["basis"] = basis if basis in ("content", "people") else "content"
        charts["dendrogram"] = analytics.topic_dendrogram(basis=charts["basis"])
    if data["level"] == "member" and data.get("detail"):
        charts["member_topics"] = {"unit": "activity units", "items": [
            {"label": r["topic"], "value": r["units"], "href": _link(f, topic=r["topic"], member="")}
            for r in data["detail"]["topics"]]}
    member_name = ""
    if f.member:
        member = db.session.get(User, f.member)
        member_name = member.name if member else f"#{f.member}"
    crumbs = [("University", _link(f, dept="", topic="", member=""))]
    if f.dept:
        crumbs.append((f.dept, _link(f, topic="", member="")))
    if f.topic:
        crumbs.append((f"#{f.topic}", _link(f, member="")))
    if f.member:
        crumbs.append((member_name, None))
    return render_template("admin_analytics.html", f=f, data=data, charts=charts, crumbs=crumbs, link=_link,
                           departments=DEPARTMENTS, meta=warehouse.warehouse_meta())


@bp.route("/analytics/refresh", methods=["POST"])
@admin_required
def refresh_warehouse():
    meta = warehouse.build_warehouse(log=lambda *_: None)
    from modules.search import get_index
    for key in [k for k in get_index().cache if k.startswith("topic_dendrogram")]:
        get_index().cache.pop(key, None)
    flash(f"Warehouse rebuilt: {sum(meta['rows'].values()):,} rows in {meta['seconds']}s.", "success")
    return redirect(safe_next(url_for("admin.analytics_dashboard")))
