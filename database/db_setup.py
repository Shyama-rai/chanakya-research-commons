"""
Database management commands.

Usage (from the project folder, with the virtual environment active):

    python database/db_setup.py init            # create any missing tables (safe, keeps data)
    python database/db_setup.py reset --yes     # DELETE everything and recreate empty tables
    python database/db_setup.py create-admin --name "Your Name" --email you@university.edu.in
    python database/db_setup.py stats           # row count of every table

Admins cannot register through the website (for security); create them here.

create-admin (run it yourself, in a real terminal):
  * shows which database it will change, and whether the email already has an account;
  * an EXISTING account is changed (role admin + new password) only after you type its email address again;
  * the password is typed twice at a hidden prompt (never on the command line: there is no --password option,
    because command lines are saved in the shell's history file) and must have at least 12 characters;
  * it refuses to ask for a password when it is not attached to a real terminal (it never falls back to visible
    input), and it never prints a password or a password hash.
  Automated environments only (e.g. a cloud deploy job whose secret store sets the variable): ADMIN_PASSWORD supplies
  the password without a prompt; changing an existing account then also needs --confirm-email <the same email>.
  Never type `ADMIN_PASSWORD=...` into an interactive shell: that line would be saved in the shell history.
"""
import argparse
import getpass
import os
import sys
import warnings

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from sqlalchemy.engine import make_url  # noqa: E402

from app import app  # noqa: E402
from constants import DEPARTMENTS  # noqa: E402
from models import User, db  # noqa: E402
from modules.schema import create_schema, reset_schema  # noqa: E402
from modules.utils import email_domain_allowed, is_valid_email  # noqa: E402


def cmd_init(_args):
    create_schema()  # SQLite: create_all(); PostgreSQL: Alembic migrations
    print("Tables are ready:", ", ".join(sorted(db.metadata.tables)))


def cmd_reset(args):
    if not args.yes:
        print("This deletes ALL data. Re-run with --yes to confirm.")
        return 1
    reset_schema()
    print("Database reset. Empty tables created:", len(db.metadata.tables))


ADMIN_MIN_PASSWORD = 12  # administrators; members keep the website's own minimum (8)


def describe_database():
    """Which database the command will change, without any password."""
    url = make_url(app.config["SQLALCHEMY_DATABASE_URI"])
    if url.get_backend_name() == "sqlite":
        return f"SQLite file {os.path.abspath(url.database) if url.database else '(in memory)'}"
    port = f":{url.port}" if url.port else ""
    return f"PostgreSQL database '{url.database}' on {url.host}{port}, login '{url.username}'"


def attached_to_terminal():
    """True only when standard input is a real, interactive terminal.

    isatty() alone is not enough on Windows: the NUL device (`< NUL`, `</dev/null`) also reports True, and Windows'
    getpass then reads the console keyboard directly and waits forever. So on Windows the handle must also be a real
    console (GetConsoleMode succeeds only for consoles, not for NUL, files or pipes).
    """
    stdin = sys.stdin
    try:
        fd = stdin.fileno()
    except (AttributeError, OSError, ValueError):
        return False
    if not os.isatty(fd):
        return False
    if os.name == "nt":
        import ctypes
        import msvcrt
        try:
            handle = msvcrt.get_osfhandle(fd)
        except OSError:
            return False
        mode = ctypes.c_uint32()
        return bool(ctypes.windll.kernel32.GetConsoleMode(ctypes.c_void_p(handle), ctypes.byref(mode)))
    return True


def read_hidden(prompt):
    """getpass, but refuse (instead of warning and showing the typed text) if input cannot be hidden."""
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            return getpass.getpass(prompt)
        except getpass.GetPassWarning:
            return None


def cmd_create_admin(args):
    email = args.email.strip().lower()
    if not is_valid_email(email):
        print("Invalid email address.")
        return 1
    print(f"Database: {describe_database()}")
    domains = app.config.get("ALLOWED_EMAIL_DOMAINS") or []
    if not email_domain_allowed(email, domains):
        # Operator-controlled, so not blocked; but the website itself only lets these domains register.
        print(f"WARNING: {email} is not a university address (website registration is limited to "
              f"{', '.join('@' + d for d in domains)}). Continuing because administrators are created by an operator.")
    user = User.query.filter_by(email=email).first()
    if user:
        print(f"Account EXISTS: id {user.id}, name '{user.name}', role '{user.role}', "
              f"{'active' if user.active else 'DEACTIVATED'}.")
        print("This will make it an administrator and REPLACE its password.")
    else:
        print(f"No account uses {email}: a NEW administrator will be created "
              f"(name '{args.name}', department '{args.department or DEPARTMENTS[0]}').")

    automated = "ADMIN_PASSWORD" in os.environ
    if automated:
        print("SECURITY WARNING: the password is taken from the ADMIN_PASSWORD environment variable. Use this only in an "
              "automated environment whose secret store sets it; never type it into an interactive shell (the shell "
              "history would keep it). Remove the variable afterwards.", file=sys.stderr)
        if user and (args.confirm_email or "").strip().lower() != email:
            print("Refused: the account already exists. In automated mode confirm the change with "
                  f"--confirm-email {email}. Nothing was changed.")
            return 1
        password = os.environ["ADMIN_PASSWORD"]
    else:
        if not attached_to_terminal():
            print("Refused: not attached to an interactive terminal, so the password cannot be typed hidden. "
                  "Run this command yourself in a terminal (PowerShell / cmd). Nothing was changed.")
            return 1
        if user:
            typed = input(f"To confirm, type the account's email address ({email}) exactly: ").strip().lower()
            if typed != email:
                print("The email did not match. Nothing was changed.")
                return 1
        password = read_hidden(f"New administrator password (at least {ADMIN_MIN_PASSWORD} characters, hidden): ")
        if password is None:
            print("Refused: this terminal cannot hide the input. Nothing was changed.")
            return 1
        if len(password) < ADMIN_MIN_PASSWORD:
            print(f"Password must be at least {ADMIN_MIN_PASSWORD} characters. Nothing was changed.")
            return 1
        again = read_hidden("Type the password again (hidden): ")
        if again != password:
            print("The two passwords did not match. Nothing was changed.")
            return 1
    if len(password) < ADMIN_MIN_PASSWORD:
        print(f"Password must be at least {ADMIN_MIN_PASSWORD} characters. Nothing was changed.")
        return 1

    if user:
        user.role = "admin"
        user.set_password(password)
        action = f"Existing account {email} (id {user.id}) is now an administrator; its password was replaced."
    else:
        user = User(name=args.name, email=email, role="admin",
                    department=args.department or DEPARTMENTS[0], research_interests="Platform administration")
        user.set_password(password)
        db.session.add(user)
        action = f"Administrator account created for {email}."
    db.session.commit()
    print(action + f" (id {user.id}; {describe_database()})")
    return 0


def cmd_stats(_args):
    with db.engine.connect() as conn:
        for name in sorted(db.metadata.tables):
            count = conn.execute(db.text(f'SELECT COUNT(*) FROM "{name}"')).scalar()
            print(f"{name:22s} {count:>8d}")


def main(argv=None):
    parser = argparse.ArgumentParser(description="Chanakya Research Commons database tools")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("init", help="create missing tables").set_defaults(func=cmd_init)
    p_reset = sub.add_parser("reset", help="drop and recreate all tables")
    p_reset.add_argument("--yes", action="store_true", help="confirm deleting all data")
    p_reset.set_defaults(func=cmd_reset)
    p_admin = sub.add_parser("create-admin", help="create an administrator, or make an existing account one "
                                                  "(password typed twice, hidden; see the module docstring)")
    p_admin.add_argument("--name", default="Administrator")
    p_admin.add_argument("--email", required=True)
    p_admin.add_argument("--department", choices=DEPARTMENTS)
    p_admin.add_argument("--confirm-email", help="automated mode (ADMIN_PASSWORD) only: required to change an "
                                                 "EXISTING account; must equal --email")
    p_admin.set_defaults(func=cmd_create_admin)
    sub.add_parser("stats", help="row counts").set_defaults(func=cmd_stats)

    argv = sys.argv[1:] if argv is None else list(argv)
    # --password was removed (command lines are saved in the shell history). Refuse it BEFORE argparse, whose
    # "unrecognized arguments" message would print the password back to the screen.
    if any(a.startswith("--pass") or a == "-p" for a in argv):
        print("The --password option was removed: a password on the command line is saved in the shell history. "
              "Run the command without it and type the password at the hidden prompt.")
        return 2
    args = parser.parse_args(argv)
    with app.app_context():
        return args.func(args) or 0


if __name__ == "__main__":
    sys.exit(main())
