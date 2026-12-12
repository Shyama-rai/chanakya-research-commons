"""
F5 entity resolution: link author mentions written in different ways to one person.

"Yann LeCun", "Y. LeCun", "LeCun, Yann" and "Yann Le Cun" should all point to the
same Author record. Exact string matching fails on all but the first.

Steps (beginner version):
  1. Blocking: only compare a mention with authors who share a surname key
     ('lecun'; for 'Le Cun' also 'lecun' by joining the last two words).
     This avoids comparing every mention with every author.
  2. Name compatibility: surnames must match, and first names must agree
     ('Yann' = 'Yann'; 'Y.' is compatible with 'Yann'). Middle names may be missing.
  3. Context evidence:
       * co-authors: does the candidate usually write with the other people on this paper?
       * topic: does the candidate publish in this paper's research topic?
  4. Score = 0.55 * name + 0.30 * co-author overlap + 0.15 * topic match.
     Link the best candidate if the score is high enough and clearly better than
     the runner-up (otherwise leave the mention unresolved rather than guess).
"""
from collections import defaultdict
from difflib import SequenceMatcher

from modules.metadata import normalize_person_name

NAME_W, COAUTHOR_W, TOPIC_W = 0.55, 0.30, 0.15
MIN_NAME, MIN_SCORE, MIN_MARGIN = 0.8, 0.6, 0.05


def name_parts(name):
    tokens = normalize_person_name(name).replace("-", " ").split()
    return tokens


def surname_keys(tokens):
    if not tokens:
        return set()
    keys = {tokens[-1]}
    if len(tokens) >= 2:
        keys.add(tokens[-2] + tokens[-1])
    return keys


def first_names_compatible(a, b):
    """'y' ~ 'yann'; 'yann' ~ 'yann'; 'yann' !~ 'yves'."""
    if not a or not b:
        return True
    if len(a) == 1 or len(b) == 1:
        return a[0] == b[0]
    return a == b


def name_similarity(mention, candidate):
    """1.0 = same name; 0.9 = compatible (initials, missing middle name, spacing); else fuzzy * 0.7."""
    m, c = name_parts(mention), name_parts(candidate)
    if not m or not c:
        return 0.0
    if m == c:
        return 1.0
    joined_m, joined_c = "".join(m[1:]), "".join(c[1:])
    surname_ok = m[-1] == c[-1] or joined_m == joined_c or (surname_keys(m) & surname_keys(c))
    if surname_ok and first_names_compatible(m[0], c[0]):
        return 0.9
    return 0.7 * SequenceMatcher(None, " ".join(m), " ".join(c)).ratio()


class AuthorIndex:
    """Everything the resolver needs to know about existing authors."""

    def __init__(self, authors, paper_authors, paper_topics):
        """
        authors:       {author_id: name}
        paper_authors: {paper_id: [(author_id or None, raw_name), ...]}
        paper_topics:  {paper_id: set(topic names)}
        """
        self.names = authors
        self.blocks = defaultdict(set)
        for aid, name in authors.items():
            for key in surname_keys(name_parts(name)):
                self.blocks[key].add(aid)
        self.coauthor_keys = defaultdict(set)   # author -> surname keys of people they wrote with
        self.topics = defaultdict(set)          # author -> topics they publish in
        for pid, rows in paper_authors.items():
            keys = [surname_keys(name_parts(raw)) for _, raw in rows]
            for i, (aid, _) in enumerate(rows):
                if aid is None:
                    continue
                for j, k in enumerate(keys):
                    if j != i:
                        self.coauthor_keys[aid] |= k
                self.topics[aid] |= paper_topics.get(pid, set())

    def candidates(self, raw_name):
        found = set()
        for key in surname_keys(name_parts(raw_name)):
            found |= self.blocks.get(key, set())
        return found


def score_candidate(index, raw_name, other_names, topics, aid):
    name = name_similarity(raw_name, index.names[aid])
    other_keys = set()
    for n in other_names:
        other_keys |= surname_keys(name_parts(n))
    coauthor = (len(other_keys & index.coauthor_keys[aid]) / max(1, len(other_names))) if other_names else 0.0
    coauthor = min(coauthor, 1.0)
    topic = 1.0 if topics & index.topics[aid] else 0.0
    return NAME_W * name + COAUTHOR_W * coauthor + TOPIC_W * topic, name


def resolve_mention(index, raw_name, other_names, topics):
    """Return (author_id or None, score, reason)."""
    scored = []
    for aid in index.candidates(raw_name):
        total, name = score_candidate(index, raw_name, other_names, topics, aid)
        if name >= MIN_NAME:
            scored.append((total, aid))
    if not scored:
        return None, 0.0, "no compatible author"
    scored.sort(reverse=True)
    best, aid = scored[0]
    if best < MIN_SCORE:
        return None, best, "evidence too weak"
    if len(scored) > 1 and best - scored[1][0] < MIN_MARGIN:
        return None, best, "ambiguous"
    return aid, best, "linked"


def exact_match_baseline(index, raw_name):
    """Baseline: link only when the normalised full name is identical to exactly one author."""
    norm = normalize_person_name(raw_name)
    hits = [aid for aid in index.candidates(raw_name) if normalize_person_name(index.names[aid]) == norm]
    return hits[0] if len(hits) == 1 else None


# ---------------------------------------------------------------------------
# Database integration
# ---------------------------------------------------------------------------
def build_index_from_db(exclude_papers=()):
    from models import Author, PaperAuthor, Tag, db, paper_tags
    authors = {a.id: a.name for a in Author.query}
    paper_authors = defaultdict(list)
    for pid, aid, raw in db.session.query(PaperAuthor.paper_id, PaperAuthor.author_id, PaperAuthor.raw_name).order_by(
            PaperAuthor.paper_id, PaperAuthor.position):
        if pid not in exclude_papers:
            paper_authors[pid].append((aid, raw))
    paper_topics = defaultdict(set)
    for pid, name in db.session.query(paper_tags.c.paper_id, Tag.name).join(Tag, Tag.id == paper_tags.c.tag_id):
        paper_topics[pid].add(name)
    return AuthorIndex(authors, paper_authors, paper_topics), paper_topics


def mentions_of_papers(paper_ids):
    from models import PaperAuthor
    rows = (PaperAuthor.query.filter(PaperAuthor.paper_id.in_(list(paper_ids)))
            .order_by(PaperAuthor.paper_id, PaperAuthor.position).all())
    by_paper = defaultdict(list)
    for r in rows:
        by_paper[r.paper_id].append(r)
    return by_paper


def apply_entity_resolution():
    """Link every unresolved mention (author_id is NULL) in the database. Returns a summary."""
    from models import PaperAuthor, db
    unresolved_papers = {pid for (pid,) in db.session.query(PaperAuthor.paper_id).filter(PaperAuthor.author_id.is_(None))}
    if not unresolved_papers:
        return {"unresolved_mentions": 0, "linked": 0}
    index, paper_topics = build_index_from_db(exclude_papers=unresolved_papers)
    linked = total = 0
    reasons = defaultdict(int)
    for pid, mentions in mentions_of_papers(unresolved_papers).items():
        names = [m.raw_name for m in mentions]
        for m in mentions:
            if m.author_id is not None:
                continue
            total += 1
            others = [n for n in names if n != m.raw_name]
            aid, _score, reason = resolve_mention(index, m.raw_name, others, paper_topics.get(pid, set()))
            reasons[reason] += 1
            if aid:
                m.author_id = aid
                linked += 1
    db.session.commit()
    return {"unresolved_mentions": total, "linked": linked, "outcomes": dict(reasons)}
