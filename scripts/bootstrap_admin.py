r"""
Create the FIRST administrator, or recover access to an existing one — private CLI only.

    # PowerShell (direct/owner DSN kept outside the Streamlit runtime)
    $env:MIGRATION_DATABASE_URL = "<Neon DIRECT DSN>"
    .\.venv\Scripts\python -m scripts.bootstrap_admin --username fatma --full-name "Fatma Ali"
    .\.venv\Scripts\python -m scripts.bootstrap_admin --recover fatma
    .\.venv\Scripts\python -m scripts.bootstrap_admin --add-admin --username batota --full-name "Batota"
    # POSIX
    MIGRATION_DATABASE_URL=... python -m scripts.bootstrap_admin --username fatma --full-name "Fatma Ali"

Why a CLI (contract §5): there is no public setup page and no known default password. The password is
typed twice at a concealed ``getpass`` prompt — never accepted as an argument or environment variable,
because those leak into shell history, process listings and CI logs.

* Normal mode refuses when ANY active admin already exists (an attacker with app access cannot use it to
  add admins, and an operator cannot create a second admin by accident — use the app for that).
* ``--add-admin`` creates an ADDITIONAL active admin (owner decision 2026-12-31). Like ``--recover`` it needs
  the private owner DSN, so it grants nothing beyond what that DSN already allows; it is audited.
* ``--recover USERNAME`` resets that admin's password, re-activates the account if it was deactivated,
  clears its login throttle and revokes all its sessions. It is the documented recovery path for a lost
  admin password and for databases restored from a backup (restored accounts have no usable password).

Both actions are written to the audit trail as the *system* actor. Nothing secret is printed.
"""

from __future__ import annotations

import argparse
import getpass
import re
import sys
from typing import Callable

from sqlalchemy import delete, func, insert, select, update

USERNAME_RE = re.compile(r"^[a-z0-9._-]{3,40}$")


class BootstrapError(RuntimeError):
    """Refusal with a safe, printable message."""


def _policy(password: str, username: str, full_name: str) -> None:
    from app.auth import check_password_policy
    from app.errors import DomainError

    try:
        check_password_policy(password, username, full_name)
    except DomainError as exc:
        raise BootstrapError(f"password rejected by policy ({exc.code})") from None


def active_admin_exists() -> bool:
    from app import db
    from app import models as m

    u = m.users
    return bool(db.read(lambda c: c.execute(select(func.count()).select_from(u).where(
        u.c.role == "admin", u.c.is_active.is_(True))).scalar_one(), label="bootstrap.check"))


def create_first_admin(username: str, full_name: str, password: str, *, additional: bool = False) -> int:
    """Insert the first active admin (refuses if one exists unless ``additional``). Returns the new user id."""
    from app import models as m
    from app.auth import hash_password, normalize_username
    from app.tx import write

    username = normalize_username(username)
    full_name = (full_name or "").strip()
    if not USERNAME_RE.match(username):
        raise BootstrapError("username must be 3-40 characters: a-z 0-9 . _ -")
    if not full_name or len(full_name) > 160:
        raise BootstrapError("full name is required (max 160 characters)")
    u = m.users

    def active_admins(conn) -> int:
        return conn.execute(select(func.count()).select_from(u)
                            .where(u.c.role == "admin", u.c.is_active.is_(True))).scalar_one()

    if not additional and active_admin_exists():
        raise BootstrapError("an active admin already exists; use --add-admin, --recover USERNAME or the app")
    _policy(password, username, full_name)
    hashed = hash_password(password)

    def work(tx) -> int:
        if not additional and active_admins(tx.conn):
            raise BootstrapError("an active admin already exists; use --add-admin, --recover USERNAME or the app")
        if tx.conn.execute(select(u.c.id).where(u.c.username == username)).first():
            raise BootstrapError("username already taken")
        uid = tx.conn.execute(insert(u).values(
            username=username, full_name=full_name, role="admin", password_hash=hashed, client_scope="all",
            must_change_password=False, password_changed_at=func.now()).returning(u.c.id)).scalar_one()
        action = "user.admin_added_cli" if additional else "user.bootstrap_admin"
        tx.audit(action, "user", uid, after={"username": username, "role": "admin"},
                 reason="additional admin created via private CLI" if additional
                 else "first admin created via private CLI")
        return uid

    return write(None, "user.admin_added_cli" if additional else "user.bootstrap_admin", work)


def recover_admin(username: str, password: str) -> int:
    """Reset an existing admin's password, re-activate it, clear throttling and revoke its sessions."""
    from app import models as m
    from app.auth import _account_key, hash_password, normalize_username, revoke_all_sessions
    from app.tx import write

    username = normalize_username(username)
    u = m.users

    def lookup(conn):
        return conn.execute(select(u.c.id, u.c.full_name, u.c.role, u.c.is_active)
                            .where(u.c.username == username)).first()

    from app import db
    row = db.read(lookup, label="bootstrap.lookup")
    if row is None or row.role != "admin":
        raise BootstrapError("no admin account with that username")
    _policy(password, username, row.full_name)
    hashed = hash_password(password)

    def work(tx) -> int:
        tx.conn.execute(update(u).where(u.c.id == row.id).values(
            password_hash=hashed, must_change_password=False, temp_password_expires_at=None,
            password_changed_at=func.now(), is_active=True, deactivated_at=None, updated_at=func.now()))
        revoked = revoke_all_sessions(tx.conn, row.id, "admin_recover")
        tx.conn.execute(delete(m.login_limits).where(m.login_limits.c.key == _account_key(username)))
        tx.audit("user.admin_recovered", "user", row.id,
                 before={"is_active": bool(row.is_active)},
                 after={"is_active": True, "sessions_revoked": revoked},
                 reason="admin password reset via private CLI (--recover)")
        return row.id

    return write(None, "user.admin_recover", work)


def _prompt_password(prompt: Callable[[str], str]) -> str:
    first = prompt("New admin password (hidden): ")
    second = prompt("Repeat password: ")
    if first != second:
        raise BootstrapError("passwords do not match")
    return first


def main(argv: list[str] | None = None, *, prompt: Callable[[str], str] = getpass.getpass) -> int:
    parser = argparse.ArgumentParser(description="Create the first admin or recover an admin account")
    parser.add_argument("--username", help="first admin username (lower-case a-z 0-9 . _ -)")
    parser.add_argument("--full-name", help="display name of the first admin")
    parser.add_argument("--recover", metavar="USERNAME", help="reset this admin's password and revoke sessions")
    parser.add_argument("--add-admin", action="store_true", help="create an additional admin (others may exist)")
    args = parser.parse_args(argv)
    from app.backup import use_cli_database

    print(f"database host: {use_cli_database()}")
    try:
        if args.recover:
            password = _prompt_password(prompt)
            uid = recover_admin(args.recover, password)
            print(f"admin recovered (user id {uid}); all of its sessions were revoked")
        else:
            if not args.username or not args.full_name:
                parser.error("--username and --full-name are required (or use --recover USERNAME)")
            if not args.add_admin and active_admin_exists():
                raise BootstrapError("an active admin already exists; use --add-admin, --recover USERNAME or the app")
            password = _prompt_password(prompt)
            uid = create_first_admin(args.username, args.full_name, password, additional=args.add_admin)
            kind = "additional admin" if args.add_admin else "first admin"
            print(f"{kind} created (user id {uid}). Sign in to the app with it.")
    except BootstrapError as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
