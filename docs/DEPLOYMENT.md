# Production deployment on PostgreSQL: logins, web server, cutover and rollback

Status (6 Dec 2026, 18:2x local time): **LOCAL CUTOVER DONE. PostgreSQL is the active database** on this computer.
`database/chanakya.db` (SQLite) is frozen and preserved unchanged as the pre-cutover archive and fallback.
Cloud deployment has not started.

| Piece | State |
|---|---|
| **Active database** | **`chanakya_production_cutover_20261206`** (PostgreSQL 18, localhost:5432), used through the `chanakya_app` login |
| Active configuration | `.env` (default) and `instance/production-local.env` (Waitress) both point at it; see "Live configuration" below |
| Web server | Waitress (`serve.py`) on http://127.0.0.1:8080, debug off |
| Data folder (search index, warehouse) | `instance/production_data_cutover_20261206/` (the project's `data/` is untouched) |
| SQLite `database/chanakya.db` | Frozen at the cutover; sha256 `43e4be3a178e50a2...`; no longer written by anything |
| Schema migrations (Alembic, `migrations/`) | Production at `0001_initial (head)` |
| Copy tools (both directions) | Used for the cutover (`copy_sqlite_to_postgres.py`) and a rollback dry run on production (`copy_postgres_to_sqlite.py`) |
| Earlier databases | `chanakya_production_20261206` (stale Stage A copy) and the rehearsal/test databases are kept, unused |

## Live configuration (local cutover, 6 Dec 2026)

**Start / stop the site** (PowerShell, project folder, virtual environment active):

```powershell
$env:CHANAKYA_ENV_FILE = "instance/production-local.env"; python serve.py     # http://127.0.0.1:8080
# stop: Ctrl+C in that window (or end the python process)
```

Plain `python app.py` and every script (e.g. `python scripts/monitor.py`) now also use PostgreSQL through `.env`
(`DATABASE_URL`, `DATA_DIR` and `FLASK_DEBUG=0` were changed; the other `.env` settings are as before).

**Scheduled jobs.** No scheduled task existed before the cutover, so none was resumed. One full scheduler cycle
(ingestion, monitoring, warehouse) was verified as `chanakya_app` on a disposable clone, and the monitoring job was run
once on production. To schedule the daily refresh (writes to PostgreSQL through `.env`):
`schtasks /Create /SC DAILY /ST 02:00 /TN "ChanakyaRefresh" /TR "<project>\.venv\Scripts\python.exe <project>\scripts\scheduler.py --once"`
(not created: needs your decision).

**Backups made at the cutover** (`database/backups/before_cutover_20261206_180245/`):

| File | What |
|---|---|
| `chanakya_pre_cutover_20261206.db` | Byte-identical copy of `chanakya.db` at the freeze |
| `dot_env.backup`, `instance/production-local.env` | `.env` and the production configuration before the cutover |
| `cutover_copy_report.json` | Copy + verification report (snapshot `pg_copy_source_20261206_181456.db`) |
| `chanakya_production_cutover_20261206_baseline.dump` | `pg_dump` of production right after the copy (restore with `pg_restore`) |
| `rollback_dryrun_from_production.db` + `rollback_dryrun_report.json` | Rollback copy of production, verified (proves the recovery path) |

**Rollback for this cutover.**
* *Nothing written by members yet, or you accept losing it:* stop `serve.py`; restore `.env` from
  `dot_env.backup` (SQLite again); start the site the old way. `chanakya.db` is exactly as at the freeze.
* *Members have written to PostgreSQL (the normal case from now on):* follow section 5, point B, with
  `--source postgresql://chanakya_migrator@localhost:5432/chanakya_production_cutover_20261206`; never point the app back at
  the old `chanakya.db`, which lacks everything written since the cutover.

---|---|
| Schema migrations (Alembic, `migrations/`) | Done; verified identical to SQLite's schema |
| Data copy + verification tool (`database/copy_sqlite_to_postgres.py`) | Done; copies 51,482 rows in about 8 s and verifies every table by checksum |
| Production database `chanakya_production_20261206` | Prepared copy (Stage A). **It goes stale as SQLite keeps receiving writes**; the cutover makes a fresh one |
| Application login `chanakya_app` (data read/write only) | Created; rights tested on the verification copy |
| Production web server (Waitress, `serve.py`) | Tested over HTTP against the verification copy |
| Cutover and rollback | This document (not yet executed) |
| Rollback copy PostgreSQL → new SQLite file (`database/copy_postgres_to_sqlite.py`) | Done; tested on a disposable lab database with real app activity (section 5) |

---

## 1. Two database logins

| Login | Used by | Rights |
|---|---|---|
| `chanakya_migrator` | Administrators: `flask --app app db upgrade`, the data copy, `db_setup.py` | Owns the databases and tables: may create, alter and drop them. Never used by the running website. |
| `chanakya_app` | The website (`serve.py`) and the scheduler | `SELECT, INSERT, UPDATE, DELETE` on the 26 app tables, `USAGE` on the 23 id sequences, read-only on `alembic_version`. **Cannot** create, alter, drop or truncate tables, create temporary tables, reset sequences, create databases or roles. Connection limit 30; statement timeout 60 s, lock timeout 10 s, idle-in-transaction timeout 5 min. |

A security mistake or bug in the website therefore cannot change or drop the schema. Passwords never appear in files
in the project: on this computer they are in `%APPDATA%\postgresql\pgpass.conf`; on a cloud host they come from the
host's secret store (environment variables).

**Setting it up** (scripts in `database/sql/`):

```powershell
# once per server, as the superuser (creates the login without a password):
& "C:\Program Files\PostgreSQL\18\bin\psql.exe" -h localhost -U postgres -d postgres -f database/sql/01_create_app_role.sql
& "C:\Program Files\PostgreSQL\18\bin\psql.exe" -h localhost -U postgres -d postgres -c "\password chanakya_app"
# then add to pgpass.conf:   localhost:5432:*:chanakya_app:<password>

# in EACH database the app should use, as the owner, after `flask --app app db upgrade`:
& "C:\Program Files\PostgreSQL\18\bin\psql.exe" -h localhost -U chanakya_migrator -d <database> -v ON_ERROR_STOP=1 -f database/sql/02_grant_app_privileges.sql

# check (safe on any database: only asks PostgreSQL about the rights):
python database/check_app_role.py --url postgresql://chanakya_app@localhost:5432/<database>
# --live additionally performs each allowed and forbidden operation (rolled back); refused on production databases
```

The grant script also stops other logins from connecting to that database, and sets default privileges so tables
added by future migrations are covered automatically.

**Tested (6 Dec 2026, on `chanakya_prod_verify_20261206` only):** before the grants the app login was refused
(`permission denied`); after them `check_app_role.py --live` confirmed every allowed operation and that PostgreSQL
refuses CREATE TABLE, CREATE TEMP TABLE, ALTER, DROP, TRUNCATE, changing `alembic_version`, `setval` and CREATE ROLE.
The grants have **not** been applied to the production database yet (step 7 of the cutover).

## 2. Production web server: Waitress

`python app.py` and `flask run` start Flask's development server (single process, debugger hooks, not meant for
production). For production use **Waitress**, a multi-threaded WSGI server that runs on Windows and Linux:

```powershell
$env:CHANAKYA_ENV_FILE = "instance/production-local.env"; python serve.py
```

| Setting | Default | Meaning |
|---|---|---|
| `HOST` | `127.0.0.1` | `127.0.0.1` = this computer only; `0.0.0.0` = reachable from the network (put a reverse proxy with HTTPS in front) |
| `PORT` | `8080` | |
| `WAITRESS_THREADS` | `8` | requests handled at the same time. With PostgreSQL keep `DB_POOL_SIZE + DB_MAX_OVERFLOW` (default 5 + 10) at or above this |

`serve.py` logs the database (password hidden) and data folder, warns if debug mode or the development secret key
is on, and warms up the search index. On Linux the same app runs under gunicorn: `gunicorn --workers 3 wsgi:app`.

**Tested (6 Dec 2026):** Waitress against the verification copy as `chanakya_app`, CSRF protection on, real HTTP from
separate browser sessions: 28/28 checks passed (registration, wrong-password rejection, login, posting, comments,
upvotes including 8 simultaneous duplicate clicks counted once, paper saving, collections, search, recommendations,
trends, research assistant, analytics refused for members and working for admins, warehouse rebuild, cascading
delete, logout, POST without CSRF token rejected, 404 page). No errors in the server log; 5 pooled connections.

## 3. The production configuration file

`instance/production-local.env` (git-ignored) holds the production settings; the app uses it only when started with
`CHANAKYA_ENV_FILE=instance/production-local.env`, so `.env` (SQLite) stays untouched and remains the instant fallback.

```
DATABASE_URL=postgresql://chanakya_app@localhost:5432/<production database>   # app login; password via pgpass
SECRET_KEY=<64 random hex characters>      # python -c "import secrets; print(secrets.token_hex(32))"
FLASK_DEBUG=0
DATA_DIR=instance/production_data          # own search index + warehouse; the project's data/ is never touched
GROUND_TRUTH_DIR=data/ground_truth
HOST=127.0.0.1
PORT=8080
WAITRESS_THREADS=8
```

The Stage A file currently points at `chanakya_production_20261206` as `chanakya_migrator`; the cutover rewrites it
(step 10). If the named file is missing the app stops instead of falling back to another database.

---

## 4. Final synchronisation and cutover runbook

### Why a full fresh copy (not an incremental sync)

SQLite keeps no change log, deletions leave no trace, and most tables have no "last changed" column, so an
incremental sync could miss updates and deletions. A full copy of all 51,482 rows takes about 8 seconds and is then
verified table by table by checksum, so it is both simpler and provably complete. The price is a short write freeze.

### Who writes to SQLite (all must be stopped)

| Writer | How to stop it |
|---|---|
| The website (`python app.py`, `flask run` or `serve.py`) | stop the process |
| The scheduler (`scripts/scheduler.py`, or the Windows task `ChanakyaRefresh`) | stop the process; `schtasks /Change /TN ChanakyaRefresh /DISABLE` |
| Manual scripts (`ingest.py`, `build_index.py`, `monitor.py`, `generate_synthetic.py`, `db_setup.py`, `build_dataset.py`) | do not run any during the cutover |

### Steps (estimated downtime: 15 to 20 minutes)

Replace `<DATE>` with the cutover date (e.g. `20270115`). Every step has a check; **if a check fails, stop and go
to rollback point A.**

| # | Action | Check |
|---|---|---|
| 0 | The day before: re-run this runbook on a clone (`CREATE DATABASE ... TEMPLATE`), take a full SQLite backup copy, announce the maintenance window. | Rehearsal passes end to end |
| 1 | **Freeze:** stop the website and the scheduler (table above). | No `python` process of the project is running (Task Manager / `Get-Process python`) |
| 2 | **Prove the freeze:** `Get-FileHash database\chanakya.db` twice, 60 s apart; then make the file read-only so a forgotten writer fails loudly instead of writing data that would be lost: `attrib +R database\chanakya.db` | Both hashes equal |
| 3 | **Back up SQLite:** copy `database\chanakya.db` to `database\backups\chanakya_pre_cutover_<DATE>.db` | Hash of the copy equals step 2 |
| 4 | **New, empty production database** (a new name: the copy tool refuses non-empty targets, and the Stage A database stays untouched as a reference): `psql -U chanakya_migrator -d postgres -c "CREATE DATABASE chanakya_production_<DATE> WITH TEMPLATE template0 ENCODING 'UTF8' LOCALE_PROVIDER builtin BUILTIN_LOCALE 'C.UTF-8'"` | `CREATE DATABASE` |
| 5 | **Schema:** `$env:DATABASE_URL="postgresql://chanakya_migrator@localhost:5432/chanakya_production_<DATE>"; flask --app app db upgrade; flask --app app db check; Remove-Item Env:DATABASE_URL` | `0001_initial (head)` (or newer); `No new upgrade operations detected.` |
| 6 | **Copy + verify:** `python database/copy_sqlite_to_postgres.py --target postgresql://chanakya_migrator@localhost:5432/chanakya_production_<DATE> --report database/backups/cutover_copy_report_<DATE>.json` | `Verified 26 tables, <N> rows: ALL MATCH`, exit code 0; `<N>` = total rows in SQLite; no "source file changed while copying" note; `Get-FileHash database\chanakya.db` still equals step 2 (the snapshot file itself has a different byte hash: it is a new file with the same data) |
| 7 | **App login rights:** run `02_grant_app_privileges.sql` in the new database (as `chanakya_migrator`), then `python database/check_app_role.py --url postgresql://chanakya_app@localhost:5432/chanakya_production_<DATE>` | `RESULT: all checks passed` (introspection only; no `--live` on production) |
| 8 | **Baseline backup of PostgreSQL:** `pg_dump -h localhost -U chanakya_migrator -Fc -f database\backups\chanakya_production_<DATE>_baseline.dump chanakya_production_<DATE>` | file written; `pg_restore --list` shows 26 tables |
| 9 | **Production configuration:** in `instance/production-local.env` set `DATABASE_URL=postgresql://chanakya_app@localhost:5432/chanakya_production_<DATE>` (the APP login), a new `SECRET_KEY` (all members must log in again), `FLASK_DEBUG=0`, `DATA_DIR=instance/production_data` | `$env:CHANAKYA_ENV_FILE="instance/production-local.env"; python -c "import config; print(config.Config.SQLALCHEMY_DATABASE_URI)"` shows the new database and `chanakya_app` |
| 10 | **Derived data for production** (never in `data/`): copy `data\index\lsa_model.joblib` to `instance\production_data\index\`; with `CHANAKYA_ENV_FILE` still set: `python scripts/build_warehouse.py` (reads the database only) | 11 warehouse tables in `instance\production_data\warehouse`; row counts consistent with the copy report |
| 11 | **Start and smoke test:** `$env:CHANAKYA_ENV_FILE="instance/production-local.env"; python serve.py`; open `/`, `/login`; log in with an administrator account; open search, a paper, Admin › Analytics. | No errors in the log; PostgreSQL shows connections as `chanakya_app` to the new database only |
| 12 | **Reopen:** announce; re-enable the scheduler **with the production configuration** (its task must set `CHANAKYA_ENV_FILE=...\instance\production-local.env`, otherwise it would keep writing to SQLite). | First scheduled run writes to PostgreSQL (`ingestion_run` row there) |
| 13 | **Probation (24 to 48 hours):** keep `.env` pointing at SQLite and `chanakya.db` read-only and unchanged; watch the server log and `pg_stat_activity`; nightly `pg_dump`. | |
| 14 | **After probation:** make PostgreSQL the default (set `DATABASE_URL` in `.env`, or keep starting with `CHANAKYA_ENV_FILE`), archive `chanakya.db`, schedule daily `pg_dump`, and decide about the old `chanakya_*` rehearsal databases. | |

Point of no return: **step 12**. Until then nothing has been written anywhere but the new PostgreSQL database.

## 5. Rollback plan

**Point A: a check fails before step 12 (nothing reopened).** No data can be lost, because SQLite was frozen and only
read since step 2.
1. Stop `serve.py` if it was started.
2. `attrib -R database\chanakya.db` (verify its hash still equals step 2).
3. Start the website and the scheduler the old way (`.env` = SQLite) and announce.
4. Keep the failed `chanakya_production_<DATE>` database for diagnosis (drop it later, deliberately).

**Point B: a problem after reopening (members have written to PostgreSQL).** Going back to the *old* `chanakya.db`
would lose every write made since step 12. **Never do that.** Instead, `database/copy_postgres_to_sqlite.py` copies
the complete current PostgreSQL database (new rows, edits and deletions) into a **new** SQLite file and verifies it;
the app is then pointed at that file. Nothing written on PostgreSQL is lost (recovery point: the moment of the freeze).

**When to roll back (exact conditions).** First try to fix forward: configuration mistakes, a missing grant, the data
folder, slow pages or a single failing page are fixed while staying on PostgreSQL (`pg_dump` backups protect the data).
Roll back to SQLite only if one of these holds:
1. the PostgreSQL server is unavailable and cannot be brought back within **2 hours**;
2. data is being stored or shown wrongly because of PostgreSQL behaviour, and no fix is possible within **24 hours**;
3. the PostgreSQL host must be taken offline (e.g. a security problem).

**Procedure** (estimated downtime about 10 minutes; tested 6 Dec 2026, see below):

| # | Action | Check |
|---|---|---|
| B1 | **Freeze PostgreSQL writers:** stop `serve.py` and the scheduler (and its scheduled task). | No project `python` process runs |
| B2 | **Safety backup of PostgreSQL:** `pg_dump -h localhost -U chanakya_migrator -Fc -f database\backups\chanakya_production_<DATE>_before_rollback.dump chanakya_production_<DATE>` | file written |
| B3 | **Copy PostgreSQL into a NEW SQLite file:** `python database/copy_postgres_to_sqlite.py --source postgresql://chanakya_migrator@localhost:5432/chanakya_production_<DATE> --out database/chanakya_rollback_<DATE_TIME>.db --report database/backups/rollback_report_<DATE_TIME>.json` | Exit code 0 and `Verified 26 tables, <N> rows: ALL MATCH`. **Exit 3** = something is still writing: stop it and run again with a new `--out` name. **Exit 1 or 2** = do not switch; PostgreSQL stays authoritative; investigate. |
| B4 | Read the report's `next_ids` (new ids continue after the highest id ever used; see "Ids are never reused"). | Every table's next id is above every id used on PostgreSQL |
| B5 | **Point the app at the new file** (never overwrite `chanakya.db`, which stays the frozen pre-cutover archive): create `instance/rollback-sqlite.env` with `DATABASE_URL=sqlite:///database/chanakya_rollback_<DATE_TIME>.db`, a `SECRET_KEY`, `FLASK_DEBUG=0`, `DATA_DIR=instance/rollback_data`; copy `data\index\lsa_model.joblib` into `instance\rollback_data\index\`; `python scripts/build_warehouse.py` with that file active | `python -c "import config; print(config.Config.SQLALCHEMY_DATABASE_URI)"` shows the rollback file |
| B6 | **Start and smoke test:** `$env:CHANAKYA_ENV_FILE="instance/rollback-sqlite.env"; python serve.py`; log in with an account created on PostgreSQL; open its posts and library. | Works; no errors in the log |
| B7 | **Reopen;** re-enable the scheduler with the same `CHANAKYA_ENV_FILE`. Keep the PostgreSQL database and the dump untouched (the record of the rollback moment). | |

The tool never writes to an existing file: `--out` must not exist and may not be `database/chanakya.db` or the
SQLite file configured in `.env`. It builds the copy in `<out>.partial`, renames it to the final name only after every
check passed, and otherwise keeps the incomplete file as `<out>.failed-<time>` with a non-zero exit code, so an
incomplete copy can never be mistaken for a good one or replace anything.

**What the tool checks.** PostgreSQL is read in one read-only snapshot transaction (all tables from the same instant).
The new file is compared with PostgreSQL *inside that snapshot*: row count and SHA-256 checksum of every table (same
independent comparison as the forward copy), SQLite `integrity_check` and `foreign_key_check`, the schema against the
existing `chanakya.db`, and that ids are SQLite `INTEGER PRIMARY KEY` columns. Afterwards every table's checksum is
recomputed on the live database: if anything changed during the copy (an insert, a deletion or an edit) the result is
refused (exit 3).

**Tested on 6 Dec 2026** (disposable `chanakya_rollback_lab_20261206`, filled from the Stage A snapshot; never on
production):
* **Round trip** SQLite → PostgreSQL → SQLite: all 51,482 rows of all 26 tables identical value by value *including
  SQLite's storage type of every value* (timestamps with microseconds, booleans as 0/1, JSON text, NULLs).
* **Real activity on PostgreSQL through the app as `chanakya_app`**: 6 new members, posts with tags and attachments,
  comments and threaded replies, upvotes (new and on old posts), saved papers with notes, collections, follows, profile
  edits, searches, an assistant question (JSON citations), deletions (a comment, a collection item, an unsaved paper,
  the newest post with its comments) and an admin confirming an old spam flag (an existing member deactivated). The
  rollback copy verified all 51,664 rows (ALL MATCH); 11 independent spot checks (new members, edits, deletions,
  replies' parents, counters = upvote rows, notes, collections, JSON text, 83 activity events with timestamps) matched.
* **The app on the rollback file:** members created on PostgreSQL logged in with their passwords and saw their posts,
  saved papers, notes and collections. (First version of the tool: a new post got id 824, the id of the post deleted
  on PostgreSQL, and inherited 2 activity records of that deleted post. Fixed, see "Ids are never reused": with the
  current tool the same test gives the new post id 825 and it inherits nothing.)
* **Failure cases** (automated, `tests/test_reverse_copy.py`): a crash in the middle, a wrong value, PostgreSQL *edited*
  during the copy, a schema-version mismatch, an existing output file, the app's own database as output, a leftover
  `.partial`: in every case no file appeared under the final name and no existing file changed.

**Limitations.**
* **A write freeze is required.** The tool refuses a copy taken while the site is writing (exit 3); it cannot merge.
* **Same code version.** The source must be at the migration the current code expects (checked). Rolling back to an
  *older* code version with a different schema is not supported.
* **Sessions.** With a different `SECRET_KEY` members log in again.
* **Derived data** (search index, warehouse) is rebuilt for the rollback data folder (B5).
* **Size.** The copy is complete each time: 7 s for 51,664 rows including all checks (measured); time grows with
  the data.
* **To return to PostgreSQL later,** repeat the cutover (a forward copy into a new database).

### Ids are never reused (both copy directions)

**The risk.** The activity log (`activity_event`: views, saves, posts, comments, upvotes, follows, searches) and the
upvote table refer to posts, comments, papers, members and tags by *type + id*, without a foreign key. They are history,
so they stay when the item is deleted (posts and comments can be deleted on the website; members, papers and tags never
are). If a *new* item later got the same id, those old records would silently count for it: trends, analytics,
recommendations and a member's activity would credit the deleted post's history to an unrelated new post. Links shared
earlier (`/posts/<id>`) would open the new post, and the search index (which refreshes when a table's row count or
highest id changes) could keep showing the deleted post's text for the new one. Real foreign keys are not affected: a
delete either removes the dependent rows (comments, attachments, upvotes, collection items) or is refused.

**Where it can happen.** PostgreSQL never reuses ids (sequences only go forward). Plain SQLite gives a new row
`MAX(id)+1`, so it reuses the ids of the *newest* deleted rows. Demonstrated on a copy of the first rollback file:
post 824, deleted on PostgreSQL, had 2 activity records; after the rollback a new, unrelated post got id 824 and
inherited both.

**What the tools now do** (no change to `models.py` or `database/chanakya.db`):
* **Rollback copy (PostgreSQL → SQLite):** the new file's 23 id tables are created with `INTEGER PRIMARY KEY
  AUTOINCREMENT`, and SQLite's counter (`sqlite_sequence`) is set to the highest id ever used on PostgreSQL: the larger
  of the highest existing id, the last value PostgreSQL's sequence handed out (covers deleted and rolled-back rows) and
  any id the activity log or upvotes still reference. Verified on every copy. Same demonstration: the new post gets
  id 825 and inherits nothing.
* **Cutover copy (SQLite → PostgreSQL):** each sequence starts after the highest existing id, any id the activity log or
  upvotes still reference (so ids deleted in SQLite before the cutover are not reused either) and, for a rollback file,
  SQLite's `AUTOINCREMENT` counter (a full cycle PostgreSQL → SQLite → PostgreSQL keeps the counters). Verified on
  every copy.
* Tests: `tests/test_id_reuse.py` (6 tests; plain SQLite reuse demonstrated, both directions, empty tables, referenced
  ids far above the highest id, the full cycle).

**Consequences of AUTOINCREMENT in the rollback file.** The app works unchanged (it never sets ids itself). SQLite
keeps one small extra table (`sqlite_sequence`) and updates it on every insert (negligible cost). New ids continue from
PostgreSQL's position, so there can be gaps (e.g. 825 after 823). `database/migrate.py` rebuilds outdated SQLite tables
from `models.py`, which has no AUTOINCREMENT: a table it rebuilds in a rollback file would lose the protection again
(it would need the same option). The normal `database/chanakya.db` is unchanged; converting it would mean rebuilding
all 23 id tables of the live database, which is not needed because PostgreSQL takes over at the cutover.

**Restoring PostgreSQL itself** (e.g. a bad migration later): `pg_restore -h localhost -U chanakya_migrator -d <new empty
database> database\backups\chanakya_production_<DATE>_baseline.dump` (or the latest nightly dump), then point
`DATABASE_URL` at it.

## Who can register (Registration Policy A, since 9 Dec 2026)

Self-registration on the website is open only to addresses at **exactly** `@chanakyauniversity.edu.in`. Upper case is
accepted and stored in lower case (`Priya@ChanakyaUniversity.EDU.IN` becomes `priya@chanakyauniversity.edu.in`).
Refused (HTTP 400, no account): any other domain, subdomains (`@student.chanakyauniversity.edu.in`), look-alikes
(`@evil-chanakyauniversity.edu.in`, `@chanakyauniversity.edu.in.evil.com`), a trailing dot, and any non-ASCII
character (e.g. a Cyrillic letter that looks like a Latin one).

* **The server decides.** `routes/auth.py` checks every `POST /register`, however it was sent; the form's hint and
  `pattern` only help users before they submit. An address from another domain does not reveal whether it is already
  registered.
* **Existing accounts are not affected**: the rule applies to new self-registration only; every existing account,
  whatever its domain (the demo `@chanakya.test` accounts, the earlier `@gmail.com` member), logs in as before.
* **Setting:** `ALLOWED_EMAIL_DOMAINS` (comma-separated exact domains). Default, also when empty:
  `chanakyauniversity.edu.in`, so every installation (including a new cloud one) is restricted unless deliberately
  changed. `*` allows any domain (local development and tests only).
* `create-admin` is operator-controlled: it prints a warning for a non-university address but does not block it.

## Administrator accounts

Administrators cannot register on the website; they are created with `database/db_setup.py create-admin`, which writes
to the database the app uses (through `.env`: the production database, as `chanakya_app`).

**Creating your own administrator** (recommended before going public; use an approved university or project-controlled
address). In **PowerShell or cmd** (a real terminal), in the project folder, with the virtual environment active:

```powershell
python database/db_setup.py create-admin --email <approved-address> --name "<Your Name>"
```

1. It prints the target, e.g. `Database: PostgreSQL database 'chanakya_production_cutover_20261206' on localhost:5432,
   login 'chanakya_app'`, and whether the address already has an account. **Stop with Ctrl+C if the database is not the
   one you expect.**
2. For a NEW address it creates the account (`--department` optional). For an EXISTING account it makes it an
   administrator and replaces its password, but only after you type the account's email address again.
3. Type the password twice at the hidden prompts (nothing is shown). At least 12 characters; a long passphrase from a
   password manager is best.
4. Log in at http://127.0.0.1:8080/login and open Admin › Analytics and Admin › Monitoring.

**Why it is safe to use:** there is no `--password` option (command lines are saved in PowerShell's history file
`%APPDATA%\Microsoft\Windows\PowerShell\PSReadLine\ConsoleHost_history.txt`; a leftover `--password` is refused
without repeating its value); it refuses to ask for a password when it is not attached to a real console (pipes, files,
`< NUL`, Git Bash's mintty), so input is never shown; and it never prints a password or a password hash.

**Automated environments only** (for example a cloud deployment job): if the environment variable `ADMIN_PASSWORD` is
set by the platform's secret store, the command uses it without prompting and prints a security warning; changing an
existing account then also requires `--confirm-email <the same address>`. Never type `ADMIN_PASSWORD=...` into an
interactive shell (it would be saved in the shell history).

**The demo administrator** `admin@chanakya.test` (id 76) belongs to the synthetic demo data: its password was random
and is unknown, and removing the demo data (`clear_synthetic`) would delete it. Leave it as it is; after your own
administrator works, it can be deactivated deliberately.

## Automated tests before the cutover

Run both before cutover step 1 (PostgreSQL only against a NEW, empty database whose name contains `test`):

```powershell
python -m pytest
$env:TEST_DATABASE_URL = "postgresql://chanakya_migrator@localhost:5432/<new>_test"; python -m pytest; Remove-Item Env:TEST_DATABASE_URL
```

| | Result (6 Dec 2026) |
|---|---|
| Unique automated tests | 282 |
| SQLite | 267 passed, 15 skipped (they need PostgreSQL: forward copy 4, rollback copy 7, id-reuse checks 4) |
| PostgreSQL 18 | 275 passed, 7 skipped (they need SQLite-only features: `strftime` comparison 1, `reverse_unordered_selects` 6) |
| Both | 260 tests run on both databases; every test runs on at least one |

Both copy directions are covered: SQLite → PostgreSQL (`test_copy_to_postgres.py`, `test_id_reuse.py`) and
PostgreSQL → SQLite (`test_reverse_copy.py`, `test_id_reuse.py`), including a full PostgreSQL → SQLite → PostgreSQL cycle.

## 6. Remaining risks and open items (before going public)

* **Rollback after reopening** is loss-free but needs a short write freeze (see rollback point B, "Limitations").
* **Id reuse in the CURRENT SQLite database until the cutover.** Plain SQLite (no AUTOINCREMENT) can hand out the id of
  the newest deleted post or comment again, so that deleted item's activity records would count for the new one. This
  is how the app has always behaved on SQLite; on 6 Dec 2026 no activity record pointed to a missing row, so no such
  mix-up exists in the data. The cutover copy starts PostgreSQL's sequences above every id the activity log still
  references, and PostgreSQL never reuses ids. Changing `chanakya.db` itself was deliberately not done (see
  "Ids are never reused").
* **Production grants not yet applied** (only on the verification copy); they are applied to the new database in step 7.
* **Every login can connect to every database on this server by default.** The grant script closes that for the
  databases it is run on; the Stage A and rehearsal databases are still open to other logins (they hold no rights to
  read the tables).
* **Members must log in again after the switch** (new `SECRET_KEY` signs sessions differently). Intended.
* **Cloud deployment** (not started): a managed PostgreSQL host, its own `chanakya_migrator`/`chanakya_app` logins with
  SSL (`sslmode=require`), secrets in the host's secret store, persistent storage for `DATA_DIR` (or rebuilding the
  search index and warehouse at start), the scheduler as a scheduled job, HTTPS via a reverse proxy, and backups by
  the provider.

## 7. Render demo (public demonstration, synthetic data only)

A separate **demonstration** deployment for the university submission. It never uses the local production database
(`chanakya_production_cutover_20261206`) or its accounts: its database is built from the synthetic demo dataset.

| Item | Value |
|---|---|
| Git branch | `deploy/render-demo`: starts WITHOUT history, so the course PDF in the first commit of `main` is never uploaded. The full history stays on `main` and the local branch `backup/pre-render-20261212` (never pushed) |
| Demo dataset (local, git-ignored) | `instance/render_demo/demo.db` (SQLite) + `instance/render_demo/data/` (its own data folder, copy of `data/raw`) |
| Demo logins (local, git-ignored) | `instance/render_demo/DEMO_CREDENTIALS.txt`: demo admin `demo.admin@chanakyauniversity.edu.in`, evaluator student `demo.student@chanakyauniversity.edu.in`. The generated `admin@chanakya.test` is locked (random password that was never stored) |
| Runtime files shipped in Git | `demo_data/` (search model + warehouse Parquet, see `demo_data/README.md`) |
| Web server | gunicorn via `wsgi.py` (warms up the search index in the background; `SEARCH_WARMUP=0` turns it off) |
| Python | 3.13.7 (`.python-version`) |

### 7.1 Rebuilding the demo dataset (local, offline)

The build is guarded: it runs only when the database URL is a SQLite file inside `instance/render_demo/` and every
data path (`DATA_DIR`, raw, processed, warehouse, index, ground truth, DuckDB) lies inside that folder.
`DATABASE_URL`, `DATA_DIR` and `SYNTHETIC_PASSWORD` must be set explicitly in the process, because the project's `.env`
also sets them and the process environment wins. Steps: `scripts/build_dataset.py --yes` (offline, from the copied raw
files), `database/db_setup.py create-admin` (password from the environment, never on the command line), create the
evaluator student, lock `admin@chanakya.test`, rebuild the warehouse, copy `lsa_model.joblib` and the warehouse files
into `demo_data/`. `build_dataset.py` also rewrites `reports/data_summary.md`; restore it with
`git checkout -- reports/data_summary.md` (the demo copy is kept at `instance/render_demo/data_summary_demo.md`).

### 7.2 Render setup (free plan, region Singapore)

1. **PostgreSQL** (Render dashboard → New → PostgreSQL): plan *Free*, region *Singapore*. Keep its URLs secret.
2. **Schema + data, from this computer** with the database's *External* URL, the password typed at a hidden prompt
   (never on the command line, never in `.env`):

   ```powershell
   Remove-Item Env:CHANAKYA_ENV_FILE -ErrorAction SilentlyContinue
   $s = Read-Host "Render DB password" -AsSecureString
   $env:PGPASSWORD = [Runtime.InteropServices.Marshal]::PtrToStringAuto([Runtime.InteropServices.Marshal]::SecureStringToBSTR($s))
   $RENDER = "postgresql://<user>@<external-host>/<database>?sslmode=require"   # External URL WITHOUT the password
   $env:DATABASE_URL = $RENDER
   .venv\Scripts\flask --app app db upgrade
   .venv\Scripts\python database/copy_sqlite_to_postgres.py --source instance/render_demo/demo.db --target $RENDER --report instance/render_demo/render_copy_report.json
   Remove-Item Env:DATABASE_URL, Env:PGPASSWORD
   ```
   Expected: `0001_initial (head)`, then `Verified 26 tables, 51,476 rows: ALL MATCH` (exit code 0).
3. **Web service** (New → Web Service → the private GitHub repository, branch `deploy/render-demo`):
   runtime *Python 3*, plan *Free*, region *Singapore* (same as the database), health check path `/`.
   * Build command: `pip install -r requirements.txt`
   * Start command: `gunicorn wsgi:app --workers 1 --threads 4 --timeout 120 --bind 0.0.0.0:$PORT`
   * Environment: `DATABASE_URL` = the database's *Internal* URL; `SECRET_KEY` = a new value from
     `python -c "import secrets; print(secrets.token_hex(32))"`; `FLASK_DEBUG=0`; `DATA_DIR=demo_data`;
     `DB_POOL_SIZE=5`; `DB_MAX_OVERFLOW=5`; `OLLAMA_ENABLED=0`. Leave `ALLOWED_EMAIL_DOMAINS` unset (university only).
4. **After each deploy or restart**: log in as the demo admin → Admin → Analytics → *Refresh warehouse* (the shipped
   warehouse works immediately, the refresh picks up new activity).

### 7.3 Free-plan limits

The service sleeps after ~15 minutes without visits (the next visit takes ~30-60 s); 512 MB RAM (one worker, measured
~290 MB after start-up); the disk is temporary (the keyword index and DuckDB file are rebuilt automatically); no cron
jobs or background workers (the daily `scripts/scheduler.py` refresh does not run there: monitoring and the warehouse
are refreshed from the admin pages); the free PostgreSQL database expires ~30 days after creation and has no backups.
Check the current limits on Render's pricing page.
