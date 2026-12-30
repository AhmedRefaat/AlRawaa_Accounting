"""
Projects and staff comments (client file → projects → service accounts; comments on the client/project).

Why this module looks the way it does
-------------------------------------
* **Projects never touch money.** A project only groups some of a client's service accounts and carries a
  progress ``status`` (planned … cancelled) that the client sees in the portal. Every balance is still computed
  per service, so moving a service between projects cannot change a figure.
* **Kinds.** ``single`` = a project for one service (at most one non-archived service); ``full`` = a complete
  project with all or part of the service types. "One open service per type" now holds per client AND project
  (database index), so e.g. two plots can each have a design account.
* **Admin only** for creating/renaming projects, changing their status and moving services in or out
  (owner decision). Reading needs ``clients.read`` on the client — projects are part of the client file.
* **Comments** are staff-only reminders ("last status / note"), never published. Reading needs
  ``comments.read``, adding needs ``comments.create`` on that client. Authors may edit their own comment while
  they still hold ``comments.create``; authors and admins may hide one (never deleted). Every version — the
  original text, each edit and each hide — is kept in the append-only, hash-chained audit log, and changes by
  employees appear in the admin's *Review changes* queue (see :mod:`app.tx`).
* Same patterns as :mod:`app.ledger`: authorize before reading, hide out-of-scope objects as :class:`NotFound`,
  one write path (:func:`app.tx.write`) with an audit event per change, structured logs without free text.
"""

from __future__ import annotations

from typing import Any, Iterable

from sqlalchemy import and_, func, insert, select, update
from sqlalchemy.engine import Connection
from sqlalchemy.exc import IntegrityError

from app import db
from app import models as m
from app.config import utc_now
from app.errors import DomainError, NotFound, allow, require
from app.logging_config import actor_ref, get_logger
from app.money import normalize_digits
from app.permissions import Principal
from app.tx import Tx, constraint_name, lock_row, write

log = get_logger("projects")

C, S, ST, PJ, CM, U = m.clients, m.services, m.service_types, m.projects, m.client_comments, m.users
PROJECT_KINDS = m.PROJECT_KINDS
PROJECT_STATUSES = m.PROJECT_STATUSES
NAME_MAX = 160
CODE_MAX = 40
COMMENT_MAX = 4000
COMMENTS_PAGE = 200


# =====================================================================================  helpers
def _id(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise NotFound()
    return value


def _opt_id(value: Any) -> int | None:
    return None if value is None else _id(value)


def _name(value: Any) -> str:
    require(isinstance(value, str), "err_project_name")
    value = value.strip()
    require(0 < len(value) <= NAME_MAX, "err_project_name")
    return value


def clean_code(value: Any) -> str:
    """Project code as typed: trimmed, Arabic digits → 0-9, no spaces, 1..40 chars, else ``err_project_code``."""
    require(isinstance(value, str), "err_project_code")
    value = normalize_digits(value).strip()
    require(0 < len(value) <= CODE_MAX and not any(ch.isspace() for ch in value), "err_project_code")
    return value


def _code_taken(conn: Connection, code: str, exclude: int | None = None) -> bool:
    stmt = select(PJ.c.id).where(func.lower(PJ.c.code) == code.lower())
    if exclude is not None:
        stmt = stmt.where(PJ.c.id != exclude)
    return conn.execute(stmt.limit(1)).first() is not None


def _auto_code(conn: Connection, client: dict) -> str:
    """Next free ``<file number>-<n>`` for the (locked) client; skips codes an admin already used elsewhere."""
    n = conn.execute(select(func.count()).select_from(PJ).where(PJ.c.client_id == client["id"])).scalar_one() + 1
    while _code_taken(conn, f"{client['file_number']}-{n}"):
        n += 1
    return f"{client['file_number']}-{n}"


def _body(value: Any) -> str:
    """Comment text: outer whitespace stripped only (mixed Arabic/Latin kept as typed), 1..4000 chars."""
    require(isinstance(value, str), "err_comment_body")
    value = value.strip()
    require(0 < len(value) <= COMMENT_MAX, "err_comment_body")
    return value


def _client(conn: Connection, p: Principal, client_id: Any, *, lock: bool = False) -> dict:
    """A real client file (never the company account) inside ``p``'s scope, else :class:`NotFound`."""
    client_id = _id(client_id)
    row = lock_row(conn, C, client_id) if lock else \
        (db.rows(conn, select(C).where(C.c.id == client_id)) or [None])[0]
    if row is None or row["kind"] != "client" or not p.in_scope(row["id"]):
        raise NotFound()
    return row


def _project(conn: Connection, p: Principal, project_id: Any, *, lock: bool = False) -> dict:
    project_id = _id(project_id)
    row = lock_row(conn, PJ, project_id) if lock else \
        (db.rows(conn, select(PJ).where(PJ.c.id == project_id)) or [None])[0]
    if row is None or not p.in_scope(row["client_id"]):
        raise NotFound()
    return row


def _audit_project(row: dict) -> dict:
    return {k: row[k] for k in ("name", "kind", "status")}


def _open_services(conn: Connection, project_id: int, *, exclude: int | None = None) -> list[dict]:
    stmt = select(S.c.id, S.c.service_type_code).where(S.c.project_id == project_id, S.c.status != "archived")
    if exclude is not None:
        stmt = stmt.where(S.c.id != exclude)
    return db.rows(conn, stmt)


def check_capacity(conn: Connection, project: dict, service: dict) -> None:
    """Raise if ``service`` cannot join ``project``: other client, or a single-service project that is full.

    Used by :func:`assign_service`, :func:`create_project` and :func:`app.ledger.open_service`.
    """
    require(project["client_id"] == service["client_id"], "err_project_client")
    if project["kind"] == "single" and service.get("status", "active") != "archived":
        require(not _open_services(conn, project["id"], exclude=service.get("id")), "err_project_single_full")


def _type_clash(conn: Connection, service: dict, project_id: int | None) -> None:
    """Same rule as the unique index: one non-archived service per client, project and type."""
    if service["status"] == "archived":
        return
    clash = conn.execute(select(S.c.id).where(
        S.c.client_id == service["client_id"], S.c.service_type_code == service["service_type_code"],
        S.c.status != "archived", S.c.id != service["id"],
        func.coalesce(S.c.project_id, 0) == (project_id or 0))).first()
    require(clash is None, "err_service_exists")


def _move(tx: Tx, service: dict, project_id: int | None) -> None:
    """Point one locked service at ``project_id`` (validated by the caller) and audit it."""
    if service["project_id"] == project_id:
        return
    _type_clash(tx.conn, service, project_id)
    tx.conn.execute(update(S).where(S.c.id == service["id"]).values(project_id=project_id))
    tx.audit("service.project_changed", "service", service["id"], client_id=service["client_id"],
             before={"project_id": service["project_id"]}, after={"project_id": project_id})


def _locked_client_service(conn: Connection, p: Principal, service_id: Any) -> dict:
    service_id = _id(service_id)
    row = (db.rows(conn, select(S).where(S.c.id == service_id).with_for_update()) or [None])[0]
    if row is None or row["service_type_code"] == "company" or not p.in_scope(row["client_id"]):
        raise NotFound()
    return row


def _integrity(exc: IntegrityError) -> DomainError:
    """Map lost races on uniqueness indexes to the friendly errors; re-raise anything else."""
    name = constraint_name(exc)
    if "one_open_per_type" in name:
        return DomainError("err_service_exists")
    if "uq_projects_code" in name:
        return DomainError("err_project_code_taken")
    raise exc


# =====================================================================================  projects — writes
def create_project(p: Principal, client_id: int, name: str, kind: str = "full", status: str = "planned",
                   service_ids: Iterable[int] = (), *, code: str | None = None,
                   idempotency_key: str | None = None) -> dict:
    """Create a project on a client (admin) and optionally move existing services of that client into it.

    ``code`` blank/None → automatic ``<file number>-<n>``; a typed code must be unique (``err_project_code_taken``).
    Returns ``{"project_id", "code"}``. A ``single`` project accepts at most one non-archived service; two services
    of one type cannot share a project.
    """
    allow(p.is_admin)
    name = _name(name)
    typed = clean_code(code) if (code or "").strip() else None
    require(kind in PROJECT_KINDS, "err_project_kind")
    require(status in PROJECT_STATUSES, "err_project_status")
    ids = list(dict.fromkeys(_id(i) for i in service_ids))

    def work(tx: Tx) -> dict:
        c = tx.conn
        client = _client(c, p, client_id, lock=True)       # serializes service moves for this client
        require(client["is_active"], "err_client_inactive")
        if typed is not None:
            require(not _code_taken(c, typed), "err_project_code_taken")
        pcode = typed or _auto_code(c, client)
        now = utc_now()
        pid = c.execute(insert(PJ).values(client_id=client["id"], name=name, code=pcode, kind=kind, status=status,
                                          status_updated_at=now, created_by=p.id).returning(PJ.c.id)).scalar_one()
        project = {"id": pid, "client_id": client["id"], "kind": kind}
        tx.audit("project.created", "project", pid, client_id=client["id"],
                 after={"name": name, "code": pcode, "kind": kind, "status": status, "service_ids": ids})
        for sid in ids:
            svc = _locked_client_service(c, p, sid)
            check_capacity(c, project, svc)
            _move(tx, svc, pid)
        log.info("project.created", project=pid, client=client["id"], kind=kind, services=len(ids),
                 actor=actor_ref(p.id))
        return {"project_id": pid, "code": pcode}

    try:
        return write(p, "project.create", work, idempotency_key=idempotency_key)
    except IntegrityError as exc:
        raise _integrity(exc) from None


def update_project(p: Principal, project_id: int, *, name: str | None = None, kind: str | None = None,
                   code: str | None = None) -> dict:
    """Rename a project, change its code and/or its kind (admin). Switching to ``single`` needs ≤ 1 open service.

    A new code must be unique (case-insensitive) → ``err_project_code_taken``. Returns the changed fields.
    """
    allow(p.is_admin)
    changes: dict[str, Any] = {}
    if name is not None:
        changes["name"] = _name(name)
    if kind is not None:
        require(kind in PROJECT_KINDS, "err_project_kind")
        changes["kind"] = kind
    if code is not None:
        changes["code"] = clean_code(code)
    require(bool(changes), "err_nothing_to_change")

    def work(tx: Tx) -> dict:
        row = _project(tx.conn, p, project_id, lock=True)
        diff = {k: v for k, v in changes.items() if row[k] != v}
        if diff.get("kind") == "single":
            require(len(_open_services(tx.conn, row["id"])) <= 1, "err_project_single_full")
        if "code" in diff:
            require(not _code_taken(tx.conn, diff["code"], exclude=row["id"]), "err_project_code_taken")
        if diff:
            tx.conn.execute(update(PJ).where(PJ.c.id == row["id"]).values(**diff, updated_at=utc_now()))
        tx.audit("project.updated", "project", row["id"], client_id=row["client_id"],
                 before={k: row[k] for k in diff}, after=diff)
        log.info("project.updated", project=row["id"], fields=",".join(sorted(diff)) or "-", actor=actor_ref(p.id))
        return diff

    try:
        return write(p, "project.update", work)
    except IntegrityError as exc:
        raise _integrity(exc) from None


def set_project_status(p: Principal, project_id: int, status: str) -> dict:
    """Change the published project status (admin). Returns ``{"project_id", "status", "status_updated_at"}``."""
    allow(p.is_admin)
    require(status in PROJECT_STATUSES, "err_project_status")

    def work(tx: Tx) -> dict:
        row = _project(tx.conn, p, project_id, lock=True)
        now = utc_now()
        if row["status"] != status:
            tx.conn.execute(update(PJ).where(PJ.c.id == row["id"]).values(status=status, status_updated_at=now,
                                                                           updated_at=now))
        tx.audit("project.status_changed", "project", row["id"], client_id=row["client_id"],
                 before={"status": row["status"]}, after={"status": status})
        log.info("project.status_changed", project=row["id"], status=status, actor=actor_ref(p.id))
        return {"project_id": row["id"], "status": status, "status_updated_at": now.isoformat()}

    return write(p, "project.set_status", work)


def assign_service(p: Principal, service_id: int, project_id: int | None) -> dict:
    """Move a client service into a project of the same client, or out of any project (``None``) — admin.

    Returns ``{"service_id", "project_id"}``. Balances are unaffected (they are per service).
    """
    allow(p.is_admin)
    target = _opt_id(project_id)

    def work(tx: Tx) -> dict:
        c = tx.conn
        probe = _locked_client_service(c, p, service_id)
        _client(c, p, probe["client_id"], lock=True)
        if target is not None:
            check_capacity(c, _project(c, p, target, lock=True), probe)
        if probe["project_id"] == target:
            tx.audit("service.project_noop", "service", probe["id"], client_id=probe["client_id"])
        _move(tx, probe, target)
        log.info("service.project_changed", service=probe["id"], project=target or 0, actor=actor_ref(p.id))
        return {"service_id": probe["id"], "project_id": target}

    try:
        return write(p, "service.assign_project", work)
    except IntegrityError as exc:
        raise _integrity(exc) from None


# =====================================================================================  projects — reads
def projects_for_client(conn: Connection, client_id: int) -> list[dict]:
    """All projects of one client (no authorization — callers must have checked it), oldest first."""
    return db.rows(conn, select(PJ.c.id, PJ.c.name, PJ.c.code, PJ.c.kind, PJ.c.status, PJ.c.status_updated_at,
                                PJ.c.created_at)
                   .where(PJ.c.client_id == client_id).order_by(PJ.c.created_at, PJ.c.id))


def list_projects(p: Principal, client_id: int) -> list[dict]:
    """Projects of a visible client (``clients.read``) with the ids of their services."""
    allow(p.is_staff and p.allows("clients", "read"))

    def work(conn: Connection) -> list[dict]:
        client = _client(conn, p, client_id)
        allow(p.allows("clients", "read", client["id"]))
        projects = projects_for_client(conn, client["id"])
        links = db.rows(conn, select(S.c.id, S.c.project_id).where(S.c.client_id == client["id"],
                                                                    S.c.project_id.isnot(None)))
        for pr in projects:
            pr["service_ids"] = [ln["id"] for ln in links if ln["project_id"] == pr["id"]]
        return projects

    return db.read(work, label="projects.list")


# =====================================================================================  comments — writes
def add_comment(p: Principal, client_id: int, body: str, project_id: int | None = None, *,
                idempotency_key: str | None = None) -> dict:
    """Add a staff comment on a client, optionally about one of its projects (``comments.create``).

    Returns ``{"comment_id"}``.
    """
    body = _body(body)
    target = _opt_id(project_id)
    allow(p.is_staff and p.allows("comments", "create"))

    def work(tx: Tx) -> dict:
        c = tx.conn
        client = _client(c, p, client_id)
        allow(p.allows("comments", "create", client["id"]))
        if target is not None:
            require(_project(c, p, target)["client_id"] == client["id"], "err_project_client")
        cid = c.execute(insert(CM).values(client_id=client["id"], project_id=target, body=body, author_id=p.id)
                        .returning(CM.c.id)).scalar_one()
        tx.audit("comment.added", "comment", cid, client_id=client["id"],
                 after={"body": body, "project_id": target})
        log.info("comment.added", comment=cid, client=client["id"], project=target or 0, chars=len(body),
                 actor=actor_ref(p.id))
        return {"comment_id": cid}

    return write(p, "comment.add", work, idempotency_key=idempotency_key)


def _own_comment(conn: Connection, p: Principal, comment_id: Any) -> dict:
    comment_id = _id(comment_id)
    row = lock_row(conn, CM, comment_id)
    if row is None or not p.in_scope(row["client_id"]) or not p.allows("comments", "read", row["client_id"]):
        raise NotFound()
    return row


def edit_comment(p: Principal, comment_id: int, body: str) -> dict:
    """Change the text of one's own visible comment (still needs ``comments.create`` on that client).

    The previous text stays in the audit log. Returns ``{"comment_id", "edited_at"}``.
    """
    body = _body(body)
    allow(p.is_staff and p.allows("comments", "create"))

    def work(tx: Tx) -> dict:
        row = _own_comment(tx.conn, p, comment_id)
        allow(row["author_id"] == p.id and p.allows("comments", "create", row["client_id"]))
        require(not row["is_hidden"], "err_comment_hidden")
        now = utc_now()
        if row["body"] != body:
            tx.conn.execute(update(CM).where(CM.c.id == row["id"]).values(body=body, edited_at=now))
        tx.audit("comment.edited", "comment", row["id"], client_id=row["client_id"],
                 before={"body": row["body"]}, after={"body": body})
        log.info("comment.edited", comment=row["id"], chars=len(body), actor=actor_ref(p.id))
        return {"comment_id": row["id"], "edited_at": now.isoformat()}

    return write(p, "comment.edit", work)


def hide_comment(p: Principal, comment_id: int, reason: str = "") -> dict:
    """Hide a comment from the timeline (author or admin). Nothing is deleted; the audit keeps the text.

    Returns ``{"comment_id"}``.
    """
    reason = (reason or "").strip()[:2000]
    allow(p.is_staff and p.allows("comments", "read"))

    def work(tx: Tx) -> dict:
        row = _own_comment(tx.conn, p, comment_id)
        allow(p.is_admin or (row["author_id"] == p.id and p.allows("comments", "create", row["client_id"])))
        if not row["is_hidden"]:
            tx.conn.execute(update(CM).where(CM.c.id == row["id"]).values(is_hidden=True, hidden_by=p.id,
                                                                           hidden_at=utc_now()))
        tx.audit("comment.hidden", "comment", row["id"], client_id=row["client_id"],
                 before={"body": row["body"], "is_hidden": row["is_hidden"]}, after={"is_hidden": True},
                 reason=reason)
        log.info("comment.hidden", comment=row["id"], actor=actor_ref(p.id))
        return {"comment_id": row["id"]}

    return write(p, "comment.hide", work)


# =====================================================================================  comments — reads
def _comment_stmt():
    author = U.alias("author")
    return (select(CM.c.id, CM.c.client_id, CM.c.project_id, CM.c.body, CM.c.author_id, CM.c.created_at,
                   CM.c.edited_at, CM.c.is_hidden, author.c.full_name.label("author_name"),
                   PJ.c.name.label("project_name"))
            .select_from(CM.join(author, author.c.id == CM.c.author_id).outerjoin(PJ, PJ.c.id == CM.c.project_id)))


def list_comments(p: Principal, client_id: int, *, project_id: int | None = None, include_hidden: bool = False,
                  limit: int = COMMENTS_PAGE) -> list[dict]:
    """Newest-first comments on a client (``comments.read``); hidden ones only for admins who ask for them.

    Each row: ``id, project_id, project_name, body, author_id, author_name, created_at, edited_at, is_hidden,
    can_edit``.
    """
    allow(p.is_staff and p.allows("comments", "read"))
    target = _opt_id(project_id)

    def work(conn: Connection) -> list[dict]:
        client = _client(conn, p, client_id)
        allow(p.allows("comments", "read", client["id"]))
        stmt = _comment_stmt().where(CM.c.client_id == client["id"])
        if target is not None:
            stmt = stmt.where(CM.c.project_id == target)
        if not (include_hidden and p.is_admin):
            stmt = stmt.where(CM.c.is_hidden.is_(False))
        rows = db.rows(conn, stmt.order_by(CM.c.created_at.desc(), CM.c.id.desc())
                       .limit(max(1, min(int(limit), 1000))))
        may_create = p.allows("comments", "create", client["id"])
        for r in rows:
            r["can_edit"] = bool(may_create and r["author_id"] == p.id and not r["is_hidden"])
            r["can_hide"] = bool(not r["is_hidden"] and (p.is_admin or r["can_edit"]))
        return rows

    return db.read(work, label="comments.list")


def latest_comments(conn: Connection, p: Principal, client_ids: Iterable[int]) -> dict[int, dict]:
    """Newest visible comment per client for the directory cards — only clients where ``comments.read`` holds."""
    ids = [cid for cid in client_ids if p.allows("comments", "read", cid)]
    if not ids:
        return {}
    newest = (select(CM.c.client_id, func.max(CM.c.id).label("id"))
              .where(CM.c.client_id.in_(ids), CM.c.is_hidden.is_(False)).group_by(CM.c.client_id).subquery())
    rows = db.rows(conn, _comment_stmt().join(newest, and_(newest.c.id == CM.c.id)))
    return {r["client_id"]: r for r in rows}


__all__ = ["PROJECT_KINDS", "PROJECT_STATUSES", "add_comment", "assign_service", "check_capacity",
           "create_project", "edit_comment", "hide_comment", "latest_comments", "list_comments", "list_projects",
           "projects_for_client", "set_project_status", "update_project"]
