"""
Local username/password authentication and server-side sessions (contract §5).

Why it is built this way
------------------------
* **Passwords** are stored only as Argon2id hashes with OWASP's minimum parameters
  (m = 19 MiB, t = 2, p = 1). Hashes are upgraded transparently at the next successful login when the
  parameters change.
* **Generic failures + constant work.** Unknown user, wrong password and disabled account all answer
  ``err_login_failed``; when the username does not exist we still verify against a dummy hash so the
  response time does not reveal whether an account exists.
* **Persistent throttling** (``login_limits``) survives Streamlit restarts and is shared by every app
  replica: one counter per account (keyed by a hash of the normalized username, so attacker-supplied
  strings are never stored in clear) and one global counter. Windows are fixed (``window_start`` +
  ``LOGIN_WINDOW_MINUTES``); throttled attempts are rejected *before* the password is checked and do not
  extend the window.
* **Sessions** are opaque random handles kept in the server-side ``st.session_state``. The database stores
  only ``sha256(token)`` with absolute expiry, idle tracking (``last_seen_at``) and revocation. Every rerun
  calls :func:`validate_session`, which reloads the :class:`~app.permissions.Principal` — so permission
  changes, deactivation and revocation apply on the very next request.
* **Audit choices.** Successful logins are audited (``auth.login``) with the system as actor and the user as
  entity so ordinary sign-ins do not flood the admin review queue (that queue is for *changes*). Failed
  logins are only logged (``auth.login_failed`` with a short hash reference, never the username) — auditing
  every failure would let an attacker flood the tamper-evident trail; instead, when an *existing* account
  reaches the throttle limit one ``auth.login_throttled`` event is audited. Password changes are audited
  with the user as actor. Session housekeeping (touching ``last_seen_at``, logout, throttle counters) is
  security bookkeeping, not business data: it is logged, not audited, and does not bump the data version.
"""

from __future__ import annotations

import hashlib
import secrets
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import lru_cache

from argon2 import PasswordHasher, Type
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from sqlalchemy import case, delete, func, insert, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import Connection

from app import db
from app import models as m
from app.config import Settings, utc_now
from app.errors import DomainError, Forbidden
from app.logging_config import actor_ref, get_logger
from app.permissions import Grant, Principal
from app.tx import write

log = get_logger("auth")

# OWASP Password Storage Cheat Sheet: Argon2id, m=19456 KiB, t=2, p=1.
_HASHER = PasswordHasher(time_cost=2, memory_cost=19456, parallelism=1, hash_len=32, salt_len=16, type=Type.ID)

# Unambiguous alphabet (no 0/O, 1/I/L): 31 symbols -> log2(31) = 4.95 bits/char; 26 chars = 128.8 bits.
TEMP_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
TEMP_LENGTH = 26
TEMP_GROUP = 4

TOUCH_INTERVAL_S = 60
GLOBAL_KEY = "global"

# Tiny denylist of passwords seen first in every credential-stuffing list (compared case-insensitively).
COMMON_PASSWORDS = frozenset({
    "password", "password1", "password12", "password123", "passw0rd", "p@ssw0rd", "p@ssword",
    "123456", "1234567", "12345678", "123456789", "1234567890", "0123456789", "12345678910", "987654321",
    "qwerty", "qwerty123", "qwertyuiop", "1q2w3e4r", "1q2w3e4r5t", "abc123", "abcd1234", "abcdef123",
    "iloveyou", "letmein", "welcome", "welcome1", "welcome123", "admin", "admin123", "admin1234",
    "administrator", "11111111", "1111111111", "00000000", "0000000000", "aaaaaaaa", "changeme",
    "changeme123", "football", "monkey", "dragon", "sunshine", "princess", "trustno1", "secret123",
    "egypt123", "cairo123", "masr123",
})

_ARABIC_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")
CELEBRATION_NAMES = ("fatma", "fatama", "fatima", "فاطمة", "فاطمه")


# ============================================================================== hashing
def hash_password(plain: str) -> str:
    """Argon2id hash (salted, encoded with its parameters)."""
    return _HASHER.hash(plain)


def verify_password(hashed: str, plain: str) -> bool:
    """True when ``plain`` matches ``hashed``; any malformed/legacy hash simply fails."""
    try:
        return _HASHER.verify(hashed, plain)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False
    except Exception:  # noqa: BLE001 - e.g. a placeholder value in a fixture row
        return False


def needs_rehash(hashed: str) -> bool:
    try:
        return _HASHER.check_needs_rehash(hashed)
    except Exception:  # noqa: BLE001
        return False


@lru_cache(maxsize=1)
def _dummy_hash() -> str:
    """Hash verified when the username is unknown (same cost as a real verification)."""
    return hash_password(secrets.token_urlsafe(24))


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _ref(username: str) -> str:
    """Short non-reversible reference for logs (correlate attempts without logging the username)."""
    return hashlib.sha256(username.encode("utf-8")).hexdigest()[:10]


def _account_key(username: str) -> str:
    return "user:" + hashlib.sha256(username.encode("utf-8")).hexdigest()


# ============================================================================== passwords & names
def generate_temp_password() -> str:
    """One-time temporary password: >=128 bits from ``secrets`` in groups like ``ABCD-EFGH-…``."""
    raw = "".join(secrets.choice(TEMP_ALPHABET) for _ in range(TEMP_LENGTH))
    return "-".join(raw[i:i + TEMP_GROUP] for i in range(0, TEMP_LENGTH, TEMP_GROUP))


def normalize_username(username: str | None) -> str:
    """Strip, NFKC, lower-case and map Arabic-Indic digits to ASCII (``C١٠٢٦`` -> ``c1026``)."""
    text = unicodedata.normalize("NFKC", (username or "")).strip().translate(_ARABIC_DIGITS)
    return text.lower()


def check_password_policy(new: str, username: str = "", full_name: str = "") -> None:
    """Raise a :class:`DomainError` when ``new`` violates the password policy."""
    new = new or ""
    min_len = Settings.min_password_length()
    if len(new) < min_len:
        raise DomainError("err_password_short", n=min_len)
    if len(new) > 256:
        raise DomainError("err_password_long")
    low = new.lower()
    if len(set(new)) == 1:
        raise DomainError("err_password_repeated")
    user = normalize_username(username)
    if user and (low == user or (len(user) >= 3 and user in low)):
        raise DomainError("err_password_username")
    for part in (full_name or "").lower().split():
        if len(part) >= 4 and part in low:
            raise DomainError("err_password_username")
    if low in COMMON_PASSWORDS or low.rstrip("!.?#*0123456789") in COMMON_PASSWORDS:
        raise DomainError("err_password_common")


def is_celebration_user(username: str | None, full_name: str | None) -> bool:
    """Accounts named Fatma/Fatama/Fatima/فاطمة/فاطمه (any case, AR or EN) get balloons on sign-in."""
    haystack = unicodedata.normalize("NFKC", f"{username or ''} {full_name or ''}").casefold()
    return any(name in haystack for name in CELEBRATION_NAMES)


# ============================================================================== principal
def load_principal(conn: Connection, user_id: int) -> Principal:
    """Build the :class:`Principal` for ``user_id`` (2 queries for staff/clients, 3 for employees)."""
    u = m.users
    company = (select(m.clients.c.id).where(m.clients.c.kind == "company").limit(1).scalar_subquery())
    row = conn.execute(select(u.c.id, u.c.username, u.c.full_name, u.c.role, u.c.lang, u.c.client_id,
                              u.c.client_scope, u.c.must_change_password, company.label("company_id"))
                       .where(u.c.id == user_id)).one()
    scoped: frozenset[int] = frozenset()
    defaults: dict[str, Grant] = {}
    overrides: dict[tuple[int, str], Grant] = {}
    if row.role == "employee":
        scoped = frozenset(conn.execute(select(m.employee_client_scope.c.client_id)
                                        .where(m.employee_client_scope.c.user_id == user_id)).scalars())
        g = m.employee_grants
        for gr in conn.execute(select(g).where(g.c.user_id == user_id)):
            grant = Grant(read=gr.can_read, create=gr.can_create, edit=gr.can_edit, correct=gr.can_correct,
                          export=gr.can_export, record_scope=gr.record_scope)
            if gr.client_id is None:
                defaults[gr.module] = grant
            else:
                overrides[(gr.client_id, gr.module)] = grant
    return Principal(id=row.id, username=row.username, full_name=row.full_name, role=row.role, lang=row.lang,
                     client_id=row.client_id, client_scope=row.client_scope, scoped_clients=scoped,
                     defaults=defaults, overrides=overrides, company_client_id=row.company_id,
                     must_change_password=bool(row.must_change_password))


# ============================================================================== throttling
def _cutoff(now: datetime) -> datetime:
    return now - timedelta(minutes=Settings.login_window_minutes())


def _is_throttled(conn: Connection, key: str, now: datetime) -> bool:
    ll = m.login_limits
    counts = {r.key: r.failures for r in conn.execute(
        select(ll.c.key, ll.c.failures).where(ll.c.key.in_([key, GLOBAL_KEY]), ll.c.window_start >= _cutoff(now)))}
    return (counts.get(key, 0) >= Settings.login_max_failures()
            or counts.get(GLOBAL_KEY, 0) >= Settings.login_global_max_failures())


def _bump(conn: Connection, key: str, now: datetime) -> int:
    """Count one failure for ``key`` in the current fixed window (a stale window restarts at 1)."""
    ll = m.login_limits
    stale = ll.c.window_start < _cutoff(now)
    stmt = pg_insert(ll).values(key=key, window_start=now, failures=1)
    stmt = stmt.on_conflict_do_update(index_elements=[ll.c.key], set_={
        "failures": case((stale, 1), else_=ll.c.failures + 1),
        "window_start": case((stale, now), else_=ll.c.window_start),
        "locked_until": None,
    }).returning(ll.c.failures, ll.c.window_start)
    failures, window_start = conn.execute(stmt).one()
    if failures >= Settings.login_max_failures() and key != GLOBAL_KEY:
        conn.execute(update(ll).where(ll.c.key == key).values(
            locked_until=window_start + timedelta(minutes=Settings.login_window_minutes())))
    return int(failures)


def _record_failure(username: str, reason: str, user_id: int | None) -> None:
    """Persist the failure in both counters; audit once when an existing account becomes throttled."""
    now = utc_now()

    def work(conn: Connection) -> int:
        _bump(conn, GLOBAL_KEY, now)
        return _bump(conn, _account_key(username), now)

    failures = db.run_with_retry(work, write=True, label="auth.throttle")
    log.warning("auth.login_failed", who=_ref(username), reason=reason, failures=failures)
    if user_id is not None and failures == Settings.login_max_failures():
        try:
            write(None, "auth.login_throttled",
                  lambda tx: tx.audit("auth.login_throttled", "user", user_id, after={"failures": failures}))
        except Exception:  # noqa: BLE001 - auditing must never turn a failed login into a crash
            log.error("auth.audit_failed", target=actor_ref(user_id))


def _check_throttle(username: str) -> None:
    now = utc_now()
    if db.read(lambda c: _is_throttled(c, _account_key(username), now), label="auth.throttle_check"):
        log.warning("auth.login_throttled", who=_ref(username))
        raise DomainError("err_login_throttled")


# ============================================================================== login
@dataclass(frozen=True)
class LoginResult:
    principal: Principal
    token: str
    must_change_password: bool


def _new_session(conn: Connection, user_id: int, now: datetime) -> tuple[str, int]:
    token = secrets.token_urlsafe(32)
    sid = conn.execute(insert(m.auth_sessions).values(
        token_hash=token_hash(token), user_id=user_id, created_at=now, last_seen_at=now,
        expires_at=now + timedelta(hours=Settings.session_absolute_hours())).returning(m.auth_sessions.c.id)
    ).scalar_one()
    return token, int(sid)


def _user_auth_row(username: str):
    u = m.users
    return db.read(lambda c: c.execute(
        select(u.c.id, u.c.password_hash, u.c.is_active, u.c.must_change_password, u.c.temp_password_expires_at)
        .where(u.c.username == username)).first(), label="auth.lookup")


def login(username: str, password: str) -> LoginResult:
    """
    Verify credentials and open a session.

    Raises ``err_login_throttled`` (too many failures), ``err_login_failed`` (generic) or
    ``err_temp_expired`` (correct temporary password past its expiry — ask the admin for a new one).
    """
    name = normalize_username(username)
    password = password or ""
    _check_throttle(name)
    row = _user_auth_row(name) if name else None
    # Constant work: always run exactly one Argon2 verification.
    ok = verify_password(row.password_hash if row else _dummy_hash(), password)
    if row is None or not ok or not row.is_active:
        reason = "unknown_user" if row is None else ("bad_password" if not ok else "inactive")
        _record_failure(name, reason, row.id if row is not None else None)
        raise DomainError("err_login_failed")
    now = utc_now()
    if row.must_change_password and row.temp_password_expires_at is not None and row.temp_password_expires_at < now:
        log.warning("auth.login_failed", who=_ref(name), reason="temp_expired")
        raise DomainError("err_temp_expired")
    rehash = needs_rehash(row.password_hash)

    def work(tx):
        conn = tx.conn
        ll = m.login_limits
        conn.execute(delete(ll).where(ll.c.key == _account_key(name)))
        values = {"last_login_at": now}
        if rehash:
            values["password_hash"] = hash_password(password)
        conn.execute(update(m.users).where(m.users.c.id == row.id).values(**values))
        token, sid = _new_session(conn, row.id, now)
        principal = load_principal(conn, row.id)
        tx.audit("auth.login", "user", row.id, client_id=principal.client_id,
                 after={"session_id": sid, "role": principal.role, "rehashed": rehash})
        return principal, token

    principal, token = write(None, "auth.login", work)
    log.info("auth.login", actor=actor_ref(principal.id), role=principal.role,
             must_change=principal.must_change_password)
    return LoginResult(principal=principal, token=token, must_change_password=principal.must_change_password)


# ============================================================================== sessions
def validate_session(token: str | None) -> Principal | None:
    """Principal for a live session handle, else ``None`` (revoked / expired / idle / inactive user)."""
    if not token:
        return None
    th = token_hash(token)
    now = utc_now()
    idle = timedelta(minutes=Settings.session_idle_minutes())

    def work(conn: Connection) -> Principal | None:
        s, u = m.auth_sessions, m.users
        row = conn.execute(select(s.c.id, s.c.user_id, s.c.last_seen_at, s.c.expires_at, s.c.revoked_at,
                                  u.c.is_active)
                           .select_from(s.join(u, u.c.id == s.c.user_id)).where(s.c.token_hash == th)).first()
        if row is None or row.revoked_at is not None:
            return None
        reason = None
        if not row.is_active:
            reason = "inactive"
        elif row.expires_at <= now:
            reason = "absolute"
        elif row.last_seen_at + idle <= now:
            reason = "idle"
        if reason:
            conn.execute(update(s).where(s.c.id == row.id, s.c.revoked_at.is_(None))
                         .values(revoked_at=now, revoke_reason=f"expired_{reason}"[:30]))
            log.info("auth.session_expired", actor=actor_ref(row.user_id), reason=reason)
            return None
        if (now - row.last_seen_at).total_seconds() >= TOUCH_INTERVAL_S:
            conn.execute(update(s).where(s.c.id == row.id).values(last_seen_at=now))
        return load_principal(conn, row.user_id)

    return db.run_with_retry(work, write=True, label="auth.validate")


def revoke_all_sessions(conn: Connection, user_id: int, reason: str = "revoked") -> int:
    """Revoke every live session of ``user_id`` inside the caller's transaction. Returns the count."""
    s = m.auth_sessions
    n = conn.execute(update(s).where(s.c.user_id == user_id, s.c.revoked_at.is_(None))
                     .values(revoked_at=utc_now(), revoke_reason=reason[:30])).rowcount
    log.info("auth.sessions_revoked", target=actor_ref(user_id), count=n, reason=reason)
    return int(n or 0)


def logout(token: str | None) -> None:
    """Revoke one session handle (idempotent)."""
    if not token:
        return
    s = m.auth_sessions
    th = token_hash(token)

    def work(conn: Connection):
        return conn.execute(update(s).where(s.c.token_hash == th, s.c.revoked_at.is_(None))
                            .values(revoked_at=utc_now(), revoke_reason="logout").returning(s.c.user_id)).first()

    row = db.run_with_retry(work, write=True, label="auth.logout")
    log.info("auth.logout", actor=actor_ref(row.user_id if row else None))


# ============================================================================== re-auth & password change
def _verify_current(user_id: int, password: str, err: str) -> tuple[str, str]:
    """Verify the user's current password with throttling; returns (username, full_name)."""
    u = m.users
    row = db.read(lambda c: c.execute(select(u.c.username, u.c.full_name, u.c.password_hash, u.c.is_active)
                                      .where(u.c.id == user_id)).first(), label="auth.reauth")
    if row is None or not row.is_active:
        raise Forbidden()
    _check_throttle(row.username)
    if not verify_password(row.password_hash, password or ""):
        _record_failure(row.username, "reauth", user_id)
        raise DomainError(err)
    return row.username, row.full_name


def reauthenticate(principal: Principal, password: str) -> None:
    """Confirm the signed-in user's password before a sensitive action (failures count toward throttling)."""
    _verify_current(principal.id, password, "err_reauth_failed")
    log.info("auth.reauth", actor=actor_ref(principal.id))


def change_password(principal: Principal, token: str, old_password: str, new_password: str) -> str:
    """
    Change the signed-in user's password; returns a NEW session token.

    All sessions (including the current one) are revoked and a fresh session is issued (rotation), the
    temporary-password state is cleared. Audited as ``auth.password_changed`` (no secrets).
    """
    th = token_hash(token or "")
    s = m.auth_sessions
    live = db.read(lambda c: c.execute(select(s.c.id).where(
        s.c.token_hash == th, s.c.user_id == principal.id, s.c.revoked_at.is_(None),
        s.c.expires_at > utc_now())).first(), label="auth.session_check")
    if live is None:
        raise Forbidden()
    username, full_name = _verify_current(principal.id, old_password, "err_old_password")
    check_password_policy(new_password, username, full_name)
    if new_password == old_password:
        raise DomainError("err_password_same")
    new_hash = hash_password(new_password)
    now = utc_now()

    def work(tx):
        conn = tx.conn
        conn.execute(update(m.users).where(m.users.c.id == principal.id).values(
            password_hash=new_hash, must_change_password=False, temp_password_expires_at=None,
            password_changed_at=now, updated_at=now))
        revoked = revoke_all_sessions(conn, principal.id, "password_change")
        new_token, sid = _new_session(conn, principal.id, now)
        tx.audit("auth.password_changed", "user", principal.id, client_id=principal.client_id,
                 after={"sessions_revoked": revoked, "session_id": sid})
        return new_token

    new_token = write(principal, "auth.password_changed", work)
    log.info("auth.password_changed", actor=actor_ref(principal.id))
    return new_token


def active_sessions(conn: Connection, user_id: int) -> int:
    """Number of live (non-revoked, unexpired) sessions — used by admin screens and tests."""
    s = m.auth_sessions
    return int(conn.execute(select(func.count()).select_from(s).where(
        s.c.user_id == user_id, s.c.revoked_at.is_(None), s.c.expires_at > utc_now())).scalar_one())


__all__ = [
    "LoginResult", "hash_password", "verify_password", "generate_temp_password", "normalize_username",
    "check_password_policy", "is_celebration_user", "load_principal", "login", "validate_session", "logout",
    "revoke_all_sessions", "reauthenticate", "change_password", "token_hash", "active_sessions",
]
