"""
config.py: separate configurations (CHANAKYA_ENV_FILE) and a movable data folder (DATA_DIR).

config.py reads its settings when it is imported, so each case runs in a fresh Python process with a controlled
environment. Nothing here connects to a database.
"""
import json
import os
import subprocess
import sys

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
PROBE = (
    "import json, sys; sys.path.insert(0, {root!r}); import config; c = config.Config; "
    "print(json.dumps({{'db': c.SQLALCHEMY_DATABASE_URI, 'data': c.DATA_DIR, 'index': c.INDEX_DIR, "
    "'gt': c.GROUND_TRUTH_DIR, 'debug': c.DEBUG, 'create_all': c.AUTO_CREATE_TABLES, "
    "'pool': bool(c.SQLALCHEMY_ENGINE_OPTIONS), 'env_file': config.ENV_FILE}}))"
).format(root=ROOT)


def run_config(env_overrides, cwd=None):
    env = {k: v for k, v in os.environ.items()
           if k not in ("DATABASE_URL", "DATA_DIR", "GROUND_TRUTH_DIR", "CHANAKYA_ENV_FILE", "FLASK_DEBUG")}
    env.update(env_overrides)
    out = subprocess.run([sys.executable, "-c", PROBE], env=env, cwd=cwd or ROOT, capture_output=True, text=True)
    return out


def config_of(env_overrides, cwd=None):
    out = run_config(env_overrides, cwd)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout.strip().splitlines()[-1])


def test_explicit_env_file_wins_over_values_preloaded_from_dotenv(tmp_path):
    """`flask run` preloads the project's .env (DATABASE_URL may be empty there); the named file must still win."""
    f = tmp_path / "prod.env"
    f.write_text("DATABASE_URL=postgresql://u@h:5432/chanakya_prod\nFLASK_DEBUG=0\nDATA_DIR=instance/prod_data\n")
    c = config_of({"CHANAKYA_ENV_FILE": str(f), "DATABASE_URL": "", "FLASK_DEBUG": "1"})
    assert c["db"] == "postgresql+psycopg://u@h:5432/chanakya_prod"
    assert c["debug"] is False and c["create_all"] is False and c["pool"] is True
    assert c["env_file"] == str(f)


def test_missing_env_file_stops_instead_of_falling_back(tmp_path):
    out = run_config({"CHANAKYA_ENV_FILE": str(tmp_path / "nope.env")})
    assert out.returncode != 0 and "CHANAKYA_ENV_FILE not found" in (out.stdout + out.stderr)


def test_relative_data_dir_counts_from_the_project_folder(tmp_path):
    c = config_of({"DATA_DIR": "instance/some_data"}, cwd=str(tmp_path))  # started from ANOTHER folder
    assert c["data"] == os.path.join(ROOT, "instance/some_data")
    assert c["index"] == os.path.join(ROOT, "instance/some_data", "index")
    assert c["gt"] == os.path.join(ROOT, "instance/some_data", "ground_truth")


def test_absolute_data_and_ground_truth_dirs_are_kept(tmp_path):
    c = config_of({"DATA_DIR": str(tmp_path / "d"), "GROUND_TRUTH_DIR": str(tmp_path / "gt")})
    assert c["data"] == str(tmp_path / "d") and c["gt"] == str(tmp_path / "gt")


def test_the_default_settings_file_is_dot_env():
    assert config_of({})["env_file"] == os.path.join(ROOT, ".env")


def test_code_defaults_without_any_settings(tmp_path):
    """With an empty settings file (so the result does not depend on what .env currently contains): data/ and SQLite."""
    empty = tmp_path / "empty.env"
    empty.write_text("")
    c = config_of({"CHANAKYA_ENV_FILE": str(empty)})
    assert c["data"] == os.path.join(ROOT, "data") and c["index"] == os.path.join(ROOT, "data", "index")
    assert c["db"].startswith("sqlite:///") and c["db"].endswith("database/chanakya.db")
    assert c["create_all"] is True and c["pool"] is False
