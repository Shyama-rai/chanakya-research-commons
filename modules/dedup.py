"""
F5 near-duplicate detection: MinHash + Locality-Sensitive Hashing (LSH).

Problem: the same paper can arrive from several sources with slightly different
titles ("Optimization" vs "optimisation", a typo, a missing subtitle...) and no
shared identifier. Comparing every pair of N papers is N^2/2 comparisons, which
is too slow for large N.

How it works (beginner version):
  1. Shingles: cut each normalised title into overlapping 4-character pieces.
     Two versions of the same title share most of their pieces.
  2. MinHash: summarise each set of pieces as 128 numbers. The chance that two
     signatures agree on one number equals the Jaccard similarity of the sets,
     so signatures can be compared instead of whole sets.
  3. LSH: split each signature into 32 bands of 4 numbers. Papers that agree
     on ALL numbers of at least one band land in the same "bucket" and become
     candidate pairs. Very different papers almost never share a bucket, so we
     only examine a tiny fraction of all pairs.
  4. Verify each candidate with the exact title similarity, author-surname
     overlap, abstract overlap and publication year.
  5. Group duplicates (union-find) and pick one "canonical" record per group;
     the others get canonical_id pointing to it.
"""
from collections import defaultdict

import numpy as np

from modules.metadata import normalize_person_name
from modules.textutil import char_shingles, jaccard, normalize_title, stable_hash, word_set

PRIME = (1 << 31) - 1  # Mersenne prime for the hash functions


class MinHasher:
    def __init__(self, num_perm=128, seed=7):
        rng = np.random.default_rng(seed)
        self.num_perm = num_perm
        self.a = rng.integers(1, PRIME - 1, size=num_perm, dtype=np.uint64)
        self.b = rng.integers(0, PRIME - 1, size=num_perm, dtype=np.uint64)

    def signature(self, shingles):
        """MinHash signature: for each of the 128 hash functions, the smallest hash over all shingles."""
        x = np.array([stable_hash(s) % PRIME for s in shingles], dtype=np.uint64)
        hashed = (self.a[:, None] * x[None, :] + self.b[:, None]) % PRIME
        return hashed.min(axis=1)


def lsh_candidates(signatures, bands=32):
    """Return candidate pairs (i, j) that share at least one identical band."""
    rows = signatures.shape[1] // bands
    pairs = set()
    for band in range(bands):
        buckets = defaultdict(list)
        chunk = signatures[:, band * rows:(band + 1) * rows]
        for i, key in enumerate(map(bytes, chunk)):
            buckets[key].append(i)
        for members in buckets.values():
            if 1 < len(members) <= 50:  # huge buckets are generic titles, not duplicates
                for a in range(len(members)):
                    for b in range(a + 1, len(members)):
                        pairs.add((members[a], members[b]))
    return pairs


def surname_keys(name):
    tokens = normalize_person_name(name).split()
    if not tokens:
        return set()
    keys = {tokens[-1]}
    if len(tokens) >= 2:
        keys.add(tokens[-2] + tokens[-1])  # 'le cun' -> 'lecun'
    return keys


def author_overlap(names_a, names_b):
    """Share of authors (in the shorter list) whose surname appears in the other list. None if unknown."""
    if not names_a or not names_b:
        return None
    keys_b = set().union(*(surname_keys(n) for n in names_b))
    short = names_a if len(names_a) <= len(names_b) else names_b
    other = keys_b if short is names_a else set().union(*(surname_keys(n) for n in names_a))
    return sum(1 for n in short if surname_keys(n) & other) / len(short)


def containment(a, b):
    """How much of the SHORTER set is inside the longer one (catches a dropped subtitle)."""
    small, big = (a, b) if len(a) <= len(b) else (b, a)
    return len(small & big) / len(small) if small else 0.0


def pair_score(a, b):
    """Combine evidence into one similarity in [0, 1] plus the parts, for explanation."""
    title = jaccard(a["shingles"], b["shingles"])
    if min(len(a["norm"]), len(b["norm"])) >= 25:   # long enough that containment is meaningful
        title = max(title, 0.9 * containment(a["shingles"], b["shingles"]))
    authors = author_overlap(a["authors"], b["authors"])
    abstract = None
    if a["abstract_words"] and b["abstract_words"]:
        abstract = jaccard(a["abstract_words"], b["abstract_words"])
    score = 0.6 * title + 0.25 * (authors if authors is not None else title) + \
        0.15 * (abstract if abstract is not None else title)
    year_ok = not a["year"] or not b["year"] or abs(a["year"] - b["year"]) <= 1
    # Vetoes: same-titled but different works (book chapters, common titles).
    veto = None
    if abstract is not None and abstract < 0.3:
        veto = "abstracts differ"
    elif authors == 0 and (abstract is None or abstract < 0.5):
        veto = "no common authors"
    return score, {"title": round(title, 3), "authors": authors if authors is None else round(authors, 3),
                   "abstract": abstract if abstract is None else round(abstract, 3), "year_ok": year_ok,
                   "veto": veto}


def prepare(records):
    """records: dicts with id, title, authors (list of names), year, abstract."""
    prepared = []
    for r in records:
        norm = normalize_title(r["title"])
        if len(norm) < 12:  # very short titles ('Editorial') are too ambiguous
            continue
        prepared.append({"id": r["id"], "norm": norm, "shingles": char_shingles(norm, 4),
                         "authors": r.get("authors") or [], "year": r.get("year"),
                         "abstract_words": word_set(r.get("abstract") or "", limit=80)})
    return prepared


def detect_duplicates(records, threshold=0.6, num_perm=128, bands=32, return_stats=False):
    """Return a list of (id_a, id_b, score, details) for pairs judged to be the same work."""
    prepared = prepare(records)
    if len(prepared) < 2:
        return ([], {"records": len(prepared), "candidates": 0}) if return_stats else []
    hasher = MinHasher(num_perm)
    sigs = np.vstack([hasher.signature(p["shingles"]) for p in prepared])
    candidates = lsh_candidates(sigs, bands)
    found = []
    for i, j in sorted(candidates):
        score, details = pair_score(prepared[i], prepared[j])
        if details["year_ok"] and not details["veto"] and score >= threshold:
            a, b = sorted((prepared[i]["id"], prepared[j]["id"]))
            found.append((a, b, round(score, 4), details))
    stats = {"records": len(prepared), "candidates": len(candidates),
             "all_pairs": len(prepared) * (len(prepared) - 1) // 2, "duplicates": len(found)}
    return (found, stats) if return_stats else found


def exact_title_baseline(records):
    """Baseline: duplicates only if the normalised titles are identical."""
    groups = defaultdict(list)
    for r in records:
        groups[normalize_title(r["title"])].append(r["id"])
    pairs = []
    for ids in groups.values():
        ids = sorted(ids)
        pairs += [(ids[a], ids[b]) for a in range(len(ids)) for b in range(a + 1, len(ids))]
    return pairs


def clusters_from_pairs(pairs):
    """Union-find: join pairs into groups of records that are all the same work."""
    parent = {}

    def find(x):
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for a, b, *_ in pairs:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[max(ra, rb)] = min(ra, rb)
    groups = defaultdict(set)
    for x in list(parent):
        groups[find(x)].add(x)
    return [sorted(g) for g in groups.values() if len(g) > 1]


# ---------------------------------------------------------------------------
# Database integration
# ---------------------------------------------------------------------------
def load_records():
    from models import Paper, PaperAuthor, db
    names = defaultdict(list)
    for pid, raw in db.session.query(PaperAuthor.paper_id, PaperAuthor.raw_name).order_by(
            PaperAuthor.paper_id, PaperAuthor.position):
        names[pid].append(raw)
    return [{"id": p.id, "title": p.title, "authors": names.get(p.id) or
             [a.strip() for a in (p.authors or "").split(",") if a.strip()],
             "year": p.publication_year, "abstract": p.abstract}
            for p in Paper.query.order_by(Paper.id)]


def choose_canonical(group, papers):
    """Keep the record with the most identifiers and sources (ties: the oldest record)."""
    def quality(pid):
        p = papers[pid]
        ids = sum(1 for f in (p.doi, p.arxiv_id, p.openalex_id, p.s2_id) if f)
        return (-ids, -len(p.sources), pid)
    return min(group, key=quality)


def apply_dedup(threshold=0.6):
    """Detect duplicates in the whole database and set canonical_id. Returns a summary dict."""
    from models import Paper, db
    pairs, stats = detect_duplicates(load_records(), threshold=threshold, return_stats=True)
    papers = {p.id: p for p in Paper.query}
    Paper.query.update({Paper.canonical_id: None})
    groups = clusters_from_pairs(pairs)
    merged = 0
    for group in groups:
        canonical = choose_canonical(group, papers)
        for pid in group:
            if pid != canonical:
                papers[pid].canonical_id = canonical
                merged += 1
    db.session.commit()
    return {**stats, "groups": len(groups), "records_merged": merged}
