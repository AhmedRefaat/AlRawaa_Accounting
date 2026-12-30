"""
Account administration: staff users, client portal provisioning, password resets, activation,
employee permissions and portal publication flags (contract §5).

Rules enforced here (server side, never only in the UI)
-------------------------------------------------------
* Only admins manage accounts and permissions. Client provisioning is also open to employees whose
  grants allow it (:meth:`Principal.can_create_clients`).
* Resets, staff creation, (de)activation and permission changes require **re-authentication** of the
  admin (:func:`app.auth.reauthenticate`), checked before the transaction starts.
* Temporary passwords: >=128 bits from ``secrets``; only the Argon2id hash is stored; the plain value is
  returned ONCE to the caller (``tx.write(secret_result=True)`` so it is never stored as an idempotent
  result and a replay cannot reveal it). Audit payloads never contain it (and ``tx.scrub`` strips secret keys
  as a second line of defence). ``must_change_password`` is set and the temp password expires after
  ``TEMP_PASSWORD_HOURS``.
* Client record + portal user + audit are ONE transaction. File numbers are allocated under a transaction-
  scoped advisory lock so concurrent provisioning cannot pick the same "next" number.
* Reset / deactivation revoke every session of the target user. Permission changes revoke nothing: every
  rerun reloads the principal, so they apply on the next request.
* ``set_own_language`` is audited with the user as actor (rare, harmless, but still a change of account data).
"""

from __future__ import annotations

import re
from datetime import timedelta
from typing import Any, Iterable, Mapping

from sqlalchemy import delete, func, insert, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import Connection
from sqlalchemy.exc import IntegrityError

from app import auth, db
from app import models as m
from app.config import Settings, utc_now
from app.errors import DomainError, Forbidden, NotFound
from app.logging_config import actor_ref, get_logger
from app.permissions import Grant, Principal, describe_access, validate_grant
from app.tx import constraint_name, lock_row, write

log = get_logger("accounts")

USERNAME_RE = re.compile(r"^[a-z0-9._-]{3,40}$")
STAFF_ROLES = ("admin", "employee")
LANGS = ("ar", "en")
PORTAL_FLAGS = ("status", "agreed_fees", "fees_received", "fees_outstanding", "pass_through", "expenses",
                "execution", "receipts_list")
FILE_LOCK_KEY = 7_311_001          # pg_advisory_xact_lock key for file-number allocation
MIN_CLIENT_FILE = 1001
MAX_FILE = 999_999

USER_PUBLIC_COLUMNS = (m.users.c.id, m.users.c.username, m.users.c.full_name, m.users.c.role, m.users.c.client_id,
                       m.users.c.is_active, m.users.c.must_change_password, m.users.c.temp_password_expires_at,
                       m.users.c.password_changed_at, m.users.c.lang, m.users.c.client_scope,
                       m.users.c.last_login_at, m.users.c.deactivated_at, m.users.c.created_at)


# ============================================================================== helpers
def _require_admin(actor: Principal) -> None:
    if getattr(actor, "role", None) != "admin":
        raise Forbidden("err_admin_only")


def _clean(value: Any, max_len: int, code: str, *, required: bool = False) -> str:
    """Strip outer whitespace only (mixed Arabic/Latin text is preserved exactly) and bound the length."""
    s = "" if value is None else str(value).strip()
    if (required and not s) or len(s) > max_len:
        raise DomainError(code)
    return s


def _temp_credentials() -> tuple[str, str, Any]:
    """(plain temp password, Argon2 hash, expiry) — the plain value only ever lives in memory."""
    plain = auth.generate_temp_password()
    return plain, auth.hash_password(plain), utc_now() + timedelta(hours=Settings.temp_password_hours())


def _user_row(conn: Connection, user_id: int, *, for_update: bool = False) -> dict:
    row = lock_row(conn, m.users, user_id) if for_update else (
        db.rows(conn, select(m.users).where(m.users.c.id == user_id)) or [None])[0]
    if row is None:
        raise NotFound()
    return row


def _public_user(row: Mapping) -> dict:
    return {c.name: row[c.name] for c in USER_PUBLIC_COLUMNS}


def _company_id(conn: Connection) -> int | None:
    return conn.execute(select(m.clients.c.id).where(m.clients.c.kind == "company")).scalar()


# ============================================================================== staff users
def create_staff_user(admin: Principal, *, username: str, full_name: str, role: str, lang: str = "ar",
                      reauth_password: str) -> dict:
    """Create an admin/employee account with a one-time temporary password.

    Returns ``{"user_id", "username", "temp_password"}`` (the temp password is shown once, never stored).
    Employees start with ``named`` scope and no grants (default deny).
    """
    _require_admin(admin)
    name = auth.normalize_username(username)
    if not USERNAME_RE.match(name):
        raise DomainError("err_username")
    full = _clean(full_name, 160, "err_full_name", required=True)
    if role not in STAFF_ROLES:
        raise DomainError("err_role")
    if lang not in LANGS:
        raise DomainError("err_lang")
    auth.reauthenticate(admin, reauth_password)
    plain, hashed, expires = _temp_credentials()

    def work(tx):
        if tx.conn.execute(select(m.users.c.id).where(m.users.c.username == name)).first():
            raise DomainError("err_username_taken")
        uid = tx.conn.execute(insert(m.users).values(
            username=name, full_name=full, role=role, lang=lang, password_hash=hashed, must_change_password=True,
            temp_password_expires_at=expires, client_scope="named", created_by=admin.id).returning(m.users.c.id)
        ).scalar_one()
        tx.audit("user.created", "user", uid, after={"username": name, "role": role, "lang": lang})
        return {"user_id": uid, "username": name, "temp_password": plain}

    try:
        out = write(admin, "user.create", work, secret_result=True)
    except IntegrityError as exc:
        if "username" in constraint_name(exc):
            raise DomainError("err_username_taken") from None
        raise
    log.info("user.created", actor=actor_ref(admin.id), target=actor_ref(out["user_id"]), role=role)
    return out


# ============================================================================== client provisioning
def provision_client(actor: Principal, *, name: str, plot_number: str = "", mobile: str = "", location: str = "",
                     notes: str = "", file_number: int | None = None, idempotency_key: str | None = None) -> dict:
    """Create a client file AND its portal login atomically.

    Returns ``{"client_id", "file_number", "user_id", "username", "temp_password"}``. The username is the
    non-PII ``c<file_number>``. ``file_number=None`` allocates max(client file numbers)+1 (minimum 1001).
    """
    if not (actor.is_admin or actor.can_create_clients()):
        raise Forbidden()
    cname = _clean(name, 160, "err_client_name", required=True)
    plot = _clean(plot_number, 60, "err_plot")
    phone = _clean(mobile, 40, "err_phone")
    loc = _clean(location, 200, "err_plot")
    note = _clean(notes, 4000, "err_notes")
    if file_number is not None:
        if isinstance(file_number, bool) or not isinstance(file_number, int) or not 0 < file_number <= MAX_FILE:
            raise DomainError("err_file_number")
    plain, hashed, expires = _temp_credentials()

    def work(tx):
        conn = tx.conn
        conn.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": FILE_LOCK_KEY})
        c = m.clients
        if file_number is None:
            top = conn.execute(select(func.max(c.c.file_number)).where(c.c.kind == "client")).scalar()
            number = max(MIN_CLIENT_FILE, (top or 0) + 1)
            company_no = conn.execute(select(c.c.file_number).where(c.c.kind == "company")).scalar()
            while number == company_no or conn.execute(select(c.c.id).where(c.c.file_number == number)).first():
                number += 1
            if number > MAX_FILE:
                raise DomainError("err_file_number")
        else:
            number = file_number
            if conn.execute(select(c.c.id).where(c.c.file_number == number)).first():
                raise DomainError("err_file_taken")
        client_id = conn.execute(insert(c).values(
            file_number=number, kind="client", name=cname, plot_number=plot, mobile=phone, location=loc,
            notes=note, created_by=actor.id)).inserted_primary_key[0]
        username = f"c{number}"
        # No pre-check: if the username already exists the INSERT fails and the client row rolls back too.
        user_id = conn.execute(insert(m.users).values(
            username=username, full_name=cname, role="client", client_id=client_id, lang="ar",
            password_hash=hashed, must_change_password=True, temp_password_expires_at=expires,
            client_scope="named", created_by=actor.id)).inserted_primary_key[0]
        tx.audit("client.created", "client", client_id, client_id=client_id,
                 after={"file_number": number, "name": cname, "plot_number": plot, "mobile": phone,
                        "location": loc, "notes": note})
        tx.audit("user.created", "user", user_id, client_id=client_id,
                 after={"username": username, "role": "client"})
        return {"client_id": client_id, "file_number": number, "user_id": user_id, "username": username,
                "temp_password": plain}

    try:
        out = write(actor, "client.provision", work, idempotency_key=idempotency_key, secret_result=True)
    except IntegrityError as exc:
        cname_ = constraint_name(exc)
        if "file_number" in cname_:
            raise DomainError("err_file_taken") from None
        if "username" in cname_:
            raise DomainError("err_username_taken") from None
        raise
    log.info("client.provisioned", actor=actor_ref(actor.id), client=out["client_id"], file=out["file_number"])
    return out


# ============================================================================== reset / activation / profile
def reset_password(admin: Principal, user_id: int, reauth_password: str) -> dict:
    """Issue a fresh temporary password (forced change, all sessions revoked). Returns ``{username, temp_password}``."""
    _require_admin(admin)
    auth.reauthenticate(admin, reauth_password)
    plain, hashed, expires = _temp_credentials()

    def work(tx):
        row = _user_row(tx.conn, user_id, for_update=True)
        tx.conn.execute(update(m.users).where(m.users.c.id == user_id).values(
            password_hash=hashed, must_change_password=True, temp_password_expires_at=expires,
            updated_at=utc_now()))
        revoked = auth.revoke_all_sessions(tx.conn, user_id, "password_reset")
        tx.audit("user.password_reset", "user", user_id, client_id=row["client_id"],
                 after={"must_change_password": True, "sessions_revoked": revoked})
        return {"username": row["username"], "temp_password": plain}

    out = write(admin, "user.reset_password", work, secret_result=True)
    log.info("user.password_reset", actor=actor_ref(admin.id), target=actor_ref(user_id))
    return out


def set_user_active(admin: Principal, user_id: int, active: bool, reauth_password: str) -> None:
    """Enable/disable any account. Disabling revokes its sessions; never yourself nor the last active admin."""
    _require_admin(admin)
    active = bool(active)
    if not active and user_id == admin.id:
        raise DomainError("err_self_deactivate")
    auth.reauthenticate(admin, reauth_password)

    def work(tx):
        conn = tx.conn
        if not active:
            # Lock all active admins so two concurrent deactivations cannot both pass the check.
            admins = conn.execute(select(m.users.c.id).where(m.users.c.role == "admin", m.users.c.is_active)
                                  .order_by(m.users.c.id).with_for_update()).scalars().all()
        row = _user_row(conn, user_id, for_update=True)
        if row["is_active"] == active:
            tx.audit("user.activation_unchanged", "user", user_id, client_id=row["client_id"],
                     after={"is_active": active})
            return
        if not active and row["role"] == "admin" and [a for a in admins if a != user_id] == []:
            raise DomainError("err_last_admin")
        now = utc_now()
        conn.execute(update(m.users).where(m.users.c.id == user_id).values(
            is_active=active, deactivated_at=None if active else now, updated_at=now))
        revoked = 0 if active else auth.revoke_all_sessions(conn, user_id, "deactivated")
        tx.audit("user.activated" if active else "user.deactivated", "user", user_id, client_id=row["client_id"],
                 before={"is_active": row["is_active"]}, after={"is_active": active, "sessions_revoked": revoked})

    write(admin, "user.set_active", work)
    log.info("user.set_active", actor=actor_ref(admin.id), target=actor_ref(user_id), active=active)


def set_client_login_active(admin: Principal, client_id: int, active: bool, reauth_password: str) -> None:
    """Enable/disable the portal login of a client (same rules as :func:`set_user_active`)."""
    _require_admin(admin)
    uid = db.read(lambda c: c.execute(select(m.users.c.id).where(m.users.c.client_id == client_id,
                                                                  m.users.c.role == "client")).scalar(),
                  label="accounts.client_login")
    if uid is None:
        raise NotFound()
    set_user_active(admin, uid, active, reauth_password)


def update_user_profile(admin: Principal, user_id: int, full_name: str | None = None, lang: str | None = None) -> None:
    """Admin edits a user's display name and/or language."""
    _require_admin(admin)
    values: dict[str, Any] = {}
    if full_name is not None:
        values["full_name"] = _clean(full_name, 160, "err_full_name", required=True)
    if lang is not None:
        if lang not in LANGS:
            raise DomainError("err_lang")
        values["lang"] = lang
    if not values:
        return

    def work(tx):
        row = _user_row(tx.conn, user_id, for_update=True)
        tx.conn.execute(update(m.users).where(m.users.c.id == user_id).values(**values, updated_at=utc_now()))
        tx.audit("user.profile_updated", "user", user_id, client_id=row["client_id"],
                 before={k: row[k] for k in values}, after=values)

    write(admin, "user.update_profile", work)
    log.info("user.profile_updated", actor=actor_ref(admin.id), target=actor_ref(user_id), fields=",".join(values))


def set_own_language(principal: Principal, lang: str) -> None:
    """Persist the signed-in user's UI language (any role)."""
    if lang not in LANGS:
        raise DomainError("err_lang")

    def work(tx):
        tx.conn.execute(update(m.users).where(m.users.c.id == principal.id).values(lang=lang, updated_at=utc_now()))
        tx.audit("user.language_set", "user", principal.id, client_id=principal.client_id, after={"lang": lang})

    write(principal, "user.set_language", work)
    log.info("user.language_set", actor=actor_ref(principal.id), lang=lang)


# ============================================================================== listing
def list_users(admin: Principal, role: str | None = None) -> list[dict]:
    """All accounts (never hashes), with the client file number for portal accounts."""
    _require_admin(admin)
    stmt = (select(*USER_PUBLIC_COLUMNS, m.clients.c.file_number)
            .select_from(m.users.outerjoin(m.clients, m.clients.c.id == m.users.c.client_id))
            .order_by(m.users.c.role, m.users.c.username))
    if role is not None:
        stmt = stmt.where(m.users.c.role == role)
    return db.read(lambda c: db.rows(c, stmt), label="accounts.list_users")


def get_user(admin: Principal, user_id: int) -> dict:
    _require_admin(admin)
    rows = db.read(lambda c: db.rows(c, select(*USER_PUBLIC_COLUMNS).where(m.users.c.id == user_id)),
                   label="accounts.get_user")
    if not rows:
        raise NotFound()
    return rows[0]


def client_login_for(admin: Principal, client_id: int) -> dict | None:
    """Portal login summary of a client: username, active, must_change, temp expiry, last login."""
    _require_admin(admin)
    u = m.users
    rows = db.read(lambda c: db.rows(c, select(u.c.id.label("user_id"), u.c.username, u.c.is_active.label("active"),
                                               u.c.must_change_password.label("must_change"),
                                               u.c.temp_password_expires_at, u.c.last_login_at)
                                     .where(u.c.client_id == client_id, u.c.role == "client")),
                   label="accounts.client_login")
    return rows[0] if rows else None


# ============================================================================== employee permissions
def _grant_dict(g: Grant) -> dict:
    return {"actions": list(g.actions()), "record_scope": g.record_scope}


def _access_snapshot(scope: str, client_ids: Iterable[int], defaults: Mapping[str, Grant],
                     overrides: Mapping[tuple[int, str], Grant]) -> dict:
    """Plain-JSON form of an access configuration (for audit before/after)."""
    return {"scope": scope, "client_ids": sorted(client_ids),
            "defaults": {k: _grant_dict(v) for k, v in sorted(defaults.items())},
            "overrides": [{"client_id": cid, "module": mod, **_grant_dict(g)}
                          for (cid, mod), g in sorted(overrides.items())]}


def _employee(conn: Connection, user_id: int, *, for_update: bool = False) -> dict:
    row = _user_row(conn, user_id, for_update=for_update)
    if row["role"] != "employee":
        raise DomainError("err_role")
    return row


def _validate_access(conn: Connection, client_scope: str, client_ids: Iterable[int],
                     defaults: Mapping[str, Grant], overrides: Mapping[tuple[int, str], Grant]):
    """Normalize and validate an access configuration; raises DomainError on any invalid part."""
    if client_scope not in ("all", "named"):
        raise DomainError("err_scope")
    ids = sorted({int(c) for c in (client_ids or [])}) if client_scope == "named" else []
    clean_defaults: dict[str, Grant] = {}
    for module, grant in (defaults or {}).items():
        if not isinstance(grant, Grant):
            raise DomainError("err_grant", module=str(module))
        try:
            validate_grant(module, grant)
        except ValueError:
            raise DomainError("err_grant", module=str(module)) from None
        if grant.actions():
            clean_defaults[module] = grant
    clean_overrides: dict[tuple[int, str], Grant] = {}
    for key, grant in (overrides or {}).items():
        cid, module = int(key[0]), key[1]
        if module == "overhead" or not isinstance(grant, Grant):
            raise DomainError("err_grant", module=str(module))
        try:
            validate_grant(module, grant)
        except ValueError:
            raise DomainError("err_grant", module=str(module)) from None
        if client_scope == "named" and cid not in ids:
            raise DomainError("err_override_scope")
        clean_overrides[(cid, module)] = grant   # an all-false override is a meaningful explicit deny
    referenced = set(ids) | {cid for cid, _ in clean_overrides}
    if referenced:
        kinds = dict(conn.execute(select(m.clients.c.id, m.clients.c.kind)
                                  .where(m.clients.c.id.in_(referenced))).all())
        if set(kinds) != referenced:
            raise NotFound()
        if any(k != "client" for k in kinds.values()):
            raise DomainError("err_company_scope")
    return ids, clean_defaults, clean_overrides


def _read_access(conn: Connection, user_id: int, scope: str) -> dict:
    p = auth.load_principal(conn, user_id)
    return {"scope": scope, "client_ids": sorted(p.scoped_clients), "defaults": dict(p.defaults),
            "overrides": dict(p.overrides)}


def get_employee_access(admin: Principal, user_id: int) -> dict:
    """``{"scope", "client_ids", "defaults": {module: Grant}, "overrides": {(client_id, module): Grant}}``."""
    _require_admin(admin)

    def work(conn):
        row = _employee(conn, user_id)
        return _read_access(conn, user_id, row["client_scope"])

    return db.read(work, label="accounts.get_access")


def set_employee_access(admin: Principal, user_id: int, *, client_scope: str, client_ids: list[int],
                        defaults: dict[str, Grant], overrides: dict[tuple[int, str], Grant],
                        reauth_password: str) -> None:
    """Replace an employee's scope and grants atomically (audited before/after; effective on next rerun)."""
    _require_admin(admin)
    auth.reauthenticate(admin, reauth_password)

    def work(tx):
        conn = tx.conn
        row = _employee(conn, user_id, for_update=True)
        ids, dflt, ovr = _validate_access(conn, client_scope, client_ids, defaults, overrides)
        before = _read_access(conn, user_id, row["client_scope"])
        conn.execute(delete(m.employee_grants).where(m.employee_grants.c.user_id == user_id))
        conn.execute(delete(m.employee_client_scope).where(m.employee_client_scope.c.user_id == user_id))
        conn.execute(update(m.users).where(m.users.c.id == user_id)
                     .values(client_scope=client_scope, updated_at=utc_now()))
        if ids:
            conn.execute(insert(m.employee_client_scope), [{"user_id": user_id, "client_id": c} for c in ids])
        grant_rows = [_grant_row(user_id, None, mod, g) for mod, g in dflt.items()]
        grant_rows += [_grant_row(user_id, cid, mod, g) for (cid, mod), g in ovr.items()]
        if grant_rows:
            conn.execute(insert(m.employee_grants), grant_rows)
        tx.audit("user.access_changed", "user", user_id,
                 before=_access_snapshot(before["scope"], before["client_ids"], before["defaults"],
                                         before["overrides"]),
                 after=_access_snapshot(client_scope, ids, dflt, ovr))

    write(admin, "user.set_access", work)
    log.info("user.access_changed", actor=actor_ref(admin.id), target=actor_ref(user_id), scope=client_scope,
             clients=len(client_ids or []), modules=len(defaults or {}), overrides=len(overrides or {}))


def _grant_row(user_id: int, client_id: int | None, module: str, g: Grant) -> dict:
    return {"user_id": user_id, "client_id": client_id, "module": module, "can_read": g.read,
            "can_create": g.create, "can_edit": g.edit, "can_correct": g.correct, "can_export": g.export,
            "record_scope": g.record_scope}


def preview_access(admin: Principal, user_id: int, *, draft: Mapping[str, Any] | None = None) -> dict:
    """Effective access exactly as enforcement sees it (:func:`permissions.describe_access`).

    ``draft`` (optional) = unsaved editor state with the same keys as :func:`set_employee_access`
    (``client_scope``, ``client_ids``, ``defaults``, ``overrides``); it is validated the same way and
    evaluated through the very same :class:`Principal` logic.
    """
    _require_admin(admin)

    def work(conn):
        row = _employee(conn, user_id)
        p = auth.load_principal(conn, user_id)
        if draft is not None:
            scope = draft.get("client_scope", row["client_scope"])
            ids, dflt, ovr = _validate_access(conn, scope, draft.get("client_ids", []), draft.get("defaults", {}),
                                              draft.get("overrides", {}))
            p = Principal(id=p.id, username=p.username, full_name=p.full_name, role="employee", lang=p.lang,
                          client_scope=scope, scoped_clients=frozenset(ids), defaults=dflt, overrides=ovr,
                          company_client_id=p.company_client_id)
        all_clients = conn.execute(select(m.clients.c.id).where(m.clients.c.kind == "client")
                                   .order_by(m.clients.c.file_number)).scalars().all()
        return describe_access(p, all_clients)

    return db.read(work, label="accounts.preview_access")


# ============================================================================== portal publication
def _validate_flags(flags: Mapping[str, Any]) -> dict[str, bool]:
    if not isinstance(flags, Mapping):
        raise DomainError("err_portal_flags")
    out = {}
    for k, v in flags.items():
        if k not in PORTAL_FLAGS or not isinstance(v, bool):
            raise DomainError("err_portal_flags")
        out[k] = v
    return out


def _defaults(conn: Connection) -> dict[str, bool]:
    raw = conn.execute(select(m.app_settings.c.value).where(m.app_settings.c.key == "portal_defaults")).scalar()
    base = {k: False for k in PORTAL_FLAGS}
    base.update({k: bool(v) for k, v in (raw or {}).items() if k in PORTAL_FLAGS})
    return base


def get_portal_defaults() -> dict[str, bool]:
    """Company-wide default publication flags (non-sensitive; every flag key present)."""
    return db.read(_defaults, label="accounts.portal_defaults")


def set_portal_defaults(admin: Principal, flags: dict[str, bool]) -> dict[str, bool]:
    """Update (merge) the default publication flags. Returns the new full set."""
    _require_admin(admin)
    clean = _validate_flags(flags)

    def work(tx):
        before = _defaults(tx.conn)
        after = {**before, **clean}
        tx.conn.execute(pg_insert(m.app_settings).values(key="portal_defaults", value=after, updated_by=admin.id)
                        .on_conflict_do_update(index_elements=[m.app_settings.c.key],
                                               set_={"value": after, "updated_by": admin.id, "updated_at": utc_now()}))
        tx.audit("portal.defaults_changed", "app_settings", "portal_defaults", before=before, after=after)
        return after

    out = write(admin, "portal.set_defaults", work)
    log.info("portal.defaults_changed", actor=actor_ref(admin.id))
    return out


def _client_kind(conn: Connection, client_id: int) -> str | None:
    return conn.execute(select(m.clients.c.kind).where(m.clients.c.id == client_id)).scalar()


def _can_view_client(actor: Principal, client_id: int) -> bool:
    if actor.is_admin:
        return True
    if actor.is_client:
        return actor.client_id == client_id
    return actor.in_scope(client_id)


def get_client_visibility(actor: Principal, client_id: int) -> dict[str, bool]:
    """Effective publication flags for one client (defaults overlaid by the client's own row)."""
    if not _can_view_client(actor, client_id):
        raise NotFound()

    def work(conn):
        if _client_kind(conn, client_id) != "client":
            raise NotFound()
        flags = _defaults(conn)
        own = conn.execute(select(m.client_visibility.c.flags)
                           .where(m.client_visibility.c.client_id == client_id)).scalar()
        flags.update({k: bool(v) for k, v in (own or {}).items() if k in PORTAL_FLAGS})
        return flags

    return db.read(work, label="accounts.client_visibility")


def get_client_visibility_override(admin: Principal, client_id: int) -> dict[str, bool] | None:
    """The client's own flags (``None`` = inherits every default) — for the admin publication editor."""
    _require_admin(admin)
    return db.read(lambda c: c.execute(select(m.client_visibility.c.flags)
                                       .where(m.client_visibility.c.client_id == client_id)).scalar(),
                   label="accounts.client_visibility_override")


def set_client_visibility(admin: Principal, client_id: int, flags: dict[str, bool] | None) -> None:
    """Set per-client publication flags (stored keys override defaults); ``None`` = inherit defaults."""
    _require_admin(admin)
    clean = None if flags is None else _validate_flags(flags)
    cv = m.client_visibility

    def work(tx):
        conn = tx.conn
        if _client_kind(conn, client_id) != "client":
            raise NotFound()
        before = conn.execute(select(cv.c.flags).where(cv.c.client_id == client_id)).scalar()
        if clean is None:
            conn.execute(delete(cv).where(cv.c.client_id == client_id))
        else:
            conn.execute(pg_insert(cv).values(client_id=client_id, flags=clean, updated_by=admin.id)
                         .on_conflict_do_update(index_elements=[cv.c.client_id],
                                                set_={"flags": clean, "updated_by": admin.id,
                                                      "updated_at": utc_now()}))
        tx.audit("portal.visibility_changed", "client", client_id, client_id=client_id,
                 before={"flags": before}, after={"flags": clean})

    write(admin, "portal.set_visibility", work)
    log.info("portal.visibility_changed", actor=actor_ref(admin.id), client=client_id, inherit=clean is None)


__all__ = [
    "create_staff_user", "provision_client", "reset_password", "set_user_active", "set_client_login_active",
    "update_user_profile", "set_own_language", "list_users", "get_user", "client_login_for",
    "get_employee_access", "set_employee_access", "preview_access", "get_portal_defaults", "set_portal_defaults",
    "get_client_visibility", "get_client_visibility_override", "set_client_visibility", "PORTAL_FLAGS",
]
