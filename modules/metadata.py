"""
Identifier parsing and metadata lookup for the library (F3) and ingestion (F4).

A member can add an item by typing a DOI, an arXiv ID or a URL. We:
  1. work out which kind of identifier it is (parse_identifier),
  2. fetch metadata from an open scholarly API (OpenAlex for DOIs, arXiv for arXiv IDs),
  3. keep the raw API response unchanged in data/raw/ (data-lake "bronze" layer),
  4. create or reuse a Paper row (upsert), so the same paper is never stored twice.
"""
import hashlib
import json
import os
import re
from datetime import datetime
from html import unescape

import feedparser
import requests
from flask import current_app

from models import Paper, PaperSource, db, utcnow

TIMEOUT = 12
USER_AGENT = "ChanakyaResearchCommons/0.1 (university course project)"

DOI_RE = re.compile(r"(10\.\d{4,9}/[^\s\"<>]+)", re.IGNORECASE)
# New-style arXiv IDs (2101.01234, optional v2) and old-style (cs.AI/0101001)
ARXIV_NEW_RE = re.compile(r"^(\d{4}\.\d{4,5})(v\d+)?$")
ARXIV_OLD_RE = re.compile(r"^([a-z\-]+(\.[A-Z]{2})?/\d{7})(v\d+)?$", re.IGNORECASE)


class LookupError_(Exception):
    """Raised when metadata cannot be fetched (network down, unknown ID...)."""


# ---------------------------------------------------------------------------
# Normalisation
# ---------------------------------------------------------------------------
def normalize_doi(value):
    if not value:
        return None
    m = DOI_RE.search(value.strip())
    if not m:
        return None
    return m.group(1).rstrip(".,;)").lower()


def normalize_arxiv_id(value):
    """'arXiv:2101.01234v2' or 'https://arxiv.org/abs/2101.01234' -> '2101.01234' (version removed)."""
    if not value:
        return None
    v = value.strip()
    v = re.sub(r"^(https?://)?(www\.|export\.)?arxiv\.org/(abs|pdf)/", "", v, flags=re.IGNORECASE)
    v = re.sub(r"^arxiv:", "", v, flags=re.IGNORECASE)
    v = re.sub(r"\.pdf$", "", v, flags=re.IGNORECASE)
    for pattern in (ARXIV_NEW_RE, ARXIV_OLD_RE):
        m = pattern.match(v)
        if m:
            return m.group(1)
    return None


def parse_identifier(text):
    """Return (kind, value) where kind is 'doi', 'arxiv', 'url' or None."""
    text = (text or "").strip()
    if not text:
        return None, None
    arxiv = normalize_arxiv_id(text)
    if arxiv:
        return "arxiv", arxiv
    if text.lower().startswith(("10.", "doi:", "https://doi.org/", "http://doi.org/", "https://dx.doi.org/")):
        doi = normalize_doi(text)
        if doi:
            return "doi", doi
    if text.lower().startswith(("http://", "https://")):
        return "url", text
    return None, None


def reconstruct_abstract(inverted_index):
    """OpenAlex stores abstracts as {word: [positions]}; rebuild the plain text."""
    if not inverted_index:
        return None
    positions = []
    for word, idxs in inverted_index.items():
        for i in idxs:
            positions.append((i, word))
    positions.sort()
    return " ".join(word for _, word in positions)


def content_hash(*parts):
    joined = "␟".join((p or "") for p in parts)
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Raw storage (bronze layer)
# ---------------------------------------------------------------------------
def save_raw(source, name, payload, kind="json"):
    """Write the untouched API response to data/raw/<source>/<YYYY-MM-DD>/<name>."""
    raw_dir = current_app.config["RAW_DIR"]
    day = datetime.now().strftime("%Y-%m-%d")
    folder = os.path.join(raw_dir, source, day)
    os.makedirs(folder, exist_ok=True)
    safe = re.sub(r"[^A-Za-z0-9_.\-]", "_", name)[:120]
    path = os.path.join(folder, f"{safe}.{kind}")
    mode_text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(mode_text)
    return path


def _http_get(url, params=None):
    headers = {"User-Agent": USER_AGENT}
    try:
        resp = requests.get(url, params=params, headers=headers, timeout=TIMEOUT)
    except requests.RequestException as exc:
        raise LookupError_(f"Could not reach {url.split('/')[2]} ({exc.__class__.__name__}). "
                           "Check your internet connection or enter the details manually.") from exc
    if resp.status_code == 404:
        raise LookupError_("No record was found for that identifier.")
    if resp.status_code >= 400:
        raise LookupError_(f"The metadata service returned an error (HTTP {resp.status_code}).")
    return resp


def openalex_params():
    mailto = current_app.config.get("OPENALEX_MAILTO", "")
    if mailto and "example.com" not in mailto:
        return {"mailto": mailto}
    return {}


# ---------------------------------------------------------------------------
# Parsers: raw API record -> plain dict with our column names
# ---------------------------------------------------------------------------
ARXIV_DOI_PREFIX = "10.48550/arxiv."


def split_arxiv_doi(doi):
    """arXiv issues DOIs like 10.48550/arxiv.1706.03762. Treat them as arXiv IDs, not journal DOIs,
    so the preprint matches the same paper fetched from the arXiv API. Returns (doi, arxiv_id)."""
    if doi and doi.startswith(ARXIV_DOI_PREFIX):
        return None, normalize_arxiv_id(doi[len(ARXIV_DOI_PREFIX):])
    return doi, None


def strip_html(text):
    text = re.sub(r"<[^>]+>", " ", text or "")
    return re.sub(r"\s+", " ", unescape(text)).strip()


def normalize_person_name(name):
    """'LeCun, Yann' -> 'yann lecun'; removes accents and punctuation (for exact author matching)."""
    import unicodedata
    name = name or ""
    if "," in name:
        last, first = name.split(",", 1)
        name = f"{first} {last}"
    name = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    name = re.sub(r"[^a-zA-Z\s\-]", " ", name).lower()
    return re.sub(r"\s+", " ", name).strip()


def parse_openalex_work(work):
    ids = work.get("ids") or {}
    authorships = work.get("authorships") or []
    authors = [a.get("author", {}).get("display_name") for a in authorships]
    authors = [a for a in authors if a]
    author_details = []
    for a in authorships:
        info = a.get("author") or {}
        if info.get("display_name"):
            author_details.append({
                "name": info["display_name"],
                "openalex_id": (info.get("id") or "").rsplit("/", 1)[-1] or None,
                "orcid": (info.get("orcid") or "").rsplit("/", 1)[-1] or None,
            })
    arxiv = None
    for loc in work.get("locations") or []:
        landing = (loc or {}).get("landing_page_url") or ""
        if "arxiv.org" in landing:
            arxiv = normalize_arxiv_id(landing)
            break
    doi, arxiv_from_doi = split_arxiv_doi(normalize_doi(ids.get("doi") or work.get("doi")))
    arxiv = arxiv or arxiv_from_doi
    venue = (((work.get("primary_location") or {}).get("source")) or {}).get("display_name")
    pub_date = None
    if work.get("publication_date"):
        try:
            pub_date = datetime.strptime(work["publication_date"], "%Y-%m-%d").date()
        except ValueError:
            pub_date = None
    openalex_id = (work.get("id") or "").rsplit("/", 1)[-1] or None
    return {
        "title": (work.get("display_name") or work.get("title") or "").strip(),
        "authors": ", ".join(authors),
        "author_list": authors,
        "author_details": author_details,
        "abstract": reconstruct_abstract(work.get("abstract_inverted_index")),
        "doi": doi,
        "arxiv_id": arxiv,
        "openalex_id": openalex_id,
        "publication_year": work.get("publication_year"),
        "published_date": pub_date,
        "venue": venue,
        "url": (work.get("primary_location") or {}).get("landing_page_url"),
        "cited_by_count": work.get("cited_by_count") or 0,
        "item_type": "paper",
        "source": "openalex",
        "external_id": openalex_id,
        "referenced_works": [r.rsplit("/", 1)[-1] for r in work.get("referenced_works") or []],
        "concepts": [c.get("display_name") for c in (work.get("concepts") or [])[:5] if c.get("display_name")],
    }


def parse_arxiv_entry(entry):
    arxiv_id = normalize_arxiv_id(entry.get("id", ""))
    published = entry.get("published_parsed")
    pub_date = datetime(*published[:3]).date() if published else None
    authors = [a.get("name") for a in entry.get("authors", []) if a.get("name")]
    doi = normalize_doi(entry.get("arxiv_doi", "") or "")
    return {
        "title": re.sub(r"\s+", " ", unescape(entry.get("title", ""))).strip(),
        "authors": ", ".join(authors),
        "author_list": authors,
        "abstract": re.sub(r"\s+", " ", unescape(entry.get("summary", ""))).strip() or None,
        "doi": doi,
        "arxiv_id": arxiv_id,
        "publication_year": pub_date.year if pub_date else None,
        "published_date": pub_date,
        "venue": "arXiv",
        "url": f"https://arxiv.org/abs/{arxiv_id}" if arxiv_id else entry.get("link"),
        "item_type": "paper",
        "source": "arxiv",
        "external_id": arxiv_id,
        "concepts": [t.get("term") for t in entry.get("tags", []) if t.get("term")][:5],
        "author_details": [{"name": a} for a in authors],
    }


def parse_s2_paper(item):
    """Semantic Scholar Graph API record -> our record format."""
    ext = item.get("externalIds") or {}
    doi, arxiv_from_doi = split_arxiv_doi(normalize_doi(ext.get("DOI") or ""))
    pub_date = None
    if item.get("publicationDate"):
        try:
            pub_date = datetime.strptime(item["publicationDate"], "%Y-%m-%d").date()
        except ValueError:
            pub_date = None
    authors = [a.get("name") for a in item.get("authors") or [] if a.get("name")]
    return {
        "title": (item.get("title") or "").strip(),
        "authors": ", ".join(authors),
        "author_list": authors,
        "author_details": [{"name": a} for a in authors],
        "abstract": item.get("abstract"),
        "doi": doi,
        "arxiv_id": normalize_arxiv_id(ext.get("ArXiv") or "") or arxiv_from_doi,
        "s2_id": item.get("paperId"),
        "publication_year": item.get("year"),
        "published_date": pub_date,
        "venue": item.get("venue") or None,
        "url": item.get("url"),
        "cited_by_count": item.get("citationCount") or 0,
        "item_type": "paper",
        "source": "semantic_scholar",
        "external_id": item.get("paperId"),
    }


def parse_rss_entry(entry, feed_name):
    """One RSS/Atom feed item -> an 'article' record."""
    published = entry.get("published_parsed") or entry.get("updated_parsed")
    pub_date = datetime(*published[:3]).date() if published else None
    link = entry.get("link")
    author = entry.get("author") or ""
    return {
        "title": strip_html(entry.get("title", ""))[:300],
        "authors": author,
        "author_list": [author] if author else [],
        "author_details": [{"name": author}] if author else [],
        "abstract": strip_html(entry.get("summary") or entry.get("description") or "")[:5000] or None,
        "publication_year": pub_date.year if pub_date else None,
        "published_date": pub_date,
        "venue": feed_name,
        "url": link,
        "item_type": "article",
        "source": "rss",
        "external_id": (entry.get("id") or link or "")[:300],
    }


# ---------------------------------------------------------------------------
# Lookups
# ---------------------------------------------------------------------------
def lookup_doi(doi):
    resp = _http_get(f"https://api.openalex.org/works/doi:{doi}", params=openalex_params())
    raw = resp.json()
    save_raw("openalex_lookup", f"doi_{doi}", raw)
    record = parse_openalex_work(raw)
    record["doi"] = record["doi"] or doi
    return record


def lookup_arxiv(arxiv_id):
    resp = _http_get("https://export.arxiv.org/api/query", params={"id_list": arxiv_id})
    save_raw("arxiv_lookup", f"arxiv_{arxiv_id}", resp.text, kind="xml")
    feed = feedparser.parse(resp.text)
    if not feed.entries or not feed.entries[0].get("title") or feed.entries[0].get("title") == "Error":
        raise LookupError_("arXiv has no paper with that ID.")
    return parse_arxiv_entry(feed.entries[0])


def lookup_url_title(url):
    """Best-effort: read the <title> of a web page. Returns None if unavailable."""
    try:
        resp = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=8, stream=True)
        chunk = resp.raw.read(200_000, decode_content=True).decode(resp.encoding or "utf-8", errors="ignore")
        resp.close()
    except Exception:
        return None
    m = re.search(r"<title[^>]*>(.*?)</title>", chunk, re.IGNORECASE | re.DOTALL)
    return re.sub(r"\s+", " ", unescape(m.group(1))).strip()[:300] if m else None


# ---------------------------------------------------------------------------
# Upsert: insert a new Paper or update/reuse the existing one
# ---------------------------------------------------------------------------
PAPER_FIELDS = ["title", "authors", "abstract", "doi", "arxiv_id", "openalex_id", "s2_id",
                "publication_year", "published_date", "venue", "url", "cited_by_count", "item_type"]
UNIQUE_ID_FIELDS = {"doi", "arxiv_id", "openalex_id", "s2_id"}

# Free-text fields from external sources that may exceed their column. SQLite stored over-long text anyway;
# PostgreSQL rejects it, which would fail the whole ingestion batch. Identifiers (DOI, arXiv id...) are NOT
# shortened: a cut identifier would point to the wrong record, so those are left for the database to reject.
TRUNCATE_FIELDS = ("title", "venue", "url")


def column_length(model, field):
    """Declared VARCHAR length of model.field (None for TEXT / unlimited)."""
    return getattr(model.__table__.c[field].type, "length", None)


def fit_text(value, model, field):
    """Shorten a string to the column's declared length; other values are returned unchanged."""
    limit = column_length(model, field)
    if isinstance(value, str) and limit and len(value) > limit:
        return value[:limit]
    return value


def find_existing_paper(record):
    for field in ("doi", "arxiv_id", "openalex_id", "s2_id"):
        value = record.get(field)
        if value:
            found = Paper.query.filter(getattr(Paper, field) == value).first()
            if found:
                return found
    if record.get("source") and record.get("external_id"):
        src = PaperSource.query.filter_by(source=record["source"], external_id=record["external_id"]).first()
        if src:
            return src.paper
    if record.get("item_type") in ("link", "article") and record.get("url"):
        return Paper.query.filter_by(url=record["url"]).first()
    return None


def upsert_paper(record, added_by_id=None):
    """
    Insert or update a paper from a parsed record. Returns (paper, status)
    where status is 'new', 'updated' or 'unchanged'. Does not commit.
    """
    if not record.get("title"):
        raise LookupError_("The record has no title.")
    record = dict(record)
    for field in TRUNCATE_FIELDS:
        if field in record:
            record[field] = fit_text(record[field], Paper, field)
    paper = find_existing_paper(record)
    is_new = paper is None
    changed = False

    if is_new:
        paper = Paper(source=record.get("source") or "user", added_by_id=added_by_id)
        db.session.add(paper)
    for field in PAPER_FIELDS:
        value = record.get(field)
        if value in (None, ""):
            continue
        current = getattr(paper, field)
        # Unique identifiers: never steal an ID that already belongs to another record.
        if field in UNIQUE_ID_FIELDS and current in (None, ""):
            owner = Paper.query.filter(getattr(Paper, field) == value).first()
            if owner is not None and owner is not paper:
                continue
        # Fill empty fields; refresh fields that legitimately change over time.
        if current in (None, "") or (field in ("abstract", "cited_by_count") and current != value):
            setattr(paper, field, value)
            changed = True
    paper.content_hash = content_hash(paper.title, paper.abstract, paper.authors)
    status = "new" if is_new else ("updated" if changed else "unchanged")

    if record.get("source") and record.get("external_id"):
        ext_id = str(record["external_id"])[:300]
        exists = any(s.source == record["source"] and s.external_id == ext_id for s in paper.sources) or \
            PaperSource.query.filter_by(source=record["source"], external_id=ext_id).first() is not None
        if not exists:
            paper.sources.append(PaperSource(source=record["source"], external_id=ext_id,
                                             url=fit_text(record.get("url"), PaperSource, "url"),
                                             fetched_at=utcnow()))
    db.session.flush()
    return paper, status


def resolve_identifier(text, added_by_id=None, manual_title=None):
    """
    High-level helper used by 'Add to library'. Returns a Paper (not yet committed).
    Raises LookupError_ with a friendly message when it cannot.
    """
    kind, value = parse_identifier(text)
    if kind is None:
        raise LookupError_("Please enter a valid DOI (10.xxxx/...), arXiv ID (e.g. 2101.01234) or a web link (https://...).")

    if kind == "doi":
        existing = Paper.query.filter_by(doi=value).first()
        if existing:
            return existing
        try:
            record = lookup_doi(value)
        except LookupError_:
            if not manual_title:
                raise
            record = {"title": manual_title, "doi": value, "source": "user", "external_id": f"doi:{value}"}
        record.setdefault("external_id", value)
        paper, _ = upsert_paper(record, added_by_id)
        return paper

    if kind == "arxiv":
        existing = Paper.query.filter_by(arxiv_id=value).first()
        if existing:
            return existing
        try:
            record = lookup_arxiv(value)
        except LookupError_:
            if not manual_title:
                raise
            record = {"title": manual_title, "arxiv_id": value, "source": "user",
                      "external_id": f"arxiv:{value}", "url": f"https://arxiv.org/abs/{value}"}
        paper, _ = upsert_paper(record, added_by_id)
        return paper

    # Plain web link: DOIs or arXiv inside a URL were handled above.
    existing = Paper.query.filter_by(url=value).first()
    if existing:
        return existing
    title = manual_title or lookup_url_title(value)
    if not title:
        raise LookupError_("Could not read a title from that page. Please type a title for the link.")
    record = {"title": title, "url": value, "item_type": "link", "source": "user", "external_id": value[:300]}
    paper, _ = upsert_paper(record, added_by_id)
    return paper
