"""
F8 Research assistant: answers grounded in retrieved papers, with citations and the supporting passages.

Plain-language overview (retrieval-augmented answering)
------------------------------------------------------
1. Retrieve.  The question goes through the same hybrid search as F5 (BM25 keywords + LSA meaning,
              fused with RRF). The best papers are the candidates. The scope can be the whole corpus,
              the Chanakya library (papers members saved) or only the member's own library.
2. Split.     Each candidate's abstract is split into sentences: these are the passages.
3. Score.     Every passage gets   0.45 x keyword similarity (TF-IDF cosine)
                                 + 0.35 x meaning similarity (LSA cosine)
                                 + 0.20 x how highly its paper was retrieved.
4. Select.    Maximal Marginal Relevance (MMR) picks passages that are relevant AND not repeats of each
              other, at most two per paper.
5. Answer.    Extractive mode (default): the answer is built only from the selected sentences, quoted
              word-for-word, each followed by its citation [n]. Nothing is invented, so every statement can
              be checked against the passage shown below the answer.
              LLM mode (optional, OLLAMA_ENABLED=true): a small local model rewrites the passages into
              prose. Its output is accepted only if every sentence cites a passage that exists; otherwise
              the extractive answer is used.
6. Abstain.   "Coverage" = the share of the question's important words (weighted by rarity, IDF) that
              appear in a passage or its paper's title. If no passage covers enough of the question, the
              assistant says it could not find enough material instead of guessing (an off-topic question
              like "Who is the captain of the cricket team?" finds loosely related papers, but they do not
              contain its key words).
"""
import re
import time
from dataclasses import dataclass, field

import numpy as np
import requests
from flask import current_app
from markupsafe import Markup, escape
from sklearn.preprocessing import normalize

from models import AssistantQuery, Paper, SavedPaper, db
from modules.textutil import query_terms

LEX_W, SEM_W, PRIOR_W = 0.45, 0.35, 0.20
MIN_COVERAGE = 0.50           # below this the assistant abstains (chosen on validation questions, see eval)
MAX_PASSAGES = 5
MAX_PER_PAPER = 2
CANDIDATE_PAPERS = 8
MMR_LAMBDA = 0.75
ABBREVIATIONS = ("e.g.", "i.e.", "et al.", "fig.", "vs.", "etc.", "approx.", "no.", "eq.", "dr.", "prof.", "cf.",
                 "al.", "resp.", "ca.")
# sentence ends: ". " before a capital/digit, or ".Capital" with no space (common in scraped abstracts)
_SPLIT = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9\"'(\[])|(?<=[a-z]{2}[.!?])(?=[A-Z][a-z])")


@dataclass
class Passage:
    paper_id: int
    index: int                # sentence number in the abstract
    text: str
    before: str = ""          # neighbouring sentences, shown greyed for context
    after: str = ""
    score: float = 0.0
    relevance: float = 0.0    # keyword + meaning similarity only
    coverage: float = 0.0     # share of the question's (IDF-weighted) words found in the passage or title
    number: int = 0           # citation number in the answer


@dataclass
class Answer:
    question: str
    text: str
    passages: list
    papers: dict              # paper_id -> Paper (cited)
    citations: dict           # paper_id -> citation number
    mode: str                 # extractive / llm / none
    note: str = ""
    other_papers: list = field(default_factory=list)
    seconds: float = 0.0
    query_id: int = None

    @property
    def answered(self):
        return self.mode != "none"


def split_sentences(text):
    """Abstract -> sentences, without breaking after 'e.g.', 'et al.' and similar."""
    text = re.sub(r"\s+", " ", (text or "").strip())
    if not text:
        return []
    parts, out = _SPLIT.split(text), []
    for part in parts:
        if out and (out[-1].lower().endswith(ABBREVIATIONS) or len(out[-1].split()) < 4):
            out[-1] = f"{out[-1]} {part}"
        else:
            out.append(part)
    return [s for s in out if len(s.split()) >= 4]


def _cosine_rows(matrix, vector):
    if matrix.shape[0] == 0:
        return np.zeros(0)
    prod = matrix @ vector.T
    return np.asarray(prod.toarray() if hasattr(prod, "toarray") else prod).ravel()


def library_paper_ids(scope, user=None):
    """Allowed papers for a scope (canonical ids), or None for the whole corpus."""
    if scope == "all":
        return None
    q = db.session.query(SavedPaper.paper_id)
    if scope == "mine":
        q = q.filter(SavedPaper.user_id == (user.id if user else -1))
    ids = {pid for (pid,) in q}
    canon = dict(db.session.query(Paper.id, Paper.canonical_id).filter(Paper.id.in_(ids))) if ids else {}
    return {canon.get(i) or i for i in ids}


def retrieve(question, scope="all", user=None, k_papers=CANDIDATE_PAPERS):
    """Candidate papers for the question: [(paper_id, prior)] where prior is 1.0 for the best paper."""
    from modules.search import get_index
    idx = get_index()
    allowed = library_paper_ids(scope, user)
    ranked = idx.ranked("papers", question, "hybrid", 300)
    hits = [(pid, s) for pid, s, _, _ in ranked if allowed is None or pid in allowed][:k_papers]
    if not hits:
        return idx, []
    best = hits[0][1]
    return idx, [(pid, s / best) for pid, s in hits]


def question_weights(idx, question):
    """Question words -> IDF weight. Words the library has never seen get the highest weight."""
    vocab, idf = idx.vectorizer.vocabulary_, idx.vectorizer.idf_
    analyzer = idx.vectorizer.build_analyzer()
    top = float(idf.max())
    return {t: (float(idf[vocab[t]]) if t in vocab else top) for t in analyzer(question) if " " not in t}


def score_passages(idx, question, papers, priors):
    """Split abstracts into passages and score them against the question."""
    passages = []
    titles = {p.id: p.title or "" for p in papers}
    for paper in papers:
        sents = split_sentences(paper.abstract)
        for i, s in enumerate(sents):
            passages.append(Passage(paper.id, i, s, before=sents[i - 1] if i else "",
                                    after=sents[i + 1] if i + 1 < len(sents) else ""))
    if not passages:
        return passages, None
    texts = [p.text for p in passages]
    tf = normalize(idx.vectorizer.transform([question] + texts))
    lex = _cosine_rows(tf[1:], tf[0])
    vecs = idx.embed([question] + texts)
    sem = np.clip(vecs[1:] @ vecs[0], 0, 1)
    weights = question_weights(idx, question)
    total = sum(weights.values()) or 1.0
    analyzer = idx.vectorizer.build_analyzer()
    for p, l, s in zip(passages, lex, sem):
        words = set(analyzer(p.text + " " + titles.get(p.paper_id, "")))
        p.coverage = sum(w for t, w in weights.items() if t in words) / total
        p.relevance = float(0.55 * l + 0.45 * s)
        p.score = float(LEX_W * l + SEM_W * s + PRIOR_W * priors.get(p.paper_id, 0.0))
    return passages, vecs[1:]


def select_passages(passages, vecs, k=MAX_PASSAGES, per_paper=MAX_PER_PAPER, lam=MMR_LAMBDA):
    """Maximal Marginal Relevance: relevant passages that add new information."""
    chosen, per = [], {}
    remaining = list(range(len(passages)))
    best_score = max((p.score for p in passages), default=0.0)
    while remaining and len(chosen) < k:
        def mmr(i):
            redundancy = max((float(vecs[i] @ vecs[j]) for j in chosen), default=0.0)
            return lam * passages[i].score - (1 - lam) * redundancy
        i = max(remaining, key=lambda j: (mmr(j), -j))
        remaining.remove(i)
        p = passages[i]
        if p.score < 0.5 * best_score:
            break
        if per.get(p.paper_id, 0) >= per_paper:
            continue
        chosen.append(i)
        per[p.paper_id] = per.get(p.paper_id, 0) + 1
    return [passages[i] for i in chosen]


def _number_citations(selected):
    citations = {}
    for p in selected:
        if p.paper_id not in citations:
            citations[p.paper_id] = len(citations) + 1
        p.number = citations[p.paper_id]
    return citations


def extractive_answer(selected, n_papers):
    lines = [f"Based on {n_papers} relevant paper{'s' if n_papers != 1 else ''} in the library, "
             f"the most relevant findings are:"]
    for p in selected:
        lines.append(f"- {p.text.rstrip()} [{p.number}]")
    return "\n".join(lines)


def llm_answer(question, selected, papers):
    """Optional: ask a local Ollama model to write prose from the passages only. Returns text or None."""
    cfg = current_app.config
    if not cfg.get("OLLAMA_ENABLED"):
        return None
    sources = "\n".join(f"[{p.number}] ({papers[p.paper_id].title}) {p.text}" for p in selected)
    prompt = ("You are a research assistant. Answer the question using ONLY the numbered passages. "
              "Every sentence must end with the number of the passage it comes from, like [1]. "
              "If the passages do not answer the question, reply exactly: INSUFFICIENT.\n\n"
              f"Passages:\n{sources}\n\nQuestion: {question}\nAnswer:")
    try:
        resp = requests.post(cfg["OLLAMA_URL"].rstrip("/") + "/api/generate", timeout=(3, 90),
                             json={"model": cfg["OLLAMA_MODEL"], "prompt": prompt, "stream": False,
                                   "options": {"temperature": 0.1}})
        resp.raise_for_status()
        text = (resp.json().get("response") or "").strip()
    except (requests.RequestException, ValueError):
        return None
    return validate_llm_answer(text, {p.number for p in selected})


def validate_llm_answer(text, valid_numbers):
    """Grounding check: keep only sentences that cite an existing passage; reject if nothing is left."""
    if not text or "INSUFFICIENT" in text.upper():
        return None
    kept = []
    for sent in split_sentences(text) or [text]:
        nums = {int(n) for n in re.findall(r"\[(\d+)\]", sent)}
        if nums and nums <= valid_numbers:
            kept.append(sent)
    return " ".join(kept) if kept else None


def answer_question(question, scope="all", user=None, use_llm=True, store=True):
    start = time.time()
    question = (question or "").strip()[:500]
    idx, hits = retrieve(question, scope, user) if query_terms(question) else (None, [])
    priors = dict(hits)
    papers = {p.id: p for p in Paper.query.filter(Paper.id.in_(list(priors))).all()} if hits else {}
    ordered = [papers[pid] for pid, _ in hits if pid in papers]
    passages, vecs = score_passages(idx, question, ordered, priors) if ordered else ([], None)
    best = max((p.coverage for p in passages), default=0.0)
    if not passages or best < MIN_COVERAGE:
        ans = Answer(question, "I could not find enough material in the library to answer this question reliably. "
                     "Try different words, a broader scope, or search the external sources.",
                     [], {}, {}, "none", note=f"best passage covers {best:.0%} of the question (minimum {MIN_COVERAGE:.0%})",
                     other_papers=ordered[:5])
    else:
        selected = select_passages(passages, vecs)
        citations = _number_citations(selected)
        cited = {pid: papers[pid] for pid in citations}
        text, mode, note = None, "extractive", ""
        if use_llm:
            text = llm_answer(question, selected, papers)
            if text:
                mode = "llm"
            elif current_app.config.get("OLLAMA_ENABLED"):
                note = "The local language model was unavailable or its answer failed the citation check; " \
                       "showing the extractive answer."
        if not text:
            text = extractive_answer(selected, len(cited))
        ans = Answer(question, text, selected, cited, citations, mode, note,
                     other_papers=[p for p in ordered if p.id not in cited][:5])
    ans.seconds = round(time.time() - start, 2)
    if store and user is not None:
        row = AssistantQuery(user_id=user.id, question=question, answer=ans.text,
                             citations=list(ans.citations), mode=ans.mode)
        db.session.add(row)
        db.session.commit()
        ans.query_id = row.id
    return ans


# ---------------------------------------------------------------------------
# Display helpers
# ---------------------------------------------------------------------------
def highlight(text, question):
    """Escape the passage and wrap words shared with the question in <mark> (stems: 'networks' ~ 'network')."""
    stems = {t[:6] for t in query_terms(question) if len(t) > 2}
    out = []
    for token in re.split(r"(\W+)", text or ""):
        if token and len(token) > 2 and token.lower()[:6] in stems:
            out.append(Markup("<mark>") + escape(token) + Markup("</mark>"))
        else:
            out.append(escape(token))
    return Markup("").join(out)


def render_answer(text):
    """Answer text -> HTML: bullet lines become a list, [n] becomes a link to passage n."""
    def cite(match):
        n = match.group(1)
        return f'<a class="cite" href="#source-{n}">[{n}]</a>'
    lines = [ln for ln in (text or "").split("\n") if ln.strip()]
    html, items = [], []
    for ln in lines:
        body = re.sub(r"\[(\d+)\]", cite, str(escape(ln.lstrip("- "))))
        if ln.startswith("- "):
            items.append(f"<li>{body}</li>")
        else:
            if items:
                html.append("<ul>" + "".join(items) + "</ul>")
                items = []
            html.append(f"<p>{body}</p>")
    if items:
        html.append("<ul>" + "".join(items) + "</ul>")
    return Markup("".join(html))
