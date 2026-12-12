"""F5: near-duplicate detection (MinHash + LSH) and author entity resolution."""
import numpy as np

from models import Author, Paper, PaperAuthor, PaperSource, db
from modules import dedup, entity_resolution as er
from modules.textutil import char_shingles, jaccard, normalize_title

ABSTRACT = ("We propose a graph neural network for molecular property prediction and show strong results "
            "on benchmark datasets with careful ablations and analysis of failure cases.")


def rec(i, title, authors=("Ada Lovelace", "Alan Turing"), year=2021, abstract=ABSTRACT):
    return {"id": i, "title": title, "authors": list(authors), "year": year, "abstract": abstract}


def test_minhash_estimates_jaccard():
    a = char_shingles(normalize_title("Graph neural networks for molecular property prediction"))
    b = char_shingles(normalize_title("Graph neural networks for molecule property prediction"))
    h = dedup.MinHasher(num_perm=256)
    estimate = float(np.mean(h.signature(a) == h.signature(b)))
    assert abs(estimate - jaccard(a, b)) < 0.12


def test_detects_realistic_variants():
    base = "Graph Neural Networks for Molecular Property Prediction: A Benchmark Study"
    records = [
        rec(1, base),
        rec(2, base.lower()),                                            # lower case
        rec(3, "Graph Nueral Networks for Molecular Property Prediction: A Benchmark Study"),  # typo
        rec(4, base + " (Preprint)", authors=("A. Lovelace", "Turing, Alan")),  # suffix + author variants
        rec(5, "Reinforcement learning for warehouse robot navigation in dynamic settings",
            authors=("Grace Hopper",), abstract="Robots learn to navigate warehouses with reinforcement learning."),
    ]
    pairs = {(a, b) for a, b, _, _ in dedup.detect_duplicates(records)}
    assert {(1, 2), (1, 3), (1, 4)} <= pairs
    assert not any(5 in p for p in pairs)
    assert dedup.clusters_from_pairs([(a, b) for a, b in pairs]) == [[1, 2, 3, 4]]


def test_same_title_different_work_is_vetoed():
    records = [rec(1, "Internet of Things and Sensor Networks", abstract="Chapter about LoRa radios and energy use."),
               rec(2, "Internet of Things and Sensor Networks", abstract="Survey of privacy attacks on smart homes.")]
    assert dedup.detect_duplicates(records) == []


def test_exact_title_baseline_misses_typos():
    records = [rec(1, "Deep learning for crop disease detection"), rec(2, "Deep lerning for crop disease detection")]
    assert dedup.exact_title_baseline(records) == []
    assert [(a, b) for a, b, _, _ in dedup.detect_duplicates(records)] == [(1, 2)]


def test_apply_dedup_keeps_best_record_as_canonical(app):
    rich = Paper(title="Attention mechanisms for low resource machine translation", doi="10.1/x", openalex_id="W1",
                 abstract=ABSTRACT, publication_year=2020)
    poor = Paper(title="attention mechanisms for low-resource machine translation", abstract=ABSTRACT,
                 publication_year=2020)
    db.session.add_all([poor, rich])  # poor gets the lower id
    db.session.commit()
    db.session.add_all([PaperSource(paper_id=rich.id, source="openalex", external_id="W1"),
                        PaperSource(paper_id=poor.id, source="partner_repository", external_id="P1")])
    db.session.commit()
    summary = dedup.apply_dedup()
    assert summary["records_merged"] == 1
    assert poor.canonical_id == rich.id and rich.canonical_id is None


# ---------------------------------------------------------------------------
# Entity resolution
# ---------------------------------------------------------------------------
def make_index():
    authors = {1: "Yann LeCun", 2: "Yves LeCun", 3: "Geoffrey E. Hinton", 4: "Wei Zhang"}
    paper_authors = {10: [(1, "Yann LeCun"), (3, "Geoffrey E. Hinton")],
                     11: [(2, "Yves LeCun"), (4, "Wei Zhang")]}
    topics = {10: {"machine-learning"}, 11: {"robotics"}}
    return er.AuthorIndex(authors, paper_authors, topics)


def test_name_similarity():
    assert er.name_similarity("Yann LeCun", "Yann LeCun") == 1.0
    assert er.name_similarity("LeCun, Yann", "Yann LeCun") == 1.0   # same name, just reordered
    for variant in ["Y. LeCun", "Yann Le Cun", "Y LeCun"]:
        assert er.name_similarity(variant, "Yann LeCun") == 0.9, variant
    assert er.name_similarity("Geoffrey Hinton", "Geoffrey E. Hinton") == 0.9   # missing middle name
    assert er.name_similarity("Yves LeCun", "Yann LeCun") < 0.8                  # different first name


def test_resolution_uses_coauthors_to_break_ties():
    idx = make_index()
    # 'Y. LeCun' fits both Yann and Yves; co-author Hinton points to Yann.
    aid, _, reason = er.resolve_mention(idx, "Y. LeCun", ["G. Hinton"], {"machine-learning"})
    assert (aid, reason) == (1, "linked")
    aid, _, _ = er.resolve_mention(idx, "Y. LeCun", ["W. Zhang"], {"robotics"})
    assert aid == 2
    # No context at all: two equally good candidates -> refuse to guess.
    aid, _, reason = er.resolve_mention(idx, "Y. LeCun", [], set())
    assert aid is None and reason in ("ambiguous", "evidence too weak")
    assert er.resolve_mention(idx, "Marie Curie", [], set())[0] is None


def test_exact_baseline():
    idx = make_index()
    assert er.exact_match_baseline(idx, "Yann LeCun") == 1
    assert er.exact_match_baseline(idx, "Y. LeCun") is None


def test_apply_entity_resolution_links_unresolved_mentions(app):
    a1, a2 = Author(name="Ada Lovelace", normalized_name="ada lovelace", openalex_id="A1"), \
        Author(name="Alan Turing", normalized_name="alan turing", openalex_id="A2")
    p1, p2 = Paper(title="Original paper"), Paper(title="Copy of the paper")
    db.session.add_all([a1, a2, p1, p2])
    db.session.flush()
    db.session.add_all([PaperAuthor(paper_id=p1.id, author_id=a1.id, raw_name="Ada Lovelace", position=0),
                        PaperAuthor(paper_id=p1.id, author_id=a2.id, raw_name="Alan Turing", position=1),
                        PaperAuthor(paper_id=p2.id, author_id=None, raw_name="A. Lovelace", position=0),
                        PaperAuthor(paper_id=p2.id, author_id=None, raw_name="Turing, Alan", position=1)])
    db.session.commit()
    summary = er.apply_entity_resolution()
    assert summary["linked"] == 2
    linked = {pa.raw_name: pa.author_id for pa in PaperAuthor.query.filter_by(paper_id=p2.id)}
    assert linked == {"A. Lovelace": a1.id, "Turing, Alan": a2.id}
