"""F3: library - identifiers, add by DOI/arXiv/URL, save counts, notes, collections, also-saved."""
import pytest

import modules.metadata as md
from conftest import login
from models import ActivityEvent, Collection, CollectionItem, Paper, PaperSource, SavedPaper, db
from modules.recommendations import also_saved


# ---------------------------------------------------------------------------
# Identifier parsing (pure functions, no network)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("text,expected", [
    ("10.1038/nature14539", ("doi", "10.1038/nature14539")),
    ("https://doi.org/10.1145/3292500.3330701", ("doi", "10.1145/3292500.3330701")),
    ("doi:10.1000/XYZ", ("doi", "10.1000/xyz")),
    ("1706.03762", ("arxiv", "1706.03762")),
    ("arXiv:1706.03762v5", ("arxiv", "1706.03762")),
    ("https://arxiv.org/abs/2101.00001v2", ("arxiv", "2101.00001")),
    ("https://arxiv.org/pdf/2101.00001.pdf", ("arxiv", "2101.00001")),
    ("hep-th/9901001", ("arxiv", "hep-th/9901001")),
    ("https://blog.example.com/post", ("url", "https://blog.example.com/post")),
    ("just some words", (None, None)),
    ("", (None, None)),
])
def test_parse_identifier(text, expected):
    assert md.parse_identifier(text) == expected


def test_reconstruct_abstract():
    assert md.reconstruct_abstract({"Deep": [0], "learning": [1, 3], "is": [2]}) == "Deep learning is learning"
    assert md.reconstruct_abstract(None) is None


# ---------------------------------------------------------------------------
# Adding items (network calls are replaced by fakes)
# ---------------------------------------------------------------------------
FAKE_DOI_RECORD = {
    "title": "Deep learning", "authors": "Y. LeCun, Y. Bengio, G. Hinton", "abstract": "Deep learning allows...",
    "doi": "10.1038/nature14539", "openalex_id": "W1", "publication_year": 2015, "item_type": "paper",
    "source": "openalex", "external_id": "W1",
}


def test_add_by_doi(logged_in, monkeypatch):
    client, alice = logged_in
    monkeypatch.setattr(md, "lookup_doi", lambda doi: dict(FAKE_DOI_RECORD))
    resp = client.post("/library/add", data={"identifier": "https://doi.org/10.1038/NATURE14539", "note": "classic"})
    assert resp.status_code == 302
    paper = Paper.query.one()
    assert paper.title == "Deep learning" and paper.doi == "10.1038/nature14539"
    assert PaperSource.query.filter_by(paper_id=paper.id, source="openalex").count() == 1
    saved = SavedPaper.query.one()
    assert saved.user_id == alice.id and saved.note == "classic"
    assert ActivityEvent.query.filter_by(event_type="save").count() == 1

    # Adding the same DOI again reuses the paper and does not duplicate the save.
    client.post("/library/add", data={"identifier": "10.1038/nature14539"})
    assert Paper.query.count() == 1 and SavedPaper.query.count() == 1


def test_add_by_arxiv(logged_in, monkeypatch):
    client, _ = logged_in
    monkeypatch.setattr(md, "lookup_arxiv", lambda aid: {
        "title": "Attention Is All You Need", "authors": "A. Vaswani", "arxiv_id": aid,
        "url": f"https://arxiv.org/abs/{aid}", "item_type": "paper", "source": "arxiv", "external_id": aid})
    client.post("/library/add", data={"identifier": "arXiv:1706.03762v7"})
    assert Paper.query.one().arxiv_id == "1706.03762"


def test_add_link_with_manual_title(logged_in, monkeypatch):
    client, _ = logged_in
    monkeypatch.setattr(md, "lookup_url_title", lambda url: None)
    resp = client.post("/library/add", data={"identifier": "https://blog.example.com/x"})
    assert resp.status_code == 400 and b"type a title" in resp.data
    client.post("/library/add", data={"identifier": "https://blog.example.com/x", "title": "Nice blog post"})
    paper = Paper.query.one()
    assert paper.item_type == "link" and paper.title == "Nice blog post"


def test_add_when_offline_shows_friendly_error(logged_in, monkeypatch):
    client, _ = logged_in

    def offline(_doi):
        raise md.LookupError_("Could not reach api.openalex.org")
    monkeypatch.setattr(md, "lookup_doi", offline)
    resp = client.post("/library/add", data={"identifier": "10.1000/abc"})
    assert resp.status_code == 400 and b"Could not reach" in resp.data
    # ...but works with a manual title
    client.post("/library/add", data={"identifier": "10.1000/abc", "title": "Offline paper"})
    assert Paper.query.one().doi == "10.1000/abc"


def test_invalid_identifier(logged_in):
    client, _ = logged_in
    resp = client.post("/library/add", data={"identifier": "hello world"})
    assert resp.status_code == 400 and b"valid DOI" in resp.data


# ---------------------------------------------------------------------------
# Saving, university library counts, notes, collections
# ---------------------------------------------------------------------------
def make_paper(title):
    p = Paper(title=title, item_type="paper")
    db.session.add(p)
    db.session.commit()
    return p


def test_university_library_save_counts(client, make_user):
    p1, p2 = make_paper("Popular paper"), make_paper("Niche paper")
    users = [make_user(n) for n in ("u1", "u2", "u3")]
    for u in users:
        login(client, u)
        client.post(f"/papers/{p1.id}/save")
        client.post(f"/papers/{p1.id}/save")  # double click must not double count
        client.post("/logout")
    login(client, users[0])
    client.post(f"/papers/{p2.id}/save")

    assert SavedPaper.query.filter_by(paper_id=p1.id).count() == 3
    page = client.get("/library").data.decode()
    assert "Saved by 3 members" in page and "Saved by 1 member" in page
    assert page.index("Popular paper") < page.index("Niche paper")  # most-saved first
    detail = client.get(f"/papers/{p1.id}").data.decode()
    assert "<strong>3</strong>" in detail and "members saved this" in detail


def test_unsave(logged_in):
    client, _ = logged_in
    p = make_paper("Temp")
    client.post(f"/papers/{p.id}/save")
    client.post(f"/papers/{p.id}/unsave")
    assert SavedPaper.query.count() == 0
    assert b"The library is empty" in client.get("/library").data


def test_private_notes(client, make_user):
    alice, bob = make_user("alice"), make_user("bob")
    p = make_paper("Paper with notes")
    login(client, alice)
    client.post(f"/papers/{p.id}/save")
    saved = SavedPaper.query.one()
    client.post(f"/saved/{saved.id}/note", data={"note": "my secret thoughts"})
    db.session.refresh(saved)
    assert saved.note == "my secret thoughts"
    client.post("/logout")

    login(client, bob)
    assert b"my secret thoughts" not in client.get(f"/papers/{p.id}").data  # not visible to others
    assert client.post(f"/saved/{saved.id}/note", data={"note": "hacked"}).status_code == 404
    db.session.refresh(saved)
    assert saved.note == "my secret thoughts"


def test_collections(client, make_user):
    alice, bob = make_user("alice"), make_user("bob")
    p = make_paper("Collected paper")
    login(client, alice)
    client.post("/collections/new", data={"name": "Thesis"})
    col = Collection.query.one()
    client.post(f"/collections/{col.id}/add", data={"paper_id": p.id})  # also saves it
    assert SavedPaper.query.count() == 1 and CollectionItem.query.count() == 1
    assert b"Collected paper" in client.get(f"/my-library?collection={col.id}").data

    client.post("/collections/new", data={"name": "Thesis"})  # duplicate name rejected
    assert Collection.query.count() == 1

    client.post(f"/collections/{col.id}/remove/{p.id}")
    assert CollectionItem.query.count() == 0 and SavedPaper.query.count() == 1
    client.post("/logout")

    login(client, bob)  # others cannot see or modify Alice's collection
    assert client.get(f"/my-library?collection={col.id}").status_code == 404
    assert client.post(f"/collections/{col.id}/delete").status_code == 404
    assert client.post(f"/collections/{col.id}/add", data={"paper_id": p.id}).status_code == 404


def test_delete_collection_keeps_saved_items(logged_in):
    client, _ = logged_in
    p = make_paper("Keep me")
    client.post("/collections/new", data={"name": "Temp"})
    col = Collection.query.one()
    client.post(f"/collections/{col.id}/add", data={"paper_id": p.id})
    client.post(f"/collections/{col.id}/delete")
    assert Collection.query.count() == 0 and SavedPaper.query.count() == 1


def test_also_saved(app, make_user):
    a, b, c = make_paper("A"), make_paper("B"), make_paper("C")
    u1, u2 = make_user("u1"), make_user("u2")
    for user, papers in ((u1, [a, b, c]), (u2, [a, b])):
        for p in papers:
            db.session.add(SavedPaper(user_id=user.id, paper_id=p.id))
    db.session.commit()
    result = [(p.title, n) for p, n in also_saved(a.id)]
    assert result == [("B", 2), ("C", 1)]


def test_paper_detail_and_browse(logged_in):
    client, _ = logged_in
    p = make_paper("Browsable paper")
    assert b"Browsable paper" in client.get("/papers?q=browsable").data
    assert client.get(f"/papers/{p.id}").status_code == 200
    assert client.get("/papers/9999").status_code == 404
