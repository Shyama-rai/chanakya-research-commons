# F9 analytics warehouse and topic clustering

Generated 2026-12-06T12:02:21 by `python evaluation/eval_analytics.py`.

Warehouse: 58,466 rows in 11 tables, built in 1.12 s.

## 1. Reconciliation: warehouse vs app database
| check | app_database | warehouse | match |
|---|---|---|---|
| activity events (with a member) | 22193 | 22193 | yes |
| save events | 2075 | 2075 | yes |
| saved items | 2014 | 2014 | yes |
| members | 76 | 76 | yes |
| canonical papers | 1876 | 1876 | yes |
| follows between different members | 732 | 732 | yes |
| upvotes on others' posts/comments | 2964 | 2964 | yes |
| events per department (sum) | 22193 | 22193 | yes |

## 2. Query speed (median of 7 runs)
| query | sqlite_ms | duckdb_parquet_ms |
|---|---|---|
| weekly events by type and department | 27.770 | 13.630 |
| department x department interactions | 3.250 | 6.820 |
| most saved papers (distinct members) | 0.710 | 3.150 |

Whole dashboard page (all queries for one drill-down level, median of 3):
university: 145 ms, department: 122 ms, topic: 137 ms, member: 97 ms.

At this size (about 22,000 events) both engines answer in milliseconds. DuckDB is already faster on the
scan-heavy weekly aggregation; SQLite is faster on tiny lookups, where DuckDB's per-query overhead of opening
Parquet files dominates. The columnar layout pays off as activity grows, because DuckDB reads only the
columns a query uses while SQLite reads whole rows - and analytics never competes with the website for the
app database.

## 3. Hierarchical clustering of the 24 research topics (k = 8 groups, one per department)
| representation | linkage | ARI | purity | cophenetic |
|---|---|---|---|---|
| paper content (LSA) | single | 0.024 | 0.458 | 0.684 |
| paper content (LSA) | complete | 0.187 | 0.542 | 0.674 |
| paper content (LSA) | average | 0.189 | 0.542 | 0.796 |
| paper content (LSA) | ward (app) | 0.296 | 0.667 | 0.631 |
| member co-activity | ward | 0.888 | 0.958 | 0.906 |
| random grouping (200 runs) | - | -0.000 | 0.419 | - |

Groups found by the app (Ward on paper content):
* computer-vision, machine-learning, natural-language-processing, robotics
* data-mining, drug-discovery, econometrics, recommender-systems
* cybersecurity, internet-of-things, wireless-communication
* renewable-energy, vlsi-design
* bioinformatics, crispr
* ai-regulation, data-privacy-law, intellectual-property
* behavioral-economics, development-economics, fintech
* additive-manufacturing, organizational-behavior, supply-chain

Reading: content clusters agree with departments far more than chance, but not perfectly, because related
departments genuinely share subject matter (for example machine learning, computer vision and NLP sit together
although they belong to two departments). Those cross-department groups are exactly what the dashboard is
meant to surface. Clustering by member co-activity reproduces the departments almost exactly, but on this
synthetic data that is partly circular: the generator gave members interests from their own department. The
dashboard offers both views ("by paper content" and "by who works on them").

