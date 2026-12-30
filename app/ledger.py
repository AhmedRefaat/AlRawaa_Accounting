"""
Ledger writes: client master data, services, agreements, receipts, daily expenses and company overhead
(contract §2 "Client file" … "Company overhead", §3, §5).

Why this module looks the way it does
-------------------------------------
* **One write path.** Every mutation runs through :func:`app.tx.write`, so it is one retried transaction with
  idempotency, a hash-chained audit event (before/after/reason) and — for employee accounts — the admin review
  flag. Functions here only validate, authorize and issue SQL.
* **Authorize first.** Each public function first asks the :class:`~app.permissions.Principal` whether the
  action is possible at all (no data is read otherwise), then loads the target, hides out-of-scope objects
  (:class:`NotFound`, never revealing existence) and finally checks the right on the real client
  (:class:`Forbidden`). Grants are re-evaluated on every call so revocation applies on the next request.
* **Append-only money.** Receipts and expenses are never updated or deleted (database triggers enforce it). A
  correction (:func:`void_receipt`, :func:`void_expense`) inserts a *reversal* row with negated amounts,
  ``reverses_id`` and the reason, plus an optional replacement, in ONE transaction. Voiding an expense also
  releases its supplier-payment links (``app.settlement.reverse_links_for_expense``) atomically.
* **Split receipts.** A receipt is a header (what arrived: date, method, total) plus allocations (which service
  and purpose it belongs to). The header total is always the sum of the allocations (also enforced by a deferred
  trigger at COMMIT); statements aggregate allocations only. Each purpose maps to a permission module
  (:data:`app.permissions.PURPOSE_MODULE`), so an employee may e.g. record fees but not execution funds.
* **Independent service accounts.** Every allocation/expense names exactly one service of the same client
  (composite foreign keys make cross-client or cross-category postings impossible); nothing is moved between
  services implicitly.
* **Money is integer piastres.** Amount parameters must already be ``int`` piastres (the UI parses text with
  :func:`app.money.parse_amount`); an integral :class:`~decimal.Decimal` is accepted, floats never are.
* **Opening balances** (legacy carry-over) are admin-only, flagged ``is_opening`` with method ``opening`` so
  reports can label them; they follow the same reversal rules.

Design choices (documented for the owner)
-----------------------------------------
* Opening a service is an agreement-level decision, so :func:`open_service` needs ``agreements.create``;
  status / staff-note changes need ``clients.edit``; the client-visible status needs ``status.edit``.
* Agreements: at most one draft per service; drafts are edited with optimistic locking (``row_version``);
  approving needs ``agreements.correct`` and a reason whenever an approved version already exists (revision).
* Supervision eligibility on an expense is accepted only for client-funded execution costs while an approved
  supervision agreement is effective on the expense date.
* Business dates may not lie in the future (Cairo calendar) nor before 2000-01-01.
* Postings on a deactivated client or an archived service are rejected; corrections of existing rows are not.
* Reading a receipt needs ``read`` on every purpose it contains — a header total would otherwise reveal hidden
  allocations.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any, Iterable

from sqlalchemy import exists, func, insert, select, update
from sqlalchemy.engine import Connection
from sqlalchemy.exc import IntegrityError

from app import db
from app import models as m
from app.config import cairo_today, utc_now
from app.errors import Conflict, DomainError, Forbidden, NotFound, allow, require
from app.logging_config import actor_ref, get_logger
from app.money import MAX_PT
from app.permissions import PURPOSE_MODULE, Principal
from app.tx import Tx, constraint_name, lock_row, write

log = get_logger("ledger")

C, S, ST, CAT, AG = m.clients, m.services, m.service_types, m.expense_categories, m.agreement_versions
RH, RA, EX = m.receipt_headers, m.receipt_allocations, m.expenses

COMPANY = "company"
EXECUTION = "execution"
MIN_DATE = date(2000, 1, 1)
MAX_ALLOCATIONS = 20
SERVICE_STATUSES = m.SERVICE_STATUSES
PUBLIC_STATUSES = m.PUBLIC_STATUSES
METHODS = m.METHODS
CLIENT_FUNDING = ("client", "fees")
OPENING = "opening"


# =====================================================================================  validation helpers
def _id(value: Any) -> int:
    """Object ids must be real ints; anything else cannot exist (NotFound, no hint)."""
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise NotFound()
    return value


def _text(value: Any, max_len: int, code: str, *, required: bool = False) -> str:
    """Strip outer whitespace only (mixed Arabic/Latin text is kept exactly) and bound the length."""
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise DomainError(code)
    value = value.strip()
    require(len(value) <= max_len, code)
    if required:
        require(bool(value), code)
    return value


def _reason(value: Any) -> str:
    return _text(value, 2000, "err_reason_required", required=True)


def _amount(value: Any) -> int:
    """Positive integer piastres within bounds (an integral Decimal is accepted; floats never)."""
    if isinstance(value, Decimal) and value == value.to_integral_value():
        value = int(value)
    if isinstance(value, bool) or not isinstance(value, int):
        raise DomainError("err_amount")
    require(value > 0, "err_amount_positive")
    require(value <= MAX_PT, "err_amount_range")
    return value


def _fee_amount(value: Any) -> int:
    """Agreed fixed fee: like :func:`_amount` but zero is allowed (e.g. a free service)."""
    if isinstance(value, Decimal) and value == value.to_integral_value():
        value = int(value)
    if isinstance(value, bool) or not isinstance(value, int):
        raise DomainError("err_amount")
    require(0 <= value <= MAX_PT, "err_amount_range")
    return value


def _business_date(value: Any) -> date:
    """A calendar ``date`` (not datetime) between 2000-01-01 and today in Cairo."""
    if isinstance(value, datetime) or not isinstance(value, date):
        raise DomainError("err_date")
    require(MIN_DATE <= value <= cairo_today(), "err_date")
    return value


def _method(value: Any) -> str:
    require(value in METHODS, "err_method")
    return value


def _flag(value: Any) -> bool:
    require(isinstance(value, bool), "err_eligible")
    return value


# =====================================================================================  loading + authorization
def _gate(p: Principal, module: str, action: str) -> None:
    """Cheap pre-check BEFORE any data is read: may ``p`` do this on at least one client?"""
    allow(p.is_staff and p.allows(module, action))


def _load_client(conn: Connection, p: Principal, client_id: Any, *, lock: bool = False) -> dict:
    """Client row visible to ``p`` (admins see every file incl. the company; employees only their scope)."""
    client_id = _id(client_id)
    row = lock_row(conn, C, client_id) if lock else (db.rows(conn, select(C).where(C.c.id == client_id)) or [None])[0]
    if row is None or not p.in_scope(row["id"]):
        raise NotFound()
    return row


def _load_service(conn: Connection, p: Principal, service_id: Any, *, lock: bool = False) -> dict:
    """Service (+ its type's fee basis and the client's kind/active flag) inside ``p``'s scope.

    Company-service visibility is decided by the caller (it is reached through the ``overhead`` module only).
    """
    service_id = _id(service_id)
    stmt = (select(S, ST.c.fee_basis, C.c.kind.label("client_kind"), C.c.is_active.label("client_active"))
            .join(ST, ST.c.code == S.c.service_type_code).join(C, C.c.id == S.c.client_id)
            .where(S.c.id == service_id))
    if lock:
        stmt = stmt.with_for_update(of=S)
    row = (db.rows(conn, stmt) or [None])[0]
    if row is None:
        raise NotFound()
    if row["service_type_code"] == COMPANY:
        if not (p.is_admin or p.allows("overhead", "read")):
            raise NotFound()
    elif not p.in_scope(row["client_id"]):
        raise NotFound()
    return row


def _client_service(conn: Connection, p: Principal, service_id: Any, module: str, action: str, *,
                    lock: bool = False) -> dict:
    """A CLIENT service (never the company account) on which ``p`` holds ``module.action``."""
    svc = _load_service(conn, p, service_id, lock=lock)
    if svc["service_type_code"] == COMPANY:
        raise DomainError("err_service")
    allow(p.allows(module, action, svc["client_id"]))
    return svc


def _postable(svc: dict) -> None:
    """New postings need an active client and a non-archived service (corrections do not)."""
    require(svc["client_active"], "err_client_inactive")
    require(svc["status"] != "archived", "err_service_archived")


def _company_service(conn: Connection) -> dict:
    row = (db.rows(conn, select(S, C.c.is_active.label("client_active"))
                   .join(C, C.c.id == S.c.client_id)
                   .where(S.c.service_type_code == COMPANY, S.c.status != "archived")
                   .order_by(S.c.id)) or [None])[0]
    if row is None:
        raise DomainError("err_service")
    return row


def _is_reversed(conn: Connection, table, ident: int) -> bool:
    return conn.execute(select(exists().where(table.c.reverses_id == ident))).scalar_one()


def _client_audit(row: dict) -> dict:
    return {k: row[k] for k in ("file_number", "name", "mobile", "plot_number", "location", "notes", "is_active")}


def _service_audit(row: dict) -> dict:
    return {k: row[k] for k in ("service_type_code", "status", "opened_on", "public_status", "public_note", "notes")}

# =====================================================================================  clients
CLIENT_FIELDS = {  # field -> (permission module, max length, error code)
    "name": ("clients", 160, "err_client_name"),
    "plot_number": ("clients", 60, "err_plot"),
    "notes": ("clients", 4000, "err_notes"),
    "mobile": ("contact", 40, "err_phone"),
    "location": ("contact", 200, "err_plot"),
}


def update_client(p: Principal, client_id: int, *, name: str | None = None, mobile: str | None = None,
                  plot_number: str | None = None, location: str | None = None, notes: str | None = None) -> dict:
    """Edit client master data; only the fields passed (not ``None``) change.

    Identity fields need ``clients.edit``; mobile/location need ``contact.edit`` (a hidden field can never be
    edited). The file number is immutable. Returns the changed fields ``{field: new value}``.
    """
    given = {"name": name, "mobile": mobile, "plot_number": plot_number, "location": location, "notes": notes}
    changes = {}
    for field, value in given.items():
        if value is not None:
            _module, max_len, code = CLIENT_FIELDS[field]
            changes[field] = _text(value, max_len, code, required=field == "name")
    modules = {CLIENT_FIELDS[f][0] for f in changes}
    for module in modules:
        _gate(p, module, "edit")

    def work(tx: Tx) -> dict:
        row = _load_client(tx.conn, p, client_id, lock=True)
        for module in modules:
            allow(p.allows(module, "edit", row["id"]))
        diff = {k: v for k, v in changes.items() if row[k] != v}
        if not diff:
            tx.audit("client.update_noop", "client", row["id"], client_id=row["id"])
            return {}
        tx.conn.execute(update(C).where(C.c.id == row["id"]).values(**diff, updated_at=utc_now()))
        tx.audit("client.updated", "client", row["id"], client_id=row["id"],
                 before={k: row[k] for k in diff}, after=diff)
        log.info("client.updated", client=row["id"], fields=",".join(sorted(diff)), actor=actor_ref(p.id))
        return diff

    require(bool(changes), "err_nothing_to_change")
    return write(p, "client.update", work)


def set_client_active(p: Principal, client_id: int, active: bool, reason: str = "") -> dict:
    """(De)activate a client file (``clients.edit``). Deactivated files accept no new postings; nothing is deleted.

    The company account cannot be deactivated. Returns ``{"client_id", "is_active"}``.
    """
    require(isinstance(active, bool), "err_nothing_to_change")
    reason = _text(reason, 2000, "err_reason_required")
    _gate(p, "clients", "edit")

    def work(tx: Tx) -> dict:
        row = _load_client(tx.conn, p, client_id, lock=True)
        allow(p.allows("clients", "edit", row["id"]))
        require(row["kind"] == "client", "err_company_locked")
        if row["is_active"] != active:
            tx.conn.execute(update(C).where(C.c.id == row["id"]).values(is_active=active, updated_at=utc_now()))
        tx.audit("client.activated" if active else "client.deactivated", "client", row["id"], client_id=row["id"],
                 before={"is_active": row["is_active"]}, after={"is_active": active}, reason=reason)
        log.info("client.active_set", client=row["id"], active=active, actor=actor_ref(p.id))
        return {"client_id": row["id"], "is_active": active}

    return write(p, "client.set_active", work)

# =====================================================================================  services
def open_service(p: Principal, client_id: int, service_type_code: str, opened_on: date | None = None, *,
                 notes: str = "", agreement: dict | None = None, project_id: int | None = None,
                 idempotency_key: str | None = None) -> dict:
    """Add an agreed service to a client file (``agreements.create``), optionally with a draft agreement.

    One non-archived service per client, project and type (archived history is kept). ``project_id`` places
    the service in one of the client's projects (a ``single`` project takes one service only). ``agreement`` =
    keyword fields of :func:`create_agreement_draft` (without ``service_id``) and creates draft version 1 in the
    same transaction. Returns ``{"service_id", "agreement_id"}`` (``agreement_id`` is ``None`` without one).
    """
    from app.projects import check_capacity  # local import: app.projects is a sibling domain module

    opened = _business_date(opened_on or cairo_today())
    note = _text(notes, 4000, "err_notes")
    require(isinstance(service_type_code, str) and service_type_code != COMPANY, "err_service_type")
    target = None if project_id is None else _id(project_id)
    _gate(p, "agreements", "create")

    def work(tx: Tx) -> dict:
        c = tx.conn
        client = _load_client(c, p, client_id, lock=True)        # lock serializes "one open service per type"
        allow(p.allows("agreements", "create", client["id"]))
        require(client["kind"] == "client", "err_client")
        require(client["is_active"], "err_client_inactive")
        st = c.execute(select(ST.c.fee_basis).where(ST.c.code == service_type_code, ST.c.is_active,
                                                    ~ST.c.is_company)).first()
        require(st is not None, "err_service_type")
        if target is not None:
            project = lock_row(c, m.projects, target)
            if project is None or project["client_id"] != client["id"]:
                raise NotFound()
            check_capacity(c, project, {"id": None, "client_id": client["id"], "status": "active"})
        clash = c.execute(select(S.c.id).where(S.c.client_id == client["id"], S.c.service_type_code == service_type_code,
                                               S.c.status != "archived",
                                               func.coalesce(S.c.project_id, 0) == (target or 0))).first()
        require(clash is None, "err_service_exists")
        sid = c.execute(insert(S).values(client_id=client["id"], service_type_code=service_type_code, opened_on=opened,
                                         notes=note, project_id=target, created_by=p.id).returning(S.c.id)).scalar_one()
        tx.audit("service.opened", "service", sid, client_id=client["id"],
                 after={"service_type_code": service_type_code, "opened_on": opened, "notes": note,
                        "project_id": target})
        log.info("service.opened", service=sid, client=client["id"], type=service_type_code, actor=actor_ref(p.id))
        aid = None
        if agreement is not None:
            vals = _clean_agreement(agreement, st.fee_basis)
            aid = _insert_draft(tx, p, {"id": sid, "client_id": client["id"]}, vals)["agreement_id"]
        return {"service_id": sid, "agreement_id": aid}

    try:
        return write(p, "service.open", work, idempotency_key=idempotency_key)
    except IntegrityError as exc:          # concurrent open of the same type lost the race
        if "one_open_per_type" in constraint_name(exc):
            raise DomainError("err_service_exists") from None
        raise


def set_service_status(p: Principal, service_id: int, status: str, reason: str = "") -> dict:
    """Change the internal status active | completed | archived (``clients.edit``).

    Re-activating an archived service fails if another open service of that type exists. A reason is required
    for archiving. Returns ``{"service_id", "status"}``.
    """
    require(status in SERVICE_STATUSES, "err_service_status")
    reason = _text(reason, 2000, "err_reason_required", required=status == "archived")
    _gate(p, "clients", "edit")

    def work(tx: Tx) -> dict:
        svc = _client_service(tx.conn, p, service_id, "clients", "edit", lock=True)
        if svc["status"] == "archived" and status != "archived":
            clash = tx.conn.execute(select(S.c.id).where(
                S.c.client_id == svc["client_id"], S.c.service_type_code == svc["service_type_code"],
                S.c.status != "archived", S.c.id != svc["id"],
                func.coalesce(S.c.project_id, 0) == (svc["project_id"] or 0))).first()
            require(clash is None, "err_service_exists")
            if svc["project_id"] is not None:          # a 'single' project may already hold another service
                from app.projects import check_capacity
                check_capacity(tx.conn, lock_row(tx.conn, m.projects, svc["project_id"]), svc | {"status": status})
        if svc["status"] != status:
            tx.conn.execute(update(S).where(S.c.id == svc["id"]).values(status=status))
        tx.audit("service.status_changed", "service", svc["id"], client_id=svc["client_id"],
                 before={"status": svc["status"]}, after={"status": status}, reason=reason)
        log.info("service.status_changed", service=svc["id"], status=status, actor=actor_ref(p.id))
        return {"service_id": svc["id"], "status": status}

    return write(p, "service.set_status", work)


def set_public_status(p: Principal, service_id: int, public_status: str, public_note: str = "") -> dict:
    """Publish the client-visible progress status and note (``status.edit``). Stamps ``public_updated_at``.

    Returns ``{"service_id", "public_status", "public_note", "public_updated_at"}``.
    """
    require(public_status in PUBLIC_STATUSES, "err_public_status")
    note = _text(public_note, 300, "err_public_note")
    _gate(p, "status", "edit")

    def work(tx: Tx) -> dict:
        svc = _client_service(tx.conn, p, service_id, "status", "edit", lock=True)
        now = utc_now()
        tx.conn.execute(update(S).where(S.c.id == svc["id"]).values(public_status=public_status, public_note=note,
                                                                     public_updated_at=now))
        tx.audit("service.public_status", "service", svc["id"], client_id=svc["client_id"],
                 before={"public_status": svc["public_status"], "public_note": svc["public_note"]},
                 after={"public_status": public_status, "public_note": note})
        log.info("service.public_status", service=svc["id"], status=public_status, actor=actor_ref(p.id))
        return {"service_id": svc["id"], "public_status": public_status, "public_note": note,
                "public_updated_at": now.isoformat()}

    return write(p, "service.public_status", work)


def update_service_notes(p: Principal, service_id: int, notes: str) -> dict:
    """Replace the staff-only service notes (``clients.edit``; never published). Returns ``{"service_id"}``."""
    note = _text(notes, 4000, "err_notes")
    _gate(p, "clients", "edit")

    def work(tx: Tx) -> dict:
        svc = _client_service(tx.conn, p, service_id, "clients", "edit", lock=True)
        tx.conn.execute(update(S).where(S.c.id == svc["id"]).values(notes=note))
        tx.audit("service.notes_updated", "service", svc["id"], client_id=svc["client_id"],
                 before={"notes": svc["notes"]}, after={"notes": note})
        log.info("service.notes_updated", service=svc["id"], actor=actor_ref(p.id))
        return {"service_id": svc["id"]}

    return write(p, "service.notes", work)

# =====================================================================================  agreements
AGREEMENT_KEYS = ("agreement_date", "effective_from", "fee_kind", "fixed_fee_pt", "rate_bp", "supervision_basis",
                  "eligible_basis_note", "excluded_basis_note", "revision_reason")


def _clean_agreement(spec: dict, fee_basis: str) -> dict:
    """Validate agreement terms against the service type's fee basis (fixed fee vs supervision percentage)."""
    require(isinstance(spec, dict) and set(spec) <= set(AGREEMENT_KEYS), "err_agreement")
    require(fee_basis in m.FEE_KINDS, "err_service_type")            # 'none' (company) has no agreement
    kind = spec.get("fee_kind") or fee_basis
    require(kind == fee_basis, "err_fee_kind")
    signed = _business_date(spec.get("agreement_date"))
    effective = spec.get("effective_from") or signed
    if isinstance(effective, datetime) or not isinstance(effective, date) or effective < MIN_DATE:
        raise DomainError("err_date")                                 # may lie in the future (agreed start)
    vals = {"agreement_date": signed, "effective_from": effective, "fee_kind": kind,
            "fixed_fee_pt": None, "rate_bp": None, "supervision_basis": None,
            "eligible_basis_note": _text(spec.get("eligible_basis_note"), 2000, "err_notes"),
            "excluded_basis_note": _text(spec.get("excluded_basis_note"), 2000, "err_notes"),
            "revision_reason": _text(spec.get("revision_reason"), 2000, "err_notes")}
    if kind == "fixed":
        require(spec.get("rate_bp") is None and spec.get("supervision_basis") is None, "err_fee_kind")
        vals["fixed_fee_pt"] = _fee_amount(spec.get("fixed_fee_pt"))
    else:
        require(spec.get("fixed_fee_pt") is None, "err_fee_kind")
        rate = spec.get("rate_bp")
        require(not isinstance(rate, bool) and isinstance(rate, int) and 0 < rate <= 10_000, "err_rate")
        basis = spec.get("supervision_basis") or "paid"               # contract default: paid basis
        require(basis in m.SUPERVISION_BASES, "err_supervision_basis")
        vals.update(rate_bp=rate, supervision_basis=basis)
    return vals


def _insert_draft(tx: Tx, p: Principal, svc: dict, vals: dict) -> dict:
    c = tx.conn
    draft = c.execute(select(AG.c.id).where(AG.c.service_id == svc["id"], AG.c.status == "draft")).first()
    require(draft is None, "err_agreement_draft_exists")
    version = int(c.execute(select(func.coalesce(func.max(AG.c.version), 0))
                            .where(AG.c.service_id == svc["id"])).scalar_one()) + 1
    aid = c.execute(insert(AG).values(service_id=svc["id"], version=version, status="draft", created_by=p.id, **vals)
                    .returning(AG.c.id)).scalar_one()
    tx.audit("agreement.drafted", "agreement", aid, client_id=svc["client_id"],
             after={"service_id": svc["id"], "version": version, **vals})
    log.info("agreement.drafted", agreement=aid, service=svc["id"], version=version, actor=actor_ref(p.id))
    return {"agreement_id": aid, "version": version, "row_version": 1}


def _load_agreement(conn: Connection, p: Principal, agreement_id: Any, action: str) -> tuple[dict, dict]:
    """Lock an agreement version and return it with its (client) service after scope/right checks."""
    agreement_id = _id(agreement_id)
    sid = conn.execute(select(AG.c.service_id).where(AG.c.id == agreement_id)).scalar()
    if sid is None:
        raise NotFound()
    svc = _client_service(conn, p, sid, "agreements", action, lock=True)
    return lock_row(conn, AG, agreement_id), svc


def create_agreement_draft(p: Principal, service_id: int, *, agreement_date: date, effective_from: date | None = None,
                           fee_kind: str | None = None, fixed_fee_pt: int | None = None, rate_bp: int | None = None,
                           supervision_basis: str | None = None, eligible_basis_note: str = "",
                           excluded_basis_note: str = "", revision_reason: str = "",
                           idempotency_key: str | None = None) -> dict:
    """Create the next agreement version as a draft (``agreements.create``); one open draft per service.

    Returns ``{"agreement_id", "version", "row_version"}``.
    """
    spec = {"agreement_date": agreement_date, "effective_from": effective_from, "fee_kind": fee_kind,
            "fixed_fee_pt": fixed_fee_pt, "rate_bp": rate_bp, "supervision_basis": supervision_basis,
            "eligible_basis_note": eligible_basis_note, "excluded_basis_note": excluded_basis_note,
            "revision_reason": revision_reason}
    _gate(p, "agreements", "create")

    def work(tx: Tx) -> dict:
        svc = _client_service(tx.conn, p, service_id, "agreements", "create", lock=True)
        require(svc["status"] != "archived", "err_service_archived")
        return _insert_draft(tx, p, svc, _clean_agreement(spec, svc["fee_basis"]))

    return write(p, "agreement.draft", work, idempotency_key=idempotency_key)


def update_agreement_draft(p: Principal, agreement_id: int, row_version: int, **fields: Any) -> dict:
    """Replace the terms of a DRAFT (``agreements.edit``) with optimistic locking.

    ``fields`` = the keyword terms of :func:`create_agreement_draft` (full replacement). A stale ``row_version``
    raises :class:`Conflict` (``err_conflict``). Returns ``{"agreement_id", "row_version"}``.
    """
    _gate(p, "agreements", "edit")

    def work(tx: Tx) -> dict:
        ag, svc = _load_agreement(tx.conn, p, agreement_id, "edit")
        require(ag["status"] == "draft", "err_agreement_not_draft")
        if ag["row_version"] != row_version:
            raise Conflict("err_conflict")
        vals = _clean_agreement(fields, svc["fee_basis"])
        tx.conn.execute(update(AG).where(AG.c.id == ag["id"]).values(**vals, row_version=ag["row_version"] + 1))
        tx.audit("agreement.draft_updated", "agreement", ag["id"], client_id=svc["client_id"],
                 before={k: ag[k] for k in vals}, after=vals)
        log.info("agreement.draft_updated", agreement=ag["id"], actor=actor_ref(p.id))
        return {"agreement_id": ag["id"], "row_version": ag["row_version"] + 1}

    return write(p, "agreement.update", work)


def approve_agreement(p: Principal, agreement_id: int, reason: str = "", row_version: int | None = None) -> dict:
    """Approve a draft (``agreements.correct``); approved versions are immutable.

    If the service already has an approved version this is a *revision* and ``reason`` is required. Only one
    approved version may start on a given ``effective_from``. Returns ``{"agreement_id", "version", "revision"}``.
    """
    reason = _text(reason, 2000, "err_reason_required")
    _gate(p, "agreements", "correct")

    def work(tx: Tx) -> dict:
        c = tx.conn
        ag, svc = _load_agreement(c, p, agreement_id, "correct")
        require(ag["status"] == "draft", "err_agreement_not_draft")
        if row_version is not None and ag["row_version"] != row_version:
            raise Conflict("err_conflict")
        approved = db.rows(c, select(AG.c.id, AG.c.effective_from, AG.c.fee_kind, AG.c.fixed_fee_pt, AG.c.rate_bp,
                                     AG.c.supervision_basis)
                           .where(AG.c.service_id == svc["id"], AG.c.status == "approved")
                           .order_by(AG.c.effective_from.desc()))
        revision = bool(approved)
        require(not revision or bool(reason), "err_reason_required")
        require(all(a["effective_from"] != ag["effective_from"] for a in approved), "err_agreement_effective_taken")
        c.execute(update(AG).where(AG.c.id == ag["id"]).values(
            status="approved", approved_by=p.id, approved_at=utc_now(),
            revision_reason=reason or ag["revision_reason"]))
        terms = ("effective_from", "fee_kind", "fixed_fee_pt", "rate_bp", "supervision_basis")
        tx.audit("agreement.revised" if revision else "agreement.approved", "agreement", ag["id"],
                 client_id=svc["client_id"],
                 before={k: approved[0][k] for k in terms} | {"agreement_id": approved[0]["id"]} if revision else None,
                 after={k: ag[k] for k in terms} | {"version": ag["version"]}, reason=reason)
        log.info("agreement.approved", agreement=ag["id"], service=svc["id"], revision=revision, actor=actor_ref(p.id))
        return {"agreement_id": ag["id"], "version": ag["version"], "revision": revision}

    try:
        return write(p, "agreement.approve", work)
    except IntegrityError as exc:          # concurrent approval with the same effective date
        if "effective" in constraint_name(exc):
            raise DomainError("err_agreement_effective_taken") from None
        raise


def discard_agreement_draft(p: Principal, agreement_id: int, reason: str = "") -> dict:
    """Discard a draft (``agreements.edit``); the row is kept as history. Returns ``{"agreement_id"}``."""
    reason = _text(reason, 2000, "err_reason_required")
    _gate(p, "agreements", "edit")

    def work(tx: Tx) -> dict:
        ag, svc = _load_agreement(tx.conn, p, agreement_id, "edit")
        require(ag["status"] == "draft", "err_agreement_not_draft")
        tx.conn.execute(update(AG).where(AG.c.id == ag["id"]).values(status="discarded"))
        tx.audit("agreement.discarded", "agreement", ag["id"], client_id=svc["client_id"],
                 before={"status": "draft", "version": ag["version"]}, after={"status": "discarded"}, reason=reason)
        log.info("agreement.discarded", agreement=ag["id"], actor=actor_ref(p.id))
        return {"agreement_id": ag["id"]}

    return write(p, "agreement.discard", work)

# =====================================================================================  receipts
RECEIPT_KEYS = ("received_on", "method", "reference", "notes", "allocations")


def _clean_allocations(allocations: Any) -> list[dict]:
    """1..20 lines of ``{service_id, purpose, amount_pt}`` with positive integer piastres."""
    require(isinstance(allocations, (list, tuple)) and 0 < len(allocations) <= MAX_ALLOCATIONS, "err_allocations")
    out = []
    for a in allocations:
        require(isinstance(a, dict) and set(a) == {"service_id", "purpose", "amount_pt"}, "err_allocations")
        require(a["purpose"] in m.RECEIPT_PURPOSES, "err_kind")
        sid = a["service_id"]
        require(not isinstance(sid, bool) and isinstance(sid, int), "err_service")
        out.append({"service_id": sid, "purpose": a["purpose"], "amount_pt": _amount(a["amount_pt"])})
    require(sum(a["amount_pt"] for a in out) <= MAX_PT, "err_amount_range")
    return out


def _clean_receipt(spec: dict, *, opening: bool) -> dict:
    vals = {"received_on": _business_date(spec.get("received_on")),
            "method": OPENING if opening else _method(spec.get("method")),
            "reference": _text(spec.get("reference"), 120, "err_reference"),
            "notes": _text(spec.get("notes"), 4000, "err_notes"),
            "allocations": _clean_allocations(spec.get("allocations"))}
    return vals


def _gate_purposes(p: Principal, allocations: Iterable[dict], action: str) -> None:
    for module in {PURPOSE_MODULE[a["purpose"]] for a in allocations}:
        _gate(p, module, action)


def _insert_receipt(tx: Tx, p: Principal, client: dict, vals: dict, *, opening: bool, action: str,
                    idempotency_key: str | None) -> dict:
    """Insert header + allocations after per-service checks; the deferred trigger re-checks the sum at COMMIT."""
    c = tx.conn
    require(client["kind"] == "client", "err_client")
    require(client["is_active"], "err_client_inactive")
    allocs = vals["allocations"]
    for a in allocs:
        allow(p.allows(PURPOSE_MODULE[a["purpose"]], action, client["id"]))
        svc = c.execute(select(S.c.service_type_code, S.c.status)
                        .where(S.c.id == a["service_id"], S.c.client_id == client["id"])).first()
        require(svc is not None and svc.service_type_code != COMPANY, "err_service")
        require(svc.status != "archived", "err_service_archived")
        # Execution funds exist only on execution services (other services hold fees / pass-through funds).
        require(a["purpose"] != "execution" or svc.service_type_code == EXECUTION, "err_receipt_purpose")
    total = sum(a["amount_pt"] for a in allocs)
    hid = c.execute(insert(RH).values(
        client_id=client["id"], received_on=vals["received_on"], total_pt=total, method=vals["method"],
        reference=vals["reference"], notes=vals["notes"], is_opening=opening, idempotency_key=idempotency_key,
        created_by=p.id).returning(RH.c.id)).scalar_one()
    ids = [c.execute(insert(RA).values(header_id=hid, client_id=client["id"], **a).returning(RA.c.id)).scalar_one()
           for a in allocs]
    tx.audit("receipt.opening_posted" if opening else "receipt.posted", "receipt", hid, client_id=client["id"],
             after={"received_on": vals["received_on"], "method": vals["method"], "total_pt": total,
                    "reference": vals["reference"], "notes": vals["notes"], "allocations": allocs})
    log.info("receipt.posted", receipt=hid, client=client["id"], amount_pt=total, lines=len(allocs),
             opening=opening, actor=actor_ref(p.id))
    return {"receipt_id": hid, "total_pt": total, "allocation_ids": ids}


def post_receipt(p: Principal, client_id: int, received_on: date, method: str, reference: str = "",
                 notes: str = "", allocations: list[dict] | None = None,
                 idempotency_key: str | None = None) -> dict:
    """Record money received from a client, split over services/purposes (one header, n allocations).

    Each allocation needs ``create`` in its purpose module (fees → ``fees_received``; pass_through / execution →
    ``pass_through``) on that client. Returns ``{"receipt_id", "total_pt", "allocation_ids"}``.
    """
    vals = _clean_receipt({"received_on": received_on, "method": method, "reference": reference, "notes": notes,
                           "allocations": allocations}, opening=False)
    _gate_purposes(p, vals["allocations"], "create")
    key = (idempotency_key or "").strip()[:64] or None

    def work(tx: Tx) -> dict:
        client = _load_client(tx.conn, p, client_id)
        return _insert_receipt(tx, p, client, vals, opening=False, action="create", idempotency_key=key)

    return write(p, "receipt.post", work, idempotency_key=key)


def post_opening_receipt(p: Principal, client_id: int, received_on: date, allocations: list[dict],
                         reference: str = "", notes: str = "", idempotency_key: str | None = None) -> dict:
    """ADMIN ONLY: carry over a legacy (pre-system) receipt balance, flagged ``is_opening`` / method ``opening``."""
    if not p.is_admin:
        raise Forbidden("err_admin_only")
    vals = _clean_receipt({"received_on": received_on, "reference": reference, "notes": notes,
                           "allocations": allocations}, opening=True)
    key = (idempotency_key or "").strip()[:64] or None

    def work(tx: Tx) -> dict:
        client = _load_client(tx.conn, p, client_id)
        return _insert_receipt(tx, p, client, vals, opening=True, action="create", idempotency_key=key)

    return write(p, "receipt.opening", work, idempotency_key=key)


def void_receipt(p: Principal, receipt_id: int, reason: str, replacement: dict | None = None,
                 idempotency_key: str | None = None) -> dict:
    """Reverse a posted receipt (all its allocations) and optionally post a corrected one, atomically.

    Needs ``correct`` in every purpose module of the original and of the replacement; opening receipts are
    admin-only. ``replacement`` = ``{received_on, method, reference, notes, allocations}`` for the SAME client.
    Returns ``{"reversal_id", "replacement_id"}``.
    """
    reason = _reason(reason)
    receipt_id = _id(receipt_id)
    allow(p.is_staff and (p.allows("fees_received", "correct") or p.allows("pass_through", "correct")))
    rep_spec = replacement
    if rep_spec is not None:
        require(isinstance(rep_spec, dict) and set(rep_spec) <= set(RECEIPT_KEYS), "err_allocations")
    key = (idempotency_key or "").strip()[:64] or None

    def work(tx: Tx) -> dict:
        c = tx.conn
        head = lock_row(c, RH, receipt_id)
        if head is None or not p.in_scope(head["client_id"]):
            raise NotFound()
        client = _load_client(c, p, head["client_id"])
        if head["is_opening"] and not p.is_admin:
            raise Forbidden("err_admin_only")
        lines = db.rows(c, select(RA).where(RA.c.header_id == head["id"]).order_by(RA.c.id))
        for module in {PURPOSE_MODULE[ln["purpose"]] for ln in lines}:
            allow(p.allows(module, "correct", head["client_id"]))
        require(head["entry_type"] == "original" and not _is_reversed(c, RH, head["id"]), "err_already_reversed")
        rid = c.execute(insert(RH).values(
            client_id=head["client_id"], received_on=head["received_on"], total_pt=-head["total_pt"],
            method=head["method"], reference=head["reference"], notes=head["notes"], is_opening=head["is_opening"],
            entry_type="reversal", reverses_id=head["id"], reason=reason, created_by=p.id)
            .returning(RH.c.id)).scalar_one()
        for ln in lines:
            c.execute(insert(RA).values(header_id=rid, client_id=ln["client_id"], service_id=ln["service_id"],
                                        purpose=ln["purpose"], amount_pt=-ln["amount_pt"], reverses_id=ln["id"]))
        tx.audit("receipt.voided", "receipt", head["id"], client_id=head["client_id"],
                 before={"total_pt": head["total_pt"], "received_on": head["received_on"], "method": head["method"],
                         "allocations": [{k: ln[k] for k in ("service_id", "purpose", "amount_pt")} for ln in lines]},
                 after={"reversal_id": rid}, reason=reason)
        log.info("receipt.voided", receipt=head["id"], reversal=rid, amount_pt=head["total_pt"], actor=actor_ref(p.id))
        new_id = None
        if rep_spec is not None:
            # Unspecified header fields default to the original's (allocations must always be given).
            spec = {k: head[k] for k in ("received_on", "method", "reference", "notes")} | rep_spec
            vals = _clean_receipt(spec, opening=head["is_opening"])
            new_id = _insert_receipt(tx, p, client, vals, opening=head["is_opening"], action="correct",
                                     idempotency_key=None)["receipt_id"]
        return {"reversal_id": rid, "replacement_id": new_id}

    return write(p, "receipt.void", work, idempotency_key=key)

# =====================================================================================  expenses
EXPENSE_KEYS = ("service_id", "category_id", "spent_on", "amount_pt", "funding", "method", "payee", "notes",
                "supervision_eligible")


def _clean_expense(spec: dict, *, opening: bool) -> dict:
    require(isinstance(spec, dict) and set(spec) <= set(EXPENSE_KEYS), "err_expense")
    cat = spec.get("category_id")
    require(not isinstance(cat, bool) and isinstance(cat, int), "err_category")
    return {"category_id": cat, "business_date": _business_date(spec.get("spent_on")),
            "amount_pt": _amount(spec.get("amount_pt")), "funding": spec.get("funding"),
            "method": OPENING if opening else _method(spec.get("method")),
            "payee": _text(spec.get("payee"), 160, "err_payee"),
            "notes": _text(spec.get("notes"), 4000, "err_notes"),
            "supervision_eligible": _flag(spec.get("supervision_eligible") or False)}


def _expense_module(svc: dict) -> str:
    return "overhead" if svc["service_type_code"] == COMPANY else "expenses"


def _insert_expense(tx: Tx, p: Principal, svc: dict, vals: dict, *, opening: bool,
                    idempotency_key: str | None) -> int:
    """Validate category / funding / eligibility against the service and insert one original expense row."""
    c = tx.conn
    company = svc["service_type_code"] == COMPANY
    _postable(svc)
    cat = c.execute(select(CAT.c.id).where(CAT.c.id == vals["category_id"], CAT.c.is_active,
                                           CAT.c.service_type_code == svc["service_type_code"])).first()
    require(cat is not None, "err_category")
    if company:
        require(vals["funding"] in (None, COMPANY), "err_allocation")
        vals = vals | {"funding": COMPANY}
    else:
        require(vals["funding"] in CLIENT_FUNDING, "err_allocation")
    if vals["supervision_eligible"]:
        # Eligible only for client-funded execution costs under an approved supervision agreement in force.
        require(svc["service_type_code"] == EXECUTION and vals["funding"] == "client", "err_eligible")
        active = c.execute(select(AG.c.fee_kind).where(
            AG.c.service_id == svc["id"], AG.c.status == "approved", AG.c.effective_from <= vals["business_date"])
            .order_by(AG.c.effective_from.desc()).limit(1)).scalar()
        require(active == "supervision", "err_eligible_agreement")
    eid = c.execute(insert(EX).values(
        client_id=svc["client_id"], service_id=svc["id"], service_type_code=svc["service_type_code"],
        is_opening=opening, idempotency_key=idempotency_key, created_by=p.id, **vals).returning(EX.c.id)).scalar_one()
    event = "overhead.posted" if company else "expense.posted"
    tx.audit("expense.opening_posted" if opening else event, "expense", eid, client_id=svc["client_id"],
             after={"service_id": svc["id"], **vals})
    log.info(event, expense=eid, service=svc["id"], client=svc["client_id"], amount_pt=vals["amount_pt"],
             funding=vals["funding"], opening=opening, actor=actor_ref(p.id))
    return eid


def post_expense(p: Principal, service_id: int, category_id: int, spent_on: date, amount_pt: int, funding: str,
                 payee: str = "", notes: str = "", supervision_eligible: bool = False,
                 idempotency_key: str | None = None, *, method: str = "cash") -> dict:
    """Record a daily expense on ONE client service (``expenses.create``). ``created_by`` is always the caller.

    ``funding`` = ``client`` (client cost / pass-through) or ``fees`` (borne from our fees, reduces fee margin).
    Company overhead uses :func:`post_overhead`. Returns ``{"expense_id"}``.
    """
    vals = _clean_expense({"category_id": category_id, "spent_on": spent_on, "amount_pt": amount_pt,
                           "funding": funding, "method": method, "payee": payee, "notes": notes,
                           "supervision_eligible": supervision_eligible}, opening=False)
    _gate(p, "expenses", "create")
    key = (idempotency_key or "").strip()[:64] or None

    def work(tx: Tx) -> dict:
        svc = _client_service(tx.conn, p, service_id, "expenses", "create")
        return {"expense_id": _insert_expense(tx, p, svc, vals, opening=False, idempotency_key=key)}

    return write(p, "expense.post", work, idempotency_key=key)


def post_overhead(p: Principal, category_id: int, spent_on: date, amount_pt: int, payee: str = "", notes: str = "",
                  idempotency_key: str | None = None, *, method: str = "cash") -> dict:
    """Record a company overhead expense (rent, wages, …) on the company account (``overhead.create``).

    Overhead never touches a client account; it is deducted once in the company result. Returns ``{"expense_id"}``.
    """
    vals = _clean_expense({"category_id": category_id, "spent_on": spent_on, "amount_pt": amount_pt,
                           "method": method, "payee": payee, "notes": notes}, opening=False)
    _gate(p, "overhead", "create")
    key = (idempotency_key or "").strip()[:64] or None

    def work(tx: Tx) -> dict:
        svc = _company_service(tx.conn)
        return {"expense_id": _insert_expense(tx, p, svc, vals, opening=False, idempotency_key=key)}

    return write(p, "overhead.post", work, idempotency_key=key)


def post_opening_expense(p: Principal, service_id: int, category_id: int, spent_on: date, amount_pt: int,
                         funding: str | None = None, payee: str = "", notes: str = "",
                         supervision_eligible: bool = False, idempotency_key: str | None = None) -> dict:
    """ADMIN ONLY: carry over a legacy expense (client service or company account), flagged ``is_opening``.

    ``funding`` is ignored/forced to ``company`` on the company service. Returns ``{"expense_id"}``.
    """
    if not p.is_admin:
        raise Forbidden("err_admin_only")
    vals = _clean_expense({"category_id": category_id, "spent_on": spent_on, "amount_pt": amount_pt,
                           "funding": funding, "payee": payee, "notes": notes,
                           "supervision_eligible": supervision_eligible}, opening=True)
    key = (idempotency_key or "").strip()[:64] or None

    def work(tx: Tx) -> dict:
        svc = _load_service(tx.conn, p, service_id)
        return {"expense_id": _insert_expense(tx, p, svc, vals, opening=True, idempotency_key=key)}

    return write(p, "expense.opening", work, idempotency_key=key)

def _visible_expense(conn: Connection, p: Principal, expense_id: Any, action: str, *,
                     lock: bool = False) -> tuple[dict, dict]:
    """Expense + its service after scope, right and record-scope (own) checks."""
    expense_id = _id(expense_id)
    row = lock_row(conn, EX, expense_id) if lock else (db.rows(conn, select(EX).where(EX.c.id == expense_id))
                                                       or [None])[0]
    if row is None:
        raise NotFound()
    svc = _load_service(conn, p, row["service_id"])
    module = _expense_module(svc)
    allow(p.allows(module, action, None if module == "overhead" else svc["client_id"]))
    # "own" record scope: other people's rows are invisible, not merely forbidden.
    if p.record_scope(module, None if module == "overhead" else svc["client_id"]) == "own" \
            and row["created_by"] != p.id:
        raise NotFound()
    return row, svc


def _release_payment_links(tx: Tx, expense_id: int, reason: str) -> int:
    """Reverse supplier-payment links of a voided expense in the SAME transaction (contract §3).

    ``app.settlement`` owns the links. The import is lazy to avoid an import cycle; the ImportError guard only
    exists for deployments/tests where the settlement module is not installed: then the void is refused if any
    live link exists (never leave a link pointing at a voided payment), otherwise nothing needs releasing.
    """
    try:
        from app import settlement
    except ImportError:                                        # pragma: no cover - settlement always ships
        AL = m.supplier_payment_allocations
        linked = tx.conn.execute(select(func.coalesce(func.sum(AL.c.amount_pt), 0))
                                 .where(AL.c.expense_id == expense_id)).scalar_one()
        require(int(linked) == 0, "err_expense_linked")
        return 0
    return settlement.reverse_links_for_expense(tx, expense_id, reason)


def void_expense(p: Principal, expense_id: int, reason: str, replacement: dict | None = None,
                 idempotency_key: str | None = None) -> dict:
    """Reverse a posted expense (``expenses.correct`` / ``overhead.correct``), optionally posting a replacement.

    Record scope ``own`` limits the caller to expenses they created; opening entries are admin-only. Live supplier
    payment links are reversed atomically. ``replacement`` = keyword fields of :func:`post_expense` (+ optional
    ``service_id``; unspecified fields default to the original's). Returns
    ``{"reversal_id", "replacement_id", "links_reversed"}``.
    """
    reason = _reason(reason)
    allow(p.is_staff and (p.allows("expenses", "correct") or p.allows("overhead", "correct")))
    if replacement is not None:
        require(isinstance(replacement, dict) and set(replacement) <= set(EXPENSE_KEYS), "err_expense")
    key = (idempotency_key or "").strip()[:64] or None

    def work(tx: Tx) -> dict:
        c = tx.conn
        ex, svc = _visible_expense(c, p, expense_id, "correct", lock=True)
        if ex["is_opening"] and not p.is_admin:
            raise Forbidden("err_admin_only")
        require(ex["entry_type"] == "original" and not _is_reversed(c, EX, ex["id"]), "err_already_reversed")
        links = _release_payment_links(tx, ex["id"], reason)
        copy = {k: ex[k] for k in ("client_id", "service_id", "service_type_code", "category_id", "business_date",
                                   "funding", "supervision_eligible", "method", "payee", "notes", "is_opening")}
        rid = c.execute(insert(EX).values(**copy, amount_pt=-ex["amount_pt"], entry_type="reversal",
                                          reverses_id=ex["id"], reason=reason, created_by=p.id)
                        .returning(EX.c.id)).scalar_one()
        tx.audit("expense.voided", "expense", ex["id"], client_id=ex["client_id"],
                 before={"amount_pt": ex["amount_pt"], "service_id": ex["service_id"], "funding": ex["funding"],
                         "business_date": ex["business_date"], "category_id": ex["category_id"]},
                 after={"reversal_id": rid, "links_reversed": links}, reason=reason)
        log.info("expense.voided", expense=ex["id"], reversal=rid, links=links, actor=actor_ref(p.id))
        new_id = None
        if replacement is not None:
            spec = {"service_id": ex["service_id"], "category_id": ex["category_id"], "spent_on": ex["business_date"],
                    "amount_pt": ex["amount_pt"], "funding": ex["funding"], "method": ex["method"],
                    "payee": ex["payee"], "notes": ex["notes"],
                    "supervision_eligible": ex["supervision_eligible"]} | replacement
            vals = _clean_expense({k: v for k, v in spec.items() if k != "service_id"}, opening=ex["is_opening"])
            target = svc if spec["service_id"] == ex["service_id"] else _load_service(c, p, spec["service_id"])
            module = _expense_module(target)
            allow(p.allows(module, "correct", None if module == "overhead" else target["client_id"]))
            new_id = _insert_expense(tx, p, target, vals, opening=ex["is_opening"], idempotency_key=None)
        return {"reversal_id": rid, "replacement_id": new_id, "links_reversed": links}

    return write(p, "expense.void", work, idempotency_key=key)

# =====================================================================================  reads for entry forms
ENTRY_KINDS = ("expense", "receipt", "overhead")


def services_for_entry(p: Principal, client_id: int | None, kind: str = "expense") -> list[dict]:
    """Services the caller may post on (non-archived), for the entry-form selector.

    * ``kind="expense"`` — client services where ``expenses.create`` holds;
    * ``kind="receipt"`` — client services with the receipt ``purposes`` the caller may create on each
      (``execution`` only on execution services);
    * ``kind="overhead"`` — the company service (``client_id`` ignored) if ``overhead.create`` holds.

    Each item: ``{"id", "client_id", "service_type_code", "name_ar", "name_en", "status", "project_id",
    "project_name", "purposes"}`` (``project_name`` tells two same-type services of different projects apart).
    """
    require(kind in ENTRY_KINDS, "err_service")
    if kind == "overhead":
        _gate(p, "overhead", "create")
    elif kind == "expense":
        _gate(p, "expenses", "create")
    else:
        allow(p.is_staff and (p.allows("fees_received", "create") or p.allows("pass_through", "create")))

    def work(conn: Connection) -> list[dict]:
        base = (select(S.c.id, S.c.client_id, S.c.service_type_code, S.c.status, ST.c.name_ar, ST.c.name_en,
                       S.c.project_id, m.projects.c.name.label("project_name"))
                .join(ST, ST.c.code == S.c.service_type_code)
                .outerjoin(m.projects, m.projects.c.id == S.c.project_id).where(S.c.status != "archived")
                .order_by(ST.c.sort_order, S.c.id))
        if kind == "overhead":
            return [r | {"purposes": []} for r in db.rows(conn, base.where(S.c.service_type_code == COMPANY))]
        client = _load_client(conn, p, client_id)
        if client["kind"] != "client" or not client["is_active"]:
            return []
        rows = db.rows(conn, base.where(S.c.client_id == client["id"], S.c.service_type_code != COMPANY))
        if kind == "expense":
            allow(p.allows("expenses", "create", client["id"]))
            return [r | {"purposes": []} for r in rows]
        out = []
        for r in rows:
            purposes = [pu for pu in m.RECEIPT_PURPOSES
                        if p.allows(PURPOSE_MODULE[pu], "create", client["id"])
                        and (pu != "execution" or r["service_type_code"] == EXECUTION)]
            if purposes:
                out.append(r | {"purposes": purposes})
        return out

    return db.read(work, label="ledger.services_for_entry")


def categories_for(p: Principal, service_type_code: str, include_inactive: bool = False) -> list[dict]:
    """Expense categories of one service type (bilingual labels; ``needs_review`` = label awaiting admin review)."""
    allow(p.is_staff)
    require(isinstance(service_type_code, str), "err_service_type")

    def work(conn: Connection) -> list[dict]:
        stmt = (select(CAT.c.id, CAT.c.code, CAT.c.name_ar, CAT.c.name_en, CAT.c.needs_review, CAT.c.is_active)
                .where(CAT.c.service_type_code == service_type_code).order_by(CAT.c.sort_order, CAT.c.id))
        if not include_inactive:
            stmt = stmt.where(CAT.c.is_active)
        return db.rows(conn, stmt)

    return db.read(work, label="ledger.categories")


def list_agreements(p: Principal, service_id: int) -> list[dict]:
    """All agreement versions of a client service, newest first (``agreements.read`` on its client).

    Lets an admin approve or discard a draft prepared by an employee in another session.
    """
    def work(conn: Connection) -> list[dict]:
        svc = _client_service(conn, p, service_id, "agreements", "read")
        rows = db.rows(conn, select(AG).where(AG.c.service_id == svc["id"])
                       .order_by(AG.c.version.desc(), AG.c.id.desc()))
        for r in rows:
            r.pop("idempotency_key", None)
        return rows

    return db.read(work, label="ledger.list_agreements")


def get_receipt(p: Principal, receipt_id: int) -> dict:
    """One receipt header with its allocations, ``reversed_by`` (id or None).

    Requires ``read`` on EVERY purpose module present: the header total would otherwise reveal hidden lines.
    """
    allow(p.is_staff and (p.allows("fees_received", "read") or p.allows("pass_through", "read")))
    receipt_id = _id(receipt_id)

    def work(conn: Connection) -> dict:
        head = (db.rows(conn, select(RH).where(RH.c.id == receipt_id)) or [None])[0]
        if head is None or not p.in_scope(head["client_id"]):
            raise NotFound()
        lines = db.rows(conn, select(RA.c.id, RA.c.service_id, RA.c.purpose, RA.c.amount_pt, RA.c.reverses_id)
                        .where(RA.c.header_id == head["id"]).order_by(RA.c.id))
        for module in {PURPOSE_MODULE[ln["purpose"]] for ln in lines}:
            allow(p.allows(module, "read", head["client_id"]))
        rev = conn.execute(select(RH.c.id).where(RH.c.reverses_id == head["id"])).scalar()
        head.pop("idempotency_key", None)
        return head | {"allocations": lines, "reversed_by": rev}

    return db.read(work, label="ledger.get_receipt")


def get_expense(p: Principal, expense_id: int) -> dict:
    """One expense row (``expenses.read`` / ``overhead.read``; ``own`` record scope hides others' rows)
    plus ``reversed_by`` (id or None)."""
    allow(p.is_staff and (p.allows("expenses", "read") or p.allows("overhead", "read")))

    def work(conn: Connection) -> dict:
        row, _svc = _visible_expense(conn, p, expense_id, "read")
        rev = conn.execute(select(EX.c.id).where(EX.c.reverses_id == row["id"])).scalar()
        row.pop("idempotency_key", None)
        return row | {"reversed_by": rev}

    return db.read(work, label="ledger.get_expense")
