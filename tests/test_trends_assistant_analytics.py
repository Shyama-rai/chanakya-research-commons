"""F7 trends/spam, F8 research assistant and F9 analytics on small hand-made data."""
from datetime import datetime, timedelta

import pandas as pd
import pytest

from conftest import login
from models import (ActivityEvent, AssistantQuery, Comment, FollowUser, Post, PostAttachment, SpamFlag, TrendAlert, Upvote,
                    User, db, utcnow)
from modules import analytics, assistant, spam, trends, warehouse
from modules.monitoring import run_monitoring
from modules.utils import get_or_create_tags
from test_search_recs import BIO, LAW, world  # noqa: F401  (pytest fixture)


@pytest.fixture(autouse=True)
def fresh_caches(app, tmp_path):
    trends.clear_cache()
    app.config.update(WAREHOUSE_DIR=str(tmp_path / "warehouse"), DUCKDB_PATH=str(tmp_path / "warehouse" / "w.duckdb"))
    yield
    trends.clear_cache()


def add_event(user, kind, target_type=None, target_id=None, when=None, query=None):
    db.session.add(ActivityEvent(user_id=user.id, event_type=kind, target_type=target_type, target_id=target_id,
                                 query_text=query, created_at=when or datetime(2026, 9, 1, 10)))


# ---------------------------------------------------------------------------
# F7: topic attribution, trending, spikes, sketches
# ---------------------------------------------------------------------------
def test_events_are_attributed_to_topics(world):
    u = world["users"]["bio1"]
    paper = world["papers"][BIO[1][0]]
    post = Post.query.filter_by(title="Consent under the DPDP Act").first()
    post.tags = get_or_create_tags(["data-privacy-law"])
    get_or_create_tags(["crispr"])  # the classifier only uses topics that exist
    add_event(u, "view", "paper", paper.id)
    add_event(u, "view", "post", post.id)
    add_event(u, "search", query="new CRISPR base editing results")    # keyword phrase of crispr
    add_event(u, "view", "paper", world["dup"].id)                      # merged duplicate -> canonical's topic
    add_event(u, "login")
    db.session.commit()
    act = trends.build_topic_activity(use_index=False)
    got = sorted(zip(act["event_type"], act["topic"]))
    assert got == [("search", "crispr"), ("view", "data-privacy-law"), ("view", "drug-discovery"),
                   ("view", "drug-discovery")]


def test_per_member_cap_stops_one_account_faking_a_trend(world):
    bot = world["users"]["law2"]
    paper = world["papers"][BIO[0][0]]
    for k in range(50):
        add_event(bot, "view", "paper", paper.id, datetime(2026, 9, 1, 2) + timedelta(seconds=k))
    db.session.commit()
    act = trends.build_topic_activity(use_index=False)
    assert trends.daily_series(act, cap=0).loc["drug-discovery"].sum() == 50
    assert trends.daily_series(act, cap=3).loc["drug-discovery"].sum() == 3


def test_robust_detector_finds_a_planted_spike_and_ignores_noise():
    days = pd.date_range("2026-05-01", periods=120, freq="D")
    rng = pd.Series(range(120)).map(lambda i: 4 + (i * 7) % 5)  # deterministic noise 4..8 per day
    spiky = rng.copy()
    spiky.iloc[80:86] += 40                                      # a 6-day burst
    daily = pd.DataFrame([rng.to_numpy(), spiky.to_numpy()], index=["calm", "spiky"], columns=days).astype(float)
    alerts = trends.detect_spikes(daily)
    assert [a["topic"] for a in alerts] == ["spiky"]
    assert days[80] <= alerts[0]["start"] <= days[81]  # detected within a day of the burst starting
    assert alerts[0]["baseline"] < alerts[0]["count"]


def test_trending_ranks_the_growing_topic_first(world):
    u1, u2 = world["users"]["bio1"], world["users"]["law1"]
    bio, law = world["papers"][BIO[0][0]], world["papers"][LAW[0][0]]
    end = datetime(2026, 9, 30, 12)
    for d in range(35):  # steady law activity
        add_event(u2, "view", "paper", law.id, end - timedelta(days=d))
    for d in range(6):   # bio only in the last week, from three members
        for u in (u1, world["users"]["bio2"], world["users"]["bio3"]):
            add_event(u, "view", "paper", bio.id, end - timedelta(days=d))
    db.session.commit()
    res = trends.trending_topics(7, as_of=end, activity=trends.build_topic_activity(use_index=False))
    assert res["trending"][0]["topic"] == "drug-discovery"
    assert res["trending"][0]["members"] == 3
    assert "data-privacy-law" not in [r["topic"] for r in res["trending"]]


def test_count_min_never_undercounts_and_space_saving_keeps_heavy_hitters():
    stream = ["gnn"] * 40 + ["crispr"] * 25 + [f"rare {i}" for i in range(300)]
    cms = trends.CountMinSketch(width=64, depth=4)
    for q in stream:
        cms.add(q)
    assert cms.estimate("gnn") >= 40 and cms.estimate("crispr") >= 25
    assert all(cms.estimate(f"rare {i}") >= 1 for i in range(300))
    top = [r["query"] for r in trends.top_queries(stream, n=2, k=20)]
    assert top == ["gnn", "crispr"]


def test_run_spike_detection_stores_alerts_and_feed_shows_them(client, world):
    u = world["users"]["law1"]
    paper = world["papers"][LAW[0][0]]
    start = (utcnow() - timedelta(days=91)).replace(hour=9, minute=0, second=0, microsecond=0)
    for d in range(90):
        add_event(u, "view", "paper", paper.id, start + timedelta(days=d))
    others = list(world["users"].values())
    for d in range(85, 90):  # burst at the end from everyone, several actions each
        for usr in others:
            for h in range(3):
                add_event(usr, "view", "paper", paper.id, start + timedelta(days=d, hours=h))
    db.session.commit()
    alerts = trends.run_spike_detection(log=lambda *_: None)
    assert [a["topic"] for a in alerts] == ["data-privacy-law"]
    assert TrendAlert.query.count() == 1
    login(client, u)  # law1 has the data-privacy-law interest tag -> alert in the feed
    assert b"Topic spike" in client.get("/feed").data
    page = client.get("/trends").data
    assert b"Spike alert" in page and b"data-privacy-law" in page


# ---------------------------------------------------------------------------
# F7: spam and abnormal activity
# ---------------------------------------------------------------------------
def make_spammer(world, make_user, posts=8):
    s = make_user("promo", department="Law")
    target = Post.query.first()
    for i in range(posts):
        db.session.add(Post(user_id=s.id, title=f"Limited offer {i}!!!",
                            content=f"Guaranteed thesis help, 70% discount, WhatsApp us or visit https://quick-help{i % 2}.example/offer"))
        db.session.add(Comment(post_id=target.id, user_id=s.id,
                               content="Cheap assignments, guaranteed approval!!! visit https://quick-help.example/offer"))
    for u in world["users"].values():
        db.session.add(FollowUser(follower_id=s.id, followed_id=u.id))
    db.session.commit()
    return s


def test_spam_detector_flags_a_link_spammer_with_reasons(world, make_user):
    s = make_spammer(world, make_user)
    good = world["users"]["bio2"]
    db.session.add(Post(user_id=good.id, title="Useful paper", content="See https://arxiv.org/abs/2101.00001 for docking"))
    db.session.add(Post(user_id=good.id, title="Another", content="Code at https://github.com/example/dock"))
    db.session.add(Post(user_id=good.id, title="Third", content="Preprint https://doi.org/10.1/abc is relevant"))
    db.session.commit()
    df = spam.member_features()
    assert df.loc[good.id, "links_share"] == 0.0          # scholarly/code links are trusted
    scored = spam.score_members(df)
    assert bool(scored.loc[s.id, "flagged"]) and scored.loc[s.id, "kind"] == "spam"
    assert not scored.loc[[u.id for u in world["users"].values()], "flagged"].any()
    assert any("external links" in r for r in scored.loc[s.id, "reasons"])


def test_flag_review_confirm_deactivates_and_reruns_keep_status(world, make_user):
    s = make_spammer(world, make_user)
    admin = make_user("boss", role="admin")
    spam.run_spam_detection(log=lambda *_: None)
    flag = SpamFlag.query.filter_by(user_id=s.id).one()
    spam.review_flag(flag, "dismiss", admin)
    spam.run_spam_detection(log=lambda *_: None)          # must not re-open a reviewed flag
    assert SpamFlag.query.filter_by(user_id=s.id).one().status == "dismissed"
    spam.review_flag(flag, "confirm", admin)
    assert db.session.get(User, s.id).active is False
    assert trends.excluded_user_ids() == {s.id}


def test_admin_pages_are_admin_only_and_review_works(client, world, make_user):
    s = make_spammer(world, make_user)
    admin = make_user("boss", role="admin")
    member = world["users"]["bio1"]
    login(client, member)
    for url in ("/admin/monitoring", "/admin/analytics"):
        assert client.get(url).status_code == 403
    assert client.post("/admin/monitoring/run").status_code == 403
    client.post("/logout")
    login(client, admin)
    assert client.post("/admin/monitoring/run").status_code == 302
    page = client.get("/admin/monitoring").data
    assert b"Promo" in page and b"external links" in page
    flag = SpamFlag.query.filter_by(user_id=s.id).one()
    r = client.post(f"/admin/flags/{flag.id}/confirm", data={"next": "https://evil.example/"})
    assert r.status_code == 302 and "evil" not in r.headers["Location"]
    assert db.session.get(User, s.id).active is False
    assert client.post(f"/admin/flags/{flag.id}/explode").status_code == 400


# ---------------------------------------------------------------------------
# F8: research assistant
# ---------------------------------------------------------------------------
def test_sentence_splitter_keeps_abbreviations_and_fixes_missing_spaces():
    text = "Docking ranks ligands, e.g. small molecules. Smith et al. 2020 agree.It works well in practice today."
    assert assistant.split_sentences(text) == ["Docking ranks ligands, e.g. small molecules.",
                                               "Smith et al. 2020 agree.", "It works well in practice today."]


def test_answer_is_grounded_and_cited(world):
    q = "Which docking simulations rank small molecules binding to protein targets?"
    a = assistant.answer_question(q, store=False)
    assert a.mode == "extractive" and a.answered
    docking = world["papers"][BIO[1][0]].id
    assert docking in a.citations and a.citations[docking] == 1
    for p in a.passages:  # every quoted passage really is in the cited abstract
        assert p.text in a.papers[p.paper_id].abstract
        assert f"{p.text} [{p.number}]" in a.text


def test_assistant_abstains_when_library_has_no_answer(world):
    a = assistant.answer_question("Who won the cricket world cup final?", store=False)
    assert a.mode == "none" and not a.citations and "could not find enough material" in a.text


def test_scope_my_library_only_uses_my_saved_papers(world):
    law1 = world["users"]["law1"]  # saved only the DPDP paper
    a = assistant.answer_question("How does the DPDP Act regulate personal data processing and consent?",
                                  scope="mine", user=law1, store=False)
    assert set(a.citations) == {world["papers"][LAW[0][0]].id}


def test_llm_answer_is_validated_and_falls_back(app, world, monkeypatch):
    assert assistant.validate_llm_answer("Docking ranks molecules [1]. Unsupported claim. Also [7].", {1, 2}) == \
        "Docking ranks molecules [1]."
    assert assistant.validate_llm_answer("INSUFFICIENT", {1}) is None
    app.config["OLLAMA_ENABLED"] = True
    try:
        def boom(*a, **k):
            raise assistant.requests.ConnectionError("no ollama")
        monkeypatch.setattr(assistant.requests, "post", boom)
        a = assistant.answer_question("Which docking simulations rank small molecules binding to protein targets?",
                                      store=False)
        assert a.mode == "extractive" and "unavailable" in a.note
    finally:
        app.config["OLLAMA_ENABLED"] = False


def test_highlight_escapes_html():
    html = str(assistant.highlight("<script>x</script> docking works", "docking"))
    assert "<script>" not in html and "<mark>docking</mark>" in html


def test_assistant_page_stores_question_and_logs_event(client, world):
    u = world["users"]["bio2"]
    login(client, u)
    r = client.post("/assistant", data={"q": "Which docking simulations rank small molecules binding to protein targets?",
                                        "scope": "all"})
    assert r.status_code == 200 and b'id="source-1"' in r.data and b"[1]" in r.data
    row = AssistantQuery.query.filter_by(user_id=u.id).one()
    assert row.mode == "extractive" and row.citations
    assert ActivityEvent.query.filter_by(user_id=u.id, event_type="ask").count() == 1
    assert b"Please type a question" in client.post("/assistant", data={"q": "hi"}).data


# ---------------------------------------------------------------------------
# F9: warehouse + analytics dashboard
# ---------------------------------------------------------------------------
def test_warehouse_reconciles_with_app_database(world):
    u = world["users"]["bio1"]
    post = Post.query.filter_by(title="Docking software recommendations").first()
    db.session.add(PostAttachment(post_id=post.id, paper_id=world["papers"][BIO[1][0]].id))
    db.session.add(Comment(post_id=post.id, user_id=world["users"]["law1"].id, content="AutoDock Vina"))
    add_event(u, "view", "paper", world["papers"][BIO[0][0]].id)
    add_event(u, "save", "paper", world["dup"].id)
    db.session.commit()
    meta = warehouse.build_warehouse(log=lambda *_: None)
    assert meta["rows"]["fact_activity"] == ActivityEvent.query.count()
    con = warehouse.connect()
    try:
        assert con.execute("SELECT COUNT(*) FROM dim_member").fetchone()[0] == User.query.count()
        # the save of a merged duplicate is attributed to the canonical paper
        keys = {r[0] for r in con.execute("SELECT paper_key FROM fact_activity WHERE paper_key IS NOT NULL").fetchall()}
        assert keys == {world["papers"][BIO[0][0]].id}
        assert con.execute("SELECT COUNT(*) FROM fact_interaction WHERE kind='comment'").fetchone()[0] == 1
    finally:
        con.close()


def test_dashboard_levels_and_drill_down(client, world, make_user):
    u = world["users"]["bio1"]
    for d in range(10):
        add_event(u, "view", "paper", world["papers"][BIO[0][0]].id, datetime(2026, 8, 1) + timedelta(days=d))
    db.session.commit()
    warehouse.build_warehouse(log=lambda *_: None)
    uni = analytics.dashboard(analytics.Filters())
    assert uni["level"] == "university" and uni["kpis"]["views"] == 10
    assert {"department": "Biotechnology", "topic": "drug-discovery", "units": 10.0} in uni["matrix"]
    dept = analytics.dashboard(analytics.Filters(dept="Biotechnology"))
    assert dept["members"][0]["name"] == u.name
    topic = analytics.dashboard(analytics.Filters(dept="Biotechnology", topic="drug-discovery"))
    assert topic["level"] == "topic" and topic["topics_time"]["series"][0]["name"] == u.name
    member = analytics.dashboard(analytics.Filters(member=u.id))
    assert member["detail"]["topics"][0]["topic"] == "drug-discovery"
    none = analytics.dashboard(analytics.Filters(start="2027-01", end="2027-02"))
    assert none["kpis"]["views"] == 0

    admin = make_user("boss", role="admin")
    login(client, admin)
    for url in ("/admin/analytics", "/admin/analytics?dept=Biotechnology",
                "/admin/analytics?dept=Biotechnology&topic=drug-discovery", f"/admin/analytics?member={u.id}",
                "/admin/analytics?basis=people"):
        r = client.get(url)
        assert r.status_code == 200, url
    assert b'data-chart="heatmap"' in client.get("/admin/analytics").data
    assert client.post("/admin/analytics/refresh").status_code == 302


def test_flagged_accounts_are_left_out_of_analytics(world, make_user):
    s = make_spammer(world, make_user)
    for k in range(30):
        add_event(s, "view", "paper", world["papers"][LAW[0][0]].id, datetime(2026, 9, 1, 2, k))
    db.session.commit()
    run_monitoring(log=lambda *_: None)
    warehouse.build_warehouse(log=lambda *_: None)
    assert analytics.dashboard(analytics.Filters())["kpis"]["views"] == 0
    assert analytics.dashboard(analytics.Filters(include_flagged=True))["kpis"]["views"] == 30


def test_topic_clustering_groups_related_topics():
    import numpy as np
    names = ["a1", "a2", "b1", "b2"]
    vecs = np.array([[1, 0.1, 0], [0.9, 0.2, 0], [0, 0.1, 1], [0, 0.2, 0.9]], dtype=float)
    vecs /= np.linalg.norm(vecs, axis=1, keepdims=True)
    _, labels, _ = analytics.cluster_topics(names, vecs, k=2)
    assert labels[0] == labels[1] and labels[2] == labels[3] and labels[0] != labels[2]


def test_member_pages_work_on_an_empty_platform(client, make_user):
    u = make_user("solo")
    login(client, u)
    for url in ("/trends", "/assistant", "/feed"):
        assert client.get(url).status_code == 200, url
    assert client.post("/assistant", data={"q": "graph neural networks for molecules"}).status_code == 200


def test_busy_but_well_liked_member_is_not_flagged_and_stale_open_flags_are_withdrawn(world, make_user):
    star = world["users"]["bio1"]
    target = Post.query.first()
    voters = [make_user(f"fan{i}") for i in range(6)]
    for i in range(40):  # far more content than anyone else, but every item is upvoted by others
        post = Post(user_id=star.id, title=f"Seminar notes {i}", content=f"Notes from seminar {i} on protein docking")
        db.session.add(post)
        db.session.flush()
        for v in voters:
            db.session.add(Upvote(user_id=v.id, target_type="post", target_id=post.id))
    db.session.add(Comment(post_id=target.id, user_id=star.id, content="Great point about docking"))
    db.session.add(SpamFlag(user_id=star.id, score=0.6, reason="old rule", status="open"))
    reviewed = world["users"]["law2"]
    db.session.add(SpamFlag(user_id=reviewed.id, score=0.6, reason="old rule", status="dismissed"))
    db.session.commit()
    scored = spam.run_spam_detection(log=lambda *_: None)
    assert not bool(scored.loc[star.id, "flagged"])
    assert SpamFlag.query.filter_by(user_id=star.id).count() == 0          # unreviewed stale flag withdrawn
    assert SpamFlag.query.filter_by(user_id=reviewed.id).one().status == "dismissed"  # reviewed flag kept
