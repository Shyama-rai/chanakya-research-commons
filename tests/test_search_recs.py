"""F5 search + ranking and F6 recommendations on a small hand-made world."""
import pytest

from conftest import login
from models import (ActivityEvent, Citation, FollowUser, Paper, PaperSource, Post, SavedPaper, User, db)
from modules import ranking, recommendations as rec, search
from modules.utils import get_or_create_tags

BIO = [  # (title, abstract) about biology / drug discovery
    ("Graph neural networks for molecular property prediction", "Molecules as graphs; message passing predicts toxicity and solubility of drug candidates."),
    ("Virtual screening of drug candidates with docking", "Docking simulations rank small molecules binding to protein targets for drug discovery."),
    ("Protein structure prediction with deep learning", "Deep networks predict three dimensional protein folds from amino acid sequences."),
    ("CRISPR base editing reduces off-target effects", "Base editors change single nucleotides in genomes with fewer off target edits."),
]
LAW = [  # about law / privacy
    ("Data protection law and consent in India", "The DPDP Act regulates personal data processing and requires informed consent."),
    ("Algorithmic accountability and AI regulation", "Regulating artificial intelligence systems requires audits, transparency and liability rules."),
    ("Copyright for AI generated works", "Courts debate whether works produced by generative models can receive copyright protection."),
    ("Privacy rights and surveillance technology", "Facial recognition surveillance raises privacy concerns under constitutional law."),
]


@pytest.fixture
def world(app, make_user):
    bio_tag, law_tag = get_or_create_tags(["drug-discovery", "data-privacy-law"])
    papers = {}
    for i, (t, a) in enumerate(BIO + LAW):
        p = Paper(title=t, abstract=a, publication_year=2018 + i % 6, item_type="paper", source="openalex",
                  openalex_id=f"W{i}")
        p.tags = [bio_tag if i < len(BIO) else law_tag]
        db.session.add(p)
        db.session.flush()
        db.session.add(PaperSource(paper_id=p.id, source="openalex", external_id=f"W{i}"))
        papers[t] = p
    # A near-duplicate of the first bio paper from another source, already merged.
    dup = Paper(title="graph neural networks for molecular property prediction (preprint)", item_type="paper",
                abstract=BIO[0][1], canonical_id=papers[BIO[0][0]].id)
    db.session.add(dup)
    db.session.flush()
    db.session.add(PaperSource(paper_id=dup.id, source="arxiv", external_id="2101.0001"))
    users = {}
    for name, dept, tag, text in [
            ("bio1", "Biotechnology", bio_tag, "drug discovery with molecules and proteins"),
            ("bio2", "Biotechnology", bio_tag, "computational drug discovery and docking"),
            ("bio3", "Biotechnology", bio_tag, "protein structure and molecules"),
            ("law1", "Law", law_tag, "data privacy law and AI regulation"),
            ("law2", "Law", law_tag, "copyright and privacy law")]:
        u = make_user(name, department=dept)
        u.research_interests = text
        u.tags = [tag]
        users[name] = u
    db.session.commit()
    # bio1..3 save the same pair (an association rule), law users save law papers
    for u in ("bio1", "bio2", "bio3"):
        for t in (BIO[0][0], BIO[1][0]):
            db.session.add(SavedPaper(user_id=users[u].id, paper_id=papers[t].id))
    db.session.add(SavedPaper(user_id=users["bio1"].id, paper_id=papers[BIO[2][0]].id))
    for u in ("law1", "law2"):
        db.session.add(SavedPaper(user_id=users[u].id, paper_id=papers[LAW[0][0]].id))
    db.session.add(Post(user_id=users["law1"].id, title="Consent under the DPDP Act",
                        content="How should universities collect consent for research data under the new privacy law?"))
    db.session.add(Post(user_id=users["bio2"].id, title="Docking software recommendations",
                        content="Which docking tool do you use for virtual screening of drug candidates?"))
    # citations: everyone cites the protein paper
    target = papers[BIO[2][0]].id
    for t in (BIO[0][0], BIO[1][0], BIO[3][0]):
        db.session.add(Citation(citing_id=papers[t].id, cited_id=target))
    db.session.commit()
    search.reset_indexes()
    return {"papers": papers, "users": users, "dup": dup}


# ---------------------------------------------------------------------------
# Search
# ---------------------------------------------------------------------------
def test_rrf_rewards_agreement():
    scores = search.rrf([[1, 2, 3], [2, 1, 4]])
    assert max(scores, key=scores.get) in (1, 2) and scores[1] == scores[2] and scores[3] > scores[4] * 0.99


def test_keyword_and_semantic_search(world):
    idx = search.get_index()
    first = world["papers"]["Virtual screening of drug candidates with docking"].id
    assert idx.keyword("papers", "docking")[0] == first
    # stemming: 'screenings' matches 'screening'
    assert first in idx.keyword("papers", "screenings")
    sem = idx.semantic("papers", "drug candidates molecules")
    bio_ids = {world["papers"][t].id for t, _ in BIO}
    assert set(sem[:3]) <= bio_ids
    assert idx.keyword("papers", "the of and") == []  # stop words only -> no crash, no results


def test_unified_search_panels_and_merged_sources(world):
    res = search.unified_search("graph neural networks molecular", per_panel=5)
    top = res["external"]["items"][0]
    assert top["paper"].title == BIO[0][0]
    assert top["sources"] == ["arxiv", "openalex"] and top["duplicates"] == 1   # duplicate shown once
    assert all(r["paper"].id != world["dup"].id for r in res["external"]["items"])
    assert top["save_count"] == 3
    assert {r["paper"].title for r in res["library"]["items"]} <= {BIO[0][0], BIO[1][0], BIO[2][0], LAW[0][0]}
    people = search.unified_search("data privacy law")["people"]["items"]
    assert people[0]["user"].department == "Law"
    posts = search.unified_search("consent privacy law")["posts"]["items"]
    assert posts[0]["post"].title == "Consent under the DPDP Act"


def test_search_filters_and_sort(world):
    res = search.unified_search("law privacy", filters={"topic": "data-privacy-law"})
    assert res["external"]["total"] >= 1
    assert all("data-privacy-law" in r["topics"] for r in res["external"]["items"])
    none = search.unified_search("law privacy", filters={"year_from": 2099})
    assert none["external"]["total"] == 0
    newest = search.unified_search("law privacy", sort="newest")["external"]["items"]
    years = [r["paper"].publication_year for r in newest]
    assert years == sorted(years, reverse=True)


def test_index_refreshes_when_data_changes(world):
    idx = search.get_index()
    assert idx.keyword("posts", "hackathon") == []
    db.session.add(Post(user_id=world["users"]["bio1"].id, title="Hackathon on protein design",
                        content="Join our weekend hackathon on protein design."))
    db.session.commit()
    idx = search.get_index(force_refresh=True)
    assert len(idx.keyword("posts", "hackathon")) == 1


def test_search_page(client, world):
    login(client, world["users"]["bio1"])
    assert client.get("/search").status_code == 200
    page = client.get("/search?q=drug+discovery+docking")
    assert page.status_code == 200
    html = page.data.decode()
    for panel in ("External sources", "Chanakya library", "People", "Discussions"):
        assert panel in html
    assert "Virtual screening of drug candidates" in html and "Found in: arxiv, openalex" in html
    assert ActivityEvent.query.filter_by(event_type="search", query_text="drug discovery docking").count() == 1
    assert client.get("/search?q=docking&mode=keyword&panel=external").status_code == 200
    assert client.get("/search?q=docking&mode=semantic&year_from=abc").status_code == 200  # bad input ignored


def test_live_search_route_and_cooldown(client, world, monkeypatch):
    calls = []
    monkeypatch.setattr("routes.search.live_search", lambda q: calls.append(q) or {"openalex_fetched": 3, "new": 1})
    login(client, world["users"]["bio1"])
    resp = client.post("/search/live", data={"q": "protein design"}, follow_redirects=True)
    assert b"3 results from OpenAlex" in resp.data
    resp = client.post("/search/live", data={"q": "protein design"}, follow_redirects=True)
    assert b"Please wait" in resp.data and calls == ["protein design"]


def test_pagerank_rewards_cited_papers(world):
    stats = ranking.compute_pagerank()
    assert stats["edges"] == 3
    cited = world["papers"][BIO[2][0]]
    db.session.refresh(cited)
    assert cited.pagerank == max(p.pagerank for p in Paper.query)
    db.session.refresh(world["dup"])
    assert world["dup"].pagerank == db.session.get(Paper, world["dup"].canonical_id).pagerank


# ---------------------------------------------------------------------------
# Recommendations
# ---------------------------------------------------------------------------
def test_paper_recommendations_follow_interests(world):
    bio1 = world["users"]["bio1"]
    recs = rec.recommend_papers_for(bio1, k=3)
    titles = [r["paper"].title for r in recs]
    saved = {BIO[0][0], BIO[1][0], BIO[2][0]}
    assert titles and not (set(titles) & saved)                  # never recommends what you saved
    assert titles[0] in {t for t, _ in BIO}                       # best suggestion is on-topic
    assert all(r["reason"] for r in recs)


def test_cold_start_uses_declared_interests(world, make_user):
    newbie = make_user("newbie", department="Law")
    newbie.research_interests = "privacy and data protection law"
    newbie.tags = get_or_create_tags(["data-privacy-law"])
    db.session.commit()
    search.get_index(force_refresh=True)
    recs = rec.recommend_papers_for(newbie, k=3)
    assert recs and all(r["paper"].title in {t for t, _ in LAW} for r in recs)


def test_association_rules_and_also_saved(world):
    user_items = {u: [i for i, _ in rows] for u, rows in rec.load_saves().items()}
    rules = rec.mine_association_rules(user_items, min_users=3)
    a, b = world["papers"][BIO[0][0]].id, world["papers"][BIO[1][0]].id
    pairs = {(r.antecedent, r.consequent) for r in rules.itertuples()}
    assert (a, b) in pairs and (b, a) in pairs
    assert rules.iloc[0]["confidence"] == 1.0
    also = rec.also_saved_for(a)
    assert also[0]["paper"].id == b and also[0]["kind"] == "rule"
    # Every item gets something, even one nobody saved (content-similarity fallback).
    lonely = world["papers"][LAW[3][0]].id
    assert rec.also_saved_for(lonely) and all(r["paper"].id != lonely for r in rec.also_saved_for(lonely))
    # Visiting the duplicate's id gives the same answer as its canonical paper.
    assert rec.also_saved_for(world["dup"].id)[0]["paper"].id == b


def test_people_recommendations(world):
    bio1 = world["users"]["bio1"]
    people = rec.recommend_people_for(bio1, k=3)
    assert people and people[0]["user"].department == "Biotechnology" and "drug-discovery" in people[0]["reason"]
    db.session.add(FollowUser(follower_id=bio1.id, followed_id=people[0]["user"].id))
    db.session.commit()
    search.get_index(force_refresh=True)
    again = [p["user"].id for p in rec.recommend_people_for(bio1, k=3)]
    assert people[0]["user"].id not in again and bio1.id not in again


def test_for_you_page_and_feed(client, world):
    login(client, world["users"]["law1"])
    page = client.get("/for-you").data.decode()
    assert "Papers you may want to read" in page and "People to connect with" in page
    assert client.get("/feed").status_code == 200
    detail = client.get(f"/papers/{world['papers'][BIO[0][0]].id}").data.decode()
    assert "Members who saved this also saved" in detail and "100% of members" in detail
    assert "Influence" in detail or "Found in" in detail


def test_empty_platform_does_not_crash(client, make_user):
    u = make_user("solo")
    login(client, u)
    assert client.get("/for-you").status_code == 200
    assert client.get("/feed").status_code == 200
    assert client.get("/search?q=anything").status_code == 200


def test_metrics():
    import sys, os
    sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "evaluation"))
    from common import ndcg_at_k, precision_at_k, prf, reciprocal_rank
    assert precision_at_k([1, 2, 3, 4], {2, 4}, 4) == 0.5
    assert reciprocal_rank([5, 2, 9], {2}) == 0.5
    assert ndcg_at_k([1, 2], {1}, 2) == 1.0 and ndcg_at_k([2, 1], {1}, 2) < 1.0
    assert prf({(1, 2), (3, 4)}, {(1, 2)})["precision"] == 0.5
