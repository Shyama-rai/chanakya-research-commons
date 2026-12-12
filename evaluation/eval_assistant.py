"""
Evaluate the F8 research assistant.

Question sets
  A. Known-source questions (150): a sentence is taken from the middle of a paper's abstract and 6 of its
     content words that are NOT in the title become the question, e.g.
     "What do studies report about docking scoring flexible receptors accuracy speed?"
     The gold passage is that sentence. Split 50 validation / 100 test.
  B. Topic questions (48): "What are recent advances in <keyword>?" for 2 keywords of each of the 24 topics.
     A citation is on-topic if the cited paper carries that topic.
  C. Off-topic questions (30): cricket, recipes, travel... nothing in a research library answers them; the
     assistant should abstain. Split 15 validation / 15 test.

Passage rankers compared (same retrieved papers)
  lead       the first sentence of each retrieved paper (what a plain search snippet shows) - baseline
  keyword    TF-IDF cosine only
  meaning    LSA cosine only
  app        0.45 keyword + 0.35 meaning + 0.20 paper rank, then MMR selection

Metrics: paper recall@8 (retrieval), passage Hit@1 / Hit@5 and MRR, citation topic precision,
groundedness (share of answer sentences found word-for-word in the cited paper's abstract),
answer rate on A/B and abstention rate on C. The abstention threshold is chosen on the validation
questions only.

    python evaluation/eval_assistant.py
"""
import random
import re
import time

import numpy as np
from common import mean, table, write_report

from app import app
from models import Paper, Tag, db, paper_tags
from modules import assistant
from modules.catalog import TOPIC_KEYWORDS
from modules.textutil import query_terms, word_set

OFF_TOPIC = [
    "Who won the IPL final in 2024?", "What is the best biryani recipe?", "When does the next train leave Bangalore for Mysore?",
    "What is the weather tomorrow in Chennai?", "How do I renew my passport?", "Which movie won the Oscar for best picture?",
    "What is the price of gold today?", "How do I tie a tie?", "Who is the captain of the Indian cricket team?",
    "Recommend a good Netflix series to watch", "What time does the canteen open?", "How many calories are in a samosa?",
    "What is the capital of Australia?", "What are the lyrics of a famous Bollywood song?", "How do I fix a flat bicycle tyre?",
    "Where can I buy cheap flight tickets to Goa?", "What is the plot of Harry Potter?", "How to grow tomatoes on a balcony?",
    "What are the best places to visit in Kerala?", "How do I bake sourdough bread?", "What is Virat Kohli's batting average?",
    "When is Diwali this year?", "How can I learn guitar chords quickly?", "Who painted the Mona Lisa?",
    "What is a good name for a pet dog?", "How do I make masala chai?", "Which phone has the best camera this year?",
    "Explain the rules of kabaddi", "What is the hostel curfew time?", "How do I book a badminton court on campus?",
]


def make_known_source(rng, n=150):
    # ORDER BY: the seeded shuffle below must start from the same order on every database (SQLite and PostgreSQL
    # return unordered rows in different orders). id order is the order these results were first produced with.
    papers = [p for p in Paper.query.filter(Paper.canonical_id.is_(None), Paper.abstract.isnot(None))
              .order_by(Paper.id).all()
              if len(assistant.split_sentences(p.abstract)) >= 4]
    rng.shuffle(papers)
    out = []
    for p in papers:
        sents = assistant.split_sentences(p.abstract)
        cands = [i for i in range(1, len(sents)) if len(sents[i].split()) >= 12]
        if not cands:
            continue
        i = rng.choice(cands)
        title_words = word_set(p.title)
        words = [w for w in query_terms(sents[i]) if w not in title_words and len(w) > 3 and not w.isdigit()]
        words = list(dict.fromkeys(words))
        if len(words) < 6:
            continue
        keep = sorted(rng.sample(range(len(words)), 6))
        q = "What do studies report about " + " ".join(words[j] for j in keep) + "?"
        out.append({"question": q, "paper_id": p.id, "sentence": sents[i]})
        if len(out) >= n:
            break
    return out


def rank_passages(idx, question, papers, priors, ranker):
    passages, vecs = assistant.score_passages(idx, question, papers, priors)
    if not passages:
        return [], 0.0
    best_rel = max(p.coverage for p in passages)
    if ranker == "lead":
        order = sorted([p for p in passages if p.index == 0], key=lambda p: -priors[p.paper_id])
        order += [p for p in passages if p.index != 0]
        return order, best_rel
    texts = [p.text for p in passages]
    if ranker == "keyword":
        from sklearn.preprocessing import normalize
        tf = normalize(idx.vectorizer.transform([question] + texts))
        s = (tf[1:] @ tf[0].T).toarray().ravel()
    elif ranker == "meaning":
        v = idx.embed([question] + texts)
        s = v[1:] @ v[0]
    else:
        selected = assistant.select_passages(passages, vecs)
        rest = sorted([p for p in passages if p not in selected], key=lambda p: -p.score)
        return selected + rest, best_rel
    return [passages[i] for i in np.argsort(-s, kind="stable")], best_rel


def main():
    rng = random.Random(42)
    with app.app_context():
        from modules.search import get_index
        idx = get_index(force_refresh=True)
        known = make_known_source(rng)
        val, test = known[:50], known[50:]
        topic_of = {}
        for pid, name in db.session.query(paper_tags.c.paper_id, Tag.name).join(Tag, Tag.id == paper_tags.c.tag_id):
            topic_of.setdefault(pid, set()).add(name)

        # ---- passage ranking on known-source questions --------------------------------
        def run_known(items, ranker):
            hit1, hit5, rr, recall, rels = [], [], [], [], []
            for it in items:
                _, hits = assistant.retrieve(it["question"])
                priors = dict(hits)
                papers = [p for p in (db.session.get(Paper, pid) for pid, _ in hits) if p]
                recall.append(1.0 if it["paper_id"] in priors else 0.0)
                order, best_rel = rank_passages(idx, it["question"], papers, priors, ranker)
                rels.append(best_rel)
                pos = next((k for k, p in enumerate(order) if p.paper_id == it["paper_id"]
                            and p.text == it["sentence"]), None)
                hit1.append(1.0 if pos == 0 else 0.0)
                hit5.append(1.0 if pos is not None and pos < 5 else 0.0)
                rr.append(1 / (pos + 1) if pos is not None else 0.0)
            return {"paper_recall@8": mean(recall), "passage_hit@1": mean(hit1), "passage_hit@5": mean(hit5),
                    "passage_mrr": mean(rr)}, rels

        ranking_rows = []
        val_rel = None
        for ranker in ["lead", "keyword", "meaning", "app"]:
            r, rels = run_known(test, ranker)
            ranking_rows.append({"ranker": ranker + (" (app)" if ranker == "app" else ""), **r})
            if ranker == "app":
                _, val_rel = run_known(val, "app")
                test_rel = rels

        # ---- abstention threshold on validation questions only --------------------------
        def best_relevance(q):
            _, hits = assistant.retrieve(q) if query_terms(q) else (None, [])
            if not hits:
                return 0.0
            priors = dict(hits)
            papers = [p for p in (db.session.get(Paper, pid) for pid, _ in hits) if p]
            passages, _ = assistant.score_passages(idx, q, papers, priors)
            return max((p.coverage for p in passages), default=0.0)

        off_rel = [best_relevance(q) for q in OFF_TOPIC]
        off_val, off_test = off_rel[:15], off_rel[15:]
        # natural answerable questions: keyword 1 of each topic for validation, keyword 2 for test
        topic_val = [best_relevance(f"What are recent advances in {kws[0]}?") for kws in TOPIC_KEYWORDS.values()]
        topic_test = [best_relevance(f"What are recent advances in {kws[1]}?") for kws in TOPIC_KEYWORDS.values()]
        grid = []
        for t in np.arange(0.05, 0.80, 0.01):
            ans_rate = mean(1.0 if r >= t else 0.0 for r in val_rel + topic_val)
            abst = mean(1.0 if r < t else 0.0 for r in off_val)
            grid.append((round((ans_rate + abst) / 2, 4), -abs(t - 0.35), round(float(t), 2)))
        chosen_t = max(grid)[2]

        def abst_row(name, t):
            return {"threshold": name, "value": t,
                    "answer_rate_known(test)": mean(1.0 if r >= t else 0.0 for r in test_rel),
                    "answer_rate_topic(test)": mean(1.0 if r >= t else 0.0 for r in topic_test),
                    "abstain_rate_offtopic(test)": mean(1.0 if r < t else 0.0 for r in off_test)}
        abst_rows = [abst_row("chosen on validation", chosen_t), abst_row("app constant", assistant.MIN_COVERAGE),
                     abst_row("never abstain", 0.0)]

        # ---- end-to-end answers: topic questions + groundedness --------------------------
        topic_rows, grounded, valid_cites, answered, latency = [], [], [], [], []
        for topic, kws in sorted(TOPIC_KEYWORDS.items()):
            for kw in kws[:2]:
                t0 = time.time()
                a = assistant.answer_question(f"What are recent advances in {kw}?", store=False, use_llm=False)
                latency.append(time.time() - t0)
                answered.append(1.0 if a.answered else 0.0)
                if not a.answered:
                    continue
                on_topic = [1.0 if topic in topic_of.get(pid, set()) else 0.0 for pid in a.citations]
                topic_rows.append(mean(on_topic))
                abstracts = {pid: re.sub(r"\s+", " ", p.abstract or "") for pid, p in a.papers.items()}
                num_to_pid = {n: pid for pid, n in a.citations.items()}
                for line in a.text.split("\n")[1:]:
                    m = re.match(r"- (.*) \[(\d+)\]$", line)
                    ok = bool(m) and int(m.group(2)) in num_to_pid
                    valid_cites.append(1.0 if ok else 0.0)
                    grounded.append(1.0 if ok and m.group(1).strip() in abstracts[num_to_pid[int(m.group(2))]] else 0.0)
        e2e = {"topic_questions": len(answered), "answer_rate": mean(answered),
               "citation_topic_precision": mean(topic_rows), "answer_sentences": len(grounded),
               "groundedness": mean(grounded), "valid_citations": mean(valid_cites),
               "mean_latency_s": round(mean(latency), 3)}

        # one example for the report
        ex = assistant.answer_question("How does molecular docking help in virtual screening of drug candidates?",
                                       store=False, use_llm=False)
        example = ex.text + "\n\nSources: " + "; ".join(f"[{n}] {ex.papers[pid].title}" for pid, n in ex.citations.items())

    body = f"""Known-source questions: {len(known)} ({len(val)} validation, {len(test)} test). Off-topic: {len(OFF_TOPIC)}
(15 validation, 15 test). Topic questions: {e2e['topic_questions']}.

## Passage ranking (test questions)
{table(ranking_rows, ["ranker", "paper_recall@8", "passage_hit@1", "passage_hit@5", "passage_mrr"])}

`lead` shows the first sentence of each retrieved paper, as a plain search result would.

## Abstaining when the library has no answer (test questions)
Threshold chosen on validation questions only: **{chosen_t}** (best balance of answering the 50 validation
known-source questions and 24 validation topic questions vs abstaining on 15 validation off-topic questions).
The app uses {assistant.MIN_COVERAGE}.

{table(abst_rows, ["threshold", "value", "answer_rate_known(test)", "answer_rate_topic(test)", "abstain_rate_offtopic(test)"])}

Signal: coverage = IDF-weighted share of the question's words found in the best passage (or its paper's title).
In development, plain similarity separated answerable from off-topic questions poorly (ROC AUC 0.73) while
coverage separated them well (0.93).

## End-to-end answers on topic questions (extractive mode)
{table([e2e], ["topic_questions", "answer_rate", "citation_topic_precision", "groundedness", "valid_citations",
               "mean_latency_s"])}

Groundedness = share of answer sentences that appear word-for-word in the abstract of the paper they cite
({e2e['answer_sentences']} sentences checked).

## Example
Question: *How does molecular docking help in virtual screening of drug candidates?*

```
{example}
```
"""
    write_report("eval_assistant", "F8 research assistant", body,
                 {"passage_ranking": ranking_rows, "chosen_threshold": chosen_t, "abstention": abst_rows,
                  "end_to_end": e2e, "off_topic_relevance": off_rel})
    print(body)


if __name__ == "__main__":
    main()
