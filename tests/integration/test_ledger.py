"""Integration (real PostgreSQL): app.ledger — permissions, split receipts, corrections, idempotency, audit."""

from __future__ import annotations

from datetime import date

import pytest
from sqlalchemy import text

from app import ledger, reports, settlement
from app.errors import Conflict, DomainError, Forbidden, NotFound
from app.permissions import PRESETS, Grant, Principal
from conftest import make_user

pytestmark = pytest.mark.integration

EGP = 100
D1, D2 = date(2026, 10, 1), date(2026, 10, 15)


def _client(engine, file_number: int, name: str = "عميل") -> int:
    with engine.begin() as c:
        return c.execute(text("INSERT INTO clients (file_number, name) VALUES (:f, :n) RETURNING id"),
                         {"f": file_number, "n": name}).scalar_one()


def _employee(engine, username: str, company_id: int, *, scope: str = "named", clients=(), defaults=None,
              overrides=None) -> Principal:
    uid = make_user(engine, username, "employee", client_scope=scope)
    return Principal(id=uid, username=username, full_name=username, role="employee", client_scope=scope,
                     scoped_clients=frozenset(clients), defaults=defaults or {}, overrides=overrides or {},
                     company_client_id=company_id)


def _cat(engine, service_type: str, code: str | None = None) -> int:
    sql = "SELECT id FROM expense_categories WHERE service_type_code = :s AND is_active"
    if code:
        sql += " AND code = :c"
    with engine.connect() as c:
        return c.execute(text(sql + " ORDER BY sort_order LIMIT 1"), {"s": service_type, "c": code}).scalar_one()


def _scalar(engine, sql: str, **params):
    with engine.connect() as c:
        return c.execute(text(sql), params).scalar_one()


def _service_cash(engine, sid: int) -> int:
    received = _scalar(engine, "SELECT COALESCE(SUM(amount_pt), 0) FROM receipt_allocations WHERE service_id=:s", s=sid)
    paid = _scalar(engine, "SELECT COALESCE(SUM(amount_pt), 0) FROM expenses WHERE service_id=:s", s=sid)
    return int(received) - int(paid)


def _actions(engine) -> list[str]:
    with engine.connect() as c:
        return [a for (a,) in c.execute(text("SELECT action FROM audit_events ORDER BY seq"))]


@pytest.fixture()
def setup(pg, admin):
    """Client A (file 1026) with building permits (fixed fee 50,000 approved) and execution; client B."""
    a, b = _client(pg, 1026), _client(pg, 1027)
    permits = ledger.open_service(admin, a, "building_permits", D1, agreement={
        "agreement_date": D1, "fixed_fee_pt": 50_000 * EGP})
    ledger.approve_agreement(admin, permits["agreement_id"])
    execution = ledger.open_service(admin, a, "execution", D1)["service_id"]
    b_permits = ledger.open_service(admin, b, "building_permits", D1)["service_id"]
    return {"a": a, "b": b, "permits": permits["service_id"], "execution": execution, "b_permits": b_permits}


def test_split_receipt_fixture_and_independent_services(pg, admin, setup):
    """Contract §3 synthetic fixture: 30,000 = 25,000 fees + 5,000 pass-through; expenses 1,000 fees + 4,500 client."""
    s = setup
    r = ledger.post_receipt(admin, s["a"], D2, "bank_transfer", "TRX-1", "", [
        {"service_id": s["permits"], "purpose": "fees", "amount_pt": 25_000 * EGP},
        {"service_id": s["permits"], "purpose": "pass_through", "amount_pt": 5_000 * EGP}])
    assert r["total_pt"] == 30_000 * EGP and len(r["allocation_ids"]) == 2
    cat = _cat(pg, "building_permits")
    ledger.post_expense(admin, s["permits"], cat, D2, 1_000 * EGP, "fees")
    ledger.post_expense(admin, s["permits"], cat, D2, 4_500 * EGP, "client", payee="x", notes="soil report")
    ledger.post_expense(admin, s["execution"], _cat(pg, "execution"), D2, 700 * EGP, "client")

    assert _service_cash(pg, s["permits"]) == 24_500 * EGP          # execution spending does not leak in
    assert _service_cash(pg, s["execution"]) == -700 * EGP
    assert _scalar(pg, "SELECT total_pt FROM receipt_headers WHERE id=:i", i=r["receipt_id"]) == \
        _scalar(pg, "SELECT SUM(amount_pt) FROM receipt_allocations WHERE header_id=:i", i=r["receipt_id"])
    got = ledger.get_receipt(admin, r["receipt_id"])
    assert [a["purpose"] for a in got["allocations"]] == ["fees", "pass_through"] and got["reversed_by"] is None

    # Allocation rules: execution funds only on the execution service; services must belong to the client.
    with pytest.raises(DomainError, match="err_receipt_purpose"):
        ledger.post_receipt(admin, s["a"], D2, "cash", allocations=[
            {"service_id": s["permits"], "purpose": "execution", "amount_pt": 100}])
    with pytest.raises(DomainError, match="err_service"):
        ledger.post_receipt(admin, s["a"], D2, "cash", allocations=[
            {"service_id": s["b_permits"], "purpose": "fees", "amount_pt": 100}])
    with pytest.raises(DomainError, match="err_amount"):
        ledger.post_receipt(admin, s["a"], D2, "cash", allocations=[
            {"service_id": s["permits"], "purpose": "fees", "amount_pt": 10.5}])   # floats never accepted
    with pytest.raises(DomainError, match="err_category"):                         # category of another type
        ledger.post_expense(admin, s["permits"], _cat(pg, "execution"), D2, 100, "client")
    with pytest.raises(DomainError, match="err_service"):                          # overhead path only
        ledger.post_expense(admin, ledger.services_for_entry(admin, None, "overhead")[0]["id"],
                            _cat(pg, "company"), D2, 100, "fees")


def test_void_receipt_with_replacement(pg, admin, setup):
    s = setup
    r = ledger.post_receipt(admin, s["a"], D2, "cash", allocations=[
        {"service_id": s["permits"], "purpose": "fees", "amount_pt": 1_000 * EGP}])
    with pytest.raises(DomainError, match="err_reason_required"):
        ledger.void_receipt(admin, r["receipt_id"], "  ")
    out = ledger.void_receipt(admin, r["receipt_id"], "wrong split", replacement={"allocations": [
        {"service_id": s["permits"], "purpose": "fees", "amount_pt": 600 * EGP},
        {"service_id": s["permits"], "purpose": "pass_through", "amount_pt": 400 * EGP}]})
    assert out["replacement_id"] and out["reversal_id"]
    assert _scalar(pg, "SELECT COALESCE(SUM(amount_pt),0) FROM receipt_allocations WHERE service_id=:s AND purpose='fees'",
                   s=s["permits"]) == 600 * EGP
    rev = ledger.get_receipt(admin, out["reversal_id"])
    assert rev["entry_type"] == "reversal" and rev["total_pt"] == -1_000 * EGP and rev["reason"] == "wrong split"
    assert ledger.get_receipt(admin, r["receipt_id"])["reversed_by"] == out["reversal_id"]
    rep = ledger.get_receipt(admin, out["replacement_id"])
    assert rep["method"] == "cash" and rep["received_on"] == D2           # header defaults to the original
    with pytest.raises(DomainError, match="err_already_reversed"):
        ledger.void_receipt(admin, r["receipt_id"], "again")
    with pytest.raises(DomainError, match="err_already_reversed"):
        ledger.void_receipt(admin, out["reversal_id"], "void a reversal")
    assert _actions(pg)[-2:] == ["receipt.voided", "receipt.posted"]

def test_idempotent_posting(pg, admin, setup, company_id):
    s = setup
    alloc = [{"service_id": s["permits"], "purpose": "fees", "amount_pt": 500}]
    first = ledger.post_receipt(admin, s["a"], D2, "cash", allocations=alloc, idempotency_key="k-rcpt-1")
    again = ledger.post_receipt(admin, s["a"], D2, "cash", allocations=alloc, idempotency_key="k-rcpt-1")
    assert again["receipt_id"] == first["receipt_id"]
    assert _scalar(pg, "SELECT count(*) FROM receipt_headers") == 1

    cat = _cat(pg, "building_permits")
    e1 = ledger.post_expense(admin, s["permits"], cat, D2, 300, "client", idempotency_key="k-exp-1")
    e2 = ledger.post_expense(admin, s["permits"], cat, D2, 300, "client", idempotency_key="k-exp-1")
    assert e1 == e2 and _scalar(pg, "SELECT count(*) FROM expenses") == 1
    v1 = ledger.void_expense(admin, e1["expense_id"], "dup", idempotency_key="k-void-1")
    assert ledger.void_expense(admin, e1["expense_id"], "dup", idempotency_key="k-void-1") == v1

    emp = _employee(pg, "emp1", company_id, scope="all", defaults={"expenses": Grant.of(["read", "create"])})
    with pytest.raises(Conflict):                        # same key from another user / action is not a replay
        ledger.post_expense(emp, s["permits"], cat, D2, 300, "client", idempotency_key="k-exp-1")


def test_employee_scope_rights_and_review_flag(pg, admin, setup, company_id):
    s = setup
    cat = _cat(pg, "building_permits")
    khalid = _employee(pg, "khalid", company_id, clients=[s["a"]], defaults=PRESETS["expense_recorder"])
    other = _employee(pg, "sara", company_id, clients=[s["a"]], defaults=PRESETS["expense_recorder"])

    mine = ledger.post_expense(khalid, s["permits"], cat, D2, 200, "client")["expense_id"]
    theirs = ledger.post_expense(other, s["permits"], cat, D2, 300, "client")["expense_id"]
    assert _scalar(pg, "SELECT created_by FROM expenses WHERE id=:i", i=mine) == khalid.id
    assert ledger.get_expense(khalid, mine)["amount_pt"] == 200
    with pytest.raises(NotFound):                         # own record scope: others' rows are invisible
        ledger.get_expense(khalid, theirs)
    assert ledger.get_expense(admin, theirs)["created_by"] == other.id

    with pytest.raises(NotFound):                         # client B is out of scope (no existence leak)
        ledger.post_expense(khalid, s["b_permits"], cat, D2, 100, "client")
    with pytest.raises(NotFound):
        ledger.services_for_entry(khalid, s["b"], "expense")
    b_exp = ledger.post_expense(admin, s["b_permits"], cat, D2, 100, "client")["expense_id"]
    with pytest.raises(NotFound):
        ledger.get_expense(khalid, b_exp)
    with pytest.raises(Forbidden):                        # no receipt rights at all
        ledger.post_receipt(khalid, s["a"], D2, "cash", allocations=[
            {"service_id": s["permits"], "purpose": "fees", "amount_pt": 100}])
    with pytest.raises(Forbidden):                        # correcting needs its own grant
        ledger.void_expense(khalid, mine, "typo")
    with pytest.raises(Forbidden):
        ledger.post_overhead(khalid, _cat(pg, "company"), D2, 100)
    with pytest.raises(Forbidden):
        ledger.update_client(khalid, s["a"], mobile="0100")
    assert [x["id"] for x in ledger.services_for_entry(khalid, s["a"], "expense")] == [s["permits"], s["execution"]]

    # Employee writes are flagged for admin review; admin writes are not.
    with pg.connect() as c:
        flags = dict(c.execute(text("SELECT entity_id, needs_review FROM audit_events "
                                    "WHERE action='expense.posted'")).all())
    assert flags[str(mine)] is True and flags[str(theirs)] is True and flags[str(b_exp)] is False

    # Per-client override replaces the default: fees on A allowed, pass-through not.
    cashier = _employee(pg, "cashier", company_id, clients=[s["a"]], overrides={
        (s["a"], "fees_received"): Grant.of(["read", "create"])})
    ledger.post_receipt(cashier, s["a"], D2, "cash", allocations=[
        {"service_id": s["permits"], "purpose": "fees", "amount_pt": 100}])
    with pytest.raises(Forbidden):
        ledger.post_receipt(cashier, s["a"], D2, "cash", allocations=[
            {"service_id": s["permits"], "purpose": "fees", "amount_pt": 100},
            {"service_id": s["permits"], "purpose": "pass_through", "amount_pt": 100}])
    entry = ledger.services_for_entry(cashier, s["a"], "receipt")
    assert {x["id"]: x["purposes"] for x in entry} == {s["permits"]: ["fees"], s["execution"]: ["fees"]}

def test_void_expense_releases_payment_links_and_replaces(pg, admin, setup):
    s = setup
    cat = _cat(pg, "execution")
    exp = ledger.post_expense(admin, s["execution"], cat, D2, 1_000 * EGP, "client")["expense_id"]
    sup = settlement.create_supplier(admin, "مورد")["supplier_id"]
    ob = settlement.post_obligation(admin, s["execution"], supplier_id=sup, obligation_date=D2,
                                    amount_pt=2_000 * EGP, description="حديد", supervision_eligible=False)
    settlement.link_payment(admin, ob["obligation_id"], exp, 1_000 * EGP)

    out = ledger.void_expense(admin, exp, "wrong amount", replacement={"amount_pt": 900 * EGP})
    assert out["links_reversed"] == 1 and out["replacement_id"]
    assert _scalar(pg, "SELECT SUM(amount_pt) FROM supplier_payment_allocations WHERE expense_id=:e", e=exp) == 0
    assert _service_cash(pg, s["execution"]) == -900 * EGP
    rep = ledger.get_expense(admin, out["replacement_id"])
    assert (rep["category_id"], rep["funding"], rep["service_id"]) == (cat, "client", s["execution"])
    assert ledger.get_expense(admin, exp)["reversed_by"] == out["reversal_id"]
    with pytest.raises(DomainError, match="err_already_reversed"):
        ledger.void_expense(admin, exp, "again")
    assert "payment_link.reversed" in _actions(pg) and "expense.voided" in _actions(pg)


def test_employee_correct_own_only(pg, admin, setup, company_id):
    s = setup
    cat = _cat(pg, "building_permits")
    grant = Grant.of(["read", "create", "correct"], record_scope="own")
    emp = _employee(pg, "emp2", company_id, scope="all", defaults={"expenses": grant})
    mine = ledger.post_expense(emp, s["permits"], cat, D2, 500, "fees")["expense_id"]
    admins = ledger.post_expense(admin, s["permits"], cat, D2, 500, "fees")["expense_id"]
    with pytest.raises(NotFound):
        ledger.void_expense(emp, admins, "not mine")
    out = ledger.void_expense(emp, mine, "typo", replacement={"amount_pt": 450})
    assert _scalar(pg, "SELECT created_by FROM expenses WHERE id=:i", i=out["replacement_id"]) == emp.id
    with pg.connect() as c:
        assert c.execute(text("SELECT bool_and(needs_review) FROM audit_events WHERE actor_id=:u"),
                         {"u": emp.id}).scalar_one() is True


def test_agreements_drafts_approval_and_eligibility(pg, admin, setup, company_id):
    s = setup
    d = ledger.create_agreement_draft(admin, s["execution"], agreement_date=D1, rate_bp=700)
    with pytest.raises(DomainError, match="err_agreement_draft_exists"):
        ledger.create_agreement_draft(admin, s["execution"], agreement_date=D1, rate_bp=500)
    with pytest.raises(DomainError, match="err_fee_kind"):
        ledger.update_agreement_draft(admin, d["agreement_id"], 1, agreement_date=D1, fixed_fee_pt=100)
    upd = ledger.update_agreement_draft(admin, d["agreement_id"], 1, agreement_date=D1, rate_bp=800,
                                        supervision_basis="paid")
    with pytest.raises(Conflict):                                    # stale row_version
        ledger.update_agreement_draft(admin, d["agreement_id"], 1, agreement_date=D1, rate_bp=900)

    cat = _cat(pg, "execution")
    with pytest.raises(DomainError, match="err_eligible_agreement"):  # no approved supervision agreement yet
        ledger.post_expense(admin, s["execution"], cat, D2, 100, "client", supervision_eligible=True)
    ledger.approve_agreement(admin, d["agreement_id"], row_version=upd["row_version"])
    ledger.post_expense(admin, s["execution"], cat, D2, 100, "client", supervision_eligible=True)
    with pytest.raises(DomainError, match="err_eligible"):           # fee-borne items never carry the fee
        ledger.post_expense(admin, s["execution"], cat, D2, 100, "fees", supervision_eligible=True)

    # Revision: a reason is mandatory; approved versions stay immutable history.
    rev = ledger.create_agreement_draft(admin, s["execution"], agreement_date=D2, rate_bp=700,
                                        supervision_basis="approved")
    with pytest.raises(DomainError, match="err_reason_required"):
        ledger.approve_agreement(admin, rev["agreement_id"])
    assert ledger.approve_agreement(admin, rev["agreement_id"], "owner approved basis switch")["revision"] is True
    with pytest.raises(DomainError, match="err_agreement_not_draft"):
        ledger.discard_agreement_draft(admin, rev["agreement_id"])
    assert _scalar(pg, "SELECT count(*) FROM agreement_versions WHERE service_id=:s AND status='approved'",
                   s=s["execution"]) == 2
    assert "agreement.revised" in _actions(pg)

    editor = _employee(pg, "ed", company_id, scope="all", defaults=PRESETS["editor"])
    d3 = ledger.create_agreement_draft(editor, s["permits"], agreement_date=D2, fixed_fee_pt=60_000 * EGP)
    with pytest.raises(Forbidden):                                   # approval is a separate right
        ledger.approve_agreement(editor, d3["agreement_id"], "raise")
    ledger.discard_agreement_draft(editor, d3["agreement_id"], "not agreed")
    with pytest.raises(DomainError, match="err_service_exists"):
        ledger.open_service(editor, s["a"], "building_permits", D2)


def test_admin_finds_employee_draft_via_list_agreements(pg, admin, setup, company_id):
    """An employee's draft is discoverable (and approvable) by the admin in a different session."""
    s = setup
    editor = _employee(pg, "ed2", company_id, scope="all", defaults=PRESETS["editor"])
    d = ledger.create_agreement_draft(editor, s["execution"], agreement_date=D1, rate_bp=600)
    versions = ledger.list_agreements(admin, s["execution"])
    draft = next(v for v in versions if v["status"] == "draft")
    assert draft["id"] == d["agreement_id"] and "idempotency_key" not in draft
    ledger.approve_agreement(admin, draft["id"], row_version=draft["row_version"])
    assert ledger.list_agreements(admin, s["execution"])[0]["status"] == "approved"
    outsider = _employee(pg, "out", company_id, clients=(s["b"],), defaults=PRESETS["editor"])
    with pytest.raises(NotFound):                                    # out-of-scope client stays invisible
        ledger.list_agreements(outsider, s["execution"])


def test_opening_entries_admin_only(pg, admin, setup, company_id):
    s = setup
    boss = _employee(pg, "boss", company_id, scope="all", defaults={
        m: Grant.of(acts) for m, acts in (("fees_received", ["read", "create", "correct"]),
                                          ("expenses", ["read", "create", "correct"]))})
    alloc = [{"service_id": s["permits"], "purpose": "fees", "amount_pt": 10_000 * EGP}]
    with pytest.raises(Forbidden):
        ledger.post_opening_receipt(boss, s["a"], D1, alloc)
    with pytest.raises(Forbidden):
        ledger.post_opening_expense(boss, s["permits"], _cat(pg, "building_permits"), D1, 100, "fees")
    r = ledger.post_opening_receipt(admin, s["a"], D1, alloc, notes="carried over from workbook")
    head = ledger.get_receipt(admin, r["receipt_id"])
    assert head["is_opening"] is True and head["method"] == "opening"
    e = ledger.post_opening_expense(admin, s["permits"], _cat(pg, "building_permits"), D1, 100, "fees")
    assert ledger.get_expense(admin, e["expense_id"])["is_opening"] is True
    with pytest.raises(Forbidden):                                   # employees cannot correct opening rows
        ledger.void_receipt(boss, r["receipt_id"], "x")
    with pytest.raises(Forbidden):
        ledger.void_expense(boss, e["expense_id"], "x")
    assert ledger.void_receipt(admin, r["receipt_id"], "wrong legacy figure")["reversal_id"]
    assert "receipt.opening_posted" in _actions(pg)


def test_overhead_and_client_master_data(pg, admin, setup, company_id):
    s = setup
    cat = _cat(pg, "company")
    o = ledger.post_overhead(admin, cat, D2, 3_000 * EGP, notes="rent October")
    row = ledger.get_expense(admin, o["expense_id"])
    assert row["funding"] == "company" and row["client_id"] == company_id
    # Company expenses are admin only: even a (legacy/forged) overhead grant row gives an employee nothing.
    office = _employee(pg, "office", company_id, defaults={"overhead": Grant.of(["read", "create"])})
    with pytest.raises(Forbidden):
        ledger.post_overhead(office, cat, D2, 100)
    with pytest.raises(Forbidden):
        ledger.get_expense(office, o["expense_id"])
    with pytest.raises(Forbidden):
        reports.overhead_report(office)
    assert not office.can_see_company_result()
    with pytest.raises(Forbidden):
        ledger.post_expense(office, s["permits"], _cat(pg, "building_permits"), D2, 100, "client")

    contact = _employee(pg, "contact", company_id, clients=[s["a"]], defaults={
        "contact": Grant.of(["read", "edit"]), "status": Grant.of(["read", "edit"])})
    assert ledger.update_client(contact, s["a"], mobile="+20 100 000 0000") == {"mobile": "+20 100 000 0000"}
    with pytest.raises(Forbidden):                                   # name is not a contact field
        ledger.update_client(contact, s["a"], name="other")
    with pytest.raises(NotFound):
        ledger.update_client(contact, s["b"], mobile="1")
    ledger.set_public_status(contact, s["permits"], "waiting_authority", "بانتظار الحي")
    assert _scalar(pg, "SELECT public_status FROM services WHERE id=:s", s=s["permits"]) == "waiting_authority"

    ledger.set_client_active(admin, s["b"], False, "closed file")
    with pytest.raises(DomainError, match="err_client_inactive"):
        ledger.post_expense(admin, s["b_permits"], _cat(pg, "building_permits"), D2, 100, "client")
    with pytest.raises(DomainError, match="err_company_locked"):
        ledger.set_client_active(admin, company_id, False)
    ledger.set_service_status(admin, s["execution"], "archived", "finished")
    with pytest.raises(DomainError, match="err_service_archived"):
        ledger.post_expense(admin, s["execution"], _cat(pg, "execution"), D2, 100, "client")
    reopened = ledger.open_service(admin, s["a"], "execution", D2)["service_id"]
    assert reopened != s["execution"]
    with pytest.raises(DomainError, match="err_service_exists"):    # archived one cannot come back now
        ledger.set_service_status(admin, s["execution"], "active")
    with pytest.raises(DomainError, match="err_date"):
        ledger.post_expense(admin, reopened, _cat(pg, "execution"), date(2999, 1, 1), 100, "client")
