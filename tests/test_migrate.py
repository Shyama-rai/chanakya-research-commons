"""database/migrate.py upgrades an old database in place without losing rows."""
import importlib.util
import os
import sqlite3
from types import SimpleNamespace

import pytest

from models import db

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
_spec = importlib.util.spec_from_file_location("migrate", os.path.join(ROOT, "database", "migrate.py"))
migrate = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(migrate)

# The schema of a database created before Phase 1 (the one that caused "no such column: user.bio").
OLD_SCHEMA = """
CREATE TABLE user (id INTEGER PRIMARY KEY, name VARCHAR(100) NOT NULL, email VARCHAR(120) NOT NULL UNIQUE,
                   password VARCHAR(200) NOT NULL, role VARCHAR(30), department VARCHAR(100), research_interests TEXT);
CREATE TABLE paper (id INTEGER PRIMARY KEY, title VARCHAR(300) NOT NULL, authors TEXT, abstract TEXT,
                    doi VARCHAR(200) UNIQUE, publication_year INTEGER, source VARCHAR(100));
CREATE TABLE post (id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES user(id), content TEXT NOT NULL,
                   tag VARCHAR(100), created_at DATETIME);
CREATE TABLE comment (id INTEGER PRIMARY KEY, post_id INTEGER NOT NULL REFERENCES post(id),
                      user_id INTEGER NOT NULL REFERENCES user(id), content TEXT NOT NULL, created_at DATETIME);
CREATE TABLE saved_paper (id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES user(id),
                          paper_id INTEGER NOT NULL REFERENCES paper(id), saved_at DATETIME);
CREATE TABLE ingestion_watermark (id INTEGER PRIMARY KEY, source VARCHAR(40) NOT NULL, query VARCHAR(300) NOT NULL,
                                  last_value VARCHAR(100), updated_at DATETIME NOT NULL);
INSERT INTO user VALUES (1, 'Old Member', 'old@example.com', 'hash', 'faculty', 'Law', 'privacy law');
INSERT INTO paper VALUES (1, 'Old paper', 'A. B.', 'Abstract.', '10.1/old', 2020, 'user');
INSERT INTO post VALUES (1, 1, 'An old post', 'privacy', '2026-01-01 10:00:00');
INSERT INTO comment VALUES (1, 1, 1, 'An old comment', '2026-01-02 10:00:00');
INSERT INTO saved_paper VALUES (1, 1, 1, '2026-01-03 10:00:00');
INSERT INTO ingestion_watermark VALUES (1, 'openalex', 'machine learning', '2026-01-01', '2026-01-01 00:00:00');
"""


@pytest.fixture
def old_db(tmp_path):
    path = tmp_path / "old.db"
    con = sqlite3.connect(path)
    con.executescript(OLD_SCHEMA)
    con.close()
    return path, SimpleNamespace(config={"SQLALCHEMY_DATABASE_URI": "sqlite:///" + str(path).replace("\\", "/")})


def columns(con, table):
    return [r[1] for r in con.execute(f'PRAGMA table_info("{table}")')]


def test_preview_changes_nothing(old_db):
    path, fake_app = old_db
    before = path.read_bytes()
    result = migrate.migrate(fake_app, apply=False, log=lambda *_: None)
    assert path.read_bytes() == before
    tables = {c["table"]: c for c in result["changes"]}
    assert "bio" in tables["user"]["added"] and tables["ingestion_watermark"]["renamed"] == {"scope": "query"}
    assert "activity_event" in result["missing_tables"]


def test_apply_keeps_rows_and_matches_models(old_db):
    path, fake_app = old_db
    result = migrate.migrate(fake_app, apply=True, log=lambda *_: None)
    assert os.path.exists(result["backup"])
    con = sqlite3.connect(path)
    for table in db.metadata.sorted_tables:  # every table now has exactly the model's columns
        assert columns(con, table.name) == [c.name for c in table.columns], table.name
    assert con.execute("SELECT name, email, role, bio, active FROM user").fetchone() == \
        ("Old Member", "old@example.com", "faculty", None, 1)
    assert con.execute("SELECT content, tag, upvote_count FROM post").fetchone() == ("An old post", "privacy", 0)
    assert con.execute("SELECT content, upvote_count, parent_id FROM comment").fetchone() == ("An old comment", 0, None)
    assert con.execute("SELECT scope FROM ingestion_watermark").fetchone() == ("machine learning",)
    assert con.execute("SELECT doi, item_type, cited_by_count FROM paper").fetchone() == ("10.1/old", "paper", 0)
    assert con.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert con.execute("PRAGMA foreign_key_check").fetchall() == []
    con.execute("INSERT INTO paper (title, item_type, arxiv_id, created_at, updated_at) VALUES ('a','paper','x','t','t')")
    with pytest.raises(sqlite3.IntegrityError):  # UNIQUE rules from the model are enforced
        con.execute("INSERT INTO paper (title, item_type, arxiv_id, created_at, updated_at) VALUES ('b','paper','x','t','t')")
    con.close()
    again = migrate.migrate(fake_app, apply=True, log=lambda *_: None)  # second run: nothing left to do
    assert again == {"missing_tables": [], "changes": []}
