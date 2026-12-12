# Intelligent features: methods, reasons and results (F5 to F9)

Every number below is reproduced by `python evaluation/run_all.py` (reports in `reports/`), run on the
demonstration database: 1,928 paper/article records (OpenAlex, arXiv, RSS; 52 merged duplicates), 76 members
(68 regular synthetic members, 6 planted spam/bot accounts, the demo admin and one real registered account),
2,830 posts and comments and 22,193 activity events, plus the planted ground truth described in [DATA.md](DATA.md).

> **Reports regenerated on 6 Dec 2026** (first run: 27 Nov 2026), after the evaluation code was made independent of
> the order in which the database returns rows (needed for PostgreSQL). Every quality metric is unchanged. What
> changed: the activity-event count (22,191 → 22,193: two events were recorded after the first run), the cophenetic
> correlations in the 8th decimal place, and the timings, which depend on machine load (all engines were about
> 3× faster in the new run; the comparisons between them still hold).

## F5 Unified search

### Keyword search: BM25 (SQLite FTS5)
**What it does.** Scores each document by the query words it contains. A word that is rare in the collection
(e.g. "docking") counts more than a common one ("method"), repeated words help with diminishing returns, and
long documents are not favoured just for being long. A Porter stemmer makes "networks" match "network".
**Why.** It is the standard keyword-ranking formula, is built into SQLite (no extra software), and is precise
when the user knows the words. Title words are weighted 4x, topics 2x.

### Meaning-based search: TF-IDF + LSA
**What it does.** TF-IDF turns each text into word weights. LSA (truncated SVD) compresses ~24,000 word
dimensions into 200 "concept" dimensions learned from which words appear together, so "drug candidates"
and "small molecules" end up close. Queries and documents are compared with cosine similarity.
**Why not a neural embedding model?** sentence-transformers would need PyTorch (~1 GB) on a nearly full
laptop disk. LSA is a classic data-mining technique, runs in milliseconds on a CPU, and is easy to explain.

### Hybrid: Reciprocal Rank Fusion (RRF)
`score = 1/(60 + keyword_rank) + 1/(60 + meaning_rank)`. A document ranked well by both methods rises.
RRF needs no score calibration between the two methods.

| Method | Topic P@10 | Typo-title Hit@1 | Content-query Hit@10 |
|---|---|---|---|
| Naive substring search (baseline) | 0.298 | 0.125 | 0.000 |
| Keyword (BM25) | 0.648 | **0.950** | **1.000** |
| Meaning (LSA) | **0.713** | 0.475 | 0.710 |
| **Hybrid (app default)** | 0.712 | 0.900 | **1.000** |
| Hybrid + PageRank | 0.708 | 0.850 | 1.000 |

Meaning search wins on topics, keyword search on exact recall; hybrid is close to the best of both.

### Graph ranking: PageRank on the citation graph (NetworkX)
A paper is important if important papers cite it (a random reader follows citations, 15% random jumps).
Duplicates are merged before computing it. Top papers found: *Learning representations by back-propagating
errors*, *word2vec*, Rubin's causal-effects paper: real classics. **Result:** mixing PageRank into
relevance ranking *lowered* accuracy slightly (it measures influence, not relevance to the query), so it
is offered as the "Most influential" sort option and shown as an "Influence N× average" badge instead.

### Near-duplicate detection: MinHash + LSH
1. Cut each normalised title into 4-character shingles (robust to typos and punctuation).
2. MinHash: 128 numbers per title; the share of equal numbers estimates the Jaccard similarity.
3. LSH: 32 bands of 4 numbers; only titles sharing a whole band become candidate pairs:
   **4,668 candidates instead of 1,853,775 pairs (0.25%)**, 1 second.
4. Verify: 0.6·title + 0.25·author-surname overlap + 0.15·abstract overlap, years within 1, with two
   vetoes: different abstracts, or no common authors (stops same-titled book chapters being merged).
5. Union-find groups duplicates; the record with the most identifiers/sources becomes canonical.

| Method | Precision | Recall | F1 |
|---|---|---|---|
| Baseline: identical normalised title | 1.000 | 0.325 | 0.491 |
| **MinHash + LSH (threshold 0.6)** | **1.000** | **0.975** | **0.987** |

It also found 13 duplicates that already existed in the real data (preprint vs journal version,
upper-case copies). The one miss lost half its title to a dropped subtitle.

Deduplication across sources also happens earlier, at ingestion (F4), by identifiers (DOI, arXiv ID,
OpenAlex ID), and search shows each paper once with all its sources ("Found in: openalex, arxiv").

### Author entity resolution
Blocking on surname keys → name compatibility (initials, reversed "Surname, First", missing middle
names, "Le Cun" = "LeCun") → context: co-author overlap and topic overlap.
Score = 0.55·name + 0.30·co-authors + 0.15·topic. Links only clear winners; ambiguous mentions stay unlinked.

| Method | Precision | Recall (rewritten names) |
|---|---|---|
| Baseline: exact normalised name | 1.000 | 0.140 |
| **Resolver** | **1.000** | **0.959** |

## F6 Recommendations

### Papers for a member
* **Content-based**: taste vector = declared interests + LSA vectors of saved papers (recent saves weigh more).
* **Item-based collaborative filtering**: papers are similar if the same members saved them
  (cosine similarity of columns of the member × paper matrix).
* **Topic-aware popularity** = content × popularity: the well-known papers *of your own topics*.
* **Final hybrid** = 0.8·topic-aware popularity + 0.2·CF, weights chosen on a **validation split**.
* Popularity has a floor (0.2) so brand-new relevant papers can still be recommended.

Temporal hold-out: the most recent 20% of each member's saves are hidden.

| Method | P@10 | Recall@10 | NDCG@10 | HitRate@10 |
|---|---|---|---|---|
| Random | 0.002 | 0.001 | 0.001 | 0.016 |
| Most popular (baseline) | 0.143 | 0.247 | 0.229 | 0.746 |
| First design (linear mix) | 0.110 | 0.195 | 0.179 | 0.683 |
| **Hybrid (app)** | **0.160** | **0.289** | **0.285** | 0.857 |
| Cold start (interests only) | 0.154 | 0.280 | 0.269 | 0.889 |

Lesson: the first design lost to plain popularity because members mostly save the classics *of their own
topics*; multiplying topic match by popularity fixed it.

### Cold start (new members)
Declared interests (profile tags + free text) × popularity. Every member gets a sensible list on day one;
the "For you" page tells them suggestions become more personal as they save papers.

### "Members who saved this also saved": FP-Growth association rules (mlxtend)
Each member's saved set is a transaction. FP-Growth finds pairs saved together by ≥ 3 members, giving rules
A → B with **support** (share of members with both), **confidence** P(B | A) and **lift** (> 1 = more than chance).
Rules are ranked by confidence × support. Fallbacks: co-save counts, then content similarity, so
**every** library item shows something.

| Method (top 144 pairs vs 144 planted bundle pairs) | Precision |
|---|---|
| Co-occurrence counts (baseline) | 0.340 |
| FP-Growth ranked by lift | 0.278 |
| **FP-Growth ranked by confidence × support** | **0.389** |

### People to connect with
0.6·cosine similarity of members' interest/activity vectors + 0.25·shared-tag Jaccard + 0.15·same
**Louvain community** (community detection on the follow + discussion graph). Already-followed members,
yourself, administrators and confirmed spam accounts are excluded. Each suggestion says why ("Shares #crispr; in your
research community").

| Method (20% of follows hidden) | P@5 | Recall@10 | HitRate@10 |
|---|---|---|---|
| Random | 0.027 | 0.153 | 0.254 |
| Most followed | 0.051 | 0.260 | 0.407 |
| Same department | 0.186 | 0.610 | 0.763 |
| Interests only | 0.203 | **0.689** | **0.831** |
| **Interests + community (app)** | **0.210** | 0.675 | 0.814 |

### Discussions in the feed
Posts whose LSA vectors match the member's interests and saved papers join the personal feed with the
label "Recommended for you".

## F7 Trends and monitoring

### Attributing activity to topics
Every event in `activity_event` is mapped to the topics it is about: a paper view or save to the paper's topic
tags (a merged duplicate inherits its canonical paper's topics), a post, comment or upvote to the discussion's
tags, a topic follow to that topic. Searches carry only text, so they are classified: first by **keyword
phrases** (all words of a topic phrase present, e.g. "UPI digital payments" → fintech), otherwise by **nearest
LSA centroid** (the average concept vector of the topic's papers, cosine ≥ 0.35). Two safeguards make the
resulting topic × day series honest: one member contributes at most **3 units per topic per day**, and members
with an open or confirmed spam flag are left out.

### Trending topics (sliding windows)
For a window of W = 7, 14 or 30 days, a topic's recent activity is compared with the average of the four
previous windows: `score = (recent − baseline) / √(baseline + 1)`, a Poisson-style z-score, so growth counts
more when it is large relative to normal noise. Topics need at least 5 units and score > 1 to be "trending".
During every planted spike the spiking topic is ranked **#1** on day 3 and day 6 (6 of 6 checks).

### Spike alerts (anomaly detection)
Each day is judged on the last 3 days of activity (a short sliding window that evens out noisy days) and
compared with the previous 28 days using a **robust z-score**: `(x − median) / max(1.4826·MAD, √median, 1)`.
Median and MAD (median absolute deviation) are not pulled up by earlier bursts or holidays the way the mean and
standard deviation are. Days with z ≥ 10 and at least 20 units become alert days; consecutive alert days are
merged into one alert, stored in `trend_alert`, shown on the Trends page and in the feed of members who follow
the topic or list it as an interest.

**Protocol.** Each detector's settings (smoothing, threshold, minimum volume) were chosen on the *tuning period*
(15 May to 31 July, containing the fintech spike) and then scored unchanged on the *test period* (August
onwards: crispr and ai-regulation). A spike counts as detected when an alert for its topic starts between one day
before and three days after it began.

| Detector (test period) | Recall | Precision | Unplanted alerts |
|---|---|---|---|
| Compare with topic's overall average (naive, uses the future) | 1.00 | 0.22 | 7 |
| Mean / standard deviation of previous 28 days | 1.00 | 0.67 | 1 |
| Exponentially weighted mean / variance | 1.00 | 0.67 | 1 |
| **Robust median / MAD (app)** | **1.00** | **0.67** | 1 |

The one remaining "unplanted" alert (natural-language-processing, 10 Oct) is a genuine organic burst: two NLP
threads received about 40 comments and upvotes in four days. **Ablation:** without the per-member cap and with
spam accounts included, the same detector raises 17 alerts, 15 of them false, mostly caused by the scraper bot's
1,500 views in two hours.

### Trending searches (stream mining)
The search stream is processed once, in time order, with two fixed-size summaries instead of a full table of
counts. A **Count-Min Sketch** (5 rows × 272 counters) estimates any query's frequency and never under-counts;
**Space-Saving** (k = 200 counters) keeps the heavy hitters. Measured on 3,181 searches (1,361 distinct queries):

| Count-Min size | Counters | Mean over-count | Worst over-count | Guaranteed bound e/w·N |
|---|---|---|---|---|
| 68 × 5 | 340 | 30.6 | 68 | 127 |
| 136 × 5 | 680 | 12.0 | 29 | 64 |
| **272 × 5 (app)** | 1,360 | **4.3** | 16 | 32 |
| 544 × 5 | 2,720 | 1.2 | 10 | 16 |

Top-10 recovery with k = 200: 7/10 when candidates are ranked by their Count-Min estimate (the app), 9/10 with
Space-Saving's own counts; with k = 400 the own-count ranking is exact. The search stream is long-tailed (the most
frequent query occurs about 30 times), which is the hard case for heavy-hitter summaries. On this small stream
the memory saving is modest; the summaries pay off because their size does not grow with the stream.

### Spam and abnormal-activity flags
Each member gets eight behaviour features: share of texts with external links (scholarly and code domains such
as arxiv.org, doi.org and github.com are trusted), share with advertising language, share of near-identical
texts (Jaccard ≥ 0.6), posts and comments per active day, most follows within 24 hours, most actions within one
hour, share of activity between 00:00 and 05:00, and texts written versus upvotes received. Three detectors are
combined:

* **Content rule**: links or advertising in at least half of a member's (3+) texts → spam.
* **Peer comparison**: robust z-score of each (log-scaled) feature against all members; ≥ 3.5 is extreme.
* **Isolation Forest** (scikit-learn, 300 trees): unusual *combinations* of features are isolated in fewer
  random splits; the top 10% are anomalous.

The app flags a member when the content rule fires, or when peer comparison **and** Isolation Forest agree and
the member's posts are not clearly appreciated by others (≥ 0.5 upvotes per item). That last condition was added
after a deployment run flagged the most active, well-liked faculty member. Each flag carries plain-language
reasons; an admin confirms (the account is deactivated and its activity leaves trends and analytics) or dismisses
it. Re-running never re-opens a reviewed flag, and an unreviewed flag that no longer applies is withdrawn.

| Detector (6 planted accounts among 75 scored) | Precision | Recall | F1 | Average precision |
|---|---|---|---|---|
| Most active accounts (baseline) | 0.17 | 0.17 | 0.17 | 0.22 |
| Content rule only | 1.00 | 0.83 | 0.91 | 0.85 |
| Peer comparison only | 0.60 | 1.00 | 0.75 | 1.00 |
| Isolation Forest only | 0.75 | 1.00 | 0.86 | 1.00 |
| **Combined (app)** | **1.00** | **1.00** | **1.00** | **1.00** |

With the content features removed (spammers writing normal-looking text) the combined detector still finds all
six. These scores are optimistic: the planted spammers are clear-cut.

## F8 Research assistant

**Retrieval.** The question goes through the F5 hybrid search (BM25 + LSA, fused by RRF); the best eight papers
are candidates. The member can restrict the scope to the Chanakya library or to their own library.
**Passages.** Abstracts are split into sentences (the splitter keeps "e.g.", "et al." and similar intact and also
splits "results.Next" where a space is missing). Each sentence is scored
`0.45 · keyword similarity (TF-IDF cosine) + 0.35 · meaning similarity (LSA cosine) + 0.20 · its paper's retrieval rank`.
**Selection.** Maximal Marginal Relevance picks up to five passages that are relevant but not repeats of each
other, at most two per paper.
**Answer.** In extractive mode (the default) the answer consists only of the selected sentences, quoted word for
word, each followed by its citation [n]; the passages are shown with their surrounding sentences and the words
shared with the question highlighted. With `OLLAMA_ENABLED=true` a local model may rewrite the passages as prose,
but its output is kept only if every sentence cites an existing passage; otherwise the extractive answer is used.
**Abstaining.** *Coverage* is the share of the question's important words (IDF-weighted; unknown words weigh the
most) found in a passage or its paper's title. Below 0.50 the assistant says it could not find enough material.
In development, plain similarity separated answerable from off-topic questions poorly (ROC AUC 0.73); coverage
separated them well (0.93). The threshold was chosen on validation questions only.

| Passage ranking (100 test questions with a known source sentence) | Hit@1 | Hit@5 | MRR |
|---|---|---|---|
| First sentence of each retrieved paper (what a search snippet shows) | 0.00 | 0.00 | 0.07 |
| Meaning (LSA) only | 0.65 | 0.80 | 0.71 |
| Keyword (TF-IDF) only | 0.89 | 0.92 | 0.90 |
| **App (combined + MMR)** | 0.88 | 0.90 | 0.89 |

Paper recall@8 is 0.92. The known-source questions are built from words of the gold sentence, which favours
keyword matching; the combined score is kept because natural questions use different words more often.

| Behaviour on test questions | Rate |
|---|---|
| Answers known-source questions | 0.91 |
| Answers topic questions ("What are recent advances in …?") | 0.96 |
| Abstains on off-topic questions (cricket, recipes, travel …) | 0.93 |
| Answer sentences found word-for-word in the cited abstract (groundedness) | 1.00 |
| Citations pointing to a shown passage | 1.00 |
| Cited papers carrying the question's topic | 0.74 |

Mean time per answer: about 0.05 s on a laptop CPU (0.16 s in the 27 Nov run; timings vary with machine load).

## F9 Institutional analytics dashboard

### Star schema, Parquet and DuckDB
The app database is designed for the website (many small reads and writes); analytics scans everything. So
`scripts/build_warehouse.py` copies the data into a **star schema** (the "gold" layer in `data/warehouse/`):

* dimensions: `dim_date`, `dim_member` (role, department, flag status), `dim_department`, `dim_topic` (home
  department), `dim_paper` (canonical papers only, so duplicates count once);
* bridge: `bridge_paper_topic`;
* facts: `fact_activity` (one row per event), `fact_topic_activity` (event × topic, weight 1/number of topics),
  `fact_interaction` (comment, reply, upvote or follow from one member to another), `fact_save`,
  `fact_discussion` (posts attaching a paper and the comments on them).

Tables are stored as **Parquet** (compressed, column-oriented) and queried with **DuckDB**, an embedded analytical
engine that reads only the columns a query needs. Each request opens an in-memory DuckDB connection with views
over the Parquet files, so there are no file locks and the website's database is never queried by analytics.
The warehouse rebuilds in a few seconds (`build_dataset.py`, the scheduler or the dashboard's "Refresh data").

**Dashboard.** University → department → topic → member drill-down (click a heatmap cell, a row or a name), with
date-range and department filters and a switch to include or exclude flagged accounts. It shows topics by
department (heatmap) and over time, reading and discussion engagement trends, the most saved and most discussed
papers, the department × department interaction matrix with the share of cross-department interaction, and each
member's topics and collaborators.

**Correctness.** All eight reconciliation checks (events, saves, members, canonical papers, follows, upvotes,
events per department) match the app database exactly. **Speed.** DuckDB answers the scan-heavy weekly
aggregation about 2× faster than SQLite (14 ms vs 28 ms; 36 ms vs 97 ms in the 27 Nov run); SQLite is faster on
tiny lookups, where DuckDB's per-query overhead dominates. A whole dashboard page takes about 0.1 to 0.15 s
(0.4 to 0.5 s in the 27 Nov run).

### Hierarchical clustering of research topics
Each topic is represented by the average LSA vector of its papers (what it is about) or, alternatively, by how
active each member is in it (who works on it). **Ward** agglomerative clustering repeatedly merges the two groups
whose merge adds the least spread; for unit vectors the Euclidean distance is √(2 × cosine distance). The tree is
cut into eight groups (one per department) and drawn as a dendrogram.

| Representation and linkage | ARI vs departments | Purity | Cophenetic correlation |
|---|---|---|---|
| Random grouping (200 runs) | 0.00 | 0.42 | – |
| Content, single linkage | 0.02 | 0.46 | 0.68 |
| Content, average linkage | 0.19 | 0.54 | 0.80 |
| **Content, Ward (app default)** | **0.30** | **0.67** | 0.63 |
| Member co-activity, Ward | 0.89 | 0.96 | 0.91 |

Content clusters agree with departments far more than chance but not perfectly, because related departments
genuinely share subject matter (machine learning, computer vision and NLP group together across CSE and AI&DS);
those cross-department groups are what the dashboard is meant to surface. Co-activity reproduces the departments
almost exactly, but on synthetic data this is partly circular (members were given interests from their own
department). The dashboard offers both views.

## Limitations
* Synthetic members behave more consistently than real people (interests match saves closely), so
  recommendation and cold-start scores are optimistic. Ranking *between methods* is the useful result.
* Topic relevance for search uses the topic each paper was fetched for, a coarse label.
* LSA understands word co-occurrence, not deep meaning; a neural embedding model would do better on
  paraphrases but needs far more disk and memory.
* Near-duplicates whose titles changed drastically (e.g. half the title dropped) can be missed.
* The community bonus adds little on this data; interest similarity does most of the work.
* F7/F8 evaluations use planted or generated ground truth: three spikes, six spam accounts and questions built
  from abstracts. They show the methods work and how they compare, not how they would score on real traffic.
* Trending searches are approximate by design (fixed-memory sketches); on this long-tailed stream 7 of the true
  top 10 queries were recovered.
* The assistant quotes sentences rather than writing a synthesis; the optional local LLM mode is implemented and
  its citation check is tested, but it was not run against a live Ollama model.
* At this data size DuckDB's columnar advantage shows only on scan-heavy queries.
