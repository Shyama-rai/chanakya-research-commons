"""
database/db_setup.py create-admin: secure administrator creation / password reset.

Runs against the test database (temporary SQLite, or PostgreSQL via TEST_DATABASE_URL); never the real one.
A real terminal is simulated by replacing the terminal check, the hidden prompt (getpass) and input().
Every test also checks that no password and no password hash ever appears in the output.
"""
import builtins
import getpass
import importlib.util
import os
import warnings

import pytest

from models import User, db

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
_spec = importlib.util.spec_from_file_location("db_setup", os.path.join(ROOT, "database", "db_setup.py"))
db_setup = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(db_setup)

GOOD = "Correct-Horse-42!"          # 17 characters
OTHER = "Different-Pass-99"


@pytest.fixture
def terminal(monkeypatch):
    """Simulate an operator at a real terminal: hidden answers for getpass, typed answers for input()."""
    hidden, typed, calls = [], [], {"getpass": 0}
    monkeypatch.delenv("ADMIN_PASSWORD", raising=False)
    monkeypatch.setattr(db_setup, "attached_to_terminal", lambda: True)

    def fake_getpass(prompt=""):
        calls["getpass"] += 1
        return hidden.pop(0)
    monkeypatch.setattr(db_setup.getpass, "getpass", fake_getpass)
    monkeypatch.setattr(builtins, "input", lambda prompt="": typed.pop(0))
    return hidden, typed, calls


def run(*args):
    return db_setup.main(["create-admin", *args])


def account(email):
    db.session.remove()
    return User.query.filter_by(email=email).first()


def no_secrets(out, *secrets):
    for s in secrets:
        if s:
            assert s not in out, "a secret was printed"


def test_creates_a_new_administrator(app, terminal, capsys):
    hidden, _typed, calls = terminal
    hidden += [GOOD, GOOD]
    assert run("--email", "Head.Admin@University.edu.in", "--name", "Head Admin") == 0
    user = account("head.admin@university.edu.in")
    assert user.role == "admin" and user.active and user.name == "Head Admin" and user.check_password(GOOD)
    out = capsys.readouterr().out
    assert "Database: " in out and ("SQLite file" in out or "PostgreSQL database" in out)  # where it writes
    assert "NEW administrator" in out and calls["getpass"] == 2                             # asked twice
    no_secrets(out, GOOD, user.password)


def test_existing_account_needs_the_typed_email(app, make_user, terminal, capsys):
    hidden, typed, _calls = terminal
    member_id = make_user("dora").id                 # dora@example.com, a student
    hidden += [GOOD, GOOD]
    typed += ["dora@example.com"]
    assert run("--email", "dora@example.com") == 0
    user = account("dora@example.com")
    assert user.role == "admin" and user.check_password(GOOD) and user.id == member_id and user.name == "Dora"
    out = capsys.readouterr().out
    assert "Account EXISTS" in out and "REPLACE its password" in out
    no_secrets(out, GOOD, user.password)


def test_wrong_typed_email_changes_nothing(app, make_user, terminal, capsys):
    hidden, typed, calls = terminal
    make_user("erin")
    before = account("erin@example.com").password
    typed += ["erin@exampel.com"]                    # typo
    assert run("--email", "erin@example.com") == 1
    user = account("erin@example.com")
    assert user.role == "student" and user.password == before and calls["getpass"] == 0
    assert "did not match. Nothing was changed" in capsys.readouterr().out


def test_password_mismatch_changes_nothing(app, terminal, capsys):
    hidden, _typed, _calls = terminal
    hidden += [GOOD, OTHER]
    assert run("--email", "new.admin@university.edu.in") == 1
    assert account("new.admin@university.edu.in") is None
    out = capsys.readouterr().out
    assert "did not match" in out
    no_secrets(out, GOOD, OTHER)


@pytest.mark.parametrize("short", ["", "short", "elevenchars"])  # 0, 5 and 11 characters
def test_passwords_shorter_than_12_are_refused(app, terminal, capsys, short):
    hidden, _typed, calls = terminal
    hidden += [short, short]
    assert run("--email", "new.admin@university.edu.in") == 1
    assert account("new.admin@university.edu.in") is None
    assert "at least 12 characters" in capsys.readouterr().out
    assert calls["getpass"] == 1                                      # refused before asking again


def test_exactly_12_characters_is_accepted(app, terminal):
    hidden, _typed, _calls = terminal
    hidden += ["twelve-chars", "twelve-chars"]
    assert run("--email", "twelve@university.edu.in") == 0 and account("twelve@university.edu.in").role == "admin"


def test_non_interactive_is_refused_without_asking(app, monkeypatch, capsys):
    """pytest's stdin is not a terminal: the real check must refuse and never call getpass."""
    monkeypatch.delenv("ADMIN_PASSWORD", raising=False)
    monkeypatch.setattr(db_setup.getpass, "getpass", lambda *a, **k: pytest.fail("must not prompt"))
    assert db_setup.attached_to_terminal() is False
    assert run("--email", "new.admin@university.edu.in") == 1
    assert account("new.admin@university.edu.in") is None
    assert "not attached to an interactive terminal" in capsys.readouterr().out


def test_real_command_with_nul_stdin_refuses_instead_of_hanging(app):
    """Regression: on Windows the NUL device reports isatty() True and getpass then waits forever on the console.
    The real command, started with stdin = NUL / /dev/null, must refuse at once."""
    import subprocess
    import sys
    env = {k: v for k, v in os.environ.items() if k != "ADMIN_PASSWORD"}  # the TEST database (set by conftest)
    out = subprocess.run([sys.executable, os.path.join(ROOT, "database", "db_setup.py"), "create-admin",
                          "--email", "nul.check@university.edu.in"], stdin=subprocess.DEVNULL, capture_output=True,
                         text=True, timeout=120, env=env, cwd=ROOT)
    assert out.returncode == 1 and "not attached to an interactive terminal" in out.stdout
    assert account("nul.check@university.edu.in") is None


@pytest.mark.skipif(os.name != "nt", reason="Windows console check")
def test_terminal_check_accepts_a_real_console(tmp_path):
    """The other direction: inside a real (hidden) console window the check says yes."""
    import ast
    import subprocess
    import sys
    src = open(os.path.join(ROOT, "database", "db_setup.py"), encoding="utf-8").read()
    fn = next(n for n in ast.parse(src).body if isinstance(n, ast.FunctionDef) and n.name == "attached_to_terminal")
    probe, result = tmp_path / "probe.py", tmp_path / "result.txt"
    probe.write_text("import os, sys\n" + ast.get_source_segment(src, fn) +
                     f"\nopen({str(result)!r}, 'w').write(str(attached_to_terminal()))\n")
    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = 0  # hidden
    subprocess.run([sys.executable, str(probe)], creationflags=subprocess.CREATE_NEW_CONSOLE, startupinfo=si,
                   timeout=60)
    assert result.read_text() == "True"
    out = subprocess.run([sys.executable, str(probe)], stdin=subprocess.DEVNULL, timeout=60)  # NUL: not a console
    assert out.returncode == 0 and result.read_text() == "False"


def test_never_falls_back_to_visible_input(app, terminal, monkeypatch, capsys):
    """If getpass cannot hide input it warns and would read visibly: that is turned into a refusal."""
    def warning_getpass(prompt=""):
        warnings.warn("Can not control echo on the terminal.", getpass.GetPassWarning)
        return GOOD
    monkeypatch.setattr(db_setup.getpass, "getpass", warning_getpass)
    assert run("--email", "new.admin@university.edu.in") == 1
    assert account("new.admin@university.edu.in") is None
    assert "cannot hide the input" in capsys.readouterr().out


@pytest.mark.parametrize("flag", [["--password", GOOD], [f"--password={GOOD}"], ["--pass", GOOD]])
def test_password_option_is_gone_and_never_echoed(app, capsys, flag):
    assert run("--email", "x@university.edu.in", *flag) == 2
    out = capsys.readouterr()
    assert "option was removed" in out.out
    no_secrets(out.out + out.err, GOOD)
    assert account("x@university.edu.in") is None


def test_automated_mode_creates_with_a_warning(app, monkeypatch, capsys):
    monkeypatch.setenv("ADMIN_PASSWORD", GOOD)
    monkeypatch.setattr(db_setup.getpass, "getpass", lambda *a, **k: pytest.fail("must not prompt"))
    assert run("--email", "deploy.admin@university.edu.in") == 0
    user = account("deploy.admin@university.edu.in")
    assert user.role == "admin" and user.check_password(GOOD)
    out = capsys.readouterr()
    assert "SECURITY WARNING" in out.err
    no_secrets(out.out + out.err, GOOD, user.password)


def test_automated_mode_needs_confirm_email_for_existing_accounts(app, make_user, monkeypatch, capsys):
    make_user("fred")
    before = account("fred@example.com").password
    monkeypatch.setenv("ADMIN_PASSWORD", GOOD)
    assert run("--email", "fred@example.com") == 1                                    # no confirmation
    assert run("--email", "fred@example.com", "--confirm-email", "other@example.com") == 1
    assert account("fred@example.com").password == before
    assert run("--email", "fred@example.com", "--confirm-email", "FRED@example.com") == 0
    assert account("fred@example.com").check_password(GOOD)
    no_secrets(capsys.readouterr().out, GOOD)


def test_automated_mode_still_needs_12_characters(app, monkeypatch, capsys):
    monkeypatch.setenv("ADMIN_PASSWORD", "too-short")
    assert run("--email", "deploy.admin@university.edu.in") == 1
    assert account("deploy.admin@university.edu.in") is None
    no_secrets(capsys.readouterr().out, "too-short")


def test_invalid_email_is_refused(app, terminal, capsys):
    assert run("--email", "not-an-email") == 1
    assert "Invalid email" in capsys.readouterr().out
