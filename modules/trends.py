"""
F7 Trends and monitoring: trending topics, spike alerts and trending searches.

Plain-language overview
-----------------------
Every action on the platform (view, save, search, post, comment, upvote, topic follow) is stored in
`activity_event`. To talk about *topics* we first attribute each event to the topics it is about:

    view/save of a paper      -> the paper's topic tags
    post / comment / upvote   -> the discussion's tags
    follow/view of a topic    -> that topic
    search                    -> topics named in the query (keyword match), otherwise the topic whose
                                 papers are closest in meaning (LSA nearest centroid)

That gives one time series per topic: "activity units per day". Two protections make the series
honest:
  * one member can add at most CAP_PER_USER_DAY units to a topic per day, so a single bot or
    over-eager member cannot fake a trend (the scraper bot made 1,500 views in two hours);
  * members with an open or confirmed spam flag are left out.

Trending (sliding window): compare the last W days with the average of the four windows before
it. score = (recent - baseline) / sqrt(baseline + 1)  - a Poisson-style z-score: growth counts more
when it is large relative to normal noise.

Spike alerts (anomaly detection): for every topic and day compare that day's activity with the
previous 28 days using a *robust* z-score (median and MAD instead of mean and standard deviation,
so earlier bursts or holidays do not distort the baseline). Days with z >= threshold and enough
volume become alert days; consecutive alert days are merged into one alert.

Trending searches (stream mining): the search stream is processed once, in time order, with two
small fixed-size summaries instead of a full table of counts:
  * Count-Min Sketch - estimates how often any query occurred (never under-counts);
  * Space-Saving    - keeps only the k most frequent queries ("heavy hitters").
Memory stays constant however many searches arrive, which is what real stream mining needs.
"""
import math
import re
import time
from collections import defaultdict
from datetime import datetime, timedelta

import numpy as np
import pandas as pd
from flask import current_app

from models import ActivityEvent, Comment, Paper, Post, SpamFlag, Tag, TrendAlert, db, paper_tags, post_tags, utcnow
from modules.catalog import TOPIC_KEYWORDS, topic_query
from modules.textutil import ascii_fold, stable_hash

TREND_EVENTS = ("view", "save", "search", "post", "comment", "upvote", "follow")
CAP_PER_USER_DAY = 3           # max activity units one member adds to one topic per day
BASELINE_DAYS = 28             # history used as "normal" for spike detection
SPIKE_THRESHOLD = 10.0         # robust z-score needed to raise an alert (chosen on May-July, see eval)
SPIKE_MIN_COUNT = 20           # ... and at least this much activity in the smoothing window
SPIKE_SMOOTH_DAYS = 3          # judge each day on the last 3 days of activity
QUERY_TOPIC_MIN_SIM = 0.35     # LSA similarity needed to attribute a search to a topic
CACHE_SECONDS = 60


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _tokens(text):
    """Lower-case word tokens with a tiny plural stemmer ('payments' -> 'payment')."""
    words = re.findall(r"[a-z0-9]+", ascii_fold(text or "").lower())
    return [w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith("ss") else w for w in words]


def reference_time():
    """'Now' for trend windows: the latest recorded activity (or the clock if that is later than now).

    Using the latest event keeps the page meaningful when the data stops (e.g. a demo database built a
    few days ago) and is identical to 'now' on a live platform."""
    latest = db.session.query(db.func.max(ActivityEvent.created_at)).scalar()
    now = utcnow()
    return min(latest, now) if latest else now


def excluded_user_ids():
    """Members whose activity must not drive trends: open or confirmed spam flags."""
    return {uid for (uid,) in db.session.query(SpamFlag.user_id).filter(SpamFlag.status.in_(("open", "confirmed")))}


_CACHE = {}


def _cached(key, builder):
    """Tiny time-based cache: trends change with every click, so we recompute at most once a minute."""
    full_key = (current_app.config["SQLALCHEMY_DATABASE_URI"],) + tuple(key)
    hit = _CACHE.get(full_key)
    if hit and time.time() - hit[0] < CACHE_SECONDS:
        return hit[1]
    value = builder()
    _CACHE[full_key] = (time.time(), value)
    return value


def clear_cache():
    _CACHE.clear()


# ---------------------------------------------------------------------------
# 1. Attributing search queries to topics
# ---------------------------------------------------------------------------
class QueryTopicClassifier:
    """Search text -> list of topics.

    Step 1, keywords: a topic matches when all words of one of its phrases occur in the query
    ('UPI digital payments' -> fintech, 'crispr' -> crispr).
    Step 2, meaning: otherwise the query's LSA vector is compared with each topic's centroid (the average
    vector of its papers); the closest topic is used if it is similar enough."""

    def __init__(self, tag_names, idx=None, min_sim=QUERY_TOPIC_MIN_SIM):
        self.phrases = []
        for name in tag_names:
            phrases = {name.replace("-", " ")}
            if name in TOPIC_KEYWORDS:
                phrases |= set(TOPIC_KEYWORDS[name]) | {topic_query(name)}
            for ph in phrases:
                toks = frozenset(_tokens(ph))
                if toks:
                    self.phrases.append((toks, name))
        self.idx, self.min_sim = idx, min_sim
        self.centroid_topics, self.centroids = [], None
        if idx is not None and len(idx.paper_ids) and idx.vectorizer is not None:
            self._build_centroids(tag_names)

    def _build_centroids(self, tag_names):
        wanted = set(tag_names) & set(TOPIC_KEYWORDS)  # catalog topics have enough papers for a centroid
        rows = defaultdict(list)
        # ORDER BY: these lists are averaged into centroids; a fixed order gives identical sums on every database
        for pid, name in (db.session.query(paper_tags.c.paper_id, Tag.name).join(Tag, Tag.id == paper_tags.c.tag_id)
                          .order_by(paper_tags.c.paper_id, paper_tags.c.tag_id)):
            r = self.idx.paper_row.get(pid)
            if name in wanted and r is not None:
                rows[name].append(r)
        names = sorted(n for n in rows if len(rows[n]) >= 3)
        if names:
            cents = np.vstack([self.idx.paper_vecs[rows[n]].mean(axis=0) for n in names])
            norms = np.linalg.norm(cents, axis=1, keepdims=True)
            self.centroids = cents / np.where(norms == 0, 1, norms)
            self.centroid_topics = names

    def classify_many(self, queries):
        out, pending = [], []
        for i, q in enumerate(queries):
            toks = set(_tokens(q))
            found = sorted({name for ph, name in self.phrases if ph <= toks})
            out.append(found)
            if not found and toks:
                pending.append(i)
        if pending and self.centroids is not None:
            vecs = self.idx.embed([queries[i] for i in pending])
            sims = vecs @ self.centroids.T
            for row, i in enumerate(pending):
                j = int(np.argmax(sims[row]))
                if sims[row, j] >= self.min_sim:
                    out[i] = [self.centroid_topics[j]]
        return out


# ---------------------------------------------------------------------------
# 2. Topic activity table: one row per (event, topic)
# ---------------------------------------------------------------------------
def build_topic_activity(exclude_users=None, use_index=True):
    """DataFrame [event_id, user_id, event_type, created_at, day, topic] for all trend-relevant events."""
    engine = db.engine
    ev = pd.read_sql_query(
        "SELECT id AS event_id, user_id, event_type, target_type, target_id, query_text, created_at "
        "FROM activity_event WHERE event_type IN (%s) ORDER BY id" % ",".join(f"'{e}'" for e in TREND_EVENTS), engine,
        parse_dates=["created_at"])
    cols = ["event_id", "user_id", "event_type", "created_at", "day", "topic"]
    if ev.empty:
        return pd.DataFrame(columns=cols)
    if exclude_users:
        ev = ev[~ev["user_id"].isin(list(exclude_users))]
    # follow events about people are not about a topic
    ev = ev[~((ev["event_type"] == "follow") & (ev["target_type"] != "tag"))]

    tag_name = dict(db.session.query(Tag.id, Tag.name))
    paper_topics = defaultdict(list)
    # ORDER BY (here and for posts): each item's topic list, and so the topic-activity rows, in a fixed order
    for pid, tid in db.session.query(paper_tags.c.paper_id, paper_tags.c.tag_id).order_by(paper_tags.c.paper_id,
                                                                                         paper_tags.c.tag_id):
        paper_topics[pid].append(tag_name[tid])
    for pid, cid in db.session.query(Paper.id, Paper.canonical_id).filter(Paper.canonical_id.isnot(None)):
        if not paper_topics.get(pid):   # a merged duplicate inherits its canonical paper's topics
            paper_topics[pid] = paper_topics.get(cid, [])
    post_topics = defaultdict(list)
    for pid, tid in db.session.query(post_tags.c.post_id, post_tags.c.tag_id).order_by(post_tags.c.post_id,
                                                                                      post_tags.c.tag_id):
        post_topics[pid].append(tag_name[tid])
    comment_post = dict(db.session.query(Comment.id, Comment.post_id))

    def topics_for(tt, tid):
        if tt == "paper":
            return paper_topics.get(tid, [])
        if tt == "post":
            return post_topics.get(tid, [])
        if tt == "comment":
            return post_topics.get(comment_post.get(tid), [])
        if tt == "tag":
            return [tag_name[tid]] if tid in tag_name else []
        return []

    topics = [topics_for(tt, (int(tid) if tid == tid and tid is not None else None))
              for tt, tid in zip(ev["target_type"], ev["target_id"])]
    is_search = (ev["event_type"] == "search").to_numpy()
    if is_search.any():
        idx = None
        if use_index:
            try:
                from modules.search import get_index
                idx = get_index()
            except Exception:  # pragma: no cover - search index unavailable; keyword matching only
                idx = None
        clf = QueryTopicClassifier(sorted(set(tag_name.values())), idx)
        positions = np.flatnonzero(is_search)
        labels = clf.classify_many([ev["query_text"].iat[i] or "" for i in positions])
        for p, lab in zip(positions, labels):
            topics[p] = lab
    ev = ev.assign(topic=topics).explode("topic").dropna(subset=["topic"])
    ev["day"] = ev["created_at"].dt.normalize()
    return ev[cols].reset_index(drop=True)


def daily_series(activity, start=None, end=None, cap=CAP_PER_USER_DAY):
    """Topic x day matrix of capped activity units (every day present, missing days = 0)."""
    if activity.empty:
        return pd.DataFrame()
    per_user = activity.groupby(["topic", "day", "user_id"], dropna=False).size()
    if cap:
        per_user = per_user.clip(upper=cap)
    table = per_user.groupby(level=["topic", "day"]).sum().unstack("day", fill_value=0)
    start = pd.Timestamp(start).normalize() if start is not None else table.columns.min()
    end = pd.Timestamp(end).normalize() if end is not None else table.columns.max()
    return table.reindex(columns=pd.date_range(start, end, freq="D"), fill_value=0).astype(float)


def activity_frame():
    """Cached topic activity (spam-flagged members excluded) for the app pages."""
    return _cached(("activity",), lambda: build_topic_activity(excluded_user_ids()))


# ---------------------------------------------------------------------------
# 3. Trending topics over a sliding window
# ---------------------------------------------------------------------------
def trending_topics(window_days=7, as_of=None, k=10, history_weeks=12, activity=None):
    """Topics ranked by how much more active they are now than in the previous four windows."""
    activity = activity_frame() if activity is None else activity
    as_of = pd.Timestamp(as_of or reference_time()).normalize()
    first = as_of - pd.Timedelta(days=max(5 * window_days, 7 * history_weeks) - 1)
    daily = daily_series(activity, first, as_of)
    if daily.empty:
        return {"as_of": as_of.date(), "window_days": window_days, "trending": [], "active": []}
    recent_cols = daily.columns[-window_days:]
    prev_cols = daily.columns[-5 * window_days:-window_days]
    recent = daily[recent_cols].sum(axis=1)
    baseline = daily[prev_cols].sum(axis=1) / 4.0
    score = (recent - baseline) / np.sqrt(baseline + 1.0)
    win = activity[(activity["day"] > as_of - pd.Timedelta(days=window_days)) & (activity["day"] <= as_of)]
    members = win.groupby("topic")["user_id"].nunique()
    weekly = daily.T.resample("W-SUN").sum().T.iloc[:, -history_weeks:]
    rows = []
    for topic in daily.index:
        rows.append({"topic": topic, "recent": int(recent[topic]), "baseline": round(float(baseline[topic]), 1),
                     "growth": (round(100 * (recent[topic] - baseline[topic]) / baseline[topic])
                                if baseline[topic] > 0 else None),
                     "score": round(float(score[topic]), 2), "members": int(members.get(topic, 0)),
                     "weekly": [int(v) for v in weekly.loc[topic].tolist()]})
    trending = sorted([r for r in rows if r["recent"] >= 5 and r["score"] > 1.0],
                      key=lambda r: (-r["score"], r["topic"]))[:k]
    active = sorted(rows, key=lambda r: (-r["recent"], r["topic"]))[:k]
    return {"as_of": as_of.date(), "window_days": window_days, "trending": trending, "active": active,
            "weeks": [d.date().isoformat() for d in weekly.columns]}


# ---------------------------------------------------------------------------
# 4. Spike detection
# ---------------------------------------------------------------------------
def spike_scores(series, method="robust", baseline_days=BASELINE_DAYS):
    """Per-day anomaly score of one topic's daily series, using only the days BEFORE each day."""
    x = pd.Series(series, dtype=float)
    hist = x.shift(1).rolling(baseline_days, min_periods=baseline_days // 2)
    if method == "robust":
        med = hist.median()
        mad = x.shift(1).rolling(baseline_days, min_periods=baseline_days // 2).apply(
            lambda w: np.median(np.abs(w - np.median(w))), raw=True) * 1.4826
        scale = np.maximum(np.maximum(mad, np.sqrt(med.clip(lower=0))), 1.0)
        return (x - med) / scale, med
    if method == "zscore":
        mu, sd = hist.mean(), hist.std()
        return (x - mu) / np.maximum(sd, 1.0), mu
    if method == "ewma":
        mu = x.shift(1).ewm(span=baseline_days, adjust=False).mean()
        var = ((x - mu) ** 2).shift(1).ewm(span=baseline_days, adjust=False).mean()
        return (x - mu) / np.maximum(np.sqrt(var), 1.0), mu
    if method == "static":  # baseline: compare with the topic's overall average (uses the future, too)
        mu = pd.Series(x.mean(), index=x.index)
        return x / max(x.mean(), 1e-9), mu
    raise ValueError(method)


def detect_spikes(daily, method="robust", threshold=SPIKE_THRESHOLD, min_count=SPIKE_MIN_COUNT,
                  baseline_days=BASELINE_DAYS, smooth_days=SPIKE_SMOOTH_DAYS, max_gap_days=1):
    """Return alert episodes [{topic, start, end, peak_day, count, baseline, score}] from a topic x day table.

    Each day is judged on the activity of the last `smooth_days` days (a short sliding window), which
    evens out single noisy days; the baseline is the `baseline_days` before that."""
    alerts = []
    for topic in daily.index:
        raw = daily.loc[topic]
        x = raw.rolling(smooth_days, min_periods=1).sum() if smooth_days > 1 else raw
        z, base = spike_scores(x.to_numpy(), method, baseline_days)
        z.index = base.index = x.index
        hot = x.index[(z >= threshold) & (x >= min_count)]
        episode = []
        for day in list(hot) + [None]:
            if episode and (day is None or (day - episode[-1]).days > max_gap_days + 1):
                days = episode
                peak = max(days, key=lambda d: z[d])
                alerts.append({"topic": topic, "start": days[0].to_pydatetime(), "end": days[-1].to_pydatetime(),
                               "peak_day": peak.to_pydatetime(), "days": len(days),
                               "count": int(raw[days[0] - pd.Timedelta(days=smooth_days - 1):days[-1]].sum()),
                               # usual activity for the same span of days (median per smoothing window, scaled)
                               "baseline": round(float(base[days[0]]) / smooth_days
                                                 * ((days[-1] - days[0]).days + smooth_days), 2),
                               "score": round(float(z[peak]), 2)})
                episode = []
            if day is not None:
                episode.append(day)
    return sorted(alerts, key=lambda a: (a["start"], a["topic"]))


def run_spike_detection(log=print):
    """Recompute all spike alerts from the full history and store them in trend_alert."""
    activity = build_topic_activity(excluded_user_ids())
    daily = daily_series(activity)
    alerts = detect_spikes(daily) if not daily.empty else []
    TrendAlert.query.delete()
    for a in alerts:
        db.session.add(TrendAlert(topic=a["topic"], window_start=a["start"],
                                  window_end=a["end"] + timedelta(hours=23, minutes=59),
                                  count=a["count"], baseline=a["baseline"], score=a["score"]))
    db.session.commit()
    clear_cache()
    log(f"  spike alerts: {len(alerts)} " + ", ".join(f"{a['topic']} {a['start']:%d %b}" for a in alerts))
    return alerts


def recent_alerts(days=14, topics=None):
    """Alerts that ended within the last `days` days (the 'active' ones members are told about)."""
    since = reference_time() - timedelta(days=days)
    q = TrendAlert.query.filter(TrendAlert.window_end >= since)
    if topics is not None:
        q = q.filter(TrendAlert.topic.in_(list(topics)))
    # nullslast(): same order on SQLite and PostgreSQL (PostgreSQL puts NULLs first in DESC order by default)
    return q.order_by(TrendAlert.score.desc().nullslast(), TrendAlert.id).all()


def topic_timeline(topic, days=180, activity=None):
    """Daily activity of one topic plus its stored alerts, for charts."""
    activity = activity_frame() if activity is None else activity
    as_of = pd.Timestamp(reference_time()).normalize()
    daily = daily_series(activity[activity["topic"] == topic], as_of - pd.Timedelta(days=days - 1), as_of)
    values = daily.loc[topic].astype(int).tolist() if topic in daily.index else [0] * days
    dates = pd.date_range(as_of - pd.Timedelta(days=days - 1), as_of, freq="D")
    return {"dates": [d.date().isoformat() for d in dates], "values": values}


# ---------------------------------------------------------------------------
# 5. Stream mining: Count-Min Sketch + Space-Saving for trending searches
# ---------------------------------------------------------------------------
class CountMinSketch:
    """Approximate counts in fixed memory: depth rows x width counters.

    add(x): in every row, increment the counter that x hashes to.
    estimate(x): the smallest of x's counters. Collisions only ever ADD, so the estimate is never too
    low, and with probability 1 - e^-depth it is at most (e / width) x total too high."""

    def __init__(self, width=272, depth=5):
        self.width, self.depth = width, depth
        self.table = np.zeros((depth, width), dtype=np.int64)
        self.total = 0

    def _cols(self, item):
        return [stable_hash(f"{row}:{item}") % self.width for row in range(self.depth)]

    def add(self, item, count=1):
        for row, col in enumerate(self._cols(item)):
            self.table[row, col] += count
        self.total += count

    def estimate(self, item):
        return int(min(self.table[row, col] for row, col in enumerate(self._cols(item))))

    @property
    def memory_counters(self):
        return self.width * self.depth


class SpaceSaving:
    """Top-k frequent items with k counters (Metwally et al., 2005).

    If the item is tracked, increment it. Otherwise replace the smallest counter: the newcomer inherits
    that count (+1) and remembers it as its possible over-count ('error'). Any item that really occurs
    more than total/k times is guaranteed to be in the summary."""

    def __init__(self, k=50):
        self.k = k
        self.counts, self.errors = {}, {}

    def add(self, item):
        if item in self.counts:
            self.counts[item] += 1
        elif len(self.counts) < self.k:
            self.counts[item], self.errors[item] = 1, 0
        else:
            victim = min(self.counts, key=lambda i: (self.counts[i], i))
            floor = self.counts.pop(victim)
            self.errors.pop(victim)
            self.counts[item], self.errors[item] = floor + 1, floor

    def top(self, n=10):
        return sorted(self.counts.items(), key=lambda kv: (-kv[1], kv[0]))[:n]


def normalize_query(q):
    return " ".join(_tokens(q))


def search_stream(since=None, until=None, exclude_users=None):
    q = db.session.query(ActivityEvent.query_text, ActivityEvent.user_id).filter(ActivityEvent.event_type == "search")
    if since is not None:
        q = q.filter(ActivityEvent.created_at > since)
    if until is not None:
        q = q.filter(ActivityEvent.created_at <= until)
    exclude_users = exclude_users or set()
    return [normalize_query(t) for t, uid in q.order_by(ActivityEvent.created_at, ActivityEvent.id)
            if t and uid not in exclude_users and normalize_query(t)]


def top_queries(stream, n=10, k=200):
    """One pass: Space-Saving keeps k candidate queries, Count-Min estimates their counts, best n returned.

    Candidates are ranked by their Count-Min estimate (Space-Saving's own counter includes inherited
    over-counts). Neither ranking is exact on this long-tailed stream: in the final evaluation
    (reports/eval_trends.md, k=200) the Count-Min ranking recovered 7 of the true top 10 and Space-Saving's
    own counts 9 of 10; on an earlier development build the Count-Min ranking recovered all 10. With
    k=400 own-count ranking is exact. The list is an approximate, fixed-memory summary, not an exact count."""
    ss, cms = SpaceSaving(k), CountMinSketch()
    for item in stream:
        ss.add(item)
        cms.add(item)
    ranked = sorted(ss.counts, key=lambda q: (-cms.estimate(q), q))[:n]
    return [{"query": q, "count": cms.estimate(q)} for q in ranked]


def trending_searches(window_days=7, n=10, k=200):
    """Most frequent searches in the window, computed in one pass with Space-Saving + Count-Min."""
    def build():
        end = reference_time()
        stream = search_stream(end - timedelta(days=window_days), end, excluded_user_ids())
        return {"total": len(stream), "top": top_queries(stream, n, k)}
    return _cached(("searches", window_days, n, k), build)


def trending_overview(window_days=7):
    return _cached(("overview", window_days), lambda: trending_topics(window_days))


