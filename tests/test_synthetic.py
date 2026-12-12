"""Phase 4: synthetic data generator - consistency, ground truth, reproducibility."""
import json
import random
from collections import Counter
from datetime import datetime

import pytest

from models import (ActivityEvent, Author, Comment, Paper, PaperAuthor, PaperSource, Post, SavedPaper, User, db)
from modules import synthetic
from modules.catalog import TOPIC_KEYWORDS
from modules.data_quality import run_checks
from modules.utils import get_or_create_tags

SMALL = dict(faculty_per_dept=1, researchers_per_dept=0, students_per_dept=2, newcomers=2, posts=60, comments=120,
             saves=100, views=400, searches=150, duplicates=5, spike_posts=5, spike_searches=10, spike_views=10,
             spike_saves=5, spam_promo=1, spam_subtle=1, scraper_bots=1)


def build_corpus():
    """A small deterministic corpus: 6 papers per topic, each with 3 authors."""
    authors = [Author(name=f"Author{i} Surname{i}", normalized_name=f"author{i} surname{i}", openalex_id=f"A{i}")
               for i in range(30)]
    db.session.add_all(authors)
    n = 0
    for topic in sorted(TOPIC_KEYWORDS):
        tag = get_or_create_tags([topic])[0]
        for j in range(6):
            n += 1
            p = Paper(title=f"A study of {topic.replace('-', ' ')} methods, part {j}: results and analysis",
                      abstract=f"We investigate {topic} in depth. " * 5, item_type="paper", source="openalex",
                      openalex_id=f"W{n}", publication_year=2020 + j % 5, cited_by_count=j * 3)
            p.tags = [tag]
            db.session.add(p)
            db.session.flush()
            for pos in range(3):
                a = authors[(n + pos) % 30]
                db.session.add(PaperAuthor(paper_id=p.id, author_id=a.id, raw_name=a.name, position=pos))
    db.session.commit()


def run_small(seed=1, tmp_path=None):
    cfg = synthetic.SynthConfig(seed=seed, **SMALL)
    path = str(tmp_path / "gt.json") if tmp_path else None
    return synthetic.generate(cfg, "pw-12345678", path, log=lambda *a: None)


def fingerprint():
    return (
        tuple(u.email for u in User.query.order_by(User.id)),
        tuple((p.title, p.created_at, p.upvote_count) for p in Post.query.order_by(Post.id)),
        tuple((c.content, c.created_at, c.parent_id) for c in Comment.query.order_by(Comment.id)),
        tuple(sorted(Counter(e.event_type for e in ActivityEvent.query).items())),
        tuple((s.user_id, s.paper_id, s.saved_at) for s in SavedPaper.query.order_by(SavedPaper.id)),
    )


def test_generates_consistent_data_and_ground_truth(app, tmp_path):
    build_corpus()
    summary, gt = run_small(tmp_path=tmp_path)

    assert summary["departments"] == 8
    assert summary["members_by_kind"]["regular"] == 8 * 3
    assert summary["posts"] >= 60 and summary["comments"] >= 120 and summary["replies"] > 0

    # Every consistency rule holds (time order, counters, save events...)
    rows = run_checks(str(tmp_path / "gt.json"))
    failed = [r for r in rows if r["group"].startswith("Consistency") and not r["ok"]]
    assert failed == []

    # Ground truth is complete and points at real rows
    with open(tmp_path / "gt.json", encoding="utf-8") as fh:
        saved_gt = json.load(fh)
    assert set(saved_gt) >= {"duplicates", "author_variants", "spam_accounts", "topic_spikes", "co_save_bundles"}
    assert len(gt["duplicates"]) == 5
    for d in gt["duplicates"]:
        dup, orig = db.session.get(Paper, d["duplicate_id"]), db.session.get(Paper, d["original_id"])
        assert dup and orig and dup.title != orig.title and d["perturbations"]
        assert dup.doi is None and dup.openalex_id is None          # no shared identifier: must be found by content
        assert PaperSource.query.filter_by(paper_id=dup.id, source=synthetic.DUPLICATE_SOURCE).count() == 1
    variants = [v for v in gt["author_variants"] if v["changed"]]
    assert variants and all(PaperAuthor.query.filter_by(paper_id=v["paper_id"], raw_name=v["raw_name"],
                                                         author_id=None).count() == 1 for v in variants)
    kinds = Counter(a["kind"] for a in gt["spam_accounts"])
    assert kinds == {"promo_spam": 1, "subtle_spam": 1, "scraper_bot": 1}
    assert all(db.session.get(User, a["user_id"]) for a in gt["spam_accounts"])
    assert len(gt["topic_spikes"]) == 3


def test_newcomers_have_no_history(app):
    build_corpus()
    _, gt = run_small()
    for uid in gt["newcomers"]:
        assert Post.query.filter_by(user_id=uid).count() == 0
        assert SavedPaper.query.filter_by(user_id=uid).count() == 0
        assert ActivityEvent.query.filter_by(user_id=uid).count() == 0


def test_spike_is_visible(app):
    build_corpus()
    _, gt = run_small()
    spike = gt["topic_spikes"][1]  # crispr
    start, end = datetime.fromisoformat(spike["start"]), datetime.fromisoformat(spike["end"])
    inside = (Post.query.join(Post.tags).filter_by(name=spike["topic"])
              .filter(Post.created_at.between(start, end)).count())
    assert inside >= 5


def test_same_seed_is_reproducible(app):
    build_corpus()
    run_small(seed=7)
    first = fingerprint()
    db.session.remove()
    db.drop_all()
    db.create_all()
    build_corpus()
    run_small(seed=7)
    assert fingerprint() == first


def test_different_seed_gives_different_data(app):
    build_corpus()
    run_small(seed=1)
    first = fingerprint()
    synthetic.clear_synthetic()
    run_small(seed=2)
    assert fingerprint() != first


def test_refuses_twice_and_clear_removes_only_synthetic(app, make_user):
    build_corpus()
    real = make_user("realperson")
    corpus_size = Paper.query.count()
    run_small()
    with pytest.raises(RuntimeError, match="already exists"):
        run_small()
    users, dups = synthetic.clear_synthetic()
    assert users > 0 and dups == 5
    assert User.query.all() == [real]                    # real member untouched
    assert Paper.query.count() == corpus_size            # ingested corpus untouched
    assert Post.query.count() == 0 and ActivityEvent.query.count() == 0


def test_title_perturbation_and_author_variants():
    rng = random.Random(3)
    for title in ["Deep Learning: A Survey of Optimization Methods", "Graphs and Networks in Biology"]:
        for _ in range(20):
            new, changes = synthetic.perturb_title(title, rng)
            assert new != title and changes
    seen = {synthetic.author_variant("Yann LeCun", rng) for _ in range(60)}
    assert {"Y. LeCun", "LeCun, Yann", "Yann Le Cun"} <= seen
    assert synthetic.author_variant("Plato", rng) == "Plato"


def test_requires_corpus(app):
    with pytest.raises(RuntimeError, match="Run ingestion first"):
        run_small()
