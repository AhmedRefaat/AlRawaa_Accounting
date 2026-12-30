"""
Execution estimates and execution settlement (contract §2 "Estimates" / "Execution settlement", §3, §4).

Why this module looks the way it does
-------------------------------------
* **Estimates are plans, not money.** An estimate is a client-specific *snapshot* of a template (later template
  revisions never propagate). Each execution service has numbered versions: ``draft`` versions are editable,
  exactly one may be ``accepted`` and accepting a new one marks the previous ``superseded`` in the same
  transaction (database triggers freeze non-draft estimates and their lines; a partial unique index allows only
  one accepted version). Estimate values never appear in paid costs, obligations or fee bases.
* **One source of cash outflow: the daily expense.** A supplier/contractor *obligation* is an approved charge
  (what we owe); a *payment link* (``supplier_payment_allocations``) says "this posted daily expense paid that
  much of that obligation". Linking never creates cash. Therefore a linked client-funded execution expense is the
  *payment of* the obligation and must never be counted again on top of it — the client position is::

      approved client-borne obligations (net)
      + standalone (unlinked part of) client-funded execution expenses
      − execution funds received

  (computed by ``app.reports``; this module guarantees the links it relies on are consistent).
* **Append-only ledger.** Obligations and links are never updated or deleted: a correction inserts a reversal
  row (negated amount, ``reverses_id``, reason) and optionally a replacement, in one transaction.
* **Caps under row locks.** Linking locks the obligation row and then the expense row (always in that order;
  the ledger's expense void locks only the expense and calls :func:`reverse_links_for_expense`, which locks no
  obligation, so no lock cycle exists) and then re-reads the net allocations, so two concurrent links cannot
  together exceed either the payment or the obligation.
* **Voiding** an obligation reverses its live payment links in the same transaction with the same reason (the
  payments themselves stay posted and become unlinked, i.e. visible for re-linking/reconciliation). Voiding an
  expense (``app.ledger``) calls :func:`reverse_links_for_expense` inside its own write transaction.
* **Authorization** is server-side: module ``estimates`` / ``settlement`` + action on the service's client.
  Objects outside the caller's client scope raise :class:`NotFound` (no existence leak); in-scope objects
  without the right raise :class:`Forbidden`. Suppliers are shared, staff-only master data.

Design choices (documented for the owner)
-----------------------------------------
* Estimate lines copied from a template store the **Arabic** description (the business language of the
  workbook) plus ``category_id`` so the UI can show the bilingual category label; the snapshot is then user
  text that "remains in its original script". Template ``default_unit_rate_pt`` is not copied because the
  database only allows a rate together with a quantity; the UI may offer it as a hint.
* ``create_estimate`` without a template or source creates an empty draft.
* Linking requires the funding to match who bears the obligation: a client-borne obligation is paid by a
  client-funded expense, a company-borne one by an expense borne from fees. Supervision eligibility of the
  obligation and the paying expense must also match so "paid" and "approved" fee bases agree.
* Accepting an estimate needs ``estimates.correct``; a reason is required whenever it supersedes another.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any, Iterable

from sqlalchemy import delete, exists, func, insert, select, update
from sqlalchemy.engine import Connection

from app import db
from app import models as m
from app.config import utc_now
from app.errors import Conflict, DomainError, NotFound, allow, require
from app.logging_config import actor_ref, get_logger
from app.money import MAX_PT, line_total_pt
from app.permissions import Principal
from app.tx import Tx, lock_row, write

log = get_logger("settlement")

EXECUTION = "execution"
MAX_LINES = 300
MAX_QTY = Decimal("99999999999.999")

S, E, EL = m.services, m.estimates, m.estimate_lines
SUP, OB, AL, EX = m.suppliers, m.supplier_obligations, m.supplier_payment_allocations, m.expenses


# =====================================================================================  helpers
def _service(conn: Connection, p: Principal, service_id: int, module: str, action: str, *,
             lock: bool = False, writing: bool = False) -> dict:
    """Load an execution service the principal may act on (NotFound out of scope, Forbidden without right)."""
    stmt = select(S.c.id, S.c.client_id, S.c.service_type_code, S.c.status).where(S.c.id == service_id)
    if lock:
        stmt = stmt.with_for_update()
    row = conn.execute(stmt).first() if isinstance(service_id, int) and not isinstance(service_id, bool) else None
    if row is None or not (p.is_staff and p.in_scope(row.client_id)):
        raise NotFound()
    allow(p.allows(module, action, row.client_id))
    require(row.service_type_code == EXECUTION, "err_not_execution")
    if writing:
        require(row.status != "archived", "err_service_archived")
    return dict(row._mapping)


def _int_id(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise NotFound()
    return value


def _text(value: Any, max_len: int, code: str, *, required: bool = False) -> str:
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise DomainError(code)
    value = value.strip()
    require(len(value) <= max_len, code)
    if required:
        require(bool(value), code)
    return value


def _amount(value: Any, code: str = "err_amount", *, allow_zero: bool = False) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise DomainError(code)
    require(value >= 0 if allow_zero else value > 0, "err_amount_positive")
    require(value <= MAX_PT, "err_amount_range")
    return value


def _reason(reason: Any) -> str:
    return _text(reason, 2000, "err_reason_required", required=True)


def _net_linked_for(conn: Connection, column, ident: int) -> int:
    return int(conn.execute(select(func.coalesce(func.sum(AL.c.amount_pt), 0)).where(column == ident)).scalar_one())


def _is_reversed(conn: Connection, table, ident: int) -> bool:
    return conn.execute(select(exists().where(table.c.reverses_id == ident))).scalar_one()


# =====================================================================================  templates
def list_templates() -> list[dict]:
    """Active estimate templates (static, non-sensitive catalogue)."""
    T, TL = m.estimate_templates, m.estimate_template_lines
    stmt = (select(T.c.id, T.c.code, T.c.version, T.c.name_ar, T.c.name_en,
                   select(func.count()).where(TL.c.template_id == T.c.id).scalar_subquery().label("line_count"))
            .where(T.c.is_active).order_by(T.c.code, T.c.version.desc()))
    return db.read(lambda c: db.rows(c, stmt), label="settlement.templates")


def get_template(template_id: int) -> dict:
    """``{"header": {...}, "lines": [...]}`` of an active template; :class:`NotFound` otherwise."""
    T, TL = m.estimate_templates, m.estimate_template_lines
    template_id = _int_id(template_id)

    def work(c: Connection) -> dict:
        head = c.execute(select(T).where(T.c.id == template_id, T.c.is_active)).first()
        if head is None:
            raise NotFound()
        lines = db.rows(c, select(TL).where(TL.c.template_id == template_id).order_by(TL.c.line_no))
        return {"header": dict(head._mapping), "lines": lines}

    return db.read(work, label="settlement.template")


# =====================================================================================  estimates
def estimate_totals(lines: Iterable[dict]) -> dict:
    """Pure: ``{"total_pt", "eligible_pt", "excluded_pt"}`` — each line rounded half-up to the piastre."""
    total = eligible = 0
    for ln in lines:
        value = line_total_pt(ln.get("quantity"), ln.get("unit_rate_pt"), ln.get("lump_sum_pt"))
        total += value
        if ln.get("supervision_eligible", True):
            eligible += value
    return {"total_pt": total, "eligible_pt": eligible, "excluded_pt": total - eligible}


def _clean_lines(conn: Connection, lines: Any) -> list[dict]:
    """Validate draft lines with friendly codes before the DB CHECK (qty × rate XOR lump sum) sees them."""
    require(isinstance(lines, (list, tuple)), "err_estimate_lines")
    require(len(lines) <= MAX_LINES, "err_too_many_lines")
    out, seen = [], set()
    for raw in lines:
        require(isinstance(raw, dict), "err_estimate_lines")
        no = raw.get("line_no")
        if isinstance(no, bool) or not isinstance(no, int) or not 1 <= no <= 32767 or no in seen:
            raise DomainError("err_line_no", line_no=no)
        seen.add(no)
        desc = _text(raw.get("description"), 200, "err_line_description", required=True)
        unit = _text(raw.get("unit"), 20, "err_line_unit")
        notes = _text(raw.get("notes"), 300, "err_notes")
        cat = raw.get("category_id")
        if cat is not None and (isinstance(cat, bool) or not isinstance(cat, int)):
            raise DomainError("err_category", line_no=no)
        qty, rate, lump = raw.get("quantity"), raw.get("unit_rate_pt"), raw.get("lump_sum_pt")
        if qty is not None:
            if isinstance(qty, (bool, float)) or not isinstance(qty, (int, Decimal, str)):
                raise DomainError("err_line_quantity", line_no=no)
            try:
                qty = Decimal(qty)
            except InvalidOperation:
                raise DomainError("err_line_quantity", line_no=no)
            exp = qty.as_tuple().exponent
            if not qty.is_finite() or qty < 0 or qty > MAX_QTY or (isinstance(exp, int) and exp < -3):
                raise DomainError("err_line_quantity", line_no=no)
        for value in (rate, lump):
            if value is not None and (isinstance(value, bool) or not isinstance(value, int)
                                      or not 0 <= value <= MAX_PT):
                raise DomainError("err_line_amount", line_no=no)
        if (qty is None) != (rate is None):
            raise DomainError("err_line_qty_rate", line_no=no)
        if qty is not None and lump is not None:
            raise DomainError("err_line_qty_xor_lump", line_no=no)
        if line_total_pt(qty, rate, lump) > MAX_PT:
            raise DomainError("err_amount_range", line_no=no)
        eligible = raw.get("supervision_eligible", True)
        require(isinstance(eligible, bool), "err_eligible")
        out.append({"line_no": no, "category_id": cat, "description": desc, "unit": unit, "quantity": qty,
                    "unit_rate_pt": rate, "lump_sum_pt": lump, "supervision_eligible": eligible, "notes": notes})
    cats = {ln["category_id"] for ln in out if ln["category_id"] is not None}
    if cats:
        ok = set(conn.execute(select(m.expense_categories.c.id).where(
            m.expense_categories.c.id.in_(cats), m.expense_categories.c.service_type_code == EXECUTION)).scalars())
        bad = sorted(cats - ok)
        if bad:
            raise DomainError("err_category", line_no=next(ln["line_no"] for ln in out if ln["category_id"] in bad))
    return sorted(out, key=lambda ln: ln["line_no"])


def _estimate(conn: Connection, p: Principal, estimate_id: int, action: str, *, lock: bool = False) -> tuple[dict, dict]:
    """(estimate row, service ctx) with scope + permission checks; optional row lock."""
    estimate_id = _int_id(estimate_id)
    stmt = select(E).where(E.c.id == estimate_id)
    row = conn.execute(stmt).first()
    if row is None:
        raise NotFound()
    svc = _service(conn, p, row.service_id, "estimates", action, lock=lock, writing=action != "read")
    if lock:
        row = conn.execute(stmt.with_for_update()).first()
    return dict(row._mapping), svc


def _lines(conn: Connection, estimate_id: int) -> list[dict]:
    return db.rows(conn, select(EL).where(EL.c.estimate_id == estimate_id).order_by(EL.c.line_no))


def _audit_lines(lines: list[dict]) -> list[dict]:
    keys = ("line_no", "category_id", "description", "unit", "quantity", "unit_rate_pt", "lump_sum_pt",
            "supervision_eligible")
    return [{k: ln.get(k) for k in keys} for ln in lines]


def create_estimate(p: Principal, service_id: int, *, template_id: int | None = None, title: str = "",
                    notes: str = "", copy_from_estimate_id: int | None = None,
                    idempotency_key: str | None = None) -> dict:
    """New draft version (next number) seeded from a template or copied from another version of the SAME service.

    Returns ``{"estimate_id", "version"}``.
    """
    service_id = _int_id(service_id)
    title = _text(title, 160, "err_estimate_title")
    notes = _text(notes, 5000, "err_notes")
    require(template_id is None or copy_from_estimate_id is None, "err_estimate_source")

    def work(tx: Tx) -> dict:
        c = tx.conn
        # Locking the service row serializes version numbering for this service.
        svc = _service(c, p, service_id, "estimates", "create", lock=True, writing=True)
        lines: list[dict] = []
        if template_id is not None:
            TL = m.estimate_template_lines
            ok = c.execute(select(m.estimate_templates.c.id).where(
                m.estimate_templates.c.id == _int_id(template_id), m.estimate_templates.c.is_active)).first()
            require(ok is not None, "err_template")
            for tl in c.execute(select(TL).where(TL.c.template_id == template_id).order_by(TL.c.line_no)):
                lines.append({"line_no": tl.line_no, "category_id": tl.category_id, "description": tl.description_ar,
                              "unit": tl.unit, "quantity": None, "unit_rate_pt": None, "lump_sum_pt": None,
                              "supervision_eligible": tl.supervision_eligible, "notes": ""})
        elif copy_from_estimate_id is not None:
            src = c.execute(select(E.c.id, E.c.service_id).where(E.c.id == _int_id(copy_from_estimate_id))).first()
            require(src is not None and src.service_id == service_id, "err_estimate_source")
            lines = [{k: ln[k] for k in ("line_no", "category_id", "description", "unit", "quantity", "unit_rate_pt",
                                         "lump_sum_pt", "supervision_eligible", "notes")}
                     for ln in _lines(c, src.id)]
        version = int(c.execute(select(func.coalesce(func.max(E.c.version), 0)).where(E.c.service_id == service_id))
                      .scalar_one()) + 1
        eid = c.execute(insert(E).values(
            client_id=svc["client_id"], service_id=service_id, service_type_code=EXECUTION, version=version,
            template_id=template_id, title=title, notes=notes, created_by=p.id).returning(E.c.id)).scalar_one()
        if lines:
            c.execute(insert(EL), [{**ln, "estimate_id": eid} for ln in lines])
        tx.audit("estimate.created", "estimate", eid, client_id=svc["client_id"],
                 after={"service_id": service_id, "version": version, "template_id": template_id,
                        "copied_from": copy_from_estimate_id, "title": title, "lines": len(lines),
                        **estimate_totals(lines)})
        log.info("estimate.created", estimate=eid, service=service_id, version=version, actor=actor_ref(p.id))
        return {"estimate_id": eid, "version": version}

    return write(p, "estimate.create", work, idempotency_key=idempotency_key)


def update_estimate_draft(p: Principal, estimate_id: int, *, title: str, notes: str, lines: list[dict],
                          row_version: int) -> dict:
    """Replace a draft's header text and all lines (optimistic ``row_version``). Returns ``{"row_version", **totals}``."""
    title = _text(title, 160, "err_estimate_title")
    notes = _text(notes, 5000, "err_notes")

    def work(tx: Tx) -> dict:
        c = tx.conn
        est, svc = _estimate(c, p, estimate_id, "edit", lock=True)
        require(est["status"] == "draft", "err_estimate_not_draft")
        if est["row_version"] != row_version:
            raise Conflict("err_conflict")
        clean = _clean_lines(c, lines)
        before_lines = _lines(c, est["id"])
        c.execute(delete(EL).where(EL.c.estimate_id == est["id"]))
        if clean:
            c.execute(insert(EL), [{**ln, "estimate_id": est["id"]} for ln in clean])
        c.execute(update(E).where(E.c.id == est["id"]).values(title=title, notes=notes,
                                                               row_version=E.c.row_version + 1))
        totals = estimate_totals(clean)
        tx.audit("estimate.updated", "estimate", est["id"], client_id=svc["client_id"],
                 before={"title": est["title"], "lines": _audit_lines(before_lines), **estimate_totals(before_lines)},
                 after={"title": title, "lines": _audit_lines(clean), **totals})
        log.info("estimate.updated", estimate=est["id"], lines=len(clean), actor=actor_ref(p.id))
        return {"row_version": est["row_version"] + 1, **totals}

    return write(p, "estimate.update", work)


def accept_estimate(p: Principal, estimate_id: int, reason: str = "") -> dict:
    """Accept a draft; the currently accepted version (if any) becomes ``superseded`` — reason required then.

    Returns ``{"estimate_id", "superseded_id"}``.
    """
    reason = _text(reason, 2000, "err_reason_required")

    def work(tx: Tx) -> dict:
        c = tx.conn
        est, svc = _estimate(c, p, estimate_id, "correct", lock=True)
        require(est["status"] == "draft", "err_estimate_not_draft")
        lines = _lines(c, est["id"])
        require(bool(lines), "err_estimate_empty")
        prev = c.execute(select(E.c.id, E.c.version).where(E.c.service_id == est["service_id"],
                                                           E.c.status == "accepted").with_for_update()).first()
        if prev is not None:
            require(bool(reason), "err_reason_required")
            # Supersede first: the partial unique index allows one accepted version per service.
            c.execute(update(E).where(E.c.id == prev.id).values(status="superseded"))
            tx.audit("estimate.superseded", "estimate", prev.id, client_id=svc["client_id"],
                     before={"status": "accepted"}, after={"status": "superseded", "by_estimate": est["id"]},
                     reason=reason)
        c.execute(update(E).where(E.c.id == est["id"]).values(status="accepted", accepted_by=p.id,
                                                              accepted_at=utc_now(),
                                                              row_version=E.c.row_version + 1))
        tx.audit("estimate.accepted", "estimate", est["id"], client_id=svc["client_id"],
                 before={"status": "draft"},
                 after={"status": "accepted", "version": est["version"], **estimate_totals(lines),
                        "supersedes": prev.id if prev else None}, reason=reason)
        log.info("estimate.accepted", estimate=est["id"], superseded=prev.id if prev else None, actor=actor_ref(p.id))
        return {"estimate_id": est["id"], "superseded_id": prev.id if prev else None}

    return write(p, "estimate.accept", work)


def discard_estimate(p: Principal, estimate_id: int, reason: str = "") -> dict:
    """Discard a draft version (kept for history, never deleted). Returns ``{"estimate_id"}``."""
    reason = _text(reason, 2000, "err_reason_required")

    def work(tx: Tx) -> dict:
        c = tx.conn
        est, svc = _estimate(c, p, estimate_id, "edit", lock=True)
        require(est["status"] == "draft", "err_estimate_not_draft")
        c.execute(update(E).where(E.c.id == est["id"]).values(status="discarded", row_version=E.c.row_version + 1))
        tx.audit("estimate.discarded", "estimate", est["id"], client_id=svc["client_id"],
                 before={"status": "draft"}, after={"status": "discarded"}, reason=reason)
        log.info("estimate.discarded", estimate=est["id"], actor=actor_ref(p.id))
        return {"estimate_id": est["id"]}

    return write(p, "estimate.discard", work)


def list_estimates(p: Principal, service_id: int) -> list[dict]:
    """All versions of a service (newest first) with totals."""
    service_id = _int_id(service_id)

    def work(c: Connection) -> list[dict]:
        _service(c, p, service_id, "estimates", "read")
        heads = db.rows(c, select(E).where(E.c.service_id == service_id).order_by(E.c.version.desc()))
        all_lines = db.rows(c, select(EL).where(EL.c.estimate_id.in_([h["id"] for h in heads]))) if heads else []
        for h in heads:
            mine = [ln for ln in all_lines if ln["estimate_id"] == h["id"]]
            h.update(estimate_totals(mine), line_count=len(mine))
        return heads

    return db.read(work, label="estimate.list")


def get_estimate(p: Principal, estimate_id: int) -> dict:
    """``{"header": {...}, "lines": [... + line_total_pt], "totals": {...}}``."""

    def work(c: Connection) -> dict:
        est, _ = _estimate(c, p, estimate_id, "read")
        lines = _lines(c, est["id"])
        for ln in lines:
            ln["line_total_pt"] = line_total_pt(ln["quantity"], ln["unit_rate_pt"], ln["lump_sum_pt"])
        return {"header": est, "lines": lines, "totals": estimate_totals(lines)}

    return db.read(work, label="estimate.get")


# =====================================================================================  suppliers
def _supplier_fields(name: Any, phone: Any, notes: Any, kind: Any) -> dict:
    require(kind in m.SUPPLIER_KINDS, "err_supplier_kind")
    return {"name": _text(name, 160, "err_supplier_name", required=True), "phone": _text(phone, 40, "err_phone"),
            "notes": _text(notes, 5000, "err_notes"), "kind": kind}


def create_supplier(p: Principal, name: str, phone: str = "", notes: str = "", *, kind: str = "supplier",
                    idempotency_key: str | None = None) -> dict:
    """Shared master data; needs ``settlement.create`` on at least one client. Returns ``{"supplier_id"}``."""
    allow(p.is_staff and p.allows("settlement", "create"))
    vals = _supplier_fields(name, phone, notes, kind)

    def work(tx: Tx) -> dict:
        sid = tx.conn.execute(insert(SUP).values(**vals, created_by=p.id).returning(SUP.c.id)).scalar_one()
        tx.audit("supplier.created", "supplier", sid, after={"kind": vals["kind"], "has_phone": bool(vals["phone"])})
        log.info("supplier.created", supplier=sid, actor=actor_ref(p.id))
        return {"supplier_id": sid}

    return write(p, "supplier.create", work, idempotency_key=idempotency_key)


def update_supplier(p: Principal, supplier_id: int, *, name: str, phone: str = "", notes: str = "",
                    kind: str = "supplier", is_active: bool = True) -> dict:
    """Edit / (de)activate a supplier; needs ``settlement.correct`` on at least one client."""
    allow(p.is_staff and p.allows("settlement", "correct"))
    supplier_id = _int_id(supplier_id)
    vals = _supplier_fields(name, phone, notes, kind)
    require(isinstance(is_active, bool), "err_supplier_name")

    def work(tx: Tx) -> dict:
        before = lock_row(tx.conn, SUP, supplier_id)
        if before is None:
            raise NotFound()
        tx.conn.execute(update(SUP).where(SUP.c.id == supplier_id).values(**vals, is_active=is_active))
        changed = sorted(k for k in (*vals, "is_active") if before[k] != {**vals, "is_active": is_active}[k])
        tx.audit("supplier.updated", "supplier", supplier_id,
                 before={"kind": before["kind"], "is_active": before["is_active"]},
                 after={"kind": kind, "is_active": is_active, "changed": changed})
        log.info("supplier.updated", supplier=supplier_id, actor=actor_ref(p.id))
        return {"supplier_id": supplier_id}

    return write(p, "supplier.update", work)


def list_suppliers(p: Principal, *, include_inactive: bool = False) -> list[dict]:
    """Staff-only supplier list (never published to clients); needs ``settlement.read`` on some client."""
    allow(p.is_staff and p.allows("settlement", "read"))
    stmt = select(SUP.c.id, SUP.c.name, SUP.c.kind, SUP.c.phone, SUP.c.notes, SUP.c.is_active).order_by(SUP.c.name)
    if not include_inactive:
        stmt = stmt.where(SUP.c.is_active)
    return db.read(lambda c: db.rows(c, stmt), label="supplier.list")


# =====================================================================================  obligations
def _clean_obligation(spec: dict) -> dict:
    d = spec.get("obligation_date")
    require(isinstance(d, date), "err_date")
    eligible, borne = spec.get("supervision_eligible", True), spec.get("client_borne", True)
    require(isinstance(eligible, bool) and isinstance(borne, bool), "err_eligible")
    require(borne or not eligible, "err_eligible")          # only client-borne items can carry the fee
    cat = spec.get("category_id")
    if cat is not None and (isinstance(cat, bool) or not isinstance(cat, int)):
        raise DomainError("err_category")
    sup = spec.get("supplier_id")
    if isinstance(sup, bool) or not isinstance(sup, int):
        raise DomainError("err_supplier")
    return {"supplier_id": sup, "approved_on": d, "amount_pt": _amount(spec.get("amount_pt")),
            "description": _text(spec.get("description"), 200, "err_description", required=True),
            "supervision_eligible": eligible, "client_borne": borne, "category_id": cat}


def _insert_obligation(tx: Tx, p: Principal, svc: dict, vals: dict, idempotency_key: str | None) -> int:
    c = tx.conn
    sup = c.execute(select(SUP.c.is_active).where(SUP.c.id == vals["supplier_id"])).first()
    require(sup is not None and sup.is_active, "err_supplier")
    if vals["category_id"] is not None:
        ok = c.execute(select(m.expense_categories.c.id).where(m.expense_categories.c.id == vals["category_id"],
                                                               m.expense_categories.c.service_type_code == EXECUTION))
        require(ok.first() is not None, "err_category")
    oid = c.execute(insert(OB).values(**vals, client_id=svc["client_id"], service_id=svc["id"],
                                      service_type_code=EXECUTION, created_by=p.id,
                                      idempotency_key=idempotency_key).returning(OB.c.id)).scalar_one()
    tx.audit("obligation.posted", "supplier_obligation", oid, client_id=svc["client_id"],
             after={**vals, "service_id": svc["id"]})
    log.info("obligation.posted", obligation=oid, service=svc["id"], amount_pt=vals["amount_pt"],
             actor=actor_ref(p.id))
    return oid


def post_obligation(p: Principal, service_id: int, *, supplier_id: int, obligation_date: date, amount_pt: int,
                    description: str, supervision_eligible: bool = True, client_borne: bool = True,
                    category_id: int | None = None, idempotency_key: str | None = None) -> dict:
    """Record an approved supplier/contractor charge on an execution service (``settlement.create``).

    Returns ``{"obligation_id"}``. Posting = approval (``approved_on`` = ``obligation_date``).
    """
    service_id = _int_id(service_id)
    vals = _clean_obligation({"supplier_id": supplier_id, "obligation_date": obligation_date, "amount_pt": amount_pt,
                              "description": description, "supervision_eligible": supervision_eligible,
                              "client_borne": client_borne, "category_id": category_id})
    key = (idempotency_key or "").strip()[:64] or None

    def work(tx: Tx) -> dict:
        svc = _service(tx.conn, p, service_id, "settlement", "create", writing=True)
        return {"obligation_id": _insert_obligation(tx, p, svc, vals, key)}

    return write(p, "obligation.post", work, idempotency_key=key)


def _obligation(conn: Connection, p: Principal, obligation_id: int, action: str, *, lock: bool) -> tuple[dict, dict]:
    obligation_id = _int_id(obligation_id)
    row = conn.execute(select(OB.c.service_id).where(OB.c.id == obligation_id)).first()
    if row is None:
        raise NotFound()
    svc = _service(conn, p, row.service_id, "settlement", action, writing=action != "read")
    ob = lock_row(conn, OB, obligation_id) if lock else dict(
        conn.execute(select(OB).where(OB.c.id == obligation_id)).one()._mapping)
    return ob, svc


def _live_links(conn: Connection, where) -> list[dict]:
    """Original allocations not yet reversed (each joined with its obligation's client)."""
    R = AL.alias("r")
    stmt = (select(AL.c.id, AL.c.obligation_id, AL.c.expense_id, AL.c.service_id, AL.c.amount_pt, AL.c.created_by,
                   OB.c.client_id)
            .join(OB, OB.c.id == AL.c.obligation_id)
            .where(where, AL.c.entry_type == "original", ~exists().where(R.c.reverses_id == AL.c.id))
            .order_by(AL.c.id))
    return db.rows(conn, stmt)


def _reverse_links(tx: Tx, links: list[dict], reason: str, cause: str) -> int:
    for ln in links:
        rid = tx.conn.execute(insert(AL).values(
            obligation_id=ln["obligation_id"], expense_id=ln["expense_id"], service_id=ln["service_id"],
            amount_pt=-ln["amount_pt"], entry_type="reversal", reverses_id=ln["id"], reason=reason,
            created_by=tx.actor_id or ln["created_by"]).returning(AL.c.id)).scalar_one()
        tx.audit("payment_link.reversed", "supplier_payment", rid, client_id=ln["client_id"],
                 before={"allocation_id": ln["id"], "obligation_id": ln["obligation_id"],
                         "expense_id": ln["expense_id"], "amount_pt": ln["amount_pt"]},
                 after={"reversal_id": rid, "cause": cause}, reason=reason)
        log.info("payment_link.reversed", allocation=ln["id"], reversal=rid, cause=cause,
                 actor=actor_ref(tx.actor_id))
    return len(links)


def void_obligation(p: Principal, obligation_id: int, reason: str, replacement: dict | None = None) -> dict:
    """Reverse an obligation (``settlement.correct``), releasing its payment links in the same transaction.

    ``replacement`` (optional) = keyword fields of :func:`post_obligation` (without ``service_id``); it is posted
    on the same service in the same transaction. Released payments stay posted and become linkable again.
    Returns ``{"reversal_id", "replacement_id", "links_reversed"}``.
    """
    reason = _reason(reason)
    rep = _clean_obligation(replacement) if replacement is not None else None

    def work(tx: Tx) -> dict:
        c = tx.conn
        ob, svc = _obligation(c, p, obligation_id, "correct", lock=True)
        require(ob["entry_type"] == "original" and not _is_reversed(c, OB, ob["id"]), "err_already_reversed")
        n = _reverse_links(tx, _live_links(c, AL.c.obligation_id == ob["id"]), reason, "obligation_void")
        rid = c.execute(insert(OB).values(
            client_id=ob["client_id"], service_id=ob["service_id"], service_type_code=EXECUTION,
            supplier_id=ob["supplier_id"], category_id=ob["category_id"], description=ob["description"],
            amount_pt=-ob["amount_pt"], approved_on=ob["approved_on"], supervision_eligible=ob["supervision_eligible"],
            client_borne=ob["client_borne"], entry_type="reversal", reverses_id=ob["id"], reason=reason,
            created_by=p.id).returning(OB.c.id)).scalar_one()
        tx.audit("obligation.voided", "supplier_obligation", ob["id"], client_id=ob["client_id"],
                 before={"amount_pt": ob["amount_pt"], "supplier_id": ob["supplier_id"]},
                 after={"reversal_id": rid, "links_reversed": n}, reason=reason)
        log.info("obligation.voided", obligation=ob["id"], reversal=rid, links=n, actor=actor_ref(p.id))
        new_id = _insert_obligation(tx, p, svc, rep, None) if rep else None
        return {"reversal_id": rid, "replacement_id": new_id, "links_reversed": n}

    return write(p, "obligation.void", work)


# =====================================================================================  payment links
def link_payment(p: Principal, obligation_id: int, expense_id: int, amount_pt: int,
                 idempotency_key: str | None = None) -> dict:
    """Link (part of) a posted daily expense to an obligation of the SAME service (``settlement.create``).

    Caps (under row locks): net links of the expense ≤ expense amount; of the obligation ≤ obligation amount.
    Returns ``{"allocation_id"}``.
    """
    amount_pt = _amount(amount_pt)
    expense_id = _int_id(expense_id)

    def work(tx: Tx) -> dict:
        c = tx.conn
        ob, svc = _obligation(c, p, obligation_id, "create", lock=True)
        require(ob["entry_type"] == "original" and not _is_reversed(c, OB, ob["id"]), "err_obligation_void")
        ex = lock_row(c, EX, expense_id)
        if ex is None or not (p.in_scope(ex["client_id"])):
            raise NotFound()
        require(ex["service_id"] == ob["service_id"], "err_link_service")
        require(ex["entry_type"] == "original" and not _is_reversed(c, EX, ex["id"]), "err_expense_reversed")
        require(ex["funding"] == ("client" if ob["client_borne"] else "fees"), "err_link_funding")
        require(ex["supervision_eligible"] == ob["supervision_eligible"], "err_link_eligibility")
        # Re-read the net sums AFTER taking both locks (READ COMMITTED: fresh snapshot per statement).
        exp_left = ex["amount_pt"] - _net_linked_for(c, AL.c.expense_id, ex["id"])
        ob_left = ob["amount_pt"] - _net_linked_for(c, AL.c.obligation_id, ob["id"])
        if amount_pt > exp_left or amount_pt > ob_left:
            raise DomainError("err_over_allocated", remaining_pt=max(0, min(exp_left, ob_left)))
        aid = c.execute(insert(AL).values(obligation_id=ob["id"], expense_id=ex["id"], service_id=ob["service_id"],
                                          amount_pt=amount_pt, created_by=p.id).returning(AL.c.id)).scalar_one()
        tx.audit("payment_link.created", "supplier_payment", aid, client_id=svc["client_id"],
                 after={"obligation_id": ob["id"], "expense_id": ex["id"], "amount_pt": amount_pt})
        log.info("payment_link.created", allocation=aid, obligation=ob["id"], expense=ex["id"], amount_pt=amount_pt,
                 actor=actor_ref(p.id))
        return {"allocation_id": aid}

    return write(p, "payment_link.create", work, idempotency_key=idempotency_key)


def unlink_payment(p: Principal, allocation_id: int, reason: str) -> dict:
    """Reverse one payment link (``settlement.correct``). Returns ``{"reversal_id"}``."""
    reason = _reason(reason)
    allocation_id = _int_id(allocation_id)

    def work(tx: Tx) -> dict:
        c = tx.conn
        row = c.execute(select(AL.c.obligation_id, AL.c.entry_type).where(AL.c.id == allocation_id)).first()
        if row is None:
            raise NotFound()
        _obligation(c, p, row.obligation_id, "correct", lock=True)   # serializes with link_payment
        live = _live_links(c, AL.c.id == allocation_id)
        require(row.entry_type == "original" and bool(live), "err_already_reversed")
        _reverse_links(tx, live, reason, "unlink")
        rid = c.execute(select(AL.c.id).where(AL.c.reverses_id == allocation_id)).scalar_one()
        return {"reversal_id": rid}

    return write(p, "payment_link.reverse", work)


def reverse_links_for_expense(tx: Tx, expense_id: int, reason: str) -> int:
    """HOOK for ``app.ledger``: release every live link of an expense being voided, inside the caller's tx.

    No permission checks (the caller already authorized the void). Records one audit event per reversed link and
    returns how many links were reversed.
    """
    lock_row(tx.conn, EX, expense_id)       # usually already locked by the caller; harmless re-lock
    return _reverse_links(tx, _live_links(tx.conn, AL.c.expense_id == expense_id),
                          (reason or "").strip() or "expense voided", "expense_void")


# =====================================================================================  reads
def list_obligations(p: Principal, service_id: int) -> list[dict]:
    """Original obligations of a service with ``linked_pt`` / ``outstanding_pt`` (net of corrections)."""
    service_id = _int_id(service_id)
    R = OB.alias("r")

    def work(c: Connection) -> list[dict]:
        _service(c, p, service_id, "settlement", "read")
        linked = (select(func.coalesce(func.sum(AL.c.amount_pt), 0)).where(AL.c.obligation_id == OB.c.id)
                  .scalar_subquery())
        stmt = (select(OB.c.id, OB.c.supplier_id, SUP.c.name.label("supplier_name"), SUP.c.kind.label("supplier_kind"),
                       OB.c.approved_on, OB.c.description, OB.c.amount_pt, OB.c.category_id,
                       OB.c.supervision_eligible, OB.c.client_borne, OB.c.created_by, OB.c.created_at,
                       R.c.id.label("reversal_id"), R.c.reason.label("void_reason"),
                       func.coalesce(R.c.amount_pt, 0).label("reversed_pt"), linked.label("linked_pt"))
                .join(SUP, SUP.c.id == OB.c.supplier_id)
                .outerjoin(R, R.c.reverses_id == OB.c.id)
                .where(OB.c.service_id == service_id, OB.c.entry_type == "original")
                .order_by(OB.c.approved_on, OB.c.id))
        out = []
        for r in db.rows(c, stmt):
            net = r["amount_pt"] + r.pop("reversed_pt")
            r["voided"] = r["reversal_id"] is not None
            r["net_pt"] = net
            r["linked_pt"] = int(r["linked_pt"])
            r["outstanding_pt"] = net - r["linked_pt"]
            out.append(r)
        return out

    return db.read(work, label="obligation.list")


def _expense_view(p: Principal, client_id: int) -> str | None:
    """How much expense detail ``p`` may see on this client: None (no expenses.read), "own" or "all".

    Settlement read alone must not reveal expense rows (payee/amount/method) — that is the expenses grant.
    """
    if not p.allows("expenses", "read", client_id):
        return None
    return p.record_scope("expenses", client_id)


def list_payment_links(p: Principal, service_id: int) -> list[dict]:
    """Live (not reversed) payment links of a service, with expense date/amount (for the settlement screen).

    Expense date/amount are only filled in where the principal may read that expense (else ``None``).
    """
    service_id = _int_id(service_id)

    def work(c: Connection) -> list[dict]:
        svc = _service(c, p, service_id, "settlement", "read")
        links = _live_links(c, AL.c.service_id == service_id)
        if not links:
            return []
        view = _expense_view(p, svc["client_id"])
        exp = {r["id"]: r for r in db.rows(c, select(EX.c.id, EX.c.business_date, EX.c.amount_pt, EX.c.created_by)
                                           .where(EX.c.id.in_({ln["expense_id"] for ln in links})))}

        def visible(eid: int) -> bool:
            return view == "all" or (view == "own" and exp[eid]["created_by"] == p.id)

        return [{"allocation_id": ln["id"], "obligation_id": ln["obligation_id"], "expense_id": ln["expense_id"],
                 "amount_pt": ln["amount_pt"],
                 "expense_date": exp[ln["expense_id"]]["business_date"] if visible(ln["expense_id"]) else None,
                 "expense_amount_pt": exp[ln["expense_id"]]["amount_pt"] if visible(ln["expense_id"]) else None}
                for ln in links]

    return db.read(work, label="payment_link.list")


def unlinked_execution_expenses(p: Principal, service_id: int) -> list[dict]:
    """Posted, non-reversed client- or fee-funded expenses of the service with an unlinked remainder (link form).

    Requires ``expenses.read`` on the client in addition to settlement read; an ``own`` record scope only lists
    the principal's own expenses.
    """
    service_id = _int_id(service_id)
    R = EX.alias("r")

    def work(c: Connection) -> list[dict]:
        svc = _service(c, p, service_id, "settlement", "read")
        view = _expense_view(p, svc["client_id"])
        if view is None:
            return []
        linked = (select(func.coalesce(func.sum(AL.c.amount_pt), 0)).where(AL.c.expense_id == EX.c.id)
                  .scalar_subquery())
        stmt = (select(EX.c.id, EX.c.business_date, EX.c.amount_pt, EX.c.funding, EX.c.supervision_eligible,
                       EX.c.category_id, EX.c.method, EX.c.payee, linked.label("linked_pt"))
                .where(EX.c.service_id == service_id, EX.c.entry_type == "original",
                       EX.c.funding.in_(("client", "fees")), ~exists().where(R.c.reverses_id == EX.c.id))
                .order_by(EX.c.business_date, EX.c.id))
        if view == "own":
            stmt = stmt.where(EX.c.created_by == p.id)
        out = []
        for r in db.rows(c, stmt):
            r["linked_pt"] = int(r["linked_pt"])
            r["remaining_pt"] = r["amount_pt"] - r["linked_pt"]
            if r["remaining_pt"] > 0:
                out.append(r)
        return out

    return db.read(work, label="expense.unlinked")


__all__ = [
    "list_templates", "get_template", "estimate_totals", "create_estimate", "update_estimate_draft",
    "accept_estimate", "discard_estimate", "list_estimates", "get_estimate", "create_supplier", "update_supplier",
    "list_suppliers", "post_obligation", "void_obligation", "link_payment", "unlink_payment",
    "reverse_links_for_expense", "list_obligations", "list_payment_links", "unlinked_execution_expenses",
]
