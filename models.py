"""
Database models (tables) for Chanakya Research Commons.

Each class below is one table. SQLAlchemy turns the classes into SQL tables,
so we can work with Python objects instead of writing SQL by hand.

Groups of tables:
  F1  Accounts & profiles ... User, Tag, user_tags, FollowUser, FollowTag
  F2  Posts & discussions ... Post, post_tags, PostAttachment, Comment, Upvote
  F3  Library ............... Paper, SavedPaper, Collection, CollectionItem
  F4  Ingestion ............. PaperSource, Author, PaperAuthor, Citation,
                              IngestionRun, IngestionWatermark, RssFeed
  F5-F9 support ............. ActivityEvent, TrendAlert, SpamFlag, AssistantQuery

Synthetic (generated) data and real data use exactly the same tables, so the
platform can switch to real members without any schema change.
"""
from datetime import datetime, timezone

from flask_login import UserMixin
from flask_sqlalchemy import SQLAlchemy
from werkzeug.security import check_password_hash, generate_password_hash

db = SQLAlchemy()


def utcnow():
    """Current UTC time without timezone info (SQLite stores datetimes without a timezone)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


# ---------------------------------------------------------------------------
# Association tables (pure many-to-many links, no extra columns)
# ---------------------------------------------------------------------------
user_tags = db.Table(
    "user_tag",
    db.Column("user_id", db.Integer, db.ForeignKey("user.id", ondelete="CASCADE"), primary_key=True),
    db.Column("tag_id", db.Integer, db.ForeignKey("tag.id", ondelete="CASCADE"), primary_key=True),
)

post_tags = db.Table(
    "post_tag",
    db.Column("post_id", db.Integer, db.ForeignKey("post.id", ondelete="CASCADE"), primary_key=True),
    db.Column("tag_id", db.Integer, db.ForeignKey("tag.id", ondelete="CASCADE"), primary_key=True),
)

paper_tags = db.Table(
    "paper_tag",
    db.Column("paper_id", db.Integer, db.ForeignKey("paper.id", ondelete="CASCADE"), primary_key=True),
    db.Column("tag_id", db.Integer, db.ForeignKey("tag.id", ondelete="CASCADE"), primary_key=True),
)


# ---------------------------------------------------------------------------
# F1 Accounts and profiles
# ---------------------------------------------------------------------------
class User(UserMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    email = db.Column(db.String(120), unique=True, nullable=False)
    password = db.Column(db.String(200), nullable=False)  # stores a HASH, never plain text
    role = db.Column(db.String(30), default="student", nullable=False)  # student/faculty/researcher/admin
    department = db.Column(db.String(100), index=True)
    research_interests = db.Column(db.Text)  # free-text interests

    # Added in Phase 1
    bio = db.Column(db.Text)
    homepage_url = db.Column(db.String(500))
    publications_url = db.Column(db.String(500))
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False, index=True)
    active = db.Column(db.Boolean, default=True, nullable=False)  # admins can deactivate spam accounts

    tags = db.relationship("Tag", secondary=user_tags, back_populates="users", lazy="selectin")
    posts = db.relationship("Post", back_populates="author", lazy="dynamic")

    # --- password helpers -------------------------------------------------
    def set_password(self, raw_password):
        self.password = generate_password_hash(raw_password)

    def check_password(self, raw_password):
        return check_password_hash(self.password, raw_password)

    # Flask-Login uses this to decide whether the user may log in.
    @property
    def is_active(self):
        return bool(self.active)

    @property
    def is_admin(self):
        return self.role == "admin"

    def __repr__(self):
        return f"<User {self.id} {self.email}>"


class Tag(db.Model):
    """A research topic, e.g. 'machine-learning'. Used by users, posts and papers."""
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(60), unique=True, nullable=False, index=True)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)

    users = db.relationship("User", secondary=user_tags, back_populates="tags", lazy="dynamic")
    posts = db.relationship("Post", secondary=post_tags, back_populates="tags", lazy="dynamic")
    papers = db.relationship("Paper", secondary=paper_tags, back_populates="tags", lazy="dynamic")

    def __repr__(self):
        return f"<Tag {self.name}>"


class FollowUser(db.Model):
    """follower_id follows followed_id."""
    __tablename__ = "follow_user"
    id = db.Column(db.Integer, primary_key=True)
    follower_id = db.Column(db.Integer, db.ForeignKey("user.id", ondelete="CASCADE"), nullable=False, index=True)
    followed_id = db.Column(db.Integer, db.ForeignKey("user.id", ondelete="CASCADE"), nullable=False, index=True)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    __table_args__ = (
        db.UniqueConstraint("follower_id", "followed_id", name="uq_follow_user"),
        db.CheckConstraint("follower_id <> followed_id", name="ck_no_self_follow"),
    )


class FollowTag(db.Model):
    __tablename__ = "follow_tag"
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id", ondelete="CASCADE"), nullable=False, index=True)
    tag_id = db.Column(db.Integer, db.ForeignKey("tag.id", ondelete="CASCADE"), nullable=False, index=True)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    __table_args__ = (db.UniqueConstraint("user_id", "tag_id", name="uq_follow_tag"),)


# ---------------------------------------------------------------------------
# F3/F4 Papers, articles and links
# ---------------------------------------------------------------------------
class Paper(db.Model):
    """One paper, article or web link. External content and library items share this table."""
    id = db.Column(db.Integer, primary_key=True)
    title = db.Column(db.String(300), nullable=False)
    authors = db.Column(db.Text)  # display string, e.g. "A. Sharma, B. Rao"
    abstract = db.Column(db.Text)
    doi = db.Column(db.String(200), unique=True)  # normalised lowercase DOI, e.g. 10.1145/123
    publication_year = db.Column(db.Integer, index=True)
    source = db.Column(db.String(100))  # first source the record came from

    # Added in Phase 1
    item_type = db.Column(db.String(20), default="paper", nullable=False)  # paper / article / link
    arxiv_id = db.Column(db.String(50), unique=True)
    openalex_id = db.Column(db.String(50), unique=True)
    s2_id = db.Column(db.String(60), unique=True)
    url = db.Column(db.String(1000))
    venue = db.Column(db.String(300))
    published_date = db.Column(db.Date)
    cited_by_count = db.Column(db.Integer, default=0)
    pagerank = db.Column(db.Float, default=0.0)  # filled by citation-graph analysis (F5)
    # If this record is a duplicate, canonical_id points to the "master" record (F5 dedup).
    canonical_id = db.Column(db.Integer, db.ForeignKey("paper.id"), index=True)
    content_hash = db.Column(db.String(64), index=True)  # detects changed records during refresh (F4)
    added_by_id = db.Column(db.Integer, db.ForeignKey("user.id"))  # set when a member added it by DOI/URL
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=utcnow, onupdate=utcnow, nullable=False)

    tags = db.relationship("Tag", secondary=paper_tags, back_populates="papers", lazy="selectin")
    sources = db.relationship("PaperSource", back_populates="paper", cascade="all, delete-orphan", lazy="selectin")
    saves = db.relationship("SavedPaper", back_populates="paper", lazy="dynamic")

    @property
    def link(self):
        if self.url:
            return self.url
        if self.doi:
            return f"https://doi.org/{self.doi}"
        if self.arxiv_id:
            return f"https://arxiv.org/abs/{self.arxiv_id}"
        return None

    def __repr__(self):
        return f"<Paper {self.id} {self.title[:40]!r}>"


class PaperSource(db.Model):
    """Which external sources returned a paper. Lets search show 'found in: OpenAlex, arXiv'."""
    __tablename__ = "paper_source"
    id = db.Column(db.Integer, primary_key=True)
    paper_id = db.Column(db.Integer, db.ForeignKey("paper.id", ondelete="CASCADE"), nullable=False, index=True)
    source = db.Column(db.String(40), nullable=False)  # openalex / arxiv / semantic_scholar / rss / user
    external_id = db.Column(db.String(300), nullable=False)
    url = db.Column(db.String(1000))
    fetched_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    paper = db.relationship("Paper", back_populates="sources")
    __table_args__ = (db.UniqueConstraint("source", "external_id", name="uq_source_external"),)


class Author(db.Model):
    """A resolved author identity (several spelling variants can point to one Author)."""
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(200), nullable=False)
    normalized_name = db.Column(db.String(200), index=True)
    openalex_id = db.Column(db.String(50), unique=True)
    orcid = db.Column(db.String(50))


class PaperAuthor(db.Model):
    __tablename__ = "paper_author"
    id = db.Column(db.Integer, primary_key=True)
    paper_id = db.Column(db.Integer, db.ForeignKey("paper.id", ondelete="CASCADE"), nullable=False, index=True)
    author_id = db.Column(db.Integer, db.ForeignKey("author.id"), index=True)
    raw_name = db.Column(db.String(200), nullable=False)  # name exactly as the source wrote it
    position = db.Column(db.Integer, default=0)
    author = db.relationship("Author")


class Citation(db.Model):
    """citing_id cites cited_id. Builds the citation graph used for PageRank."""
    id = db.Column(db.Integer, primary_key=True)
    citing_id = db.Column(db.Integer, db.ForeignKey("paper.id", ondelete="CASCADE"), nullable=False, index=True)
    cited_id = db.Column(db.Integer, db.ForeignKey("paper.id", ondelete="CASCADE"), nullable=False, index=True)
    __table_args__ = (db.UniqueConstraint("citing_id", "cited_id", name="uq_citation"),)


# ---------------------------------------------------------------------------
# F2 Posts and discussions
# ---------------------------------------------------------------------------
class Post(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    content = db.Column(db.Text, nullable=False)
    tag = db.Column(db.String(100))  # legacy single tag; tags now live in post_tag
    created_at = db.Column(db.DateTime, default=utcnow, index=True)

    # Added in Phase 1
    title = db.Column(db.String(200))
    updated_at = db.Column(db.DateTime, default=utcnow, onupdate=utcnow)
    upvote_count = db.Column(db.Integer, default=0, nullable=False)  # cached for fast sorting

    author = db.relationship("User", back_populates="posts")
    tags = db.relationship("Tag", secondary=post_tags, back_populates="posts", lazy="selectin")
    attachments = db.relationship("PostAttachment", back_populates="post", cascade="all, delete-orphan", lazy="selectin")
    comments = db.relationship("Comment", back_populates="post", cascade="all, delete-orphan", lazy="dynamic")


class PostAttachment(db.Model):
    """A library paper or an external link attached to a post."""
    __tablename__ = "post_attachment"
    id = db.Column(db.Integer, primary_key=True)
    post_id = db.Column(db.Integer, db.ForeignKey("post.id", ondelete="CASCADE"), nullable=False, index=True)
    paper_id = db.Column(db.Integer, db.ForeignKey("paper.id"))
    url = db.Column(db.String(1000))
    label = db.Column(db.String(300))
    post = db.relationship("Post", back_populates="attachments")
    paper = db.relationship("Paper")
    __table_args__ = (db.CheckConstraint("paper_id IS NOT NULL OR url IS NOT NULL", name="ck_attachment_target"),)


class Comment(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    post_id = db.Column(db.Integer, db.ForeignKey("post.id"), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    content = db.Column(db.Text, nullable=False)
    created_at = db.Column(db.DateTime, default=utcnow, index=True)

    # Added in Phase 1: a reply points to the comment it answers.
    parent_id = db.Column(db.Integer, db.ForeignKey("comment.id", ondelete="CASCADE"), index=True)
    upvote_count = db.Column(db.Integer, default=0, nullable=False)

    post = db.relationship("Post", back_populates="comments")
    author = db.relationship("User")
    parent = db.relationship("Comment", remote_side=[id], backref=db.backref("replies", lazy="selectin"))


class Upvote(db.Model):
    """One upvote by a user on a post or a comment (target_type says which)."""
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id", ondelete="CASCADE"), nullable=False, index=True)
    target_type = db.Column(db.String(20), nullable=False)  # 'post' or 'comment'
    target_id = db.Column(db.Integer, nullable=False)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    __table_args__ = (
        db.UniqueConstraint("user_id", "target_type", "target_id", name="uq_upvote"),
        db.Index("ix_upvote_target", "target_type", "target_id"),
    )


# ---------------------------------------------------------------------------
# F3 Library
# ---------------------------------------------------------------------------
class SavedPaper(db.Model):
    """A member saved a paper. Every save also counts towards the university-wide library."""
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    paper_id = db.Column(db.Integer, db.ForeignKey("paper.id"), nullable=False, index=True)
    saved_at = db.Column(db.DateTime, default=utcnow, index=True)

    # Added in Phase 1
    note = db.Column(db.Text)  # private note, only visible to its owner

    user = db.relationship("User")
    paper = db.relationship("Paper", back_populates="saves")
    __table_args__ = (db.UniqueConstraint("user_id", "paper_id", name="uq_saved_paper"),)


class Collection(db.Model):
    """A member's personal folder of saved items."""
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id", ondelete="CASCADE"), nullable=False, index=True)
    name = db.Column(db.String(100), nullable=False)
    description = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    items = db.relationship("CollectionItem", back_populates="collection", cascade="all, delete-orphan", lazy="selectin")
    __table_args__ = (db.UniqueConstraint("user_id", "name", name="uq_collection_name"),)


class CollectionItem(db.Model):
    __tablename__ = "collection_item"
    id = db.Column(db.Integer, primary_key=True)
    collection_id = db.Column(db.Integer, db.ForeignKey("collection.id", ondelete="CASCADE"), nullable=False, index=True)
    saved_paper_id = db.Column(db.Integer, db.ForeignKey("saved_paper.id", ondelete="CASCADE"), nullable=False, index=True)
    added_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    collection = db.relationship("Collection", back_populates="items")
    saved_paper = db.relationship("SavedPaper")
    __table_args__ = (db.UniqueConstraint("collection_id", "saved_paper_id", name="uq_collection_item"),)


# ---------------------------------------------------------------------------
# Activity history (feeds F5-F9: trends, recommendations, analytics)
# ---------------------------------------------------------------------------
class ActivityEvent(db.Model):
    """
    One thing a member did: view, save, unsave, search, post, comment, upvote,
    follow, login, ask. This is the 'fact' data that analytics and mining use.
    """
    __tablename__ = "activity_event"
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id", ondelete="SET NULL"), index=True)
    event_type = db.Column(db.String(20), nullable=False, index=True)
    target_type = db.Column(db.String(20))  # paper / post / comment / user / tag
    target_id = db.Column(db.Integer)
    query_text = db.Column(db.String(500))  # for search / ask events
    extra = db.Column(db.JSON)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False, index=True)
    __table_args__ = (db.Index("ix_event_target", "target_type", "target_id"),)


# ---------------------------------------------------------------------------
# F4 Ingestion bookkeeping
# ---------------------------------------------------------------------------
class IngestionRun(db.Model):
    __tablename__ = "ingestion_run"
    id = db.Column(db.Integer, primary_key=True)
    source = db.Column(db.String(40), nullable=False, index=True)
    scope = db.Column(db.String(300))
    started_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    finished_at = db.Column(db.DateTime)
    status = db.Column(db.String(20), default="running", nullable=False)  # running / success / failed
    records_fetched = db.Column(db.Integer, default=0)
    records_new = db.Column(db.Integer, default=0)
    records_updated = db.Column(db.Integer, default=0)
    raw_path = db.Column(db.String(500))  # where the untouched raw response was saved
    message = db.Column(db.Text)


class IngestionWatermark(db.Model):
    """Remembers how far each source/query has been fetched, so refreshes only fetch new data."""
    __tablename__ = "ingestion_watermark"
    id = db.Column(db.Integer, primary_key=True)
    source = db.Column(db.String(40), nullable=False)
    scope = db.Column(db.String(300), nullable=False, default="")
    last_value = db.Column(db.String(100))  # e.g. last updated date or cursor
    updated_at = db.Column(db.DateTime, default=utcnow, onupdate=utcnow, nullable=False)
    __table_args__ = (db.UniqueConstraint("source", "scope", name="uq_watermark"),)


class RssFeed(db.Model):
    __tablename__ = "rss_feed"
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(200), nullable=False)
    url = db.Column(db.String(1000), unique=True, nullable=False)
    active = db.Column(db.Boolean, default=True, nullable=False)
    last_fetched_at = db.Column(db.DateTime)


# ---------------------------------------------------------------------------
# F7 Trends & monitoring, F8 Assistant
# ---------------------------------------------------------------------------
class TrendAlert(db.Model):
    __tablename__ = "trend_alert"
    id = db.Column(db.Integer, primary_key=True)
    topic = db.Column(db.String(100), nullable=False, index=True)
    window_start = db.Column(db.DateTime, nullable=False)
    window_end = db.Column(db.DateTime, nullable=False)
    count = db.Column(db.Integer, nullable=False)
    baseline = db.Column(db.Float)
    score = db.Column(db.Float)  # how unusual the spike is (e.g. z-score)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)


class SpamFlag(db.Model):
    __tablename__ = "spam_flag"
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id", ondelete="CASCADE"), nullable=False, index=True)
    score = db.Column(db.Float)
    reason = db.Column(db.Text)
    status = db.Column(db.String(20), default="open", nullable=False)  # open / dismissed / confirmed
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    reviewed_by_id = db.Column(db.Integer, db.ForeignKey("user.id"))
    user = db.relationship("User", foreign_keys=[user_id])


class AssistantQuery(db.Model):
    __tablename__ = "assistant_query"
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id", ondelete="SET NULL"), index=True)
    question = db.Column(db.Text, nullable=False)
    answer = db.Column(db.Text)
    citations = db.Column(db.JSON)  # list of paper ids cited in the answer
    mode = db.Column(db.String(20))  # extractive / llm
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)
