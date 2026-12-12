"""
Personal feed (F2).

The feed mixes four kinds of posts and explains why each one is shown:
  * posts by people you follow ............. weight 3.0
  * posts tagged with topics you follow ..... weight 2.0
  * posts matching your profile interests ... weight 1.5  (simple content-based recommendation)
  * popular recent posts .................... weight 0.5  (fallback for brand-new users)

Final score = source weight + popularity bonus + recency bonus, so fresh,
well-liked posts from relevant sources rise to the top. F6 later plugs in
smarter recommendations through `extra_candidates`.
"""
import math

from models import FollowTag, FollowUser, Post, post_tags, utcnow

WEIGHTS = {"following": 3.0, "topic": 2.0, "interest": 1.5, "popular": 0.5, "recommended": 1.8}
REASON_TEXT = {
    "following": "From someone you follow",
    "topic": "In a topic you follow",
    "interest": "Matches your research interests",
    "popular": "Popular on Chanakya Research Commons",
    "recommended": "Recommended for you",
}
CANDIDATES_PER_SOURCE = 200


def _score(post, weight, now):
    age_days = max((now - (post.created_at or now)).total_seconds() / 86400, 0)
    recency = 2.0 * math.exp(-age_days / 14)  # halves roughly every 10 days
    popularity = 0.5 * math.log1p(post.upvote_count or 0)
    return weight + recency + popularity


def build_feed(user, limit=50, extra_candidates=None):
    """Return a list of (post, score, reasons) sorted best first."""
    now = utcnow()
    followed_users = [f.followed_id for f in FollowUser.query.filter_by(follower_id=user.id)]
    followed_tags = [f.tag_id for f in FollowTag.query.filter_by(user_id=user.id)]
    interest_tags = [t.id for t in user.tags if t.id not in followed_tags]

    base = Post.query.filter(Post.user_id != user.id).order_by(Post.created_at.desc())
    buckets = {}
    if followed_users:
        buckets["following"] = base.filter(Post.user_id.in_(followed_users)).limit(CANDIDATES_PER_SOURCE).all()
    if followed_tags:
        buckets["topic"] = (base.join(post_tags).filter(post_tags.c.tag_id.in_(followed_tags))
                            .distinct().limit(CANDIDATES_PER_SOURCE).all())
    if interest_tags:
        buckets["interest"] = (base.join(post_tags).filter(post_tags.c.tag_id.in_(interest_tags))
                               .distinct().limit(CANDIDATES_PER_SOURCE).all())
    if extra_candidates:
        buckets["recommended"] = list(extra_candidates)
    # Popular posts always join, so new users with no follows still see a useful feed.
    buckets["popular"] = (Post.query.filter(Post.user_id != user.id)
                          .order_by(Post.upvote_count.desc(), Post.created_at.desc())
                          .limit(CANDIDATES_PER_SOURCE // 2).all())

    combined = {}
    for source, posts in buckets.items():
        for post in posts:
            entry = combined.setdefault(post.id, {"post": post, "score": 0.0, "reasons": []})
            entry["score"] = max(entry["score"], _score(post, WEIGHTS[source], now))
            entry["reasons"].append(REASON_TEXT[source])
    # A post reached through several routes gets a small bonus.
    for entry in combined.values():
        entry["score"] += 0.3 * (len(entry["reasons"]) - 1)

    ranked = sorted(combined.values(), key=lambda e: e["score"], reverse=True)[:limit]
    return [(e["post"], round(e["score"], 3), e["reasons"]) for e in ranked]
