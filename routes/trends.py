"""F7 Trends page for every member: trending topics, spike alerts, trending searches, topic timelines."""
from datetime import timedelta

from flask import Blueprint, abort, render_template, request
from flask_login import login_required

from models import Post, Tag, TrendAlert, post_tags
from modules import trends

bp = Blueprint("trends", __name__)
WINDOWS = (7, 14, 30)


@bp.route("/trends")
@login_required
def overview():
    window = request.args.get("window", 7, type=int)
    window = window if window in WINDOWS else 7
    data = trends.trending_overview(window)
    top = data["trending"][:5] or data["active"][:5]
    chart = {"labels": data.get("weeks", []), "xLabel": "Week ending",
             "series": [{"name": r["topic"], "values": r["weekly"]} for r in top]}
    active_bars = {"unit": f"Activity units, last {window} days",
                   "items": [{"label": r["topic"], "value": r["recent"], "note": f"{r['members']} members active",
                              "href": f"/trends/topic/{r['topic']}"} for r in data["active"]]}
    return render_template("trends.html", data=data, window=window, windows=WINDOWS, chart=chart,
                           active_bars=active_bars, searches=trends.trending_searches(window),
                           alerts=trends.recent_alerts(days=14),
                           history=TrendAlert.query.order_by(TrendAlert.window_start.desc()).limit(20).all())


@bp.route("/trends/topic/<name>")
@login_required
def topic(name):
    tag = Tag.query.filter_by(name=name).first()
    if tag is None:
        abort(404)
    timeline = trends.topic_timeline(name, days=180)
    alerts = TrendAlert.query.filter_by(topic=name).order_by(TrendAlert.window_start).all()
    bands = [{"from": a.window_start.date().isoformat(), "to": a.window_end.date().isoformat(),
              "label": f"Spike alert: {a.count} units vs usual {a.baseline:.0f} (score {a.score:.1f})"} for a in alerts]
    chart = {"labels": timeline["dates"], "series": [{"name": f"#{name} activity", "values": timeline["values"]}],
             "bands": bands, "title": f"Daily activity for {name}"}
    since = trends.reference_time() - timedelta(days=30)
    posts = (Post.query.join(post_tags, post_tags.c.post_id == Post.id).filter(post_tags.c.tag_id == tag.id)
             .filter(Post.created_at >= since).filter(Post.user_id.notin_(trends.excluded_user_ids() or {0}))
             .order_by(Post.upvote_count.desc()).limit(8).all())
    return render_template("trend_topic.html", name=name, chart=chart, alerts=alerts, posts=posts)
