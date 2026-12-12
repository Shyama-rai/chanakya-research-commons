"""F4 ingestion tests. All HTTP calls are faked, so no internet is needed and no API budget is used."""
import json
import os

import pandas as pd
import pytest

from models import (Author, Citation, IngestionRun, IngestionWatermark, Paper, PaperAuthor, PaperSource, RssFeed,
                    db)
from modules import ingestion as ing

TOPIC = [("Computer Science and Engineering", "machine-learning", "machine learning", "cs.LG")]


def openalex_work(wid, title, year, refs=(), arxiv=None, doi=None):
    return {
        "id": f"https://openalex.org/{wid}",
        "ids": {"doi": f"https://doi.org/{doi}" if doi else (f"https://doi.org/10.48550/arxiv.{arxiv}" if arxiv else None)},
        "display_name": title, "publication_year": year, "publication_date": f"{year}-03-01",
        "authorships": [{"author": {"id": "https://openalex.org/A1", "display_name": "Ada Lovelace"}},
                        {"author": {"id": "https://openalex.org/A2", "display_name": "Alan Turing"}}],
        "abstract_inverted_index": {"We": [0], "study": [1], title.split()[0]: [2]},
        "referenced_works": [f"https://openalex.org/{r}" for r in refs],
        "cited_by_count": 5, "primary_location": {"source": {"display_name": "Journal X"}}, "locations": [],
        "concepts": [], "type": "article",
    }


OPENALEX_PAGE = json.dumps({"meta": {}, "results": [
    openalex_work("W1", "Graph learning methods", 2021, refs=["W2", "W999"], arxiv="2101.00001"),
    openalex_work("W2", "Foundations of graphs", 2019, doi="10.1000/found"),
]}).encode()

ARXIV_FEED = b"""<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom" xmlns:arxiv="http://arxiv.org/schemas/atom">
  <entry><id>http://arxiv.org/abs/2101.00001v2</id><published>2021-01-01T00:00:00Z</published>
    <title>Graph learning methods</title><summary>We study graphs.</summary>
    <author><name>Ada Lovelace</name></author></entry>
  <entry><id>http://arxiv.org/abs/2305.12345v1</id><published>2023-05-20T00:00:00Z</published>
    <title>A brand new preprint</title><summary>Something new.</summary>
    <author><name>Grace Hopper</name></author></entry>
</feed>"""

RSS_FEED = b"""<?xml version="1.0"?><rss version="2.0"><channel><title>News</title>
<item><title>AI news &amp; views</title><link>https://news.example.org/a</link><guid>news-a</guid>
<description>&lt;p&gt;Big &lt;b&gt;AI&lt;/b&gt; story&lt;/p&gt;</description><pubDate>Mon, 02 Nov 2026 10:00:00 GMT</pubDate></item>
</channel></rss>"""


class FakeResponse:
    def __init__(self, status=200, content=b"", headers=None):
        self.status_code, self.content, self.headers = status, content, headers or {}
        self.text = content.decode("utf-8", "ignore")


class FakeClient:
    """Returns queued responses and records every call."""

    def __init__(self, responses):
        self.responses, self.calls = list(responses), []

    def get(self, url, params=None, headers=None):
        self.calls.append({"url": url, "params": params or {}, "headers": headers or {}})
        return self.responses.pop(0)


@pytest.fixture
def dirs(app, tmp_path):
    app.config["RAW_DIR"] = str(tmp_path / "raw")
    app.config["PROCESSED_DIR"] = str(tmp_path / "processed")
    return tmp_path


def quiet(*_a, **_k):
    pass


# ---------------------------------------------------------------------------
def test_polite_client_retries_then_succeeds():
    sleeps = []
    client = ing.PoliteClient(min_interval=0, max_retries=3, sleep=sleeps.append)
    queue = [FakeResponse(429, headers={"Retry-After": "7"}), FakeResponse(503), FakeResponse(200, b"ok")]
    client.session.get = lambda *a, **k: queue.pop(0)
    resp = client.get("https://api.example.org/x")
    assert resp.status_code == 200 and client.attempts == 3
    assert sleeps == [7.0, 4.0]  # honours Retry-After, then exponential backoff (2**2)


def test_polite_client_gives_up():
    client = ing.PoliteClient(min_interval=0, max_retries=2, sleep=lambda s: None)
    client.session.get = lambda *a, **k: FakeResponse(429)
    with pytest.raises(ing.FetchError, match="gave up after 3 attempts"):
        client.get("https://api.example.org/x")


def test_openalex_fetch_stores_raw_and_loads(app, dirs):
    app.config["OPENALEX_API_KEY"] = "SECRET-KEY-123"
    client = FakeClient([FakeResponse(200, OPENALEX_PAGE)])
    stats = ing.fetch_openalex({"openalex": client}, TOPIC, per_topic=40, log=quiet)
    app.config["OPENALEX_API_KEY"] = ""

    assert stats["new"] == 2
    entry = ing.read_manifest()[0]
    with open(os.path.join(dirs, "raw", entry["file"]), "rb") as fh:
        assert fh.read() == OPENALEX_PAGE                      # raw response kept byte-for-byte
    assert "SECRET-KEY-123" not in json.dumps(entry)            # API key never written to disk
    assert client.calls[0]["params"]["api_key"] == "SECRET-KEY-123"

    p1 = Paper.query.filter_by(openalex_id="W1").one()
    assert p1.arxiv_id == "2101.00001" and p1.doi is None      # arXiv DOI converted to arXiv ID
    assert p1.abstract.startswith("We study")
    assert [t.name for t in p1.tags] == ["machine-learning"]
    assert PaperAuthor.query.filter_by(paper_id=p1.id).count() == 2
    assert Author.query.count() == 2                            # same OpenAlex author IDs reused
    p2 = Paper.query.filter_by(openalex_id="W2").one()
    assert Citation.query.filter_by(citing_id=p1.id, cited_id=p2.id).count() == 1
    edges = pd.read_parquet(os.path.join(dirs, "processed", "citation_edges.parquet"))
    assert len(edges) == 2                                      # W999 (not in corpus) kept in Parquet
    assert IngestionRun.query.one().status == "success"
    assert IngestionWatermark.query.filter_by(source="openalex", scope="machine-learning").one().last_value == "2021-03-01"


def test_incremental_refresh_uses_watermark_and_skips_known(app, dirs):
    ing.fetch_openalex({"openalex": FakeClient([FakeResponse(200, OPENALEX_PAGE)])}, TOPIC, 40, log=quiet)
    client = FakeClient([FakeResponse(200, OPENALEX_PAGE)])
    stats = ing.fetch_openalex({"openalex": client}, TOPIC, 40, log=quiet)
    assert "from_publication_date:2021-03-01" in client.calls[0]["params"]["filter"]
    assert stats["new"] == 0 and Paper.query.count() == 2      # nothing duplicated


def test_arxiv_merges_with_openalex_record(app, dirs):
    ing.fetch_openalex({"openalex": FakeClient([FakeResponse(200, OPENALEX_PAGE)])}, TOPIC, 40, log=quiet)
    client = FakeClient([FakeResponse(200, ARXIV_FEED)])
    stats = ing.fetch_arxiv({"arxiv": client}, TOPIC, 15, log=quiet)
    assert stats["new"] == 1                                    # only the brand-new preprint
    merged = Paper.query.filter_by(arxiv_id="2101.00001").one()
    assert {s.source for s in merged.sources} == {"openalex", "arxiv"}
    assert Paper.query.count() == 3
    # second run asks arXiv only for newer submissions
    client2 = FakeClient([FakeResponse(200, ARXIV_FEED)])
    ing.fetch_arxiv({"arxiv": client2}, TOPIC, 15, log=quiet)
    assert "submittedDate:[202305200000 TO" in client2.calls[0]["params"]["search_query"]


def test_rss_etag_and_not_modified(app, dirs):
    from modules import catalog
    feeds = catalog.RSS_FEEDS
    catalog_feed = [("Test feed", "https://news.example.org/rss", "machine-learning")]
    ing.RSS_FEEDS = catalog_feed
    try:
        client = FakeClient([FakeResponse(200, RSS_FEED, {"ETag": '"v1"'})])
        stats = ing.fetch_rss({"rss": client}, log=quiet)
        assert stats["new"] == 1
        article = Paper.query.one()
        assert article.item_type == "article" and article.title == "AI news & views"
        assert article.abstract == "Big AI story"               # HTML stripped
        client2 = FakeClient([FakeResponse(304)])
        ing.fetch_rss({"rss": client2}, log=quiet)
        assert client2.calls[0]["headers"]["If-None-Match"] == '"v1"'
        assert IngestionRun.query.order_by(IngestionRun.id.desc()).first().status == "not_modified"
        assert RssFeed.query.count() == 1 and Paper.query.count() == 1
    finally:
        ing.RSS_FEEDS = feeds


def test_semantic_scholar_rate_limit_is_handled(app, dirs):
    two_topics = TOPIC + [("Law", "ai-regulation", "ai law", None)]
    client = FakeClient([])

    def refuse(*_a, **_k):
        raise ing.FetchError("api.semanticscholar.org: gave up after 3 attempts (HTTP 429)")
    client.get = refuse
    stats = ing.fetch_semantic_scholar({"semantic_scholar": client}, two_topics, 10, log=quiet)
    assert sum(stats.values()) == 0
    runs = IngestionRun.query.all()
    assert len(runs) == 1 and runs[0].status == "failed"        # stopped after the first refusal


def test_rebuild_from_raw_reproduces_database(app, dirs):
    ing.fetch_openalex({"openalex": FakeClient([FakeResponse(200, OPENALEX_PAGE)])}, TOPIC, 40, log=quiet)
    ing.fetch_arxiv({"arxiv": FakeClient([FakeResponse(200, ARXIV_FEED)])}, TOPIC, 15, log=quiet)
    before = (Paper.query.count(), PaperSource.query.count(), Citation.query.count(), PaperAuthor.query.count())

    db.session.remove()  # end the open read transaction: on PostgreSQL DROP TABLE would wait for it forever
    db.drop_all()
    db.create_all()
    assert Paper.query.count() == 0
    ing.rebuild_from_raw(log=quiet)
    after = (Paper.query.count(), PaperSource.query.count(), Citation.query.count(), PaperAuthor.query.count())
    assert after == before
    assert IngestionWatermark.query.filter_by(source="arxiv").one().last_value == "2023-05-20"


def test_export_processed(app, dirs):
    ing.fetch_openalex({"openalex": FakeClient([FakeResponse(200, OPENALEX_PAGE)])}, TOPIC, 40, log=quiet)
    ing.export_processed(log=quiet)
    out = os.path.join(dirs, "processed")
    assert len(pd.read_parquet(os.path.join(out, "papers.parquet"))) == 2
    assert len(pd.read_parquet(os.path.join(out, "paper_authors.parquet"))) == 4
    assert set(pd.read_parquet(os.path.join(out, "paper_topics.parquet"))["topic"]) == {"machine-learning"}
    assert len(pd.read_parquet(os.path.join(out, "citations.parquet"))) == 1


def test_failed_request_is_recorded(app, dirs):
    client = FakeClient([FakeResponse(400, b'{"error": "bad filter"}')])
    ing.fetch_openalex({"openalex": client}, TOPIC, 40, log=quiet)
    run = IngestionRun.query.one()
    assert run.status == "failed" and "HTTP 400" in run.message
    assert Paper.query.count() == 0 and ing.read_manifest() == []


def test_upsert_never_steals_unique_ids(app):
    from modules.metadata import upsert_paper
    a, _ = upsert_paper({"title": "A", "doi": "10.1/a", "source": "x", "external_id": "a"})
    b, _ = upsert_paper({"title": "B", "openalex_id": "W5", "source": "y", "external_id": "b"})
    # A record claiming A's DOI and B's OpenAlex ID must not crash or move W5 to paper A.
    c, status = upsert_paper({"title": "A", "doi": "10.1/a", "openalex_id": "W5", "source": "z", "external_id": "c"})
    db.session.commit()
    assert c.id == a.id and a.openalex_id is None and b.openalex_id == "W5"
