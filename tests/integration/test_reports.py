"""
Integration (real PostgreSQL): read models, contract fixtures, reversals, as-of dates, projections, portal,
search and exports. Ledger rows are inserted directly with SQL (tables are append-only; a receipt's
allocations must balance its header at COMMIT, so each receipt is one transaction).
"""

from __future__ import annotations

import json
from datetime import date

import pytest
from sqlalchemy import text

from app import reports as r
from app.errors import Forbidden, NotFound
from app.permissions import Grant, Principal

pytestmark = pytest.mark.integration

EGP = 100
D = date


# ----------------------------------------------------------------------------- SQL fixture helpers
def q(engine, sql, **params):
    with engine.begin() as c:
        res = c.execute(text(sql), params)
        return res.scalar_one() if res.returns_rows else None


def client(engine, file_number, name="عميل", plot="", mobile="", location="", notes=""):
    return q(engine, "INSERT INTO clients (file_number, name, plot_number, mobile, location, notes) "
                     "VALUES (:f, :n, :p, :m, :l, :no) RETURNING id",
             f=file_number, n=name, p=plot, m=mobile, l=location, no=notes)


def service(engine, cid, stype="building_permits", notes="", public_note=""):
    return q(engine, "INSERT INTO services (client_id, service_type_code, opened_on, notes, public_note) "
                     "VALUES (:c, :t, '2026-01-01', :n, :pn) RETURNING id", c=cid, t=stype, n=notes, pn=public_note)


def agreement(engine, sid, admin_id, *, version=1, fixed=None, rate=None, basis=None, effective="2026-01-01",
              status="approved"):
    kind = "fixed" if fixed is not None else "supervision"
    return q(engine, "INSERT INTO agreement_versions (service_id, version, agreement_date, effective_from, fee_kind, "
                     "fixed_fee_pt, rate_bp, supervision_basis, status, approved_by, approved_at) VALUES "
                     "(:s, :v, :e, :e, :k, :f, :r, :b, :st, :a, CASE WHEN :st = 'approved' THEN now() END) "
                     "RETURNING id", s=sid, v=version, e=effective, k=kind, f=fixed, r=rate, b=basis, st=status,
             a=admin_id if status == "approved" else None)


def receipt(engine, cid, on, allocs, *, method="bank_transfer", reverses=None, reason="", created_by=None):
    """``allocs`` = [(service_id, purpose, amount_pt[, reverses_alloc_id])]; returns (header_id, [alloc ids])."""
    total = sum(a[2] for a in allocs)
    with engine.begin() as c:
        hid = c.execute(text(
            "INSERT INTO receipt_headers (client_id, received_on, total_pt, method, is_opening, entry_type, "
            "reverses_id, reason, created_by) VALUES (:c, :d, :t, :m, :o, :et, :rv, :rs, :cb) RETURNING id"),
            {"c": cid, "d": on, "t": total, "m": method, "o": method == "opening",
             "et": "reversal" if reverses else "original", "rv": reverses, "rs": reason, "cb": created_by}).scalar_one()
        ids = [c.execute(text(
            "INSERT INTO receipt_allocations (header_id, client_id, service_id, purpose, amount_pt, reverses_id) "
            "VALUES (:h, :c, :s, :p, :a, :rv) RETURNING id"),
            {"h": hid, "c": cid, "s": a[0], "p": a[1], "a": a[2], "rv": a[3] if len(a) > 3 else None}).scalar_one()
            for a in allocs]
    return hid, ids


def reverse_receipt(engine, cid, hid, on, reason="خطأ"):
    with engine.connect() as c:
        allocs = c.execute(text("SELECT id, service_id, purpose, amount_pt FROM receipt_allocations "
                                "WHERE header_id = :h ORDER BY id"), {"h": hid}).all()
    return receipt(engine, cid, on, [(a.service_id, a.purpose, -a.amount_pt, a.id) for a in allocs],
                   reverses=hid, reason=reason)


def category(engine, stype):
    return q(engine, "SELECT id FROM expense_categories WHERE service_type_code = :t ORDER BY sort_order LIMIT 1",
             t=stype)


def expense(engine, cid, sid, stype, on, amount, funding, by, *, eligible=False, payee="", notes="",
            reverses=None, reason="", method="cash"):
    if reverses:
        orig = None
        with engine.connect() as c:
            orig = c.execute(text("SELECT funding, supervision_eligible, category_id FROM expenses WHERE id=:i"),
                             {"i": reverses}).one()
        funding, eligible, cat = orig.funding, orig.supervision_eligible, orig.category_id
    else:
        cat = category(engine, stype)
    return q(engine, "INSERT INTO expenses (client_id, service_id, service_type_code, category_id, business_date, "
                     "amount_pt, funding, supervision_eligible, method, payee, notes, is_opening, entry_type, "
                     "reverses_id, reason, created_by) VALUES (:c, :s, :t, :cat, :d, :a, :f, :e, :m, :p, :n, :o, "
                     ":et, :rv, :rs, :by) RETURNING id",
             c=cid, s=sid, t=stype, cat=cat, d=on, a=amount, f=funding, e=eligible, m=method, p=payee, n=notes,
             o=method == "opening", et="reversal" if reverses else "original", rv=reverses, rs=reason, by=by)


def obligation(engine, cid, sid, supplier_id, amount, by, on="2026-02-01", eligible=True, client_borne=True):
    return q(engine, "INSERT INTO supplier_obligations (client_id, service_id, supplier_id, amount_pt, approved_on, "
                     "supervision_eligible, client_borne, created_by, description) VALUES "
                     "(:c, :s, :sp, :a, :d, :e, :cb, :by, 'أعمال خرسانة') RETURNING id",
             c=cid, s=sid, sp=supplier_id, a=amount, d=on, e=eligible, cb=client_borne, by=by)


def link(engine, oid, eid, sid, amount, by):
    return q(engine, "INSERT INTO supplier_payment_allocations (obligation_id, expense_id, service_id, amount_pt, "
                     "created_by) VALUES (:o, :e, :s, :a, :by) RETURNING id", o=oid, e=eid, s=sid, a=amount, by=by)


def employee(engine, company_id, username, *, scope="named", clients=(), defaults=None, overrides=None):
    from conftest import make_user

    uid = make_user(engine, username, "employee", client_scope=scope)
    return Principal(id=uid, username=username, full_name=username, role="employee", client_scope=scope,
                     scoped_clients=frozenset(clients), defaults=defaults or {}, overrides=overrides or {},
                     company_client_id=company_id)


VIEW = Grant.of(["read"])
ALL_READ = {mod: VIEW for mod in ("clients", "contact", "status", "agreements", "fees_received", "pass_through",
                                  "expenses", "cash", "fee_margin", "estimates", "settlement")}


def fixture_a(engine, admin_id, file_number=1026, name="أحمد محمود", plot="٤٦"):
    cid = client(engine, file_number, name, plot=plot, mobile="01000000000", notes="STAFF-CLIENT-NOTE")
    sid = service(engine, cid, "building_permits", notes="STAFF-SERVICE-NOTE", public_note="جاري استخراج الرخصة")
    agreement(engine, sid, admin_id, fixed=50_000 * EGP)
    receipt(engine, cid, D(2026, 1, 10), [(sid, "fees", 25_000 * EGP), (sid, "pass_through", 5_000 * EGP)])
    expense(engine, cid, sid, "building_permits", D(2026, 1, 12), 1_000 * EGP, "fees", admin_id, payee="PAYEE-X")
    expense(engine, cid, sid, "building_permits", D(2026, 1, 13), 4_500 * EGP, "client", admin_id,
            notes="EXPENSE-NOTE")
    return cid, sid


# ----------------------------------------------------------------------------- contract fixtures
def test_contract_fixture_a(pg, admin):
    cid, sid = fixture_a(pg, admin.id)
    acc = r.service_account(admin, sid, as_of=D(2026, 2, 1))
    assert acc["cash_balance_pt"] == 24_500 * EGP
    assert acc["estimated_fee_margin_pt"] == 49_000 * EGP
    assert acc["outstanding_fees_pt"] == 25_000 * EGP
    assert acc["pass_through_remaining_pt"] == 500 * EGP
    assert acc["entitlement_pt"] == 50_000 * EGP and acc["fees_received_pt"] == 25_000 * EGP
    assert acc["first_transfer_date"] == D(2026, 1, 10)
    assert acc["labels"]["cash_balance_pt"] == "rp_cash_balance"
    assert acc["labels"]["entitlement_pt"] == "rp_entitlement_fixed"
    assert "execution_client_position_pt" not in acc          # execution-only figures absent elsewhere

    prof = r.client_profile(admin, cid, as_of=D(2026, 2, 1))
    assert prof["services"][0]["cash_balance_pt"] == 24_500 * EGP and prof["mobile"] == "01000000000"


def test_contract_fixture_b_execution_and_basis_switch(pg, admin):
    cid = client(pg, 1100, "عميل تنفيذ")
    sid = service(pg, cid, "execution")
    agreement(pg, sid, admin.id, rate=700, basis="paid", effective="2026-01-01")
    sup = q(pg, "INSERT INTO suppliers (name, kind) VALUES ('SUPPLIER-X', 'contractor') RETURNING id")
    paid = expense(pg, cid, sid, "execution", D(2026, 2, 5), 100_000 * EGP, "client", admin.id, eligible=True)
    expense(pg, cid, sid, "execution", D(2026, 2, 6), 6_000 * EGP, "client", admin.id, eligible=False)
    oid = obligation(pg, cid, sid, sup, 140_000 * EGP, admin.id, on="2026-02-01")
    link(pg, oid, paid, sid, 100_000 * EGP, admin.id)
    receipt(pg, cid, D(2026, 2, 1), [(sid, "execution", 150_000 * EGP)])

    acc = r.service_account(admin, sid, as_of=D(2026, 3, 1))
    assert acc["entitlement_pt"] == 7_000 * EGP
    assert acc["execution_paid_pt"] == 106_000 * EGP
    assert acc["supplier_outstanding_pt"] == 40_000 * EGP
    assert acc["standalone_execution_charges_pt"] == 6_000 * EGP
    # 140,000 obligation (payment inside it, counted once) + 6,000 unlinked − 150,000 received
    assert acc["execution_client_position_pt"] == -4_000 * EGP
    assert acc["labels"]["entitlement_pt"] == "rp_entitlement_supervision"

    st = r.execution_settlement(admin, sid, as_of=D(2026, 3, 1))
    assert st["fee_paid_basis_pt"] == 7_000 * EGP and st["fee_approved_basis_pt"] == 9_800 * EGP
    assert st["supervision_fee_pt"] == 7_000 * EGP
    assert st["paid_costs_pt"] == 106_000 * EGP and st["paid_excluded_pt"] == 6_000 * EGP
    assert st["supplier_outstanding_pt"] == 40_000 * EGP and st["client_position_pt"] == -4_000 * EGP
    assert st["obligations"][0]["outstanding_pt"] == 40_000 * EGP
    assert [u["unlinked_pt"] for u in st["unmatched_payments"]] == [6_000 * EGP]

    # Switching basis = a new approved agreement version effective later; as-of decides which applies.
    agreement(pg, sid, admin.id, version=2, rate=700, basis="approved", effective="2026-04-01")
    assert r.service_account(admin, sid, as_of=D(2026, 3, 31))["entitlement_pt"] == 7_000 * EGP
    assert r.service_account(admin, sid, as_of=D(2026, 4, 1))["entitlement_pt"] == 9_800 * EGP
    assert r.execution_settlement(admin, sid, as_of=D(2026, 4, 2))["supervision_fee_pt"] == 9_800 * EGP

    with pytest.raises(Exception):
        r.execution_settlement(admin, service(pg, cid, "design"))   # not an execution service


# ----------------------------------------------------------------------------- reversals & as-of
def test_reversal_netting_void_replace_and_first_transfer(pg, admin):
    cid = client(pg, 1200, "عميل تصحيح")
    sid = service(pg, cid)
    agreement(pg, sid, admin.id, fixed=20_000 * EGP)
    h1, _ = receipt(pg, cid, D(2026, 1, 1), [(sid, "fees", 10_000 * EGP)])
    reverse_receipt(pg, cid, h1, D(2026, 2, 1))                                 # void …
    receipt(pg, cid, D(2026, 2, 1), [(sid, "fees", 8_000 * EGP)])               # … and replace
    e1 = expense(pg, cid, sid, "building_permits", D(2026, 1, 5), 500 * EGP, "client", admin.id)
    expense(pg, cid, sid, "building_permits", D(2026, 2, 1), -500 * EGP, "client", admin.id, reverses=e1,
            reason="مبلغ غلط")
    expense(pg, cid, sid, "building_permits", D(2026, 2, 1), 400 * EGP, "client", admin.id)

    before = r.service_account(admin, sid, as_of=D(2026, 1, 15))
    assert before["fees_received_pt"] == 10_000 * EGP and before["client_borne_pt"] == 500 * EGP
    assert before["first_transfer_date"] == D(2026, 1, 1)              # not yet reversed at that date
    after = r.service_account(admin, sid, as_of=D(2026, 2, 10))
    assert after["fees_received_pt"] == 8_000 * EGP and after["client_borne_pt"] == 400 * EGP
    assert after["first_transfer_date"] == D(2026, 2, 1)               # reversed receipt ignored
    assert after["outstanding_fees_pt"] == 12_000 * EGP
    assert r.service_account(admin, sid, as_of=D(2025, 12, 31))["first_transfer_date"] is None

    txs = r.service_transactions(admin, sid, "all", limit=50)
    rec = [t for t in txs if t["row_kind"] == "receipt"]
    orig = next(t for t in rec if t["header_id"] == h1)
    assert orig["is_reversed"] and orig["entry_type"] == "original"
    rev = next(t for t in rec if t["reverses_header_id"] == h1)
    assert rev["amount_pt"] == -10_000 * EGP and rev["reason"] == "خطأ"
    exps = {t["id"]: t for t in txs if t["row_kind"] == "expense"}
    assert exps[e1]["is_reversed"] and any(t["reverses_id"] == e1 for t in exps.values())
    assert all("created_by_name" in t for t in txs)                     # admin sees who recorded
    assert len(r.service_transactions(admin, sid, "receipts", limit=2, offset=1)) == 2


def test_opening_entries_flagged(pg, admin):
    cid = client(pg, 1300, "رصيد افتتاحي")
    sid = service(pg, cid)
    receipt(pg, cid, D(2025, 12, 31), [(sid, "pass_through", 3_000 * EGP)], method="opening")
    acc = r.service_account(admin, sid, as_of=D(2026, 1, 1))
    assert acc["opening_received_pt"] == 3_000 * EGP
    assert "entitlement_pt" not in acc and acc["agreement_pending"] is True    # absent, not zero
    rows = r.receipts_list(admin, client_id=cid)
    assert rows[0]["is_opening"] is True and rows[0]["method"] == "opening"


# ----------------------------------------------------------------------------- projections
def test_named_scope_employee_sees_only_assigned_clients(pg, admin, company_id):
    a_id, a_sid = fixture_a(pg, admin.id, 1026, "أحمد")
    b_id, b_sid = fixture_a(pg, admin.id, 1027, "بسمة")
    emp = employee(pg, company_id, "emp_named", clients=[a_id], defaults=ALL_READ)

    assert [c["id"] for c in r.client_directory(emp)] == [a_id]
    dash = r.dashboard(emp, as_of=D(2026, 2, 1))
    assert dash["counts"]["clients"] == 1 and dash["totals"]["cash_balance_pt"] == 24_500 * EGP
    assert "company_result" not in dash
    admin_dash = r.dashboard(admin, as_of=D(2026, 2, 1))
    assert admin_dash["totals"]["cash_balance_pt"] == 49_000 * EGP and "company_result" in admin_dash
    for fn, arg in ((r.client_profile, b_id), (r.service_account, b_sid), (r.service_transactions, b_sid)):
        with pytest.raises(NotFound):
            fn(emp, arg)
    assert {x["client_id"] for x in r.receipts_list(emp)} == {a_id}
    assert {x["client_id"] for x in r.expenses_list(emp)} == {a_id}
    assert all("created_by_name" not in x for x in r.expenses_list(emp))
    with pytest.raises(Forbidden):
        r.company_result(emp)


def test_per_client_override_hides_fee_margin_on_one_client(pg, admin, company_id):
    a_id, a_sid = fixture_a(pg, admin.id, 1026, "أحمد")
    b_id, b_sid = fixture_a(pg, admin.id, 1027, "بسمة")
    emp = employee(pg, company_id, "emp_ovr", clients=[a_id, b_id], defaults=ALL_READ,
                   overrides={(b_id, "fee_margin"): Grant()})
    pa = r.client_profile(emp, a_id, as_of=D(2026, 2, 1))["services"][0]
    pb = r.client_profile(emp, b_id, as_of=D(2026, 2, 1))["services"][0]
    assert pa["estimated_fee_margin_pt"] == 49_000 * EGP and pa["outstanding_fees_pt"] == 25_000 * EGP
    for hidden in ("estimated_fee_margin_pt", "outstanding_fees_pt", "realized_fee_cash_pt"):
        assert hidden not in pb
    assert pb["cash_balance_pt"] == 24_500 * EGP and pb["entitlement_pt"] == 50_000 * EGP   # fixed fee = terms
    dash = r.dashboard(emp, as_of=D(2026, 2, 1))
    assert dash["totals"]["estimated_fee_margin_pt"] == 49_000 * EGP            # only client A summed
    assert dash["totals"]["cash_balance_pt"] == 49_000 * EGP


def test_expense_recorder_sees_own_rows_only_and_no_totals(pg, admin, company_id):
    a_id, a_sid = fixture_a(pg, admin.id)
    emp = employee(pg, company_id, "khalid", scope="all",
                   defaults={"clients": VIEW, "expenses": Grant.of(["read", "create"], record_scope="own")})
    mine = expense(pg, a_id, a_sid, "building_permits", D(2026, 1, 20), 300 * EGP, "client", emp.id)
    rows = r.expenses_list(emp)
    assert [x["id"] for x in rows] == [mine] and rows[0]["is_mine"]
    acc = r.service_account(emp, a_sid, as_of=D(2026, 2, 1))
    for hidden in ("cash_balance_pt", "client_borne_pt", "fees_received_pt", "entitlement_pt", "agreement"):
        assert hidden not in acc
    dash = r.dashboard(emp, as_of=D(2026, 2, 1))
    assert dash["my_expenses"] == {"count": 1, "total_pt": 300 * EGP} and dash["totals"] == {}
    assert "recent_receipts" not in dash
    with pytest.raises(Forbidden):
        r.receipts_list(r_client_principal(pg, a_id))  # portal accounts have no staff lists
    with pytest.raises(Forbidden):
        r.export_csv(emp, "expenses")


def r_client_principal(engine, cid, username="c1026"):
    from conftest import make_user

    uid = make_user(engine, username, "client", client_id=cid)
    return Principal(id=uid, username=username, full_name="client", role="client", client_id=cid)


# ----------------------------------------------------------------------------- client portal
def _flatten(obj) -> str:
    return json.dumps(obj, default=str, ensure_ascii=False)


def test_portal_publishes_only_allowed_fields(pg, admin, company_id):
    a_id, a_sid = fixture_a(pg, admin.id, 1026, "أحمد")
    b_id, _ = fixture_a(pg, admin.id, 1027, "OTHER-CLIENT")
    ex_sid = service(pg, a_id, "execution")
    sup = q(pg, "INSERT INTO suppliers (name) VALUES ('SUPPLIER-X') RETURNING id")
    obligation(pg, a_id, ex_sid, sup, 1_000 * EGP, admin.id)
    p = r_client_principal(pg, a_id)

    st = r.portal_statement(p)
    blob = _flatten(st)
    for secret in ("STAFF-CLIENT-NOTE", "STAFF-SERVICE-NOTE", "SUPPLIER-X", "PAYEE-X", "EXPENSE-NOTE",
                   "OTHER-CLIENT", "margin", "fee_borne", "created_by", "notes", "supplier"):
        assert secret not in blob
    svc = next(s for s in st["services"] if s["service_id"] == a_sid)
    assert svc["agreed_fees_pt"] == 50_000 * EGP and svc["fees_received_pt"] == 25_000 * EGP
    assert svc["fees_outstanding_pt"] == 25_000 * EGP and svc["public_note"] == "جاري استخراج الرخصة"
    assert "pass_through_remaining_pt" not in svc and "expenses" not in st     # off by default
    assert st["receipts"] and {x["purpose"] for x in st["receipts"]} == {"fees", "pass_through"}
    ex = next(s for s in st["services"] if s["service_id"] == ex_sid)
    assert "balance_due_pt" not in ex

    q(pg, "INSERT INTO client_visibility (client_id, flags) VALUES (:c, CAST(:f AS jsonb))", c=a_id,
      f=json.dumps({"fees_received": False, "pass_through": True, "expenses": True, "execution": True,
                    "status": False}))
    st = r.portal_statement(p)
    svc = next(s for s in st["services"] if s["service_id"] == a_sid)
    assert "fees_received_pt" not in svc and "public_status" not in svc and "public_note" not in svc
    assert svc["pass_through_remaining_pt"] == 500 * EGP and svc["spent_for_you_pt"] == 4_500 * EGP
    assert [e["amount_pt"] for e in st["expenses"]] == [4_500 * EGP]               # client-borne only
    ex = next(s for s in st["services"] if s["service_id"] == ex_sid)
    assert ex["balance_due_pt"] == 1_000 * EGP
    blob = _flatten(st)
    assert "PAYEE-X" not in blob and "EXPENSE-NOTE" not in blob and "SUPPLIER-X" not in blob

    with pytest.raises(Forbidden):
        r.portal_statement(admin)
    with pytest.raises(Forbidden):
        r.client_directory(p)


# ----------------------------------------------------------------------------- search
def test_directory_search_arabic_variants_and_digits(pg, admin):
    a = client(pg, 1026, "أحمد عبد الله", plot="قطعة ٤٦")
    b = client(pg, 1100, "فاطمة السيد", plot="12")
    c = client(pg, 2000, "Mostafa", plot="")
    q(pg, "UPDATE clients SET is_active = false WHERE id = :i", i=c)
    ids = lambda term, **kw: [x["id"] for x in r.client_directory(admin, term, **kw)]  # noqa: E731
    assert ids("احمد") == [a] and ids("إحمد") == [a]
    assert ids("فاطمه") == [b]
    assert ids("١٠٢٦") == [a] and ids("1026") == [a]
    assert ids("46") == [a] and ids("٤٦") == [a]
    assert ids("most") == [] and ids("most", include_inactive=True) == [c]
    assert ids("") == [a, b]
    assert ids("%") == []                                         # LIKE wildcards are escaped
    assert all(x["id"] != q(pg, "SELECT id FROM clients WHERE kind='company'") for x in
               r.client_directory(admin, include_inactive=True))


# ----------------------------------------------------------------------------- company & overhead & export
def test_company_result_overhead_once_and_export(pg, admin, company_id):
    a_id, a_sid = fixture_a(pg, admin.id)
    comp_sid = q(pg, "SELECT id FROM services WHERE client_id = :c", c=company_id)
    expense(pg, company_id, comp_sid, "company", D(2026, 1, 31), 10_000 * EGP, "company", admin.id)
    expense(pg, company_id, comp_sid, "company", D(2026, 3, 1), 7_000 * EGP, "company", admin.id)

    res = r.company_result(admin, D(2026, 1, 1), D(2026, 1, 31))
    assert res["estimated"]["total_fee_margin_pt"] == 49_000 * EGP
    assert res["estimated"]["overhead_pt"] == 10_000 * EGP and res["estimated"]["result_pt"] == 39_000 * EGP
    assert res["realized"]["result_pt"] == (25_000 - 1_000 - 10_000) * EGP
    ov = r.overhead_report(admin, D(2026, 1, 1), D(2026, 12, 31))
    assert ov["total_pt"] == 17_000 * EGP and len(ov["categories"]) == 1
    acc = r.service_account(admin, a_sid, as_of=D(2026, 12, 31))
    assert acc["cash_balance_pt"] == 24_500 * EGP                         # overhead never in client accounts

    name, data = r.export_csv(admin, "receipts")
    assert name.startswith("receipts_") and name.endswith(".csv")
    assert data.startswith(b"\xef\xbb\xbf")
    body = data.decode("utf-8-sig")
    assert "25000.00" in body and "5000.00" in body
    with pg.connect() as c:
        assert c.execute(text("SELECT count(*) FROM audit_events WHERE action = 'export.receipts'")).scalar_one() == 1

    emp = employee(pg, company_id, "exporter", scope="all",
                   defaults={"clients": Grant.of(["read", "export"]), "contact": VIEW})
    body = r.export_csv(emp, "clients")[1].decode("utf-8-sig")
    assert "1026" in body and "01000000000" in body and "STAFF" not in body
    with pytest.raises(Forbidden):
        r.export_csv(emp, "receipts")
    for report in ("expenses", "overhead", "service_accounts"):
        assert r.export_csv(admin, report)[1].startswith(b"\xef\xbb\xbf")


def test_as_of_between_payment_and_later_void_has_no_phantom_link(pg, admin):
    """Expense + link on 5 Feb, voided later (reversal rows back-dated / posted today): as of March the voided
    payment must not linger as a link (review finding: link reversals were dated by posting day)."""
    cid = client(pg, 1101, "عميل تنفيذ")
    sid = service(pg, cid, "execution")
    sup = q(pg, "INSERT INTO suppliers (name, kind) VALUES ('SUPPLIER-Y', 'contractor') RETURNING id")
    oid = obligation(pg, cid, sid, sup, 50_000 * EGP, admin.id, on="2026-02-01")
    paid = expense(pg, cid, sid, "execution", D(2026, 2, 5), 20_000 * EGP, "client", admin.id, eligible=True)
    lid = link(pg, oid, paid, sid, 20_000 * EGP, admin.id)
    before = r.execution_settlement(admin, sid, as_of=D(2026, 3, 31))
    assert before["supplier_outstanding_pt"] == 30_000 * EGP

    # Void the expense (reversal keeps the original business date) and its link (no business date).
    expense(pg, cid, sid, "execution", D(2026, 2, 5), -20_000 * EGP, "client", admin.id, reverses=paid,
            reason="duplicate")
    q(pg, "INSERT INTO supplier_payment_allocations (obligation_id, expense_id, service_id, amount_pt, entry_type, "
          "reverses_id, reason, created_by) VALUES (:o, :e, :s, :a, 'reversal', :r, 'duplicate', :by) RETURNING id",
      o=oid, e=paid, s=sid, a=-20_000 * EGP, r=lid, by=admin.id)

    for as_of in (D(2026, 3, 31), D(2026, 12, 30)):
        st = r.execution_settlement(admin, sid, as_of=as_of)
        assert st["paid_costs_pt"] == 0
        assert st["supplier_outstanding_pt"] == 50_000 * EGP
        assert st["unmatched_payments"] == []
        acc = r.service_account(admin, sid, as_of=as_of)
        assert acc["execution_client_position_pt"] == 50_000 * EGP
