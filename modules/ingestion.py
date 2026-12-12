"""
F4 External content ingestion - an ELT pipeline.

  E  Extract   Call open scholarly APIs (OpenAlex, arXiv, Semantic Scholar) and RSS feeds.
               Every response is written to data/raw/ BYTE-FOR-BYTE, and indexed in
               data/raw/manifest.jsonl.                          ("bronze" layer)
  L  Load      Parse each raw file into records and upsert them into SQLite
               (papers, sources, authors, tags, citations). Identifier matching
               (DOI / arXiv ID / OpenAlex ID / S2 ID) stops duplicates.
  T  Transform Export clean, analysis-ready Parquet tables to data/processed/.
                                                                  ("silver" layer)

Incremental refresh: a watermark (newest publication date already fetched) is
kept per source + topic, so the next run only asks for newer items. RSS feeds
use HTTP ETag / Last-Modified, so an unchanged feed costs nothing.

Rebuild: because raw files are kept unchanged, the whole database can be
rebuilt from them with no network access (rebuild_from_raw).
"""
import hashlib
import json
import os
import re
import time
from collections import Counter, defaultdict
from datetime import datetime

import feedparser
import pandas as pd
import requests
from flask import current_app

from models import (Author, Citation, IngestionRun, IngestionWatermark, Paper, PaperAuthor, PaperSource,
                    RssFeed, Tag, db, paper_tags, utcnow)
from modules.catalog import RSS_FEEDS, all_topics
from modules.metadata import (USER_AGENT, normalize_person_name, parse_arxiv_entry, parse_openalex_work,
                              parse_rss_entry, parse_s2_paper, upsert_paper)
from modules.utils import get_or_create_tags

OPENALEX_URL = "https://api.openalex.org/works"
ARXIV_URL = "https://export.arxiv.org/api/query"
S2_URL = "https://api.semanticscholar.org/graph/v1/paper/search"
OPENALEX_SELECT = ("id,ids,doi,display_name,publication_year,publication_date,authorships,"
                   "abstract_inverted_index,referenced_works,cited_by_count,primary_location,locations,concepts,type")
S2_FIELDS = "title,abstract,externalIds,year,venue,authors,citationCount,url,publicationDate"
DEFAULT_FROM_DATE = "2015-01-01"
SECRET_PARAMS = {"api_key", "mailto"}  # never written to the manifest


class FetchError(Exception):
    pass


# ---------------------------------------------------------------------------
# Polite HTTP client: rate limiting + retries with exponential backoff
# ---------------------------------------------------------------------------
class PoliteClient:
    """
    * waits at least `min_interval` seconds between requests (each API publishes a limit),
    * retries on HTTP 429 (too many requests) and 5xx errors, doubling the wait each time
      (exponential backoff) and honouring the server's Retry-After header,
    * gives up after `max_retries` and raises FetchError.
    """
    RETRY_STATUS = {429, 500, 502, 503, 504}

    def __init__(self, min_interval=0.2, max_retries=4, backoff=2.0, timeout=40, headers=None, sleep=time.sleep):
        self.min_interval = min_interval
        self.max_retries = max_retries
        self.backoff = backoff
        self.timeout = timeout
        self.sleep = sleep
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": USER_AGENT, **(headers or {})})
        self._last = 0.0
        self.attempts = 0

    def get(self, url, params=None, headers=None):
        last_problem = "unknown error"
        for attempt in range(self.max_retries + 1):
            wait = self.min_interval - (time.monotonic() - self._last)
            if wait > 0:
                self.sleep(wait)
            self._last = time.monotonic()
            self.attempts += 1
            try:
                resp = self.session.get(url, params=params, headers=headers, timeout=self.timeout)
            except requests.RequestException as exc:
                resp, last_problem = None, exc.__class__.__name__
            else:
                if resp.status_code not in self.RETRY_STATUS:
                    return resp
                last_problem = f"HTTP {resp.status_code}"
            if attempt == self.max_retries:
                break
            delay = self.backoff ** (attempt + 1)
            if resp is not None and resp.headers.get("Retry-After", "").isdigit():
                delay = min(float(resp.headers["Retry-After"]), 60.0)
            self.sleep(delay)
        raise FetchError(f"{url.split('/')[2]}: gave up after {self.max_retries + 1} attempts ({last_problem})")


def make_clients():
    s2_headers = {}
    if current_app.config.get("SEMANTIC_SCHOLAR_API_KEY"):
        s2_headers["x-api-key"] = current_app.config["SEMANTIC_SCHOLAR_API_KEY"]
    return {
        "openalex": PoliteClient(min_interval=0.15),
        "arxiv": PoliteClient(min_interval=3.1),           # arXiv asks for 1 request / 3 s
        "semantic_scholar": PoliteClient(min_interval=1.1, max_retries=2, headers=s2_headers),
        "rss": PoliteClient(min_interval=0.5, max_retries=2),
    }


# ---------------------------------------------------------------------------
# Raw layer (bronze): store responses unchanged + manifest
# ---------------------------------------------------------------------------
def raw_dir():
    path = current_app.config["RAW_DIR"]
    os.makedirs(path, exist_ok=True)
    return path


def manifest_path():
    return os.path.join(raw_dir(), "manifest.jsonl")


def store_raw(source, label, content, ext, meta):
    """Write `content` (bytes, exactly as received) and append a manifest line. Returns the manifest entry."""
    now = datetime.now()
    rel_dir = f"{source}/{now:%Y-%m-%d}"
    os.makedirs(os.path.join(raw_dir(), rel_dir), exist_ok=True)
    safe = re.sub(r"[^A-Za-z0-9_\-]", "_", label)[:60]
    rel = f"{rel_dir}/{now:%H%M%S%f}_{safe}.{ext}"
    with open(os.path.join(raw_dir(), rel), "wb") as fh:
        fh.write(content)
    entry = {"file": rel, "source": source, "fetched_at": now.isoformat(timespec="seconds"),
             "sha256": hashlib.sha256(content).hexdigest(), "bytes": len(content), **meta}
    with open(manifest_path(), "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return entry


def read_manifest():
    if not os.path.exists(manifest_path()):
        return []
    with open(manifest_path(), encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


def public_params(params):
    return {k: v for k, v in (params or {}).items() if k not in SECRET_PARAMS}


# ---------------------------------------------------------------------------
# Parse raw file -> records
# ---------------------------------------------------------------------------
def parse_raw(entry, content):
    source = entry["source"]
    if source == "openalex":
        records = [parse_openalex_work(w) for w in json.loads(content).get("results") or []]
    elif source == "arxiv":
        feed = feedparser.parse(content)
        records = [parse_arxiv_entry(e) for e in feed.entries if "api/errors" not in (e.get("id") or "")]
    elif source == "semantic_scholar":
        records = [parse_s2_paper(i) for i in json.loads(content).get("data") or []]
    elif source == "rss":
        records = [parse_rss_entry(e, entry.get("feed_name")) for e in feedparser.parse(content).entries]
    else:
        raise ValueError(f"Unknown source {source}")
    for r in records:
        r["topic"] = entry.get("topic")
    return [r for r in records if r.get("title") and r.get("external_id")]


# ---------------------------------------------------------------------------
# Load records into the database
# ---------------------------------------------------------------------------
class AuthorResolver:
    """Exact author matching during load: by OpenAlex author ID, else by normalised name.
    (Fuzzy matching of name variants is done later, in F5 entity resolution.)"""

    def __init__(self):
        self.by_openalex = {a.openalex_id: a for a in Author.query.filter(Author.openalex_id.isnot(None))}
        self.by_name = {}
        for a in Author.query.filter(Author.openalex_id.is_(None)):
            self.by_name.setdefault(a.normalized_name, a)

    def resolve(self, detail):
        name = (detail.get("name") or "").strip()[:200]
        norm = normalize_person_name(name)
        oa = detail.get("openalex_id")
        if oa:
            author = self.by_openalex.get(oa)
            if author is None:
                author = Author(name=name, normalized_name=norm, openalex_id=oa, orcid=detail.get("orcid"))
                db.session.add(author)
                self.by_openalex[oa] = author
            return author
        author = self.by_name.get(norm)
        if author is None:
            author = Author(name=name, normalized_name=norm)
            db.session.add(author)
            self.by_name[norm] = author
        return author


def _attach(paper, record, resolver):
    if record.get("topic"):
        tag = get_or_create_tags([record["topic"]])[0]
        if tag not in paper.tags:
            paper.tags.append(tag)
    if record.get("author_details") and not PaperAuthor.query.filter_by(paper_id=paper.id).first():
        for pos, detail in enumerate(record["author_details"][:50]):
            if detail.get("name"):
                db.session.add(PaperAuthor(paper_id=paper.id, author=resolver.resolve(detail),
                                           raw_name=detail["name"][:200], position=pos))


def load_records(records):
    """Upsert records. Commits once per call; if that fails, retries record by record
    so one bad record cannot block the rest. Returns (Counter stats, citation edges)."""
    stats, edges = Counter(), []
    resolver = AuthorResolver()
    try:
        for rec in records:
            paper, status = upsert_paper(rec)
            _attach(paper, rec, resolver)
            stats[status] += 1
        db.session.commit()
    except Exception:
        db.session.rollback()
        stats = Counter()
        resolver = AuthorResolver()
        for rec in records:
            try:
                paper, status = upsert_paper(rec)
                _attach(paper, rec, resolver)
                db.session.commit()
                stats[status] += 1
            except Exception as exc:  # pragma: no cover - defensive
                db.session.rollback()
                stats["errors"] += 1
                current_app.logger.warning("Skipped record %r: %s", rec.get("title", "")[:60], exc)
                resolver = AuthorResolver()
    for rec in records:
        for cited in rec.get("referenced_works") or []:
            if rec.get("openalex_id"):
                edges.append((rec["openalex_id"], cited))
    return stats, edges


# ---------------------------------------------------------------------------
# Watermarks (incremental refresh) and run bookkeeping
# ---------------------------------------------------------------------------
def get_watermark(source, query):
    wm = IngestionWatermark.query.filter_by(source=source, scope=query).first()
    return wm.last_value if wm else None


def set_watermark(source, query, value, keep_max=True):
    wm = IngestionWatermark.query.filter_by(source=source, scope=query).first()
    if wm is None:
        wm = IngestionWatermark(source=source, scope=query, last_value=value)
        db.session.add(wm)
    elif not keep_max or not wm.last_value or (value and value > wm.last_value):
        wm.last_value = value
    db.session.commit()


def _advance_date_watermark(entry, records):
    today = utcnow().date().isoformat()
    # Ignore future-dated records (journals sometimes post-date issues) so the watermark never jumps ahead.
    dates = [d for d in (r["published_date"].isoformat() for r in records if r.get("published_date")) if d <= today]
    if dates and entry.get("topic") and entry["source"] in ("openalex", "arxiv"):
        set_watermark(entry["source"], entry["topic"], max(dates))


def start_run(source, query):
    run = IngestionRun(source=source, scope=query, status="running")
    db.session.add(run)
    db.session.commit()
    return run


def finish_run(run, status, stats=None, raw_path=None, message=None):
    stats = stats or Counter()
    run.status = status
    run.finished_at = utcnow()
    run.records_fetched = sum(v for k, v in stats.items() if k != "errors")
    run.records_new = stats.get("new", 0)
    run.records_updated = stats.get("updated", 0)
    run.raw_path = raw_path
    run.message = message
    db.session.commit()


def process_response(entry, content, run, log):
    """Shared by every source: parse -> load -> citations -> watermark -> finish the run."""
    records = parse_raw(entry, content)
    stats, edges = load_records(records)
    add_citation_edges(edges)
    _advance_date_watermark(entry, records)
    finish_run(run, "success", stats, entry["file"])
    log(f"  {entry['source']:16s} {str(entry.get('topic') or entry.get('feed_name')):32s} "
        f"fetched={len(records):3d} new={stats['new']:3d} updated={stats['updated']:3d}")
    return stats


# ---------------------------------------------------------------------------
# Extract: one function per source
# ---------------------------------------------------------------------------
def _openalex_auth_params():
    params = {}
    if current_app.config.get("OPENALEX_API_KEY"):
        params["api_key"] = current_app.config["OPENALEX_API_KEY"]
    mailto = current_app.config.get("OPENALEX_MAILTO", "")
    if mailto and "example.com" not in mailto:
        params["mailto"] = mailto
    return params


def fetch_openalex(clients, topics, per_topic, log=print):
    total = Counter()
    for _dept, slug, query, _cat in topics:
        since = get_watermark("openalex", slug) or DEFAULT_FROM_DATE
        params = {"search": query, "per-page": per_topic, "select": OPENALEX_SELECT,
                  "filter": f"has_abstract:true,type:article|preprint,from_publication_date:{since}",
                  **_openalex_auth_params()}
        run = start_run("openalex", slug)
        try:
            resp = clients["openalex"].get(OPENALEX_URL, params=params)
            if resp.status_code != 200:
                raise FetchError(f"HTTP {resp.status_code}: {resp.text[:200]}")
        except FetchError as exc:
            finish_run(run, "failed", message=str(exc))
            log(f"  openalex         {slug:32s} FAILED: {exc}")
            continue
        entry = store_raw("openalex", slug, resp.content, "json",
                          {"topic": slug, "query": query, "params": public_params(params)})
        total += process_response(entry, resp.content, run, log)
    return total


def fetch_arxiv(clients, topics, per_topic, log=print):
    total = Counter()
    for _dept, slug, _query, cat in topics:
        if not cat:
            continue
        search = f"cat:{cat}"
        since = get_watermark("arxiv", slug)
        if since:
            search += f" AND submittedDate:[{since.replace('-', '')}0000 TO 209912312359]"
        params = {"search_query": search, "max_results": per_topic, "sortBy": "submittedDate", "sortOrder": "descending"}
        run = start_run("arxiv", slug)
        try:
            resp = clients["arxiv"].get(ARXIV_URL, params=params)
            if resp.status_code != 200:
                raise FetchError(f"HTTP {resp.status_code}")
        except FetchError as exc:
            finish_run(run, "failed", message=str(exc))
            log(f"  arxiv            {slug:32s} FAILED: {exc}")
            continue
        entry = store_raw("arxiv", slug, resp.content, "xml", {"topic": slug, "query": search, "params": params})
        total += process_response(entry, resp.content, run, log)
    return total


def fetch_semantic_scholar(clients, topics, per_topic, log=print):
    """Optional source. Without an API key it is often rate-limited; we stop politely on the first refusal."""
    total = Counter()
    for _dept, slug, query, _cat in topics:
        params = {"query": query, "limit": per_topic, "fields": S2_FIELDS, "year": "2015-"}
        run = start_run("semantic_scholar", slug)
        try:
            resp = clients["semantic_scholar"].get(S2_URL, params=params)
            if resp.status_code != 200:
                raise FetchError(f"HTTP {resp.status_code}")
        except FetchError as exc:
            finish_run(run, "failed", message=str(exc))
            log(f"  semantic_scholar rate-limited or unavailable ({exc}); skipping the remaining topics.")
            break
        entry = store_raw("semantic_scholar", slug, resp.content, "json",
                          {"topic": slug, "query": query, "params": params})
        total += process_response(entry, resp.content, run, log)
    return total


def sync_feeds():
    """Make sure every catalog feed has a row in rss_feed."""
    known = {f.url for f in RssFeed.query}
    for name, url, _topic in RSS_FEEDS:
        if url not in known:
            db.session.add(RssFeed(name=name, url=url))
    db.session.commit()


def fetch_rss(clients, log=print):
    sync_feeds()
    total = Counter()
    topic_by_url = {url: topic for _n, url, topic in RSS_FEEDS}
    for feed in RssFeed.query.filter_by(active=True).order_by(RssFeed.id):
        cache = json.loads(get_watermark("rss", feed.url) or "{}")
        headers = {}
        if cache.get("etag"):
            headers["If-None-Match"] = cache["etag"]
        if cache.get("modified"):
            headers["If-Modified-Since"] = cache["modified"]
        run = start_run("rss", feed.name)
        try:
            resp = clients["rss"].get(feed.url, headers=headers)
        except FetchError as exc:
            finish_run(run, "failed", message=str(exc))
            log(f"  rss              {feed.name:32s} FAILED: {exc}")
            continue
        feed.last_fetched_at = utcnow()
        if resp.status_code == 304:
            finish_run(run, "not_modified", message="Feed unchanged since last fetch (HTTP 304)")
            log(f"  rss              {feed.name:32s} unchanged (304)")
            continue
        if resp.status_code != 200:
            finish_run(run, "failed", message=f"HTTP {resp.status_code}")
            log(f"  rss              {feed.name:32s} FAILED: HTTP {resp.status_code}")
            continue
        entry = store_raw("rss", feed.name, resp.content, "xml",
                          {"topic": topic_by_url.get(feed.url), "feed_name": feed.name, "feed_url": feed.url})
        total += process_response(entry, resp.content, run, log)
        set_watermark("rss", feed.url, json.dumps({"etag": resp.headers.get("ETag"),
                                                   "modified": resp.headers.get("Last-Modified")}), keep_max=False)
    return total


def expand_citations(clients, top_n=150, log=print):
    """
    Citation expansion: find the works our papers cite most often that we do not
    have yet (the field's 'classic' papers) and fetch them. This gives the citation
    graph real hubs, which PageRank (F5) needs.
    """
    edges = read_citation_edges()
    if edges.empty:
        log("  no citation edges yet; run OpenAlex ingestion first")
        return Counter()
    have = {r[0] for r in db.session.query(Paper.openalex_id).filter(Paper.openalex_id.isnot(None))}
    counts = Counter(c for c in edges["cited_openalex_id"] if c not in have)
    wanted = [w for w, n in counts.most_common(top_n) if n >= 2]
    total = Counter()
    for i in range(0, len(wanted), 50):
        batch = wanted[i:i + 50]
        params = {"filter": "openalex:" + "|".join(batch), "per-page": 50, "select": OPENALEX_SELECT,
                  **_openalex_auth_params()}
        run = start_run("openalex", "citation-expansion")
        try:
            resp = clients["openalex"].get(OPENALEX_URL, params=params)
            if resp.status_code != 200:
                raise FetchError(f"HTTP {resp.status_code}: {resp.text[:200]}")
        except FetchError as exc:
            finish_run(run, "failed", message=str(exc))
            log(f"  citation expansion batch FAILED: {exc}")
            continue
        entry = store_raw("openalex", f"citation_expansion_{i // 50}", resp.content, "json",
                          {"topic": None, "query": "citation-expansion", "params": public_params(params)})
        total += process_response(entry, resp.content, run, log)
    infer_missing_topics()
    return total


# ---------------------------------------------------------------------------
# Citations
# ---------------------------------------------------------------------------
def citation_edges_path():
    os.makedirs(current_app.config["PROCESSED_DIR"], exist_ok=True)
    return os.path.join(current_app.config["PROCESSED_DIR"], "citation_edges.parquet")


def read_citation_edges():
    path = citation_edges_path()
    if os.path.exists(path):
        return pd.read_parquet(path)
    return pd.DataFrame(columns=["citing_openalex_id", "cited_openalex_id"])


def add_citation_edges(new_edges):
    """Keep ALL reference edges (also to papers we do not have) in Parquet, and store the
    edges between papers we DO have in the citation table."""
    if not new_edges:
        return 0
    df = pd.concat([read_citation_edges(),
                    pd.DataFrame(new_edges, columns=["citing_openalex_id", "cited_openalex_id"])])
    df = df.drop_duplicates().reset_index(drop=True)
    df.to_parquet(citation_edges_path(), index=False)
    return sync_internal_citations(df)


def sync_internal_citations(df=None):
    df = read_citation_edges() if df is None else df
    id_map = dict(db.session.query(Paper.openalex_id, Paper.id).filter(Paper.openalex_id.isnot(None)))
    existing = set(db.session.query(Citation.citing_id, Citation.cited_id))
    rows = []
    for citing, cited in df.itertuples(index=False):
        a, b = id_map.get(citing), id_map.get(cited)
        if a and b and a != b and (a, b) not in existing:
            existing.add((a, b))
            rows.append({"citing_id": a, "cited_id": b})
    if rows:
        db.session.execute(Citation.__table__.insert(), rows)
        db.session.commit()
    return len(rows)


def infer_missing_topics():
    """Papers fetched by citation expansion have no topic; give them the most common topic
    of the papers that cite them."""
    # ORDER BY everywhere: Counter.most_common() breaks ties by insertion order, which decides the inferred topic
    tagged = defaultdict(list)
    for paper_id, tag_id in db.session.query(paper_tags.c.paper_id, paper_tags.c.tag_id).order_by(
            paper_tags.c.paper_id, paper_tags.c.tag_id):
        tagged[paper_id].append(tag_id)
    untagged = [p for p in Paper.query.filter(Paper.item_type == "paper").order_by(Paper.id) if p.id not in tagged]
    changed = 0
    for paper in untagged:
        votes = Counter()
        for (citing_id,) in db.session.query(Citation.citing_id).filter(Citation.cited_id == paper.id).order_by(
                Citation.id):
            votes.update(tagged.get(citing_id, []))
        if votes:
            paper.tags.append(db.session.get(Tag, votes.most_common(1)[0][0]))
            changed += 1
    db.session.commit()
    return changed


# ---------------------------------------------------------------------------
# Rebuild from raw files (no network)
# ---------------------------------------------------------------------------
def rebuild_from_raw(log=print):
    """Replay every raw file in the manifest, in order, into the current database."""
    entries = read_manifest()
    if os.path.exists(citation_edges_path()):
        os.remove(citation_edges_path())
    total, missing = Counter(), 0
    for entry in entries:
        path = os.path.join(raw_dir(), entry["file"])
        if not os.path.exists(path):
            missing += 1
            continue
        with open(path, "rb") as fh:
            content = fh.read()
        run = start_run(entry["source"], f"rebuild:{entry.get('topic') or entry.get('feed_name') or entry.get('query')}")
        total += process_response(entry, content, run, lambda *_: None)
    infer_missing_topics()
    log(f"Rebuilt from {len(entries) - missing} raw files ({missing} missing): "
        f"new={total['new']} updated={total['updated']} unchanged={total['unchanged']}")
    return total


# ---------------------------------------------------------------------------
# Transform: analysis-ready Parquet tables (silver layer)
# ---------------------------------------------------------------------------
def export_processed(log=print):
    out = current_app.config["PROCESSED_DIR"]
    os.makedirs(out, exist_ok=True)
    engine = db.engine
    queries = {
        "papers": """SELECT p.id AS paper_id, p.title, p.abstract, p.authors, p.doi, p.arxiv_id, p.openalex_id,
                            p.s2_id, p.publication_year, p.published_date, p.venue, p.item_type, p.source,
                            p.cited_by_count, p.url, p.canonical_id, p.created_at
                     FROM paper p ORDER BY p.id""",
        "paper_sources": "SELECT paper_id, source, external_id, fetched_at FROM paper_source ORDER BY id",
        "paper_topics": """SELECT pt.paper_id, t.name AS topic FROM paper_tag pt JOIN tag t ON t.id = pt.tag_id
                          ORDER BY pt.paper_id, pt.tag_id""",
        "paper_authors": """SELECT pa.paper_id, pa.position, pa.raw_name, pa.author_id, a.name AS author_name,
                                   a.openalex_id AS author_openalex_id
                            FROM paper_author pa LEFT JOIN author a ON a.id = pa.author_id ORDER BY pa.id""",
        "citations": "SELECT citing_id, cited_id FROM citation ORDER BY id",
    }
    for name, sql in queries.items():
        df = pd.read_sql_query(sql, engine)
        df.to_parquet(os.path.join(out, f"{name}.parquet"), index=False)
        log(f"  data/processed/{name}.parquet  rows={len(df)}")


# ---------------------------------------------------------------------------
# One-call refresh used by the CLI and the scheduler
# ---------------------------------------------------------------------------
def refresh(sources=("openalex", "arxiv", "semantic_scholar", "rss"), per_topic=40, arxiv_per_topic=15,
            s2_per_topic=10, topics=None, expand_top=150, log=print):
    topics = topics or all_topics()
    clients = make_clients()
    summary = {}
    if "openalex" in sources:
        log("OpenAlex:")
        summary["openalex"] = fetch_openalex(clients, topics, per_topic, log)
    if "arxiv" in sources:
        log("arXiv (1 request every 3 seconds, please wait):")
        summary["arxiv"] = fetch_arxiv(clients, topics, arxiv_per_topic, log)
    if "semantic_scholar" in sources:
        log("Semantic Scholar (optional):")
        summary["semantic_scholar"] = fetch_semantic_scholar(clients, topics, s2_per_topic, log)
    if "rss" in sources:
        log("RSS feeds:")
        summary["rss"] = fetch_rss(clients, log)
    if expand_top and "openalex" in sources:
        log("Citation expansion:")
        summary["citation_expansion"] = expand_citations(clients, expand_top, log)
    log("Exporting processed tables:")
    export_processed(log)
    return summary
