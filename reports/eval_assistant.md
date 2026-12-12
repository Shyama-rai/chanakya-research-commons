# F8 research assistant

Generated 2026-12-06T12:02:17 by `python evaluation/eval_assistant.py`.

Known-source questions: 150 (50 validation, 100 test). Off-topic: 30
(15 validation, 15 test). Topic questions: 48.

## Passage ranking (test questions)
| ranker | paper_recall@8 | passage_hit@1 | passage_hit@5 | passage_mrr |
|---|---|---|---|---|
| lead | 0.920 | 0.000 | 0.000 | 0.066 |
| keyword | 0.920 | 0.890 | 0.920 | 0.902 |
| meaning | 0.920 | 0.650 | 0.800 | 0.712 |
| app (app) | 0.920 | 0.880 | 0.900 | 0.892 |

`lead` shows the first sentence of each retrieved paper, as a plain search result would.

## Abstaining when the library has no answer (test questions)
Threshold chosen on validation questions only: **0.5** (best balance of answering the 50 validation
known-source questions and 24 validation topic questions vs abstaining on 15 validation off-topic questions).
The app uses 0.5.

| threshold | value | answer_rate_known(test) | answer_rate_topic(test) | abstain_rate_offtopic(test) |
|---|---|---|---|---|
| chosen on validation | 0.500 | 0.910 | 0.958 | 0.933 |
| app constant | 0.500 | 0.910 | 0.958 | 0.933 |
| never abstain | 0.000 | 1.000 | 1.000 | 0.000 |

Signal: coverage = IDF-weighted share of the question's words found in the best passage (or its paper's title).
In development, plain similarity separated answerable from off-topic questions poorly (ROC AUC 0.73) while
coverage separated them well (0.93).

## End-to-end answers on topic questions (extractive mode)
| topic_questions | answer_rate | citation_topic_precision | groundedness | valid_citations | mean_latency_s |
|---|---|---|---|---|---|
| 48 | 0.958 | 0.742 | 1.000 | 1.000 | 0.054 |

Groundedness = share of answer sentences that appear word-for-word in the abstract of the paper they cite
(215 sentences checked).

## Example
Question: *How does molecular docking help in virtual screening of drug candidates?*

```
Based on 4 relevant papers in the library, the most relevant findings are:
- Docking helps in the virtual screening of drug along with its hit identification. [1]
- Results demonstrate that GPU-accelerated molecular docking simulations and virtual screening can reduce computation times by up to 10-fold, enabling rapid and accurate identification of promising drug candidates. [2]
- AutoDock Vina, a new program for molecular docking and virtual screening, is presented. [3]
- In order to find possible antiviral drugs against HSV, this work makes use of computational drug discovery tools, including molecular docking virtual screening. [4]
- This study explores the implementation of GPU-accelerated computational methods to enhance molecular docking simulations and virtual screening techniques, two crucial components of drug discovery. [2]

Sources: [1] Review on Computational Bioinformatics and Molecular Modelling: Novel Tool for Drug Discovery; [2] Accelerating Drug Discovery: GPU-Enhanced Computational Biology Methods for Molecular Docking Simulations and Virtual Screening; [3] AutoDock Vina: Improving the speed and accuracy of docking with a new scoring function, efficient optimization, and multithreading; [4] COMPUTATIONAL DRUG DISCOVERY TARGETING HERPES: VIRTUAL SCREENING AND MOLECULAR DOCKING ANALYSIS OF POTENTIAL ANTIVIRAL COMPOUNDS
```

