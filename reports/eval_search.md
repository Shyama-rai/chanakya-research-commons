# F5 search evaluation

Generated 2026-12-06T12:00:16 by `python evaluation/eval_search.py`.

Queries: 120 topic queries, 40 typo-title known-item queries,
100 abstract-content known-item queries. Corpus: 1876 canonical papers/articles.

| method | topic_P@10 | topic_NDCG@10 | topic_MRR | typo_Hit@1 | typo_Hit@10 | typo_MRR | content_Hit@10 | content_MRR | ms_per_query |
|---|---|---|---|---|---|---|---|---|---|
| baseline_like | 0.298 | 0.344 | 0.561 | 0.125 | 0.125 | 0.125 | 0.000 | 0.000 | 13.800 |
| keyword | 0.648 | 0.672 | 0.827 | 0.950 | 0.975 | 0.955 | 1.000 | 0.983 | 3.000 |
| semantic | 0.713 | 0.728 | 0.840 | 0.475 | 0.950 | 0.634 | 0.710 | 0.458 | 24.100 |
| hybrid | 0.712 | 0.726 | 0.841 | 0.900 | 0.975 | 0.924 | 1.000 | 0.789 | 26.100 |
| hybrid+pagerank | 0.708 | 0.724 | 0.838 | 0.850 | 0.975 | 0.906 | 1.000 | 0.781 | 26.600 |

**How to read this.** P@10 = share of the top 10 results that are relevant. NDCG@10 also rewards putting
relevant results higher. MRR = 1 / position of the first relevant result (1.0 = always first).
Hit@k = share of known-item queries whose target paper appears in the top k.

**Caveat.** Topic relevance uses the topic each paper was fetched for, which is a coarse label: a paper
found for "machine learning" may also be relevant to "data mining" but counts as non-relevant there.
Absolute topic scores are therefore underestimates; the comparison between methods is what matters.

