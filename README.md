# Chanakya Research Commons

A research collaboration platform for Chanakya University, built as the Data Mining and Warehousing mini-project
(B.Tech V Semester, 2026-27). Members connect, post and discuss research ideas, save papers to a shared university
library, and search any research topic in one place: external papers, the Chanakya library, people and
discussions. Behind the website, data-mining features deduplicate and link records, rank and recommend content
and people, detect trends, spikes and spam, answer research questions with citations, and power an institutional
analytics dashboard. Every intelligent feature runs inside the application and is evaluated with numbers.

* **Technical report:** [docs/REPORT.md](docs/REPORT.md)
* **Methods and evaluation results for F5 to F9:** [docs/METHODS.md](docs/METHODS.md)
* **Data layer, synthetic data and ground truth:** [docs/DATA.md](docs/DATA.md)

## Features (F1 to F9)

| # | Feature | Where in the app | What is implemented |
|---|---|---|---|
| F1 | Accounts and profiles | Register, Log in, Members, profile pages | Roles (student, faculty, researcher, admin), department, free-text interests and tags, links, follow members and topics |
| F2 | Posts and discussions | Discussions, Feed | Tagged posts with paper/link attachments, comments, threaded replies, upvotes, personal feed from follows, interests and recommendations |
| F3 | Library | Papers, Chanakya Library, My Library | Save from any list or by DOI / arXiv ID / URL, collections, private notes, university-wide library with save counts |
| F4 | External content ingestion | `scripts/ingest.py`, scheduler | OpenAlex, arXiv, Semantic Scholar (optional), 10 RSS feeds; raw responses kept unchanged; Parquet tables; incremental refresh with watermarks |
| F5 | Unified search | Header search box, Search | Four panels; BM25 keyword + LSA meaning + hybrid (RRF); MinHash/LSH near-duplicate merging; author entity resolution; citation PageRank; filters; live OpenAlex/arXiv search |
| F6 | Recommendations | For you, Feed, every paper page | Papers (topic-aware popularity + item collaborative filtering), cold start, people (interests + Louvain communities), FP-Growth "members who saved this also saved" |
| F7 | Trends and monitoring | Trends, topic trend pages, Admin › Monitoring | Trending topics over 7/14/30-day windows, robust spike alerts (also in members' feeds), trending searches (Count-Min Sketch + Space-Saving), spam / abnormal-activity flags with admin review |
| F8 | Research assistant | Assistant | Hybrid retrieval, sentence passages, MMR selection, extractive answers with citations and the supporting passages, abstains when evidence is weak, optional local LLM with a citation check |
| F9 | Institutional analytics dashboard | Admin › Analytics | Star schema in Parquet queried with DuckDB; topics by department over time; cross-department interaction; most saved/discussed papers; engagement trends; drill-down university › department › topic › member; hierarchical topic clustering |

## Tech stack

| Layer | Tool | Role in the design |
|---|---|---|
| Backend | Python 3.13, Flask 3.1 | Web server, routes (blueprints), server-rendered Jinja templates |
| App database | **PostgreSQL 18 (active since the local cutover, 6 Dec 2026)** + SQLAlchemy 2.1, Alembic migrations, psycopg 3; SQLite supported (frozen pre-cutover archive) | Members, posts, library, papers, activity events (transactional data) |
| Analytics | DuckDB 2.0 over Parquet (PyArrow) | Star-schema warehouse for the admin dashboard (analytical data) |
| Frontend | HTML, CSS, vanilla JavaScript | University design system, offline SVG chart library (`static/js/charts.js`), inline SVG icons |
| Data processing | pandas, NumPy | Cleaning and transforming ingested data, feature tables |
| Mining and ML | scikit-learn, SciPy, mlxtend | TF-IDF/LSA, Isolation Forest, hierarchical clustering, FP-Growth |
| Graphs | NetworkX | Citation PageRank, Louvain community detection |
| Ingestion | requests, feedparser | Polite API client with retries and rate limits; RSS parsing |
| Auth and security | Flask-Login, Flask-WTF, Werkzeug | Sessions, CSRF protection, salted password hashes |
| Tests | pytest | 282 automated tests (267 run on SQLite, 275 on PostgreSQL; see Running the tests) |

No Docker is needed; everything runs locally on Windows (also macOS and Linux). Optional: Ollama for the
assistant's language-model mode (off by default).

## Architecture

```
 OpenAlex · arXiv · Semantic Scholar · RSS        Members (browser)
        │ polite HTTP client                            │
        ▼                                               ▼
 data/raw/  (bronze: unchanged responses)     Flask app (routes/ + templates/)
        │ parse + identifier upsert                     │
        ▼                                               ▼
 ┌──────────────────── SQLite app database (database/chanakya.db) ────────────────────┐
 │ members, posts, comments, upvotes, library, papers, authors, citations, activity log │
 └───────────┬──────────────────────────────┬───────────────────────────┬──────────────┘
             │ build_index.py               │ monitor.py                │ build_warehouse.py
             ▼                              ▼                           ▼
   data/index/ (search index:      spam_flag, trend_alert       data/warehouse/*.parquet
   FTS5 BM25 + LSA model)          (F7 monitoring)              (gold: star schema) ── DuckDB ── Admin dashboard (F9)
             │
             ▼
   F5 search · F6 recommendations · F8 assistant (in-process, cached, refreshed when data changes)
```

* `routes/`: one blueprint per area (auth, profiles, posts, library, search, recommend, trends, assistant, admin).
* `modules/`: feature logic (ingestion, dedup, entity resolution, ranking, search, recommendations, trends, spam,
  monitoring, assistant, warehouse, analytics, synthetic data).
* `data/processed/` (silver) holds analysis-ready Parquet tables of the ingested corpus.
* **App database.** Since the local cutover (6 Dec 2026) the active database is PostgreSQL
  (`chanakya_production_cutover_20261206`, see `docs/DEPLOYMENT.md`, "Live configuration"); `database/chanakya.db` is
  the frozen pre-cutover SQLite archive. The same code runs on both:
  the schema is defined by Alembic migrations (`migrations/`), and a full rehearsal copied every row into
  PostgreSQL 18 and verified it (row counts, per-table checksums, foreign keys, sequences), with identical
  data-quality and evaluation results and identical app behaviour. The local switch was made on 6 Dec 2026.
  Queries whose result order matters use an explicit `ORDER BY`, because the two databases return unordered rows
  in different orders. The search index (FTS5) and the analytics warehouse (DuckDB over Parquet) are separate
  files and work with either database.

## Setup and running (Windows)

**First-time setup**

```powershell
cd C:\Users\<you>\Desktop\Chanakya-Research-Commons
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
copy .env.example .env
#   edit .env: set SECRET_KEY (python -c "import secrets; print(secrets.token_hex(32))")
#   and SYNTHETIC_PASSWORD (the password of all demo accounts)
python scripts/build_dataset.py --yes      # builds the demo dataset; DELETES any existing data (about 1 minute)
python app.py                               # open http://127.0.0.1:5000
```

**Every day after that**

```powershell
cd C:\Users\<you>\Desktop\Chanakya-Research-Commons
.venv\Scripts\activate
python app.py
```

Always start the app with the virtual environment activated; the system Python does not have Flask installed.

`python app.py` starts Flask's development server. For production-style serving use **Waitress**:
`python serve.py` (settings `HOST`, `PORT`, `WAITRESS_THREADS`). The PostgreSQL production setup (separate database
logins, Waitress, the cutover runbook and rollback plan) is described in [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md).

**Demo accounts:** every generated member and the demo administrator `admin@chanakya.test` use
`SYNTHETIC_PASSWORD` (if it was empty, the generator printed a random password once). Member emails are listed on
the Members page. Log in as the administrator to see Admin › Analytics and Admin › Monitoring.

**Upgrading an existing database without losing data.** If the app warns "Database schema is out of date", run
`python database/migrate.py` (preview) and then `python database/migrate.py --apply` (backs up to
`database/backups/`, then upgrades the tables in place). To add the demo dataset to a database that already
contains real accounts, without resetting it, run the build steps individually:

```powershell
python scripts/ingest.py rebuild          # papers from data/raw (offline)
python scripts/generate_synthetic.py      # demo members and activity (refuses to run twice)
python scripts/build_index.py             # dedup, entity resolution, PageRank, search index
python scripts/monitor.py                 # spam flags and spike alerts
python scripts/build_warehouse.py         # analytics warehouse
python scripts/data_report.py             # data-quality checks
```

### Data commands

| Command | What it does |
|---|---|
| `python scripts/build_dataset.py --yes` | **Resets the database**, then runs every step above (seed 42) |
| `python scripts/ingest.py refresh` | Incremental fetch from OpenAlex, arXiv, Semantic Scholar and RSS (only new items) |
| `python scripts/ingest.py rebuild` | Rebuild papers from the raw files in `data/raw` (no internet) |
| `python scripts/ingest.py status` | Ingestion runs and watermarks |
| `python scripts/build_index.py` | Dedup (MinHash+LSH), author entity resolution, PageRank, search index |
| `python scripts/monitor.py` | F7: spam / abnormal-activity flags, then topic spike alerts |
| `python scripts/build_warehouse.py` | F9: rebuild the star-schema warehouse (Parquet + DuckDB) |
| `python scripts/scheduler.py --every-hours 24` | Scheduled refresh, then monitoring and warehouse rebuild |
| `python scripts/data_report.py` | Check the PDF minimums and data consistency, write `reports/data_summary.md` |

### Database commands

| Command | What it does |
|---|---|
| `python database/migrate.py` | Preview which tables/columns differ from `models.py` (changes nothing) |
| `python database/migrate.py --apply` | Safe upgrade: backup, then rebuild outdated tables keeping every row |
| `python database/db_setup.py create-admin --email ... --name "..."` | Create an administrator, or make an existing account one (admins cannot self-register). Run it yourself in PowerShell/cmd: it shows the target database, asks you to retype the email of an existing account, and asks for the password twice at a hidden prompt (at least 12 characters). There is no `--password` option. See `docs/DEPLOYMENT.md`, "Administrator accounts" |
| `python database/db_setup.py stats` | Row count of every table |
| `python database/db_setup.py reset --yes` | **Delete all data** and recreate empty tables |
| `flask --app app db upgrade` | PostgreSQL only: create or upgrade the schema from the Alembic migrations |
| `python database/check_app_role.py --url postgresql://chanakya_app@...` | Check that the application login has exactly its data rights (no DDL); see `docs/DEPLOYMENT.md` |
| `python database/copy_postgres_to_sqlite.py --source postgresql://... --out database/<new>.db` | Rollback copy: the whole PostgreSQL database into a NEW SQLite file, verified (never overwrites a file); see `docs/DEPLOYMENT.md` |
| `python database/copy_sqlite_to_postgres.py --target postgresql://...` | Copy all SQLite data into an EMPTY, migrated PostgreSQL database and verify it (reads a snapshot; never writes to SQLite) |

**Who can register.** Website registration is limited to addresses at exactly `@chanakyauniversity.edu.in`
(checked on the server; setting `ALLOWED_EMAIL_DOMAINS`, see `docs/DEPLOYMENT.md`, "Who can register"). Existing
accounts with other domains keep working.

**Which tool owns the schema.** On SQLite (the active database) the app creates missing tables at start-up and
`migrate.py` upgrades older files, as before. On PostgreSQL only the Alembic migrations in `migrations/` change the
schema; the app never creates tables there at start-up. See `migrations/README`.

**A separate (e.g. production) configuration** runs without touching `.env`: put its settings in a file such as
`instance/production-local.env` (git-ignored: `DATABASE_URL`, `SECRET_KEY`, `FLASK_DEBUG=0`, `DATA_DIR`) and start
the app with `CHANAKYA_ENV_FILE=instance/production-local.env`. `DATA_DIR` gives that configuration its own search
index and warehouse, so the project's `data/` folder is never touched. SQLite via `.env` stays the default.

## Running the tests

```powershell
python -m pytest
```

The suite covers accounts, posts, library, ingestion (with recorded API responses, no internet), the synthetic
generator, deduplication, entity resolution, search, recommendations, trends, spam flags, the assistant, the
warehouse and dashboard, the migration and copy tools (both directions), id reuse, database portability, independence
from row order, simultaneous duplicate upvotes, secure administrator creation, the university-only registration policy, configuration, the Waitress server and database-login scripts, and
the admin access rules. Tests use a temporary database and never modify `database/chanakya.db`.

**Test counts (last full runs: 6 Dec 2026, before and after the local cutover)**

| | Count |
|---|---|
| Unique automated tests | **282** |
| Run on SQLite (default) | **267 passed, 15 skipped**, 0 failed |
| Run on PostgreSQL 18 (`TEST_DATABASE_URL`, a disposable test database) | **275 passed, 7 skipped**, 0 failed |
| Run on both databases | 260 (every one of the 282 runs on at least one) |

Skipped tests and why (a skip is a test that only makes sense on the other database, not a failure):

| Skipped on | Tests | Reason |
|---|---|---|
| SQLite | 4 in `test_copy_to_postgres.py` | copy data into PostgreSQL |
| SQLite | 7 in `test_reverse_copy.py` | copy data out of PostgreSQL (rollback copy) |
| SQLite | 4 in `test_id_reuse.py` | check PostgreSQL sequences in both copy directions |
| PostgreSQL | 1 in `test_db_portability.py` | compares with SQLite's own `strftime()` |
| PostgreSQL | 6 in `test_query_order.py` | use SQLite's `reverse_unordered_selects`, which reverses every query without `ORDER BY` |

To run the same tests on PostgreSQL, point `TEST_DATABASE_URL` at an empty, dedicated test database (its name
must contain `test`; every test deletes its tables):

```powershell
$env:TEST_DATABASE_URL = "postgresql://USER:PASSWORD@localhost:5432/chanakya_test"; python -m pytest
```

## Reproducing the evaluation results

```powershell
python evaluation/run_all.py              # writes reports/eval_*.md and .json (several minutes)
```

| Script | Measures |
|---|---|
| `evaluation/eval_dedup.py` | Near-duplicate detection vs 40 planted duplicates (precision, recall, F1) |
| `evaluation/eval_entity_resolution.py` | Author name-variant linking vs 121 planted variants |
| `evaluation/eval_search.py` | 120 topic queries + 140 known-item queries (P@10, NDCG, MRR, Hit@k) |
| `evaluation/eval_recommendations.py` | Paper recs (temporal hold-out), FP-Growth vs planted bundles, people recs (hidden follows) |
| `evaluation/eval_trends.py` | Spike detectors vs 3 planted spikes (tuned May-July, tested Aug-Nov), trending ranks, sketch accuracy |
| `evaluation/eval_spam.py` | Spam/abnormal flags vs 6 planted accounts, including a behaviour-only test |
| `evaluation/eval_assistant.py` | Passage ranking, abstention on off-topic questions, groundedness of answers |
| `evaluation/eval_analytics.py` | Warehouse reconciliation, DuckDB vs SQLite speed, topic clustering vs departments |

The committed reports were produced on the demonstration database (regenerated on 6 Dec 2026; see the note at the
top of `docs/METHODS.md` for what changed since the first run). Evaluation results are deterministic and identical
on SQLite and PostgreSQL; only timings vary between runs. API results change over time; to reproduce exactly the
same corpus, share the `data/raw/` folder (about 19 MB, not in Git) and rebuild from it offline.

## Project structure

```
app.py               Application factory: config, extensions, blueprints, error pages
serve.py             Production web server (Waitress); wsgi.py: the same app for gunicorn on Linux
config.py            Settings loaded from .env
models.py            Database tables (SQLAlchemy models)
routes/              Pages by feature: auth, profiles, posts, library, search, recommend, trends, assistant, admin
modules/             Feature logic (ingestion, dedup, entity_resolution, ranking, search, recommendations,
                     trends, spam, monitoring, assistant, warehouse, analytics, synthetic, ...)
templates/           Jinja pages; base.html (header, navigation, footer), _macros.html, _icons.html (SVG icons)
static/              css/style.css (design system), js/charts.js (offline charts)
scripts/             Command-line tools: ingest, generate_synthetic, build_dataset, build_index, monitor,
                     build_warehouse, data_report, scheduler
database/            SQLite database, db_setup.py, migrate.py (SQLite upgrades), copy_sqlite_to_postgres.py,
                     copy_postgres_to_sqlite.py (rollback copy), check_app_role.py, sql/ (PostgreSQL login and grant scripts), backups/ (not in Git)
migrations/          Alembic (Flask-Migrate) schema migrations, used for PostgreSQL
evaluation/          One script per evaluated feature, plus run_all.py
reports/             Generated evaluation reports and data summary
docs/                REPORT.md (technical report), METHODS.md, DATA.md, DEPLOYMENT.md (PostgreSQL production)
data/raw/            Raw API responses, unchanged (bronze, not in Git)
data/processed/      Analysis-ready Parquet tables (silver, not in Git)
data/warehouse/      Star-schema Parquet + warehouse.duckdb (gold, not in Git)
data/index/          Search index and LSA model (regenerated, not in Git)
data/ground_truth/   Planted labels for evaluation only; the app never reads them (not in Git)
tests/               Automated tests
```

## Design

The interface uses the university's colours: **Midnight Blue** (`#14264B`) for navigation, headings and dark
sections, and **Pirate Gold** (`#D6A329`) for buttons, highlights and active states, on white and light neutral
backgrounds. Headings use Source Serif 4 and text uses Inter (loaded from Google Fonts when online, with system
font fallbacks offline). Charts use a brand palette checked for colour-vision deficiency, every chart has hover
values and a "Show as table" view, and all pages adapt to phones, tablets and desktops.

## Security and configuration

* Passwords are stored as salted hashes; every form carries a CSRF token; redirects stay on this site.
* Private notes and collections are visible only to their owner; admin pages require the admin role.
* User-supplied links must be `http(s)://`; all page text is escaped.
* All configuration lives in `.env` (see `.env.example`). `.env`, the database, backups and data folders are
  excluded from Git, so no passwords or API keys are committed.

## Team

Chanakya University, School of Engineering, B.Tech V Semester. Team members: *(add names)*
