"""Integration (real PostgreSQL): execution estimates, supplier obligations and payment links (app.settlement).

Prerequisite clients/services/expenses/receipts are inserted with SQL (synthetic data only) because the
ledger module is developed independently; expenses are append-only so only originals/reversals are inserted.
"""

from __future__ import annotations

import threading
from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app import settlement as st
from app.errors import Conflict, DomainError, Forbidden, NotFound
from app.permissions import Grant, Principal
from app.tx import write

pytestmark = pytest.mark.integration

EGP = 100
D = date(2026, 12, 1)


# ----------------------------------------------------------------------------- SQL fixtures
def _client(pg, file_number):
    with pg.begin() as c:
        return c.execute(text("INSERT INTO clients (file_number, name) VALUES (:f, 'عميل تجريبي') RETURNING id"),
                         {"f": file_number}).scalar_one()


def _service(pg, client_id, stype="execution"):
    with pg.begin() as c:
        return c.execute(text("INSERT INTO services (client_id, service_type_code, opened_on) "
                              "VALUES (:c, :t, CURRENT_DATE) RETURNING id"), {"c": client_id, "t": stype}).scalar_one()


def _cat(pg, code="reinforced_concrete"):
    with pg.connect() as c:
        return c.execute(text("SELECT id FROM expense_categories WHERE service_type_code='execution' AND code=:c"),
                         {"c": code}).scalar_one()


def _expense(pg, service_id, amount_pt, user_id, *, funding="client", eligible=True):
    with pg.begin() as c:
        return c.execute(text(
            "INSERT INTO expenses (client_id, service_id, service_type_code, category_id, business_date, amount_pt, "
            "funding, supervision_eligible, method, created_by) SELECT s.client_id, s.id, s.service_type_code, "
            "(SELECT id FROM expense_categories WHERE service_type_code = s.service_type_code ORDER BY id LIMIT 1), "
            ":d, :a, :f, :e, 'cash', :u FROM services s WHERE s.id = :s RETURNING id"),
            {"s": service_id, "a": amount_pt, "f": funding, "e": eligible, "u": user_id, "d": D}).scalar_one()


def _reverse_expense_sql(conn, expense_id, user_id):
    conn.execute(text(
        "INSERT INTO expenses (client_id, service_id, service_type_code, category_id, business_date, amount_pt, "
        "funding, supervision_eligible, method, entry_type, reverses_id, reason, created_by) "
        "SELECT client_id, service_id, service_type_code, category_id, business_date, -amount_pt, funding, "
        "supervision_eligible, method, 'reversal', id, 'void', :u FROM expenses WHERE id = :e"),
        {"e": expense_id, "u": user_id})


def _execution_receipt(pg, client_id, service_id, amount_pt):
    with pg.begin() as c:
        h = c.execute(text("INSERT INTO receipt_headers (client_id, received_on, total_pt, method) "
                           "VALUES (:c, :d, :a, 'bank_transfer') RETURNING id"),
                      {"c": client_id, "d": D, "a": amount_pt}).scalar_one()
        c.execute(text("INSERT INTO receipt_allocations (header_id, client_id, service_id, purpose, amount_pt) "
                       "VALUES (:h, :c, :s, 'execution', :a)"), {"h": h, "c": client_id, "s": service_id, "a": amount_pt})


def _scalar(pg, sql, **kw):
    with pg.connect() as c:
        return c.execute(text(sql), kw).scalar_one()


@pytest.fixture()
def setup(pg, admin):
    cid = _client(pg, 1026)
    sid = _service(pg, cid)
    sup = st.create_supplier(admin, "مقاول خرسانة", "01000000000", kind="contractor")["supplier_id"]
    return {"client": cid, "service": sid, "supplier": sup}


def _obligation(p, sid, sup, amount_pt, **kw):
    return st.post_obligation(p, sid, supplier_id=sup, obligation_date=D, amount_pt=amount_pt,
                              description="خرسانة الدور الأرضي", **kw)["obligation_id"]


def _code(exc_info):
    return exc_info.value.code


# ----------------------------------------------------------------------------- acceptance gate
def test_contract_fixture_payment_never_counted_twice(pg, admin, setup):
    sid, cid = setup["service"], setup["client"]
    paid_eligible = _expense(pg, sid, 100_000 * EGP, admin.id, eligible=True)
    _expense(pg, sid, 6_000 * EGP, admin.id, eligible=False)                     # excluded from the fee basis
    ob = _obligation(admin, sid, setup["supplier"], 140_000 * EGP, supervision_eligible=True)
    st.link_payment(admin, ob, paid_eligible, 100_000 * EGP)
    _execution_receipt(pg, cid, sid, 120_000 * EGP)

    rate_bp = 700
    paid_costs = _scalar(pg, "SELECT sum(amount_pt) FROM expenses WHERE service_id=:s AND funding='client'", s=sid)
    paid_basis = _scalar(pg, "SELECT sum(amount_pt) FROM expenses WHERE service_id=:s AND supervision_eligible", s=sid)
    approved_basis = _scalar(pg, "SELECT sum(amount_pt) FROM supplier_obligations "
                                 "WHERE service_id=:s AND supervision_eligible", s=sid)
    assert paid_costs == 106_000 * EGP
    assert paid_basis * rate_bp // 10_000 == 7_000 * EGP
    assert approved_basis * rate_bp // 10_000 == 9_800 * EGP
    outstanding = _scalar(pg, "SELECT (SELECT sum(amount_pt) FROM supplier_obligations WHERE service_id=:s) - "
                              "(SELECT sum(amount_pt) FROM supplier_payment_allocations WHERE service_id=:s)", s=sid)
    assert outstanding == 40_000 * EGP

    # Client position = approved client-borne obligations + UNLINKED part of client-funded execution expenses
    #                   − execution funds received. The linked 100,000 is inside the 140,000 already.
    position = _scalar(pg, """
        SELECT (SELECT coalesce(sum(amount_pt),0) FROM supplier_obligations WHERE service_id=:s AND client_borne)
             + (SELECT coalesce(sum(e.amount_pt - coalesce((SELECT sum(a.amount_pt) FROM supplier_payment_allocations a
                                                             WHERE a.expense_id = e.id), 0)), 0)
                FROM expenses e WHERE e.service_id=:s AND e.funding='client')
             - (SELECT coalesce(sum(amount_pt),0) FROM receipt_allocations WHERE service_id=:s AND purpose='execution')
        """, s=sid)
    assert position == (140_000 + 6_000 - 120_000) * EGP

    [row] = st.list_obligations(admin, sid)
    assert (row["linked_pt"], row["outstanding_pt"], row["supplier_name"]) == (100_000 * EGP, 40_000 * EGP,
                                                                               "مقاول خرسانة")
    # The same payment cannot be linked a second time.
    with pytest.raises(DomainError) as ei:
        st.link_payment(admin, ob, paid_eligible, 1)
    assert _code(ei) == "err_over_allocated"
    assert [(e["remaining_pt"], e["supervision_eligible"]) for e in st.unlinked_execution_expenses(admin, sid)] \
        == [(6_000 * EGP, False)]


# ----------------------------------------------------------------------------- caps & rules
def test_split_partial_payments_and_caps(pg, admin, setup):
    sid, sup = setup["service"], setup["supplier"]
    e1 = _expense(pg, sid, 50_000 * EGP, admin.id)
    e2 = _expense(pg, sid, 30_000 * EGP, admin.id)
    o1 = _obligation(admin, sid, sup, 60_000 * EGP)
    o2 = _obligation(admin, sid, sup, 40_000 * EGP)
    st.link_payment(admin, o1, e1, 30_000 * EGP)
    st.link_payment(admin, o2, e1, 20_000 * EGP)                 # split payment across two obligations
    with pytest.raises(DomainError) as ei:                       # per expense: e1 fully used
        st.link_payment(admin, o2, e1, 1)
    assert _code(ei) == "err_over_allocated"
    st.link_payment(admin, o1, e2, 30_000 * EGP)                 # o1 now 60,000 of 60,000
    with pytest.raises(DomainError) as ei:                       # per obligation
        st.link_payment(admin, o1, _expense(pg, sid, 5 * EGP, admin.id), 1)
    assert _code(ei) == "err_over_allocated"
    rows = {r["id"]: r for r in st.list_obligations(admin, sid)}
    assert rows[o1]["outstanding_pt"] == 0 and rows[o2]["outstanding_pt"] == 20_000 * EGP
    assert sorted((r["obligation_id"], r["expense_id"], r["amount_pt"]) for r in st.list_payment_links(admin, sid)) \
        == sorted([(o1, e1, 30_000 * EGP), (o2, e1, 20_000 * EGP), (o1, e2, 30_000 * EGP)])


def test_concurrent_links_cannot_exceed_payment(pg, admin, setup):
    sid, sup = setup["service"], setup["supplier"]
    exp = _expense(pg, sid, 100_000 * EGP, admin.id)
    obs = [_obligation(admin, sid, sup, 100_000 * EGP) for _ in range(2)]
    barrier, results = threading.Barrier(2), []

    def attempt(ob):
        barrier.wait()
        try:
            st.link_payment(admin, ob, exp, 60_000 * EGP)
            results.append("ok")
        except DomainError as exc:
            results.append(exc.code)

    threads = [threading.Thread(target=attempt, args=(ob,)) for ob in obs]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert sorted(results) == ["err_over_allocated", "ok"]
    assert _scalar(pg, "SELECT sum(amount_pt) FROM supplier_payment_allocations WHERE expense_id=:e", e=exp) == \
        60_000 * EGP


def test_link_rejections(pg, admin, setup):
    sid, sup, cid = setup["service"], setup["supplier"], setup["client"]
    other_sid = _service(pg, _client(pg, 1027))
    ob = _obligation(admin, sid, sup, 10_000 * EGP)
    foreign = _expense(pg, other_sid, 1_000 * EGP, admin.id)
    with pytest.raises(DomainError) as ei:
        st.link_payment(admin, ob, foreign, 100)
    assert _code(ei) == "err_link_service"

    fee_funded = _expense(pg, sid, 1_000 * EGP, admin.id, funding="fees", eligible=False)
    with pytest.raises(DomainError) as ei:
        st.link_payment(admin, ob, fee_funded, 100)
    assert _code(ei) == "err_link_funding"

    excluded = _expense(pg, sid, 1_000 * EGP, admin.id, eligible=False)
    with pytest.raises(DomainError) as ei:
        st.link_payment(admin, ob, excluded, 100)
    assert _code(ei) == "err_link_eligibility"

    voided = _expense(pg, sid, 1_000 * EGP, admin.id)
    with pg.begin() as c:
        _reverse_expense_sql(c, voided, admin.id)
    with pytest.raises(DomainError) as ei:
        st.link_payment(admin, ob, voided, 100)
    assert _code(ei) == "err_expense_reversed"

    with pytest.raises(NotFound):
        st.link_payment(admin, ob, 999_999, 100)
    with pytest.raises(DomainError) as ei:
        _obligation(admin, _service(pg, cid, "design"), sup, 100)
    assert _code(ei) == "err_not_execution"
    with pytest.raises(DomainError) as ei:
        _obligation(admin, sid, sup, 100, supervision_eligible=True, client_borne=False)
    assert _code(ei) == "err_eligible"


def test_void_expense_hook_reverses_links_atomically(pg, admin, setup):
    sid, sup = setup["service"], setup["supplier"]
    exp = _expense(pg, sid, 50_000 * EGP, admin.id)
    o1, o2 = _obligation(admin, sid, sup, 30_000 * EGP), _obligation(admin, sid, sup, 30_000 * EGP)
    st.link_payment(admin, o1, exp, 30_000 * EGP)
    st.link_payment(admin, o2, exp, 20_000 * EGP)

    def failing_void(tx):
        _reverse_expense_sql(tx.conn, exp, admin.id)
        assert st.reverse_links_for_expense(tx, exp, "duplicate entry") == 2
        raise DomainError("err_unexpected")

    with pytest.raises(DomainError):
        write(admin, "expense.void", failing_void)
    assert _scalar(pg, "SELECT sum(amount_pt) FROM supplier_payment_allocations WHERE expense_id=:e", e=exp) == \
        50_000 * EGP                                                       # rolled back together

    def void(tx):
        _reverse_expense_sql(tx.conn, exp, admin.id)
        tx.audit("expense.voided", "expense", exp, client_id=setup["client"], reason="duplicate entry")
        return st.reverse_links_for_expense(tx, exp, "duplicate entry")

    assert write(admin, "expense.void", void) == 2
    assert _scalar(pg, "SELECT sum(amount_pt) FROM supplier_payment_allocations WHERE expense_id=:e", e=exp) == 0
    assert all(r["outstanding_pt"] == 30_000 * EGP for r in st.list_obligations(admin, sid))
    assert _scalar(pg, "SELECT count(*) FROM audit_events WHERE action='payment_link.reversed' "
                       "AND client_id=:c AND reason='duplicate entry'", c=setup["client"]) == 2
    assert st.unlinked_execution_expenses(admin, sid) == []                # reversed payment is not linkable
    assert write(admin, "noop", lambda tx: (tx.audit("x", "x"), st.reverse_links_for_expense(tx, exp, "again"))[1]) == 0


def test_void_obligation_unlink_and_replacement(pg, admin, setup):
    sid, sup = setup["service"], setup["supplier"]
    exp = _expense(pg, sid, 20_000 * EGP, admin.id)
    ob = _obligation(admin, sid, sup, 25_000 * EGP)
    a1 = st.link_payment(admin, ob, exp, 5_000 * EGP)["allocation_id"]
    st.link_payment(admin, ob, exp, 10_000 * EGP)

    with pytest.raises(DomainError) as ei:
        st.unlink_payment(admin, a1, "  ")
    assert _code(ei) == "err_reason_required"
    st.unlink_payment(admin, a1, "wrong amount")
    with pytest.raises(DomainError) as ei:
        st.unlink_payment(admin, a1, "again")
    assert _code(ei) == "err_already_reversed"

    res = st.void_obligation(admin, ob, "contract revised", replacement={
        "supplier_id": sup, "obligation_date": D, "amount_pt": 22_000 * EGP, "description": "بعد المراجعة"})
    assert res["links_reversed"] == 1 and res["replacement_id"]
    rows = {r["id"]: r for r in st.list_obligations(admin, sid)}
    assert rows[ob]["voided"] and rows[ob]["net_pt"] == 0 and rows[ob]["outstanding_pt"] == 0
    assert rows[res["replacement_id"]]["outstanding_pt"] == 22_000 * EGP
    [free] = st.unlinked_execution_expenses(admin, sid)
    assert free["remaining_pt"] == 20_000 * EGP                           # payment released, still posted once
    with pytest.raises(DomainError) as ei:
        st.void_obligation(admin, ob, "twice")
    assert _code(ei) == "err_already_reversed"
    with pytest.raises(DomainError) as ei:
        st.link_payment(admin, ob, exp, 100)
    assert _code(ei) == "err_obligation_void"
    # Idempotent posting: a replayed submission does not create a second obligation.
    k = st.post_obligation(admin, sid, supplier_id=sup, obligation_date=D, amount_pt=100, description="x",
                           idempotency_key="k-ob-1")
    assert st.post_obligation(admin, sid, supplier_id=sup, obligation_date=D, amount_pt=100, description="x",
                              idempotency_key="k-ob-1") == k


# ----------------------------------------------------------------------------- estimates
def test_estimate_totals_round_half_up_per_line():
    lines = [{"quantity": Decimal("2.5"), "unit_rate_pt": 1, "lump_sum_pt": None, "supervision_eligible": True},
             {"quantity": Decimal("0.125"), "unit_rate_pt": 4, "lump_sum_pt": None, "supervision_eligible": True},
             {"quantity": None, "unit_rate_pt": None, "lump_sum_pt": 1000, "supervision_eligible": False},
             {"quantity": None, "unit_rate_pt": None, "lump_sum_pt": None, "supervision_eligible": True}]
    assert st.estimate_totals(lines) == {"total_pt": 3 + 1 + 1000, "eligible_pt": 4, "excluded_pt": 1000}


def _line(no, **kw):
    base = {"line_no": no, "category_id": None, "description": "بند", "unit": "م³", "quantity": None,
            "unit_rate_pt": None, "lump_sum_pt": None, "supervision_eligible": True, "notes": ""}
    return {**base, **kw}


def test_estimate_versioning_and_freeze(pg, admin, setup):
    sid = setup["service"]
    [tpl] = [t for t in st.list_templates() if t["code"] == "execution"]
    assert tpl["line_count"] == 8 and len(st.get_template(tpl["id"])["lines"]) == 8
    v1 = st.create_estimate(admin, sid, template_id=tpl["id"], title="مقايسة أولى")
    assert v1["version"] == 1
    est = st.get_estimate(admin, v1["estimate_id"])
    assert len(est["lines"]) == 8 and est["lines"][1]["description"] == "حفر" and est["lines"][1]["category_id"]
    assert est["totals"]["total_pt"] == 0

    lines = [_line(1, quantity=Decimal("12.5"), unit_rate_pt=15_001, category_id=_cat(pg)),   # 187512.5 → 187513
             _line(2, lump_sum_pt=500_000, supervision_eligible=False)]
    with pytest.raises(DomainError) as ei:
        st.update_estimate_draft(admin, v1["estimate_id"], title="t", notes="", row_version=1,
                                 lines=[_line(1, quantity=Decimal(1), unit_rate_pt=1, lump_sum_pt=5)])
    assert _code(ei) == "err_line_qty_xor_lump"
    with pytest.raises(DomainError) as ei:
        st.update_estimate_draft(admin, v1["estimate_id"], title="t", notes="", row_version=1,
                                 lines=[_line(1, quantity=Decimal(1))])
    assert _code(ei) == "err_line_qty_rate"
    out = st.update_estimate_draft(admin, v1["estimate_id"], title="t", notes="", row_version=1, lines=lines)
    assert out == {"row_version": 2, "total_pt": 687_513, "eligible_pt": 187_513, "excluded_pt": 500_000}
    with pytest.raises(Conflict):                                            # stale form
        st.update_estimate_draft(admin, v1["estimate_id"], title="t", notes="", row_version=1, lines=lines)

    st.accept_estimate(admin, v1["estimate_id"])                             # first acceptance: no reason needed
    with pytest.raises(DomainError) as ei:
        st.update_estimate_draft(admin, v1["estimate_id"], title="t", notes="", row_version=3, lines=lines)
    assert _code(ei) == "err_estimate_not_draft"
    with pytest.raises(DBAPIError, match="frozen"):                         # DB trigger freezes accepted lines
        with pg.begin() as c:
            c.execute(text("UPDATE estimate_lines SET lump_sum_pt = 1 WHERE estimate_id = :e"),
                      {"e": v1["estimate_id"]})

    v2 = st.create_estimate(admin, sid, copy_from_estimate_id=v1["estimate_id"], title="مراجعة")
    assert v2["version"] == 2
    copy = st.get_estimate(admin, v2["estimate_id"])
    assert copy["totals"] == st.get_estimate(admin, v1["estimate_id"])["totals"]
    st.update_estimate_draft(admin, v2["estimate_id"], title="مراجعة", notes="", row_version=1,
                             lines=[_line(1, lump_sum_pt=900_000)])
    with pytest.raises(DomainError) as ei:
        st.accept_estimate(admin, v2["estimate_id"])
    assert _code(ei) == "err_reason_required"
    assert st.accept_estimate(admin, v2["estimate_id"], "client changed scope")["superseded_id"] == v1["estimate_id"]
    statuses = {e["version"]: (e["status"], e["total_pt"]) for e in st.list_estimates(admin, sid)}
    assert statuses == {1: ("superseded", 687_513), 2: ("accepted", 900_000)}   # v1 snapshot untouched

    # Isolation: another client's execution service cannot copy this estimate; discard works on drafts only.
    other = _service(pg, _client(pg, 1030))
    with pytest.raises(DomainError) as ei:
        st.create_estimate(admin, other, copy_from_estimate_id=v1["estimate_id"])
    assert _code(ei) == "err_estimate_source"
    v3 = st.create_estimate(admin, sid)
    st.discard_estimate(admin, v3["estimate_id"])
    with pytest.raises(DomainError):
        st.discard_estimate(admin, v2["estimate_id"])
    with pytest.raises(DomainError) as ei:
        st.create_estimate(admin, _service(pg, setup["client"], "design"))
    assert _code(ei) == "err_not_execution"


# ----------------------------------------------------------------------------- permissions
def test_permissions_scope_and_review_flag(pg, admin, setup, company_id):
    from conftest import make_user

    a_sid, sup = setup["service"], setup["supplier"]
    b_sid = _service(pg, _client(pg, 1040))
    uid = make_user(pg, "khalid", "employee", client_scope="named")
    emp = Principal(id=uid, username="khalid", full_name="Khalid", role="employee", client_scope="named",
                    scoped_clients=frozenset({setup["client"]}), company_client_id=company_id,
                    defaults={"settlement": Grant.of(["read", "create"]), "estimates": Grant.of(["read"])})

    with pytest.raises(NotFound):                                            # out of named scope
        st.list_obligations(emp, b_sid)
    with pytest.raises(NotFound):
        _obligation(emp, b_sid, sup, 100)
    with pytest.raises(Forbidden):                                           # in scope, missing right
        st.create_estimate(emp, a_sid)

    ob = _obligation(emp, a_sid, sup, 1_000 * EGP)
    with pytest.raises(Forbidden):
        st.void_obligation(emp, ob, "no right to correct")
    exp = _expense(pg, a_sid, 500 * EGP, admin.id)
    aid = st.link_payment(emp, ob, exp, 500 * EGP)["allocation_id"]
    with pytest.raises(Forbidden):
        st.unlink_payment(emp, aid, "no right")
    assert [s["name"] for s in st.list_suppliers(emp)] == ["مقاول خرسانة"]
    with pytest.raises(Forbidden):
        st.update_supplier(emp, sup, name="x")

    flagged = _scalar(pg, "SELECT bool_and(needs_review) FROM audit_events WHERE actor_id=:u", u=uid)
    assert flagged is True
    assert _scalar(pg, "SELECT count(*) FROM audit_events WHERE actor_id=:u AND client_id=:c",
                   u=uid, c=setup["client"]) == 2

    portal = Principal(id=uid, username="c", full_name="c", role="client", client_id=setup["client"])
    with pytest.raises(NotFound):
        st.get_estimate(portal, st.create_estimate(admin, a_sid)["estimate_id"])
    with pytest.raises(Forbidden):
        st.list_suppliers(portal)
    nobody = Principal(id=uid, username="n", full_name="n", role="employee", client_scope="all")
    with pytest.raises(Forbidden):
        st.list_suppliers(nobody)


def test_settlement_reader_does_not_see_expense_rows_beyond_expense_grant(pg, admin, setup, company_id):
    """settlement.read alone must not reveal expense payees/amounts; an ``own`` expense scope sees only own rows."""
    from conftest import make_user

    sid, sup = setup["service"], setup["supplier"]
    uid = make_user(pg, "sara", "employee", client_scope="named")
    base = dict(id=uid, username="sara", full_name="Sara", role="employee", client_scope="named",
                scoped_clients=frozenset({setup["client"]}), company_client_id=company_id)
    settle_only = Principal(**base, defaults={"settlement": Grant.of(["read"])})
    own = Principal(**base, defaults={"settlement": Grant.of(["read"]),
                                      "expenses": Grant.of(["read", "create"], record_scope="own")})
    others = _expense(pg, sid, 700 * EGP, admin.id)
    mine = _expense(pg, sid, 300 * EGP, uid)
    ob = _obligation(admin, sid, sup, 2_000 * EGP)
    st.link_payment(admin, ob, others, 200 * EGP)

    assert st.unlinked_execution_expenses(settle_only, sid) == []
    [ln] = st.list_payment_links(settle_only, sid)
    assert ln["amount_pt"] == 200 * EGP and ln["expense_amount_pt"] is None and ln["expense_date"] is None
    assert [e["id"] for e in st.unlinked_execution_expenses(own, sid)] == [mine]
    assert st.list_payment_links(own, sid)[0]["expense_amount_pt"] is None
    assert {e["id"] for e in st.unlinked_execution_expenses(admin, sid)} == {others, mine}
