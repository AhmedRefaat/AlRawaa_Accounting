"""
Read models and business formulas (contract §2, §3, §5) — every number the UI shows comes from here.

Three layers, kept separate on purpose
--------------------------------------
1. **Formula layer** (pure, no DB, unit-tested): :class:`ServiceTotals` holds the *net-of-reversal* sums of
   one service as of a date, and small functions turn them into the contract figures (cash balance, fee
   entitlement, outstanding fees, estimated fee margin, realized fee cash, pass-through remaining, supplier
   outstanding, execution client position, company result). Every component is returned next to the
   result — nothing disputed is silently netted away.
2. **SQL aggregation layer**: one grouped query per screen (no N+1). Reversal rows carry negative amounts,
   so ``SUM`` already yields the net figure; attributes that decide a bucket (purpose, funding, eligibility)
   are taken from the *original* row so a correction always lands in the same bucket as what it corrects.
   Authorization is part of the SQL ``WHERE`` (client scope, per-client overrides and own-record scope)
   so out-of-scope rows are never fetched.
3. **Projection layer**: returns only the field groups (= permission modules) the principal may read *for
   that client* — hidden values are absent from the dict, never zero. Derived values are shown only when
   all their inputs are visible (e.g. outstanding fees needs agreements + fee_margin + fees_received).

Labels follow the contract wording ("cash balance is not fee margin"); keys live in
``app/locales/{ar,en}.reports.json``.
"""

from __future__ import annotations

import csv
import io
import re
from dataclasses import asdict, dataclass, fields
from datetime import date
from typing import Any, Iterable

from sqlalchemy import Date, String, and_, case, cast, exists, false, func, literal, or_, select, true
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.engine import Connection

from app import db
from app import models as m
from app import projects
from app.config import cairo_today
from app.errors import Forbidden, NotFound, require
from app.logging_config import get_logger, timed
from app.money import normalize_digits, supervision_fee_pt
from app.permissions import NO_GRANT, PURPOSE_MODULE, Principal

log = get_logger("reports")

# =====================================================================================  1. formula layer


@dataclass(frozen=True)
class ServiceTotals:
    """Net-of-reversal sums for one service as of a date (all amounts in piastres)."""

    fees_received_pt: int = 0
    pass_through_received_pt: int = 0
    execution_received_pt: int = 0
    fee_borne_pt: int = 0                       # expenses borne from company fees
    client_borne_pt: int = 0                    # client-funded expenses on NON-execution services
    execution_paid_eligible_pt: int = 0         # client-funded execution costs inside the supervision basis
    execution_paid_excluded_pt: int = 0         # client-funded execution costs excluded from the basis
    approved_obligations_eligible_pt: int = 0   # approved, eligible, client-borne supplier obligations
    approved_obligations_client_borne_pt: int = 0
    approved_obligations_total_pt: int = 0
    linked_payments_pt: int = 0                 # daily expenses linked to obligations (net)
    standalone_execution_charges_pt: int = 0    # client-funded execution expenses minus their linked amounts
    opening_received_pt: int = 0                # informational: opening balances included above
    opening_paid_pt: int = 0
    first_transfer_date: date | None = None
    # agreement effective at the as-of date (None = no approved agreement → fees pending)
    fee_kind: str | None = None
    fixed_fee_pt: int | None = None
    rate_bp: int | None = None
    supervision_basis: str | None = None


def total_received(t: ServiceTotals) -> int:
    return t.fees_received_pt + t.pass_through_received_pt + t.execution_received_pt


def total_paid(t: ServiceTotals) -> int:
    return t.fee_borne_pt + t.client_borne_pt + t.execution_paid_eligible_pt + t.execution_paid_excluded_pt


def cash_balance(t: ServiceTotals) -> int:
    """Service cash balance = all received allocations − all paid expenses (not margin, not settlement)."""
    return total_received(t) - total_paid(t)


def supervision_basis_amount(t: ServiceTotals, basis: str | None = None) -> int:
    """Eligible paid execution costs ('paid') or eligible approved obligations ('approved')."""
    basis = basis or t.supervision_basis or "paid"
    if basis == "approved":
        return t.approved_obligations_eligible_pt
    return t.execution_paid_eligible_pt


def fee_entitlement(t: ServiceTotals, basis: str | None = None) -> int | None:
    """Agreed fixed fee, or round_half_up(basis × rate). ``None`` when no agreement is approved."""
    if t.fee_kind == "fixed":
        return int(t.fixed_fee_pt or 0)
    if t.fee_kind == "supervision":
        return supervision_fee_pt(supervision_basis_amount(t, basis), int(t.rate_bp or 0))
    return None


def outstanding_fees(t: ServiceTotals) -> int | None:
    """Entitlement − fee receipts (negative = fee credit)."""
    ent = fee_entitlement(t)
    return None if ent is None else ent - t.fees_received_pt


def estimated_fee_margin(t: ServiceTotals) -> int | None:
    """Entitlement − expenses borne from fees."""
    ent = fee_entitlement(t)
    return None if ent is None else ent - t.fee_borne_pt


def realized_fee_cash(t: ServiceTotals) -> int:
    """Fee receipts − fee-borne cash expenses (a cash contribution, not accounting profit)."""
    return t.fees_received_pt - t.fee_borne_pt


def pass_through_remaining(t: ServiceTotals) -> int:
    """Client pass-through funds received − client-borne (non-execution) expenses."""
    return t.pass_through_received_pt - t.client_borne_pt


def supplier_outstanding(t: ServiceTotals) -> int:
    """Approved obligations − linked posted payments (net of corrections)."""
    return t.approved_obligations_total_pt - t.linked_payments_pt


def execution_client_position(t: ServiceTotals) -> int:
    """
    Accrual-style: approved client-borne obligations + standalone billable charges − execution funds received.
    Positive = client owes, negative = client credit. A payment linked to an obligation is counted once
    (inside the obligation), never again as a standalone charge. Supervision fee is a SEPARATE line.
    """
    return t.approved_obligations_client_borne_pt + t.standalone_execution_charges_pt - t.execution_received_pt


def first_transfer(receipts: Iterable[tuple[date, bool]]) -> date | None:
    """Earliest receipt date among ``(received_on, is_reversed)`` pairs, ignoring reversed receipts."""
    dates = [d for d, reversed_ in receipts if not reversed_ and d is not None]
    return min(dates) if dates else None


def company_result_figures(fee_margins: Iterable[int | None], overhead_pt: int,
                           unagreed_fee_borne_pt: int = 0) -> dict:
    """
    Company operating result = total fee margin across client services − overhead (counted once).
    Fee-borne costs of services without an approved agreement have no entitlement to net against; they are
    reported on their own line and still deducted (they are real company costs).
    """
    margins = [int(x) for x in fee_margins if x is not None]
    total_margin = sum(margins)
    return {"total_fee_margin_pt": total_margin, "unagreed_fee_borne_pt": int(unagreed_fee_borne_pt),
            "overhead_pt": int(overhead_pt), "services_counted": len(margins),
            "result_pt": total_margin - int(unagreed_fee_borne_pt) - int(overhead_pt)}


def compute(t: ServiceTotals) -> dict[str, Any]:
    """Every contract figure for one service (unprojected)."""
    out: dict[str, Any] = asdict(t)
    out.update({
        "total_received_pt": total_received(t),
        "total_paid_pt": total_paid(t),
        "cash_balance_pt": cash_balance(t),
        "agreement_pending": t.fee_kind is None,
        "entitlement_pt": fee_entitlement(t),
        "outstanding_fees_pt": outstanding_fees(t),
        "estimated_fee_margin_pt": estimated_fee_margin(t),
        "realized_fee_cash_pt": realized_fee_cash(t),
        "pass_through_remaining_pt": pass_through_remaining(t),
        "supplier_outstanding_pt": supplier_outstanding(t),
        "execution_client_position_pt": execution_client_position(t),
        "execution_paid_pt": t.execution_paid_eligible_pt + t.execution_paid_excluded_pt,
    })
    if t.fee_kind == "supervision":
        out["supervision_basis_pt"] = supervision_basis_amount(t)
        out["fee_paid_basis_pt"] = fee_entitlement(t, "paid")
        out["fee_approved_basis_pt"] = fee_entitlement(t, "approved")
    return out


# =====================================================================================  labels
# field -> locale key (UI shows t(LABELS[field])). Specific wording on purpose: cash ≠ margin ≠ settlement.
LABELS: dict[str, str] = {
    "cash_balance_pt": "rp_cash_balance",
    "total_received_pt": "rp_total_received",
    "total_paid_pt": "rp_total_paid",
    "fees_received_pt": "rp_fees_received",
    "pass_through_received_pt": "rp_pass_through_received",
    "execution_received_pt": "rp_execution_received",
    "fee_borne_pt": "rp_fee_borne",
    "client_borne_pt": "rp_client_borne",
    "execution_paid_eligible_pt": "rp_execution_paid_eligible",
    "execution_paid_excluded_pt": "rp_execution_paid_excluded",
    "execution_paid_pt": "rp_execution_paid",
    "entitlement_pt": "rp_entitlement_fixed",
    "supervision_basis_pt": "rp_supervision_basis",
    "fee_paid_basis_pt": "rp_fee_paid_basis",
    "fee_approved_basis_pt": "rp_fee_approved_basis",
    "outstanding_fees_pt": "rp_outstanding_fees",
    "estimated_fee_margin_pt": "rp_estimated_fee_margin",
    "realized_fee_cash_pt": "rp_realized_fee_cash",
    "pass_through_remaining_pt": "rp_pass_through_remaining",
    "first_transfer_date": "rp_first_transfer",
    "approved_obligations_total_pt": "rp_obligations_total",
    "approved_obligations_eligible_pt": "rp_obligations_eligible",
    "approved_obligations_client_borne_pt": "rp_obligations_client_borne",
    "linked_payments_pt": "rp_linked_payments",
    "supplier_outstanding_pt": "rp_supplier_outstanding",
    "standalone_execution_charges_pt": "rp_standalone_charges",
    "execution_client_position_pt": "rp_client_position",
    "opening_received_pt": "rp_opening_received",
    "opening_paid_pt": "rp_opening_paid",
    "agreement_pending": "rp_agreement_pending",
}
FORMULAS: dict[str, str] = {
    "cash_balance_pt": "rp_f_cash",
    "entitlement_pt": "rp_f_entitlement",
    "outstanding_fees_pt": "rp_f_outstanding",
    "estimated_fee_margin_pt": "rp_f_margin",
    "realized_fee_cash_pt": "rp_f_realized",
    "pass_through_remaining_pt": "rp_f_pass_through",
    "supplier_outstanding_pt": "rp_f_supplier",
    "execution_client_position_pt": "rp_f_client_position",
}


def labels_for(fee_kind: str | None) -> dict[str, str]:
    labels = dict(LABELS)
    if fee_kind == "supervision":
        labels["entitlement_pt"] = "rp_entitlement_supervision"
    return labels


# =====================================================================================  2. SQL helpers

_HARAKAT = "\u064b\u064c\u064d\u064e\u064f\u0650\u0651\u0652\u0670"
_AR_DIGITS = "٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹"
# SQL translate(): characters of FROM beyond the length of TO are deleted (tatweel + harakat).
_TR_FROM = "أإآٱةى" + _AR_DIGITS + "ـ" + _HARAKAT
_TR_TO = "ااااهي" + "01234567890123456789"
_PY_TR = str.maketrans({**{a: b for a, b in zip(_TR_FROM, _TR_TO)}, **{c: None for c in "ـ" + _HARAKAT}})


def normalize_search(text: str | None) -> str:
    """Arabic-aware search folding: alef variants → ا, ة → ه, ى → ي, no tatweel/harakat, ASCII digits, lower."""
    return re.sub(r"\s+", " ", normalize_digits(text or "").translate(_PY_TR)).strip().lower()


def _norm_sql(col):
    """SQL side of :func:`normalize_search` — ``daftar_fold`` (migration 0005) so trigram indexes are used."""
    return func.daftar_fold(col)


def _like_escape(s: str) -> str:
    return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def access_clause(p: Principal, module: str, client_col, *, action: str = "read", created_by_col=None):
    """
    SQL condition: rows of clients on which ``p`` may perform ``action`` in ``module``.

    Mirrors :meth:`Principal.grant`: the default grant applies to every in-scope client WITHOUT an override
    for the module; an override replaces it on its client. For record-scoped modules a grant with
    ``record_scope='own'`` adds ``created_by = p.id``. The company account is never in client scope.
    """
    if p.is_admin:
        return true()
    if not p.is_employee:
        return false()
    scope = p.scope_filter()
    overrides = {cid: g for (cid, mod), g in p.overrides.items() if mod == module and p.in_scope(cid)}

    def own(g, cond):
        if created_by_col is not None and g.record_scope == "own":
            return and_(cond, created_by_col == p.id)
        return cond

    conds = []
    default = p.defaults.get(module, NO_GRANT)
    if default.has(action) and (scope is None or scope):
        base = true() if scope is None else client_col.in_(sorted(scope))
        if overrides:
            base = and_(base, client_col.notin_(sorted(overrides)))
        conds.append(own(default, base))
    for cid, g in sorted(overrides.items()):
        if g.has(action):
            conds.append(own(g, client_col == cid))
    if not conds:
        return false()
    if p.company_client_id is not None:
        return and_(client_col != p.company_client_id, or_(*conds))
    return or_(*conds)


def _readable(p: Principal, module: str, client_id: int) -> bool:
    return p.allows(module, "read", client_id)


def _as_of(as_of: date | None) -> date:
    return as_of or cairo_today()


def _sum(col, cond=None):
    agg = func.sum(col)
    if cond is not None:
        agg = agg.filter(cond)
    return func.coalesce(agg, 0)


def _service_rows(conn: Connection, where, as_of: date, *, service_id: int | None = None,
                  client_id: int | None = None, include_archived: bool = True) -> list[dict]:
    """
    One grouped query: services (+ client + type labels) with every :class:`ServiceTotals` component as of
    ``as_of``. ``where`` is the authorization condition on ``clients.id`` (applied before anything is read).
    """
    s, c, st, pj = m.services, m.clients, m.service_types, m.projects
    base = (select(s.c.id.label("service_id"), s.c.client_id)
            .select_from(s.join(c, c.c.id == s.c.client_id))
            .where(c.c.kind == "client", where))
    if service_id is not None:
        base = base.where(s.c.id == service_id)
    if client_id is not None:
        base = base.where(s.c.client_id == client_id)
    if not include_archived:
        base = base.where(s.c.status != "archived")
    svc = base.cte("svc")
    svc_ids = select(svc.c.service_id)

    # ---- receipts (allocations; bucket by the ORIGINAL allocation's purpose)
    h, ra = m.receipt_headers, m.receipt_allocations
    ra_o = ra.alias("ra_o")
    rh_rev, ra_rev, h_rev = h.alias("rh_rev"), ra.alias("ra_rev"), h.alias("h_rev")
    purpose = func.coalesce(ra_o.c.purpose, ra.c.purpose)
    header_reversed = (select(1).where(rh_rev.c.reverses_id == h.c.id, rh_rev.c.received_on <= as_of).exists())
    alloc_reversed = (select(1).select_from(ra_rev.join(h_rev, h_rev.c.id == ra_rev.c.header_id))
                      .where(ra_rev.c.reverses_id == ra.c.id, h_rev.c.received_on <= as_of).exists())
    rec = (select(ra.c.service_id,
                  _sum(ra.c.amount_pt, purpose == "fees").label("fees_received_pt"),
                  _sum(ra.c.amount_pt, purpose == "pass_through").label("pass_through_received_pt"),
                  _sum(ra.c.amount_pt, purpose == "execution").label("execution_received_pt"),
                  _sum(ra.c.amount_pt, h.c.is_opening).label("opening_received_pt"),
                  func.min(h.c.received_on).filter(and_(h.c.entry_type == "original", ra.c.reverses_id.is_(None),
                                                         ~header_reversed, ~alloc_reversed))
                  .label("first_transfer_date"))
           .select_from(ra.join(h, h.c.id == ra.c.header_id).outerjoin(ra_o, ra_o.c.id == ra.c.reverses_id))
           .where(ra.c.service_id.in_(svc_ids), h.c.received_on <= as_of)
           .group_by(ra.c.service_id).cte("rec"))

    # ---- expenses (bucket by the ORIGINAL row's funding / eligibility)
    e = m.expenses
    e_o = e.alias("e_o")
    funding = func.coalesce(e_o.c.funding, e.c.funding)
    eligible = func.coalesce(e_o.c.supervision_eligible, e.c.supervision_eligible)
    is_exec = e.c.service_type_code == "execution"
    exp = (select(e.c.service_id,
                  _sum(e.c.amount_pt, funding == "fees").label("fee_borne_pt"),
                  _sum(e.c.amount_pt, and_(funding == "client", ~is_exec)).label("client_borne_pt"),
                  _sum(e.c.amount_pt, and_(funding == "client", is_exec, eligible)).label("execution_paid_eligible_pt"),
                  _sum(e.c.amount_pt, and_(funding == "client", is_exec, ~eligible)).label("execution_paid_excluded_pt"),
                  _sum(e.c.amount_pt, e.c.is_opening).label("opening_paid_pt"))
           .select_from(e.outerjoin(e_o, e_o.c.id == e.c.reverses_id))
           .where(e.c.service_id.in_(svc_ids), e.c.business_date <= as_of)
           .group_by(e.c.service_id).cte("exp"))

    # ---- supplier obligations
    o = m.supplier_obligations
    o_o = o.alias("o_o")
    o_elig = func.coalesce(o_o.c.supervision_eligible, o.c.supervision_eligible)
    o_cb = func.coalesce(o_o.c.client_borne, o.c.client_borne)
    obl = (select(o.c.service_id,
                  _sum(o.c.amount_pt).label("approved_obligations_total_pt"),
                  _sum(o.c.amount_pt, o_cb).label("approved_obligations_client_borne_pt"),
                  _sum(o.c.amount_pt, and_(o_cb, o_elig)).label("approved_obligations_eligible_pt"))
           .select_from(o.outerjoin(o_o, o_o.c.id == o.c.reverses_id))
           .where(o.c.service_id.in_(svc_ids), o.c.approved_on <= as_of)
           .group_by(o.c.service_id).cte("obl"))

    # ---- payment links. A link has no business date: originals take the linked expense's date. A reversal
    #      caused by voiding the expense or the obligation follows its parent, whose reversal is back-dated to the
    #      original date — so it takes the linked expense's date too (else as-of figures between the original
    #      and the void would keep a phantom link). A manual unlink is dated the Cairo day it was posted.
    a, le = m.supplier_payment_allocations, e.alias("le")
    le_o = e.alias("le_o")
    e_rev, o_rev = e.alias("e_rev"), o.alias("o_rev")
    parent_voided = or_(exists().where(e_rev.c.reverses_id == a.c.expense_id),
                        exists().where(o_rev.c.reverses_id == a.c.obligation_id))
    link_date = case((a.c.entry_type == "original", le.c.business_date),
                     (parent_voided, le.c.business_date),
                     else_=cast(func.timezone("Africa/Cairo", a.c.created_at), Date))
    le_funding = func.coalesce(le_o.c.funding, le.c.funding)
    lnk = (select(a.c.service_id,
                  _sum(a.c.amount_pt).label("linked_payments_pt"),
                  _sum(a.c.amount_pt, le_funding == "client").label("linked_client_funded_pt"))
           .select_from(a.join(le, le.c.id == a.c.expense_id).outerjoin(le_o, le_o.c.id == le.c.reverses_id))
           .where(a.c.service_id.in_(svc_ids), link_date <= as_of)
           .group_by(a.c.service_id).cte("lnk"))

    # ---- agreement in force at as_of (latest approved effective_from <= as_of)
    av = m.agreement_versions
    agr = (select(av.c.service_id, av.c.id.label("agreement_id"), av.c.version.label("agreement_version"),
                  av.c.agreement_date, av.c.effective_from, av.c.fee_kind, av.c.fixed_fee_pt, av.c.rate_bp,
                  av.c.supervision_basis, av.c.eligible_basis_note, av.c.excluded_basis_note)
           .where(av.c.service_id.in_(svc_ids), av.c.status == "approved", av.c.effective_from <= as_of)
           .ext(distinct_on(av.c.service_id)).order_by(av.c.service_id, av.c.effective_from.desc()).cte("agr"))
    draft = (select(av.c.service_id).where(av.c.service_id.in_(svc_ids), av.c.status == "draft")
             .group_by(av.c.service_id).cte("drf"))

    z = lambda col: func.coalesce(col, 0)  # noqa: E731
    stmt = (select(
        s.c.id.label("service_id"), s.c.client_id, s.c.service_type_code, s.c.status, s.c.opened_on,
        s.c.public_status, s.c.public_note, s.c.public_updated_at, s.c.notes.label("service_notes"),
        s.c.project_id, pj.c.name.label("project_name"), pj.c.kind.label("project_kind"),
        pj.c.status.label("project_status"),
        st.c.name_ar.label("type_name_ar"), st.c.name_en.label("type_name_en"), st.c.fee_basis, st.c.sort_order,
        c.c.file_number, c.c.name.label("client_name"), c.c.plot_number, c.c.is_active.label("client_active"),
        z(rec.c.fees_received_pt).label("fees_received_pt"),
        z(rec.c.pass_through_received_pt).label("pass_through_received_pt"),
        z(rec.c.execution_received_pt).label("execution_received_pt"),
        z(rec.c.opening_received_pt).label("opening_received_pt"),
        rec.c.first_transfer_date,
        z(exp.c.fee_borne_pt).label("fee_borne_pt"), z(exp.c.client_borne_pt).label("client_borne_pt"),
        z(exp.c.execution_paid_eligible_pt).label("execution_paid_eligible_pt"),
        z(exp.c.execution_paid_excluded_pt).label("execution_paid_excluded_pt"),
        z(exp.c.opening_paid_pt).label("opening_paid_pt"),
        z(obl.c.approved_obligations_total_pt).label("approved_obligations_total_pt"),
        z(obl.c.approved_obligations_client_borne_pt).label("approved_obligations_client_borne_pt"),
        z(obl.c.approved_obligations_eligible_pt).label("approved_obligations_eligible_pt"),
        z(lnk.c.linked_payments_pt).label("linked_payments_pt"),
        z(lnk.c.linked_client_funded_pt).label("linked_client_funded_pt"),
        agr.c.agreement_id, agr.c.agreement_version, agr.c.agreement_date, agr.c.effective_from, agr.c.fee_kind,
        agr.c.fixed_fee_pt, agr.c.rate_bp, agr.c.supervision_basis, agr.c.eligible_basis_note,
        agr.c.excluded_basis_note, (draft.c.service_id.isnot(None)).label("has_draft_agreement"))
        .select_from(svc.join(s, s.c.id == svc.c.service_id).join(c, c.c.id == s.c.client_id)
                     .join(st, st.c.code == s.c.service_type_code).outerjoin(pj, pj.c.id == s.c.project_id)
                     .outerjoin(rec, rec.c.service_id == s.c.id).outerjoin(exp, exp.c.service_id == s.c.id)
                     .outerjoin(obl, obl.c.service_id == s.c.id).outerjoin(lnk, lnk.c.service_id == s.c.id)
                     .outerjoin(agr, agr.c.service_id == s.c.id).outerjoin(draft, draft.c.service_id == s.c.id))
        .order_by(c.c.file_number, st.c.sort_order, s.c.id))
    return db.rows(conn, stmt)


def totals_from_row(row: dict) -> ServiceTotals:
    """Build :class:`ServiceTotals` from a :func:`_service_rows` row."""
    exec_paid = int(row["execution_paid_eligible_pt"]) + int(row["execution_paid_excluded_pt"])
    vals = {f.name: row.get(f.name) for f in fields(ServiceTotals)}
    for k, v in list(vals.items()):
        if k.endswith("_pt") and k != "fixed_fee_pt":
            vals[k] = int(v or 0)
    vals["standalone_execution_charges_pt"] = exec_paid - int(row["linked_client_funded_pt"] or 0)
    vals["rate_bp"] = int(row["rate_bp"]) if row.get("rate_bp") is not None else None
    vals["fixed_fee_pt"] = int(row["fixed_fee_pt"]) if row.get("fixed_fee_pt") is not None else None
    return ServiceTotals(**vals)


# =====================================================================================  3. projection

def visible_groups(p: Principal, client_id: int) -> set[str]:
    """Field groups (modules) readable on this client, plus the pseudo-group ``expense_totals``."""
    groups = {mod for mod in ("clients", "contact", "status", "agreements", "fees_received", "pass_through",
                              "expenses", "cash", "fee_margin", "estimates", "settlement")
              if _readable(p, mod, client_id)}
    # Expense totals include other people's rows → only with record scope 'all'.
    if "expenses" in groups and p.record_scope("expenses", client_id) == "all":
        groups.add("expense_totals")
    return groups


def _field_rules(fee_kind: str | None) -> dict[str, tuple[str, ...]]:
    """field -> every group required to show it (AND)."""
    ent = ("agreements",) if fee_kind == "fixed" else ("agreements", "fee_margin")
    return {
        "fees_received_pt": ("fees_received",),
        "pass_through_received_pt": ("pass_through",),
        "execution_received_pt": ("pass_through",),
        "total_received_pt": ("fees_received", "pass_through"),
        "first_transfer_date": ("fees_received", "pass_through"),
        "opening_received_pt": ("fees_received", "pass_through"),
        "fee_borne_pt": ("expense_totals",),
        "client_borne_pt": ("expense_totals",),
        "execution_paid_eligible_pt": ("expense_totals",),
        "execution_paid_excluded_pt": ("expense_totals",),
        "execution_paid_pt": ("expense_totals",),
        "total_paid_pt": ("expense_totals",),
        "opening_paid_pt": ("expense_totals",),
        "pass_through_remaining_pt": ("pass_through", "expense_totals"),
        "cash_balance_pt": ("cash",),
        "agreement_pending": ("agreements",),
        "entitlement_pt": ent,
        "supervision_basis_pt": ("agreements", "fee_margin"),
        "fee_paid_basis_pt": ("agreements", "fee_margin"),
        "fee_approved_basis_pt": ("agreements", "fee_margin"),
        "outstanding_fees_pt": ("agreements", "fee_margin", "fees_received"),
        "estimated_fee_margin_pt": ("agreements", "fee_margin"),
        "realized_fee_cash_pt": ("fee_margin", "fees_received"),
        "approved_obligations_total_pt": ("settlement",),
        "approved_obligations_eligible_pt": ("settlement",),
        "approved_obligations_client_borne_pt": ("settlement",),
        "linked_payments_pt": ("settlement",),
        "supplier_outstanding_pt": ("settlement",),
        "standalone_execution_charges_pt": ("settlement", "expense_totals"),
        "execution_client_position_pt": ("settlement", "pass_through", "expense_totals"),
    }


SUMMABLE = ("fees_received_pt", "pass_through_received_pt", "execution_received_pt", "total_received_pt",
            "fee_borne_pt", "client_borne_pt", "execution_paid_pt", "total_paid_pt", "cash_balance_pt",
            "pass_through_remaining_pt", "entitlement_pt", "outstanding_fees_pt", "estimated_fee_margin_pt",
            "realized_fee_cash_pt", "supplier_outstanding_pt")
_EXEC_ONLY = ("execution_paid_eligible_pt", "execution_paid_excluded_pt", "execution_paid_pt",
              "approved_obligations_total_pt", "approved_obligations_eligible_pt",
              "approved_obligations_client_borne_pt", "linked_payments_pt", "supplier_outstanding_pt",
              "standalone_execution_charges_pt", "execution_client_position_pt")


def project_service(p: Principal, row: dict, groups: set[str] | None = None) -> dict:
    """Account panel for one service with only the fields ``p`` may see on that client."""
    groups = visible_groups(p, row["client_id"]) if groups is None else groups
    figures = compute(totals_from_row(row))
    is_exec = row["service_type_code"] == "execution"
    out: dict[str, Any] = {
        "service_id": row["service_id"], "client_id": row["client_id"], "file_number": row["file_number"],
        "service_type_code": row["service_type_code"], "type_name_ar": row["type_name_ar"],
        "type_name_en": row["type_name_en"], "status": row["status"], "opened_on": row["opened_on"],
        "is_execution": is_exec, "project_id": row.get("project_id"), "project_name": row.get("project_name"),
    }
    if p.is_staff:
        out["notes"] = row.get("service_notes", "")
    if "status" in groups:
        out.update(public_status=row["public_status"], public_note=row["public_note"],
                   public_updated_at=row["public_updated_at"])
    if "agreements" in groups:
        out["agreement"] = None if row["fee_kind"] is None else {
            "id": row["agreement_id"], "version": row["agreement_version"],
            "agreement_date": row["agreement_date"], "effective_from": row["effective_from"],
            "fee_kind": row["fee_kind"], "fixed_fee_pt": row["fixed_fee_pt"], "rate_bp": row["rate_bp"],
            "supervision_basis": row["supervision_basis"],
            "eligible_basis_note": row["eligible_basis_note"], "excluded_basis_note": row["excluded_basis_note"]}
        out["has_draft_agreement"] = bool(row["has_draft_agreement"])
    for field_name, needs in _field_rules(row["fee_kind"]).items():
        if field_name not in figures or not all(g in groups for g in needs):
            continue
        if field_name in _EXEC_ONLY and not is_exec:
            continue
        value = figures[field_name]
        if value is None and field_name != "first_transfer_date":
            continue                        # e.g. no approved agreement → no entitlement (not zero)
        out[field_name] = value
    out["labels"] = {k: v for k, v in labels_for(row["fee_kind"]).items() if k in out}
    out["formulas"] = {k: v for k, v in FORMULAS.items() if k in out}
    return out


def _client_fields(p: Principal, row: dict, groups: set[str]) -> dict:
    out = {"id": row["id"], "file_number": row["file_number"], "name": row["name"],
           "plot_number": row["plot_number"], "is_active": row["is_active"]}
    if "contact" in groups:
        out.update(mobile=row["mobile"], location=row["location"])
    if p.is_staff:
        out["notes"] = row["notes"]
    return out


def _require_client_visible(p: Principal, conn: Connection, client_id: int) -> dict:
    c = m.clients
    row = conn.execute(select(c).where(c.c.id == client_id, c.c.kind == "client",
                                       access_clause(p, "clients", c.c.id))).mappings().first()
    if row is None:
        raise NotFound()
    return dict(row)


# =====================================================================================  public API — staff

def client_directory(p: Principal, q: str = "", include_inactive: bool = False, limit: int = 200) -> list[dict]:
    """Search visible clients by name (Arabic-folded), file number or plot number. Arabic digits accepted."""
    if not p.is_staff:
        raise Forbidden()
    c, s, st = m.clients, m.services, m.service_types
    term = normalize_search(q)
    stmt = (select(c.c.id, c.c.file_number, c.c.name, c.c.plot_number, c.c.is_active, c.c.mobile, c.c.location,
                   c.c.notes)
            .where(c.c.kind == "client", access_clause(p, "clients", c.c.id))
            .order_by(c.c.file_number).limit(max(1, min(int(limit), 1000))))
    if not include_inactive:
        stmt = stmt.where(c.c.is_active.is_(True))
    if term:
        like = f"%{_like_escape(term)}%"
        conds = [_norm_sql(c.c.name).like(like, escape="\\"), _norm_sql(c.c.plot_number).like(like, escape="\\")]
        if term.isdigit():
            conds.append(cast(c.c.file_number, String).like(f"{term}%"))
        stmt = stmt.where(or_(*conds))

    def work(conn):
        clients = db.rows(conn, stmt)
        ids = [r["id"] for r in clients]
        pj = m.projects
        svc = db.rows(conn, select(s.c.id, s.c.client_id, s.c.service_type_code, s.c.status, st.c.name_ar,
                                   st.c.name_en, s.c.project_id, pj.c.name.label("project_name"))
                      .select_from(s.join(st, st.c.code == s.c.service_type_code)
                                   .outerjoin(pj, pj.c.id == s.c.project_id))
                      .where(s.c.client_id.in_(ids)).order_by(st.c.sort_order, s.c.id)) if ids else []
        return clients, svc, projects.latest_comments(conn, p, ids)

    with timed(log, "report.client_directory"):
        clients, svc, last = db.read(work, label="reports.directory")
    by_client: dict[int, list] = {}
    for r in svc:
        by_client.setdefault(r.pop("client_id"), []).append(r)
    out = []
    for r in clients:
        item = _client_fields(p, r, visible_groups(p, r["id"]))
        item["services"] = by_client.get(r["id"], [])
        if r["id"] in last:                 # only present where comments.read holds
            item["last_comment"] = last[r["id"]]
        out.append(item)
    return out


def service_account(p: Principal, service_id: int, as_of: date | None = None) -> dict:
    """Totals + formulas + label keys for one service, projected for ``p``."""
    if not p.is_staff:
        raise Forbidden()
    as_of = _as_of(as_of)
    rows = db.read(lambda conn: _service_rows(conn, access_clause(p, "clients", m.clients.c.id), as_of,
                                              service_id=service_id), label="reports.service_account")
    if not rows:
        raise NotFound()
    row = rows[0]
    out = project_service(p, row)
    out.update(as_of=as_of, client_name=row["client_name"], plot_number=row["plot_number"])
    return out


def client_profile(p: Principal, client_id: int, as_of: date | None = None) -> dict:
    """Client fields + every service with its projected account panel (one services query) + the client's
    projects (name, kind, status; part of the client file, so ``clients.read`` is enough)."""
    if not p.is_staff:
        raise Forbidden()
    as_of = _as_of(as_of)

    def work(conn):
        client = _require_client_visible(p, conn, client_id)
        return (client,
                _service_rows(conn, access_clause(p, "clients", m.clients.c.id), as_of, client_id=client_id),
                projects.projects_for_client(conn, client_id))

    client, rows, project_rows = db.read(work, label="reports.client_profile")
    groups = visible_groups(p, client_id)
    out = _client_fields(p, client, groups)
    out.update(as_of=as_of, services=[project_service(p, r, groups) for r in rows], projects=project_rows)
    return out


def _receipt_stmt(p: Principal, *, action: str = "read", client_id=None, service_id=None, date_from=None,
                  date_to=None):
    h, ra, s, st, c, u = (m.receipt_headers, m.receipt_allocations, m.services, m.service_types, m.clients,
                          m.users)
    ra_o, rh_rev, ra_rev = ra.alias("ra_o"), h.alias("rh_rev"), ra.alias("ra_rev")
    purpose = func.coalesce(ra_o.c.purpose, ra.c.purpose)
    allowed = or_(and_(purpose == "fees", access_clause(p, "fees_received", ra.c.client_id, action=action)),
                  and_(purpose.in_(("pass_through", "execution")),
                       access_clause(p, "pass_through", ra.c.client_id, action=action)))
    reversed_ = or_(select(1).where(rh_rev.c.reverses_id == h.c.id).exists(),
                    select(1).where(ra_rev.c.reverses_id == ra.c.id).exists())
    stmt = (select(ra.c.id, ra.c.header_id, h.c.received_on, h.c.method, h.c.reference, h.c.notes, h.c.is_opening,
                   h.c.entry_type, h.c.reverses_id.label("reverses_header_id"), ra.c.reverses_id, h.c.reason,
                   h.c.total_pt.label("header_total_pt"), reversed_.label("is_reversed"),
                   purpose.label("purpose"), ra.c.amount_pt, ra.c.client_id, ra.c.service_id,
                   s.c.service_type_code, st.c.name_ar.label("type_name_ar"), st.c.name_en.label("type_name_en"),
                   c.c.file_number, c.c.name.label("client_name"), h.c.created_by, h.c.created_at,
                   u.c.full_name.label("created_by_name"))
            .select_from(ra.join(h, h.c.id == ra.c.header_id).outerjoin(ra_o, ra_o.c.id == ra.c.reverses_id)
                         .join(s, s.c.id == ra.c.service_id).join(st, st.c.code == s.c.service_type_code)
                         .join(c, c.c.id == ra.c.client_id).outerjoin(u, u.c.id == h.c.created_by))
            .where(c.c.kind == "client", allowed)
            .order_by(h.c.received_on.desc(), h.c.id.desc(), ra.c.id))
    if client_id is not None:
        stmt = stmt.where(ra.c.client_id == client_id)
    if service_id is not None:
        stmt = stmt.where(ra.c.service_id == service_id)
    if date_from is not None:
        stmt = stmt.where(h.c.received_on >= date_from)
    if date_to is not None:
        stmt = stmt.where(h.c.received_on <= date_to)
    return stmt


def _project_receipt(p: Principal, r: dict) -> dict:
    r = dict(r)
    r["module"] = PURPOSE_MODULE[r["purpose"]]
    if not p.is_admin:
        r.pop("created_by_name", None)
        r.pop("created_by", None)
        # The header total reveals the other purposes' allocations of a split receipt.
        if not (_readable(p, "fees_received", r["client_id"]) and _readable(p, "pass_through", r["client_id"])):
            r.pop("header_total_pt", None)
    return r


def _expense_stmt(p: Principal, *, action: str = "read", company: bool = False, client_id=None, service_id=None,
                  service_type=None, date_from=None, date_to=None, mine_only=False):
    e, s, st, c, u, ec = m.expenses, m.services, m.service_types, m.clients, m.users, m.expense_categories
    e_o, e_rev = e.alias("e_o"), e.alias("e_rev")
    a = m.supplier_payment_allocations
    if company:
        allowed = (true() if p.is_admin else
                   and_(literal(p.allows("overhead", action)),
                        (e.c.created_by == p.id) if p.record_scope("overhead") == "own" else true()))
        kind_cond = e.c.service_type_code == "company"
    else:
        allowed = access_clause(p, "expenses", e.c.client_id, action=action, created_by_col=e.c.created_by)
        kind_cond = e.c.service_type_code != "company"
    linked = (select(func.coalesce(func.sum(a.c.amount_pt), 0)).where(a.c.expense_id == e.c.id)
              .scalar_subquery())
    stmt = (select(e.c.id, e.c.business_date, e.c.client_id, e.c.service_id, e.c.service_type_code,
                   e.c.category_id, ec.c.code.label("category_code"), ec.c.name_ar.label("category_ar"),
                   ec.c.name_en.label("category_en"), e.c.amount_pt,
                   func.coalesce(e_o.c.funding, e.c.funding).label("funding"),
                   func.coalesce(e_o.c.supervision_eligible, e.c.supervision_eligible).label("supervision_eligible"),
                   e.c.method, e.c.payee, e.c.notes, e.c.is_opening, e.c.entry_type, e.c.reverses_id, e.c.reason,
                   select(1).where(e_rev.c.reverses_id == e.c.id).exists().label("is_reversed"),
                   linked.label("linked_pt"),
                   st.c.name_ar.label("type_name_ar"), st.c.name_en.label("type_name_en"),
                   c.c.file_number, c.c.name.label("client_name"), e.c.created_by, e.c.created_at,
                   u.c.full_name.label("created_by_name"))
            .select_from(e.outerjoin(e_o, e_o.c.id == e.c.reverses_id)
                         .join(s, s.c.id == e.c.service_id).join(st, st.c.code == e.c.service_type_code)
                         .join(ec, ec.c.id == e.c.category_id).join(c, c.c.id == e.c.client_id)
                         .join(u, u.c.id == e.c.created_by))
            .where(kind_cond, allowed)
            .order_by(e.c.business_date.desc(), e.c.id.desc()))
    if client_id is not None:
        stmt = stmt.where(e.c.client_id == client_id)
    if service_id is not None:
        stmt = stmt.where(e.c.service_id == service_id)
    if service_type:
        stmt = stmt.where(e.c.service_type_code == service_type)
    if date_from is not None:
        stmt = stmt.where(e.c.business_date >= date_from)
    if date_to is not None:
        stmt = stmt.where(e.c.business_date <= date_to)
    if mine_only:
        stmt = stmt.where(e.c.created_by == p.id)
    return stmt


def _project_expense(p: Principal, r: dict) -> dict:
    r = dict(r)
    r["is_mine"] = r["created_by"] == p.id
    if not p.is_admin:
        r.pop("created_by_name", None)
        r.pop("created_by", None)
        if not _readable(p, "settlement", r["client_id"]):
            r.pop("linked_pt", None)
    return r


def _page(limit: int, offset: int = 0) -> tuple[int, int]:
    return max(1, min(int(limit), 1000)), max(0, int(offset))


def receipts_list(p: Principal, *, client_id: int | None = None, date_from: date | None = None,
                  date_to: date | None = None, limit: int = 200) -> list[dict]:
    """Receipt allocation rows (one per purpose line) the principal may read; reversal pairing included."""
    if not p.is_staff:
        raise Forbidden()
    lim, _ = _page(limit)
    stmt = _receipt_stmt(p, client_id=client_id, date_from=date_from, date_to=date_to).limit(lim)
    return [_project_receipt(p, r) for r in db.read(lambda c: db.rows(c, stmt), label="reports.receipts")]


def expenses_list(p: Principal, *, client_id: int | None = None, service_type: str | None = None,
                  date_from: date | None = None, date_to: date | None = None, mine_only: bool = False,
                  limit: int = 200) -> list[dict]:
    """Client-service expense rows respecting client scope, overrides and own-record scope."""
    if not p.is_staff:
        raise Forbidden()
    lim, _ = _page(limit)
    stmt = _expense_stmt(p, client_id=client_id, service_type=service_type, date_from=date_from,
                         date_to=date_to, mine_only=mine_only).limit(lim)
    return [_project_expense(p, r) for r in db.read(lambda c: db.rows(c, stmt), label="reports.expenses")]


def service_transactions(p: Principal, service_id: int, kind: str = "all", limit: int = 100,
                         offset: int = 0) -> list[dict]:
    """Receipts and/or expenses of one service, newest first, each row tagged ``row_kind``."""
    require(kind in ("receipts", "expenses", "all"), "err_kind")
    if not p.is_staff:
        raise Forbidden()
    lim, off = _page(limit, offset)
    s, c = m.services, m.clients

    def work(conn):
        svc = conn.execute(select(s.c.client_id).select_from(s.join(c, c.c.id == s.c.client_id))
                           .where(s.c.id == service_id, c.c.kind == "client",
                                  access_clause(p, "clients", c.c.id))).first()
        if svc is None:
            raise NotFound()
        rec = exp = []
        if kind in ("receipts", "all"):
            rec = db.rows(conn, _receipt_stmt(p, service_id=service_id).limit(lim + off))
        if kind in ("expenses", "all"):
            exp = db.rows(conn, _expense_stmt(p, service_id=service_id).limit(lim + off))
        return rec, exp

    rec, exp = db.read(work, label="reports.service_transactions")
    rows = ([{**_project_receipt(p, r), "row_kind": "receipt", "date": r["received_on"]} for r in rec]
            + [{**_project_expense(p, r), "row_kind": "expense", "date": r["business_date"]} for r in exp])
    rows.sort(key=lambda r: (r["date"], r["created_at"], r["id"]), reverse=True)
    return rows[off:off + lim]


def overhead_report(p: Principal, date_from: date | None = None, date_to: date | None = None,
                    limit: int = 500) -> dict:
    """Company overhead by category for a period (company account only; never in client accounts)."""
    if not p.allows("overhead", "read"):
        raise Forbidden()
    lim, _ = _page(limit)
    stmt = _expense_stmt(p, company=True, date_from=date_from, date_to=date_to)
    sub = stmt.order_by(None).subquery()
    by_cat = (select(sub.c.category_id, sub.c.category_code, sub.c.category_ar, sub.c.category_en,
                     func.sum(sub.c.amount_pt).label("total_pt"),
                     func.count().filter(sub.c.entry_type == "original").label("entries"))
              .group_by(sub.c.category_id, sub.c.category_code, sub.c.category_ar, sub.c.category_en)
              .order_by(func.sum(sub.c.amount_pt).desc()))

    def work(conn):
        return db.rows(conn, by_cat), db.rows(conn, stmt.limit(lim))

    cats, rows = db.read(work, label="reports.overhead")
    for r in cats:
        r["total_pt"] = int(r["total_pt"])
    return {"date_from": date_from, "date_to": date_to, "categories": cats,
            "total_pt": sum(r["total_pt"] for r in cats), "rows": [_project_expense(p, r) for r in rows],
            "record_scope": p.record_scope("overhead")}


def _overhead_total(conn: Connection, date_from, date_to) -> int:
    e = m.expenses
    stmt = select(func.coalesce(func.sum(e.c.amount_pt), 0)).where(e.c.service_type_code == "company")
    if date_from is not None:
        stmt = stmt.where(e.c.business_date >= date_from)
    if date_to is not None:
        stmt = stmt.where(e.c.business_date <= date_to)
    return int(conn.execute(stmt).scalar_one())


def _period_flows(conn: Connection, date_from, date_to) -> dict:
    """Realized basis: fee receipts and fee-borne expenses dated inside the period."""
    h, ra, e = m.receipt_headers, m.receipt_allocations, m.expenses
    ra_o, e_o = ra.alias("ra_o"), e.alias("e_o")
    rq = (select(_sum(ra.c.amount_pt, func.coalesce(ra_o.c.purpose, ra.c.purpose) == "fees"))
          .select_from(ra.join(h, h.c.id == ra.c.header_id).outerjoin(ra_o, ra_o.c.id == ra.c.reverses_id)))
    eq = (select(_sum(e.c.amount_pt, func.coalesce(e_o.c.funding, e.c.funding) == "fees"))
          .select_from(e.outerjoin(e_o, e_o.c.id == e.c.reverses_id)))
    if date_from is not None:
        rq, eq = rq.where(h.c.received_on >= date_from), eq.where(e.c.business_date >= date_from)
    if date_to is not None:
        rq, eq = rq.where(h.c.received_on <= date_to), eq.where(e.c.business_date <= date_to)
    return {"fees_received_pt": int(conn.execute(rq).scalar_one()),
            "fee_borne_pt": int(conn.execute(eq).scalar_one())}


def company_result(p: Principal, date_from: date | None = None, date_to: date | None = None) -> dict:
    """
    Company operating result on two clearly labelled bases:

    * ``estimated`` — total estimated fee margin of all client services as of ``date_to`` (cumulative contract
      entitlement; NOT a per-period figure) − overhead dated in the period, counted once.
    * ``realized`` — fee receipts − fee-borne expenses − overhead, all dated inside the period (cash basis).

    Period attribution of entitlements needs accountant approval (``period_note``).
    """
    if not p.can_see_company_result() or p.record_scope("overhead") != "all":
        raise Forbidden()
    as_of = _as_of(date_to)

    def work(conn):
        rows = _service_rows(conn, access_clause(p, "clients", m.clients.c.id), as_of)
        return rows, _overhead_total(conn, date_from, date_to), _period_flows(conn, date_from, date_to)

    with timed(log, "report.company_result"):
        rows, overhead, flows = db.read(work, label="reports.company_result")
    totals = [totals_from_row(r) for r in rows]
    margins = [estimated_fee_margin(t) for t in totals]
    unagreed = sum(t.fee_borne_pt for t in totals if t.fee_kind is None)
    estimated = company_result_figures(margins, overhead, unagreed)
    realized_cash = flows["fees_received_pt"] - flows["fee_borne_pt"]
    return {
        "date_from": date_from, "date_to": date_to, "as_of": as_of,
        "estimated": {**estimated, "basis": "estimated", "label": "rp_basis_estimated"},
        "realized": {**flows, "realized_fee_cash_pt": realized_cash, "overhead_pt": overhead,
                     "result_pt": realized_cash - overhead, "basis": "realized", "label": "rp_basis_realized"},
        "services_pending_agreement": sum(1 for t in totals if t.fee_kind is None),
        "period_note": "rp_period_note",
        "labels": {"total_fee_margin_pt": "rp_company_fee_margin", "overhead_pt": "rp_overhead",
                   "result_pt": "rp_company_result", "unagreed_fee_borne_pt": "rp_unagreed_fee_borne",
                   "realized_fee_cash_pt": "rp_realized_fee_cash"},
    }


def execution_settlement(p: Principal, service_id: int, as_of: date | None = None) -> dict:
    """
    Execution settlement (contract §2): estimated vs approved vs paid costs, supplier outstanding,
    supervision basis and fee (paid AND approved basis shown side by side), client receipts and position.
    Needs ``settlement.read``; fee lines need ``agreements.read``; estimate total needs ``estimates.read``.
    """
    if not p.is_staff:
        raise Forbidden()
    as_of = _as_of(as_of)
    o, sp, a, e, ec = (m.supplier_obligations, m.suppliers, m.supplier_payment_allocations, m.expenses,
                       m.expense_categories)

    def work(conn):
        rows = _service_rows(conn, access_clause(p, "clients", m.clients.c.id), as_of, service_id=service_id)
        if not rows:
            raise NotFound()
        row = rows[0]
        require(row["service_type_code"] == "execution", "err_service_type")
        if not _readable(p, "settlement", row["client_id"]):
            raise Forbidden()
        o_rev = o.alias("o_rev")
        rev_amt = (select(func.coalesce(func.sum(o_rev.c.amount_pt), 0))
                   .where(o_rev.c.reverses_id == o.c.id, o_rev.c.approved_on <= as_of).scalar_subquery())
        linked = (select(func.coalesce(func.sum(a.c.amount_pt), 0)).where(a.c.obligation_id == o.c.id)
                  .scalar_subquery())
        obligations = db.rows(conn, select(
            o.c.id, o.c.approved_on, o.c.description, o.c.amount_pt.label("original_pt"),
            (o.c.amount_pt + rev_amt).label("amount_pt"), linked.label("linked_pt"),
            o.c.supervision_eligible, o.c.client_borne, sp.c.name.label("supplier_name"),
            sp.c.kind.label("supplier_kind"), ec.c.name_ar.label("category_ar"), ec.c.name_en.label("category_en"))
            .select_from(o.join(sp, sp.c.id == o.c.supplier_id).outerjoin(ec, ec.c.id == o.c.category_id))
            .where(o.c.service_id == service_id, o.c.entry_type == "original", o.c.approved_on <= as_of)
            .order_by(o.c.approved_on, o.c.id))
        e_rev = e.alias("e_rev")
        e_rev_amt = (select(func.coalesce(func.sum(e_rev.c.amount_pt), 0))
                     .where(e_rev.c.reverses_id == e.c.id, e_rev.c.business_date <= as_of).scalar_subquery())
        unmatched = db.rows(conn, select(
            e.c.id, e.c.business_date, e.c.amount_pt, (e.c.amount_pt + e_rev_amt).label("net_pt"),
            select(func.coalesce(func.sum(a.c.amount_pt), 0)).where(a.c.expense_id == e.c.id)
            .scalar_subquery().label("linked_pt"),
            e.c.supervision_eligible, e.c.payee, ec.c.name_ar.label("category_ar"),
            ec.c.name_en.label("category_en"))
            .select_from(e.join(ec, ec.c.id == e.c.category_id))
            .where(e.c.service_id == service_id, e.c.entry_type == "original", e.c.funding == "client",
                   e.c.business_date <= as_of)
            .order_by(e.c.business_date, e.c.id))
        estimate_total = None
        if _readable(p, "estimates", row["client_id"]):
            est, el = m.estimates, m.estimate_lines
            line_val = func.coalesce(el.c.lump_sum_pt, func.round(el.c.quantity * el.c.unit_rate_pt), 0)
            estimate_total = conn.execute(
                select(func.sum(line_val)).select_from(el.join(est, est.c.id == el.c.estimate_id))
                .where(est.c.service_id == service_id, est.c.status == "accepted")).scalar()
        return row, obligations, unmatched, estimate_total

    row, obligations, unmatched, estimate_total = db.read(work, label="reports.execution_settlement")
    t = totals_from_row(row)
    groups = visible_groups(p, row["client_id"])
    for ob in obligations:
        ob["amount_pt"], ob["linked_pt"] = int(ob["amount_pt"]), int(ob["linked_pt"])
        ob["outstanding_pt"] = ob["amount_pt"] - ob["linked_pt"]
        ob["is_reversed"] = ob["amount_pt"] == 0
    unmatched_rows = []
    for ex in unmatched:
        net, lk = int(ex["net_pt"]), int(ex["linked_pt"])
        if net - lk != 0:
            unmatched_rows.append({**ex, "net_pt": net, "linked_pt": lk, "unlinked_pt": net - lk})
    out: dict[str, Any] = {
        "service_id": row["service_id"], "client_id": row["client_id"], "file_number": row["file_number"],
        "client_name": row["client_name"], "as_of": as_of,
        "approved_costs_pt": t.approved_obligations_total_pt,
        "approved_obligations_eligible_pt": t.approved_obligations_eligible_pt,
        "approved_obligations_client_borne_pt": t.approved_obligations_client_borne_pt,
        "linked_payments_pt": t.linked_payments_pt,
        "supplier_outstanding_pt": supplier_outstanding(t),
        "obligations": obligations,
    }
    if "expense_totals" in groups:
        out.update(paid_costs_pt=t.execution_paid_eligible_pt + t.execution_paid_excluded_pt,
                   paid_eligible_pt=t.execution_paid_eligible_pt, paid_excluded_pt=t.execution_paid_excluded_pt,
                   standalone_execution_charges_pt=t.standalone_execution_charges_pt,
                   unmatched_payments=unmatched_rows)
    if estimate_total is not None:
        out["estimated_costs_pt"] = int(estimate_total)
    if "pass_through" in groups:
        out["execution_received_pt"] = t.execution_received_pt
        if "expense_totals" in groups:
            out["client_position_pt"] = execution_client_position(t)
            out["client_position_label"] = ("rp_client_owes" if out["client_position_pt"] > 0 else
                                            "rp_client_credit" if out["client_position_pt"] < 0 else "rp_settled")
    if "agreements" in groups:
        out["agreement_pending"] = t.fee_kind is None
        if t.fee_kind == "supervision":
            out.update(rate_bp=t.rate_bp, supervision_basis=t.supervision_basis,
                       basis_paid_pt=supervision_basis_amount(t, "paid"),
                       basis_approved_pt=supervision_basis_amount(t, "approved"),
                       fee_paid_basis_pt=fee_entitlement(t, "paid"),
                       fee_approved_basis_pt=fee_entitlement(t, "approved"),
                       supervision_fee_pt=fee_entitlement(t))
            if "expense_totals" not in groups:      # paid basis reveals paid execution costs
                for k in ("basis_paid_pt", "fee_paid_basis_pt"):
                    out.pop(k)
                if t.supervision_basis == "paid":
                    out.pop("supervision_fee_pt")
    out["labels"] = {k: v for k, v in {
        "approved_costs_pt": "rp_obligations_total", "paid_costs_pt": "rp_execution_paid",
        "paid_eligible_pt": "rp_execution_paid_eligible", "paid_excluded_pt": "rp_execution_paid_excluded",
        "estimated_costs_pt": "rp_estimate_total", "linked_payments_pt": "rp_linked_payments",
        "supplier_outstanding_pt": "rp_supplier_outstanding", "execution_received_pt": "rp_execution_received",
        "client_position_pt": "rp_client_position", "supervision_fee_pt": "rp_supervision_fee_line",
        "fee_paid_basis_pt": "rp_fee_paid_basis", "fee_approved_basis_pt": "rp_fee_approved_basis",
        "standalone_execution_charges_pt": "rp_standalone_charges"}.items() if k in out}
    return out


def dashboard(p: Principal, as_of: date | None = None) -> dict:
    """Home screen: counts and totals limited to what ``p`` may see; company result for authorized users."""
    if not p.is_staff:
        raise Forbidden()
    as_of = _as_of(as_of)
    e = m.expenses

    def work(conn):
        rows = _service_rows(conn, access_clause(p, "clients", m.clients.c.id), as_of)
        clients = conn.execute(select(func.count()).select_from(m.clients).where(
            m.clients.c.kind == "client", m.clients.c.is_active.is_(True),
            access_clause(p, "clients", m.clients.c.id))).scalar_one()
        mine = conn.execute(select(func.count().filter(e.c.entry_type == "original"),
                                   func.coalesce(func.sum(e.c.amount_pt), 0))
                            .where(e.c.created_by == p.id, e.c.service_type_code != "company",
                                   access_clause(p, "expenses", e.c.client_id, created_by_col=e.c.created_by),
                                   e.c.business_date <= as_of)).one()
        return rows, int(clients), mine

    with timed(log, "report.dashboard"):
        rows, n_clients, mine = db.read(work, label="reports.dashboard")
    group_cache: dict[int, set[str]] = {}
    totals: dict[str, int] = {}
    pending = 0
    for r in rows:
        groups = group_cache.setdefault(r["client_id"], visible_groups(p, r["client_id"]))
        panel = project_service(p, r, groups)
        for k in SUMMABLE:
            if k in panel:
                totals[k] = totals.get(k, 0) + int(panel[k])
        if panel.get("agreement_pending"):
            pending += 1
    out: dict[str, Any] = {
        "as_of": as_of, "role": p.role,
        "counts": {"clients": n_clients, "services": len(rows),
                   "active_services": sum(1 for r in rows if r["status"] == "active")},
        "totals": totals,
        "labels": {k: LABELS.get(k, "rp_entitlement_fixed") for k in totals},
    }
    if p.allows("agreements", "read"):
        out["counts"]["pending_agreements"] = pending
    if p.allows("expenses", "read"):
        out["my_expenses"] = {"count": int(mine[0]), "total_pt": int(mine[1])}
        out["recent_expenses"] = expenses_list(p, limit=5)
    if p.allows("fees_received", "read") or p.allows("pass_through", "read"):
        out["recent_receipts"] = receipts_list(p, limit=5)
    if p.can_see_company_result() and p.record_scope("overhead") == "all":
        out["company_result"] = company_result(p, None, as_of)
    return out


# =====================================================================================  client portal

PORTAL_KEYS = ("status", "agreed_fees", "fees_received", "fees_outstanding", "pass_through", "expenses",
               "execution", "receipts_list")


def portal_flags(conn: Connection, client_id: int) -> dict[str, bool]:
    """``app_settings.portal_defaults`` overlaid by ``client_visibility.flags`` (unknown keys ignored)."""
    defaults = conn.execute(select(m.app_settings.c.value).where(m.app_settings.c.key == "portal_defaults")
                            ).scalar() or {}
    own = conn.execute(select(m.client_visibility.c.flags).where(m.client_visibility.c.client_id == client_id)
                       ).scalar() or {}
    return {k: bool(own.get(k, defaults.get(k, False))) for k in PORTAL_KEYS}


def portal_statement(p: Principal) -> dict:
    """
    Read-only, publication-filtered statement for a client portal account (own client only).

    Never contains staff notes, margins, fee-borne costs, supplier names/details, payees, created_by or any
    other client. Sections whose flag is off are absent.
    """
    if not p.is_client or not p.client_id:
        raise Forbidden()
    cid = p.client_id
    as_of = cairo_today()
    c = m.clients

    def work(conn):
        client = conn.execute(select(c.c.file_number, c.c.name).where(c.c.id == cid, c.c.kind == "client")).first()
        if client is None:
            raise NotFound()
        flags = portal_flags(conn, cid)
        rows = _service_rows(conn, c.c.id == cid, as_of, client_id=cid, include_archived=False)
        # Projects (name, kind, status) are published with the progress status; nothing else of a project exists.
        project_rows = projects.projects_for_client(conn, cid) if flags["status"] else []
        receipts = expenses = []
        if flags["receipts_list"]:
            h, ra, s, st = m.receipt_headers, m.receipt_allocations, m.services, m.service_types
            rh_rev, ra_rev = h.alias("rh_rev"), ra.alias("ra_rev")
            receipts = db.rows(conn, select(
                h.c.received_on, h.c.method, h.c.is_opening, ra.c.purpose, ra.c.amount_pt, ra.c.service_id,
                st.c.name_ar.label("type_name_ar"), st.c.name_en.label("type_name_en"))
                .select_from(ra.join(h, h.c.id == ra.c.header_id).join(s, s.c.id == ra.c.service_id)
                             .join(st, st.c.code == s.c.service_type_code))
                .where(ra.c.client_id == cid, s.c.status != "archived", h.c.entry_type == "original",
                       ra.c.reverses_id.is_(None),
                       ~select(1).where(rh_rev.c.reverses_id == h.c.id).exists(),
                       ~select(1).where(ra_rev.c.reverses_id == ra.c.id).exists())
                .order_by(h.c.received_on.desc(), h.c.id.desc()).limit(500))
        if flags["expenses"]:
            e, s, st, ec = m.expenses, m.services, m.service_types, m.expense_categories
            e_rev = e.alias("e_rev")
            expenses = db.rows(conn, select(
                e.c.business_date, e.c.amount_pt, e.c.service_id, e.c.is_opening, ec.c.name_ar.label("category_ar"),
                ec.c.name_en.label("category_en"), st.c.name_ar.label("type_name_ar"),
                st.c.name_en.label("type_name_en"))
                .select_from(e.join(s, s.c.id == e.c.service_id).join(st, st.c.code == e.c.service_type_code)
                             .join(ec, ec.c.id == e.c.category_id))
                .where(e.c.client_id == cid, s.c.status != "archived", e.c.funding == "client",
                       e.c.entry_type == "original", ~select(1).where(e_rev.c.reverses_id == e.c.id).exists())
                .order_by(e.c.business_date.desc(), e.c.id.desc()).limit(500))
        return client, flags, rows, receipts, expenses, project_rows

    client, flags, rows, receipts, expenses, project_rows = db.read(work, label="reports.portal")
    services = []
    for r in rows:
        t = totals_from_row(r)
        is_exec = r["service_type_code"] == "execution"
        svc: dict[str, Any] = {"service_id": r["service_id"], "service_type_code": r["service_type_code"],
                               "type_name_ar": r["type_name_ar"], "type_name_en": r["type_name_en"],
                               "project_id": r["project_id"] if flags["status"] else None}
        if flags["status"]:
            svc.update(public_status=r["public_status"], public_note=r["public_note"],
                       public_updated_at=r["public_updated_at"])
        ent = fee_entitlement(t)
        if flags["agreed_fees"] and t.fee_kind is not None:
            svc["fee_kind"] = t.fee_kind
            if t.fee_kind == "fixed":
                svc["agreed_fees_pt"] = ent
            else:
                svc.update(rate_bp=t.rate_bp, supervision_fee_pt=ent)
        if flags["fees_received"]:
            svc["fees_received_pt"] = t.fees_received_pt
        if flags["fees_outstanding"] and ent is not None:
            svc["fees_outstanding_pt"] = ent - t.fees_received_pt
        if flags["pass_through"] and not is_exec:
            svc.update(pass_through_received_pt=t.pass_through_received_pt, spent_for_you_pt=t.client_borne_pt,
                       pass_through_remaining_pt=pass_through_remaining(t))
        if flags["execution"] and is_exec:
            svc.update(execution_received_pt=t.execution_received_pt,
                       execution_paid_pt=t.execution_paid_eligible_pt + t.execution_paid_excluded_pt,
                       approved_charges_pt=t.approved_obligations_client_borne_pt + t.standalone_execution_charges_pt,
                       balance_due_pt=execution_client_position(t))
        services.append(svc)
    out: dict[str, Any] = {"file_number": client.file_number, "name": client.name, "as_of": as_of,
                           "flags": flags, "services": services}
    if flags["status"]:
        out["projects"] = [{k: pr[k] for k in ("id", "name", "kind", "status", "status_updated_at")}
                           for pr in project_rows]
    if flags["receipts_list"]:
        out["receipts"] = receipts
    if flags["expenses"]:
        out["expenses"] = expenses
    return out


# =====================================================================================  exports

def _egp(pt: int | None) -> str:
    if pt is None:
        return ""
    pt = int(pt)
    sign = "-" if pt < 0 else ""
    return f"{sign}{abs(pt) // 100}.{abs(pt) % 100:02d}"


_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _safe_cell(value: Any) -> Any:
    """Neutralize spreadsheet formula injection in user-typed text (names, payees, notes, references).

    Numbers stay numeric; amounts are formatted by :func:`_egp` *before* this and must keep their sign, so only
    text that is not a plain signed decimal is prefixed with an apostrophe.
    """
    if value is None:
        return ""
    if isinstance(value, str) and value.startswith(_FORMULA_PREFIXES):
        if value[0] == "-" and value[1:].replace(".", "", 1).isdigit():
            return value                                   # a negative amount such as "-12.00"
        return "'" + value
    return value


def _csv_bytes(header: list[str], rows: list[list[Any]]) -> bytes:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow([_safe_cell(h) for h in header])
    for r in rows:
        w.writerow([_safe_cell(v) for v in r])
    return ("\ufeff" + buf.getvalue()).encode("utf-8")       # BOM so Excel opens UTF-8 Arabic correctly


EXPORTS = ("receipts", "expenses", "overhead", "clients", "service_accounts")


def export_csv(p: Principal, report: str, **params) -> tuple[str, bytes]:
    """
    CSV export (UTF-8 with BOM) of one report, containing only rows the principal may EXPORT and only
    fields they may read. Every export is audited (``export.<report>``).
    """
    from app import audit
    from app.i18n import t

    require(report in EXPORTS, "err_not_found")
    if not p.is_staff:
        raise Forbidden()
    lang = p.lang if p.lang in ("ar", "en") else "ar"
    tr = lambda k: t(k, lang)  # noqa: E731
    name = lambda r, pfx: r.get(f"{pfx}_{lang}") or r.get(f"{pfx}_ar") or ""  # noqa: E731
    yes = lambda b: tr("rp_yes") if b else ""  # noqa: E731
    lim = int(params.get("limit", 100_000))
    allowed_params = {k: params.get(k) for k in ("client_id", "date_from", "date_to", "service_type",
                                                 "mine_only", "as_of") if params.get(k) is not None}

    if report == "receipts":
        if not (p.allows("fees_received", "export") or p.allows("pass_through", "export")):
            raise Forbidden()
        stmt = _receipt_stmt(p, action="export", client_id=params.get("client_id"),
                             date_from=params.get("date_from"), date_to=params.get("date_to")).limit(lim)
        data = [_project_receipt(p, r) for r in db.read(lambda c: db.rows(c, stmt), label="reports.export")]
        header = [tr(k) for k in ("rp_col_date", "rp_col_file", "rp_col_client", "rp_col_service",
                                  "rp_col_purpose", "rp_col_amount", "rp_col_method", "rp_col_reference",
                                  "rp_col_entry", "rp_col_reason", "rp_col_opening")]
        rows = [[r["received_on"].isoformat(), r["file_number"], r["client_name"], name(r, "type_name"),
                 tr(f"rp_purpose_{r['purpose']}"), _egp(r["amount_pt"]), tr(f"rp_method_{r['method']}"),
                 r["reference"], tr(f"rp_entry_{r['entry_type']}"), r["reason"], yes(r["is_opening"])]
                for r in data]
    elif report in ("expenses", "overhead"):
        company = report == "overhead"
        if not p.allows("overhead" if company else "expenses", "export"):
            raise Forbidden()
        stmt = _expense_stmt(p, action="export", company=company, client_id=params.get("client_id"),
                             service_type=params.get("service_type"), date_from=params.get("date_from"),
                             date_to=params.get("date_to"), mine_only=bool(params.get("mine_only"))).limit(lim)
        data = [_project_expense(p, r) for r in db.read(lambda c: db.rows(c, stmt), label="reports.export")]
        keys = ["rp_col_date", "rp_col_file", "rp_col_client", "rp_col_service", "rp_col_category",
                "rp_col_amount", "rp_col_funding", "rp_col_eligible", "rp_col_method", "rp_col_payee",
                "rp_col_notes", "rp_col_entry", "rp_col_reason", "rp_col_opening"]
        if p.is_admin:
            keys.append("rp_col_created_by")
        header = [tr(k) for k in keys]
        rows = []
        for r in data:
            line = [r["business_date"].isoformat(), r["file_number"], r["client_name"], name(r, "type_name"),
                    name(r, "category"), _egp(r["amount_pt"]), tr(f"rp_funding_{r['funding']}"),
                    yes(r["supervision_eligible"]), tr(f"rp_method_{r['method']}"), r["payee"], r["notes"],
                    tr(f"rp_entry_{r['entry_type']}"), r["reason"], yes(r["is_opening"])]
            if p.is_admin:
                line.append(r["created_by_name"])
            rows.append(line)
    elif report == "clients":
        if not p.allows("clients", "export"):
            raise Forbidden()
        c = m.clients
        stmt = (select(c.c.id, c.c.file_number, c.c.name, c.c.plot_number, c.c.mobile, c.c.location,
                       c.c.is_active, c.c.notes)
                .where(c.c.kind == "client", access_clause(p, "clients", c.c.id, action="export"))
                .order_by(c.c.file_number).limit(lim))
        data = db.read(lambda conn: db.rows(conn, stmt), label="reports.export")
        any_contact = any(_readable(p, "contact", r["id"]) for r in data)
        header = [tr(k) for k in ("rp_col_file", "rp_col_client", "rp_col_plot")]
        if any_contact:
            header += [tr("rp_col_mobile"), tr("rp_col_location")]
        rows = []
        for r in data:
            line = [r["file_number"], r["name"], r["plot_number"]]
            if any_contact:
                vis = _readable(p, "contact", r["id"])
                line += [r["mobile"] if vis else "", r["location"] if vis else ""]
            rows.append(line)
    else:  # service_accounts
        if not p.allows("fee_margin", "export"):
            raise Forbidden()
        as_of = _as_of(params.get("as_of"))
        data = db.read(lambda conn: _service_rows(
            conn, and_(access_clause(p, "clients", m.clients.c.id),
                       access_clause(p, "fee_margin", m.clients.c.id, action="export")), as_of,
            client_id=params.get("client_id")), label="reports.export")
        panels = [project_service(p, r) for r in data]
        cols = [k for k in LABELS if k != "agreement_pending" and any(k in pn for pn in panels)]
        header = [tr("rp_col_file"), tr("rp_col_service")] + [tr(LABELS[k]) for k in cols]
        rows = []
        for pn in panels:
            line = [pn["file_number"], name(pn, "type_name")]
            for k in cols:
                v = pn.get(k)
                line.append(v.isoformat() if isinstance(v, date) else _egp(v) if k.endswith("_pt") else v)
            rows.append(line)

    payload = _csv_bytes(header, rows)
    audit.record(p, f"export.{report}", "report", report,
                 client_id=params.get("client_id"),
                 after={"rows": len(rows), "params": {k: str(v) for k, v in allowed_params.items()}})
    log.info("report.exported", report=report, rows=len(rows))
    stamp = cairo_today().isoformat()
    return f"{report}_{stamp}.csv", payload
