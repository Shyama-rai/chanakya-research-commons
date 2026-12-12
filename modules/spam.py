"""
F7 Flags for admins: spam and abnormal activity.

Plain-language overview
-----------------------
For every member we compute a small "behaviour profile" (features) from their posts, comments, follows
and activity log, for example:

    links_share      share of their posts/comments that contain an external link
    promo_share      share containing advertising words ("guaranteed", "discount", "WhatsApp", ...)
    dup_share        share that are near-copies of another of their own texts (Jaccard >= 0.6)
    content_per_day  posts + comments per active day
    follow_burst     most members followed within any 24 hours
    peak_hour        most actions within any single hour (a human rarely exceeds a few dozen)
    night_share      share of actions between 00:00 and 05:00
    engagement       upvotes received per post/comment (spam gets almost none)

Two complementary detectors then look at these profiles:

1. Peer comparison (robust z-scores). Each feature is compared with the whole membership using the
   median and MAD. A member who is extreme on a feature ("peak_hour 6x the usual spread") is unusual.
   This is transparent: it produces the reasons shown to admins.
2. Isolation Forest (unsupervised outlier detection, scikit-learn). Random trees split the feature space;
   unusual members are isolated in fewer splits. It catches odd *combinations* of features without any
   hand-written rule and without labelled examples.

The app flags a member when the content signals are clear (links or advertising in most of their texts),
or when both detectors agree that their behaviour is extreme. A flag is never an automatic ban: an admin
reviews it and confirms (the account is deactivated) or dismisses it.
"""
import re
from collections import defaultdict
from datetime import timedelta
from urllib.parse import urlparse

import numpy as np
import pandas as pd
from sklearn.ensemble import IsolationForest

from models import ActivityEvent, Comment, FollowUser, Post, PostAttachment, SpamFlag, Upvote, User, db
from modules.textutil import jaccard, word_set

URL_RE = re.compile(r"https?://[^\s)>\]]+", re.I)
PROMO_TERMS = ["guaranteed", "discount", "offer", "earn", "whatsapp", "cheap", "register now", "limited",
               "per week", "from home", "visit", "buy", "fast acceptance", "plagiarism-free", "!!!",
               "help at", "editing support", "assignments"]
FEATURES = ["links_share", "promo_share", "dup_share", "content_per_day", "follow_burst", "peak_hour",
            "night_share", "engagement_gap"]
# Links to scholarly and code sites are normal in research discussions and never count as spam links.
TRUSTED_DOMAINS = ("arxiv.org", "doi.org", "openalex.org", "semanticscholar.org", "github.com", "acm.org",
                   "ieee.org", "springer.com", "sciencedirect.com", "nature.com", "ncbi.nlm.nih.gov",
                   "wikipedia.org", "biorxiv.org", "ssrn.com", "nber.org", "chanakyauniversity.edu.in")
ROBUST_Z = 3.5                  # "extreme compared with other members"
CONTENT_MIN_ITEMS = 3           # content rules need at least this many posts/comments
IF_SEED = 42


def _domain(url):
    try:
        return urlparse(url).netloc.lower()
    except ValueError:
        return ""


def _max_in_window(times, window):
    """Largest number of timestamps inside any sliding window of the given length."""
    if not times:
        return 0
    t = np.sort(np.array(times, dtype="datetime64[s]"))
    j, best = 0, 0
    for i in range(len(t)):
        while t[i] - t[j] > np.timedelta64(int(window.total_seconds()), "s"):
            j += 1
        best = max(best, i - j + 1)
    return best


def is_trusted(domain):
    return any(domain == d or domain.endswith("." + d) for d in TRUSTED_DOMAINS)


def external_links(text):
    """Links in a text, excluding trusted scholarly domains."""
    return [u for u in URL_RE.findall(text or "") if not is_trusted(_domain(u))]


def member_features(exclude_admins=True):
    """DataFrame indexed by user id with the behaviour features (plus raw counts used for reasons)."""
    users = User.query.order_by(User.id).all()
    if exclude_admins:
        users = [u for u in users if u.role != "admin"]
    ids = [u.id for u in users]
    texts = defaultdict(list)          # uid -> [(text, has_link)]
    item_owner = {}
    for p in Post.query.all():
        texts[p.user_id].append(f"{p.title or ''} {p.content or ''}")
        item_owner[("post", p.id)] = p.user_id
    attach_links = defaultdict(int)
    for pid, url, paper_id in db.session.query(PostAttachment.post_id, PostAttachment.url, PostAttachment.paper_id):
        if url and not paper_id and not is_trusted(_domain(url)):
            owner = item_owner.get(("post", pid))
            if owner:
                attach_links[owner] += 1
    for c in Comment.query.all():
        texts[c.user_id].append(c.content or "")
        item_owner[("comment", c.id)] = c.user_id
    upvotes = defaultdict(int)
    for tt, tid in db.session.query(Upvote.target_type, Upvote.target_id):
        owner = item_owner.get((tt, tid))
        if owner:
            upvotes[owner] += 1
    follows = defaultdict(list)
    for uid, when in db.session.query(FollowUser.follower_id, FollowUser.created_at):
        follows[uid].append(when)
    ev = pd.read_sql_query("SELECT user_id, created_at FROM activity_event WHERE user_id IS NOT NULL",
                           db.engine, parse_dates=["created_at"])
    ev_by_user = {uid: g["created_at"].tolist() for uid, g in ev.groupby("user_id")}

    rows = []
    for u in users:
        ts = texts.get(u.id, [])
        n = len(ts)
        links = [external_links(t) for t in ts]
        n_link = sum(1 for l in links if l)
        domains = {_domain(x) for l in links for x in l}
        lowered = [t.lower() for t in ts]
        n_promo = sum(1 for t in lowered if sum(term in t for term in PROMO_TERMS) >= 2)
        sets = [word_set(t) for t in ts]
        n_dup = sum(1 for i, s in enumerate(sets)
                    if any(jaccard(s, sets[j]) >= 0.6 for j in range(len(sets)) if j != i)) if n <= 300 else 0
        times = ev_by_user.get(u.id, [])
        active_days = len({t.date() for t in times}) or 1
        night = sum(1 for t in times if t.hour < 5)
        rows.append({
            "user_id": u.id, "name": u.name, "items": n, "events": len(times), "active_days": active_days,
            "link_items": n_link, "attach_links": attach_links.get(u.id, 0), "domains": len(domains),
            "links_share": n_link / n if n else 0.0,
            "promo_share": n_promo / n if n else 0.0,
            "dup_share": n_dup / n if n else 0.0,
            "content_per_day": n / active_days,
            "follow_burst": _max_in_window(follows.get(u.id, []), timedelta(hours=24)),
            "peak_hour": _max_in_window(times, timedelta(hours=1)),
            "night_share": night / len(times) if times else 0.0,
            "upvotes_received": upvotes.get(u.id, 0),
            # many texts but nobody upvotes them -> high gap (0 when the member wrote little)
            "engagement_gap": (n / (1.0 + upvotes.get(u.id, 0))) if n >= CONTENT_MIN_ITEMS else 0.0,
        })
    return pd.DataFrame(rows).set_index("user_id") if rows else pd.DataFrame(columns=["user_id"] + FEATURES)


# ---------------------------------------------------------------------------
# Detectors
# ---------------------------------------------------------------------------
def robust_z(df, features=FEATURES):
    """Each feature (log-scaled) compared with all members: (x - median) / (1.4826 * MAD)."""
    out = {}
    for f in features:
        x = np.log1p(df[f].astype(float))
        med = x.median()
        mad = 1.4826 * (x - med).abs().median()
        scale = mad if mad > 1e-9 else max(x.std(), 1e-9)
        out[f] = (x - med) / scale
    return pd.DataFrame(out, index=df.index)


def isolation_scores(df, features=FEATURES, seed=IF_SEED):
    """Isolation Forest anomaly score per member, higher = more unusual (0..1 after min-max)."""
    if len(df) < 5:
        return pd.Series(0.0, index=df.index)
    X = np.log1p(df[features].astype(float).to_numpy())
    forest = IsolationForest(n_estimators=300, contamination="auto", random_state=seed).fit(X)
    s = -forest.score_samples(X)
    s = (s - s.min()) / (s.max() - s.min() + 1e-12)
    return pd.Series(s, index=df.index)


def content_rule(df):
    """Clear content signals: links or advertising in most of a member's (3+) texts."""
    enough = df["items"] >= CONTENT_MIN_ITEMS
    return enough & ((df["links_share"] >= 0.5) | (df["promo_share"] >= 0.5))


def score_members(df):
    """Combine the detectors. Returns DataFrame with score, flagged, kind and reasons per member."""
    if df.empty:
        return pd.DataFrame(columns=["score", "flagged", "kind", "reasons"])
    z = robust_z(df)
    iso = isolation_scores(df)
    content = content_rule(df)
    extreme = z.max(axis=1)
    iso_cut = iso.quantile(0.9) if len(iso) >= 10 else 1.0
    # Members whose posts others clearly value (>= 0.5 upvotes per post/comment) are not flagged for
    # behaviour alone: a very active, well-received faculty member is busy, not abusive. Spam gets ~0
    # upvotes and a scraper writes nothing, so neither is protected by this rule.
    well_received = (df["items"] >= CONTENT_MIN_ITEMS) & (df["upvotes_received"] >= 0.5 * df["items"])
    behaviour = (extreme >= ROBUST_Z) & (iso >= iso_cut) & ~well_received
    flagged = content | behaviour
    score = (0.5 * iso + 0.5 * np.clip(extreme / (2 * ROBUST_Z), 0, 1)).where(~content, np.maximum(iso, 0.9))
    out = pd.DataFrame({"score": score.round(3), "flagged": flagged, "iso": iso.round(3),
                        "max_z": extreme.round(2)}, index=df.index)
    out["kind"] = np.where(content, "spam", np.where(behaviour, "abnormal activity", ""))
    out["reasons"] = [explain(df.loc[uid], z.loc[uid]) for uid in df.index]
    return out


def explain(f, z):
    """Human-readable reasons, strongest first."""
    reasons = []
    if f["items"] >= CONTENT_MIN_ITEMS and f["links_share"] >= 0.5:
        reasons.append(f"{f['link_items']} of {f['items']} posts/comments contain external links "
                       f"({f['domains']} domain{'s' if f['domains'] != 1 else ''})")
    if f["items"] >= CONTENT_MIN_ITEMS and f["promo_share"] >= 0.5:
        reasons.append(f"advertising language in {round(100 * f['promo_share'])}% of texts")
    if f["dup_share"] >= 0.5 and f["items"] >= CONTENT_MIN_ITEMS:
        reasons.append(f"near-identical text in {round(100 * f['dup_share'])}% of texts")
    labels = {"content_per_day": lambda v: f"{v:.1f} posts/comments per active day",
              "follow_burst": lambda v: f"followed {int(v)} members within 24 hours",
              "peak_hour": lambda v: f"{int(v)} actions within one hour",
              "night_share": lambda v: f"{round(100 * v)}% of activity between 00:00 and 05:00",
              "engagement_gap": lambda v: f"{f['items']} posts/comments but only {f['upvotes_received']} upvotes"}
    for feat in sorted(labels, key=lambda k: -z[k]):
        if z[feat] >= ROBUST_Z:
            reasons.append(f"{labels[feat](f[feat])} ({z[feat]:.1f} spreads above typical members)")
    return reasons


# ---------------------------------------------------------------------------
# Storing flags for admin review
# ---------------------------------------------------------------------------
def run_spam_detection(log=print):
    """Score everyone and upsert SpamFlag rows.

    Reviewed flags (confirmed / dismissed) are never changed or re-opened. An OPEN flag whose member no longer
    looks suspicious (e.g. after the rules improved) is withdrawn, because nobody has acted on it yet."""
    df = member_features()
    scored = score_members(df)
    existing = {f.user_id: f for f in SpamFlag.query.all()}
    new = 0
    for uid, row in scored[scored["flagged"]].iterrows():
        reason = f"{row['kind'].capitalize()}: " + "; ".join(row["reasons"] or ["unusual combination of behaviour"])
        flag = existing.get(int(uid))
        if flag is None:
            db.session.add(SpamFlag(user_id=int(uid), score=float(row["score"]), reason=reason, status="open"))
            new += 1
        else:
            flag.score, flag.reason = float(row["score"]), reason
    still_flagged = {int(u) for u in scored.index[scored["flagged"]]}
    withdrawn = [f for uid, f in existing.items() if f.status == "open" and uid not in still_flagged]
    for f in withdrawn:
        db.session.delete(f)
    db.session.commit()
    log(f"  spam/abnormal flags: {int(scored['flagged'].sum())} members ({new} new, {len(withdrawn)} withdrawn)")
    return scored


def review_flag(flag, action, admin):
    """Admin decision: 'confirm' deactivates the account, 'dismiss' clears it, 'reopen' undoes either."""
    user = db.session.get(User, flag.user_id)
    if action == "confirm":
        flag.status = "confirmed"
        if user and user.role != "admin":
            user.active = False
    elif action == "dismiss":
        flag.status = "dismissed"
        if user:
            user.active = True
    elif action == "reopen":
        flag.status = "open"
        if user:
            user.active = True
    else:
        raise ValueError(action)
    flag.reviewed_by_id = admin.id
    db.session.commit()


def activity_by_hour(days=14):
    """Events per hour over the last `days` days (for the admin activity monitor)."""
    from modules.trends import reference_time
    end = reference_time()
    start = end - timedelta(days=days)
    # Bind the start as a typed DateTime (not a hand-formatted string) so every database compares it as a
    # timestamp: SQLAlchemy writes it in SQLite's stored text format, and as a real timestamp for PostgreSQL.
    sql = db.text("SELECT user_id, created_at FROM activity_event WHERE created_at > :s").bindparams(
        db.bindparam("s", type_=db.DateTime))
    with db.engine.connect() as conn:
        ev = pd.read_sql_query(sql, conn, params={"s": start}, parse_dates=["created_at"])
    hours = pd.date_range(start.replace(minute=0, second=0, microsecond=0), end, freq="h")
    counts = ev.set_index("created_at").resample("h").size().reindex(hours, fill_value=0) if len(ev) else \
        pd.Series(0, index=hours)
    return {"hours": [h.strftime("%Y-%m-%d %H:00") for h in hours], "values": [int(v) for v in counts]}


def flag_counts():
    rows = db.session.query(SpamFlag.status, db.func.count(SpamFlag.id)).group_by(SpamFlag.status).all()
    return dict(rows)

