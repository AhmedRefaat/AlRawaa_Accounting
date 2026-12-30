"""Company expenses: admin-only access, owner's category list, admin-added categories, append-only comment thread."""

from __future__ import annotations

from datetime import date

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app import accounts, company, ledger
from app.errors import DomainError, Forbidden, NotFound
from app.permissions import Grant, Principal, validate_grant
from conftest import make_user

pytestmark = pytest.mark.integration

D = date(2026, 3, 1)


def _employee(engine, company_id: int) -> Principal:
    uid = make_user(engine, "emp1", "employee")
    return Principal(id=uid, username="emp1", full_name="emp1", role="employee", client_scope="all",
                     defaults={"clients": Grant.of(["read"]), "expenses": Grant.of(["read", "create"])},
                     company_client_id=company_id)


def test_owner_category_list_and_admin_added_category(pg, admin, company_id):
    cats = ledger.categories_for(admin, "company")
    assert [c["name_en"] for c in cats] == ["Rent", "Fuel", "Transportation", "Supplies", "Salaries",
                                            "Electricity", "Internet", "Maintenance", "Gratuities",
                                            "Others"]
    new = company.create_category(admin, "  تأمينات ", "Insurance")
    cats = ledger.categories_for(admin, "company")
    assert cats[-1]["id"] == new["category_id"] and cats[-1]["name_ar"] == "تأمينات"
    assert ledger.post_overhead(admin, new["category_id"], D, 50_000)["expense_id"]
    with pytest.raises(DomainError, match="err_category_exists"):
        company.create_category(admin, "إيجار")
    with pytest.raises(DomainError, match="err_category_name"):
        company.create_category(admin, "   ")
    with pytest.raises(Forbidden):
        company.create_category(_employee(pg, company_id), "x")


def test_company_expenses_are_admin_only(pg, admin, company_id):
    emp = _employee(pg, company_id)
    cat = ledger.categories_for(admin, "company")[0]["id"]
    eid = ledger.post_overhead(admin, cat, D, 1_000)["expense_id"]
    for call in (lambda: ledger.post_overhead(emp, cat, D, 100),
                 lambda: ledger.services_for_entry(emp, None, "overhead"),
                 lambda: ledger.void_expense(emp, eid, "x"),
                 lambda: company.add_expense_comment(emp, eid, "hi"),
                 lambda: company.expense_comments(emp, [eid])):
        with pytest.raises((Forbidden, NotFound)):
            call()
    with pytest.raises(ValueError):                              # can no longer be granted at all
        validate_grant("overhead", Grant.of(["read"]))


def test_expense_comment_thread_is_append_only_and_audited(pg, admin, company_id):
    cat = ledger.categories_for(admin, "company")[0]["id"]
    eid = ledger.post_overhead(admin, cat, D, 1_000, notes="rent March")["expense_id"]
    first = company.add_expense_comment(admin, eid, "paid by transfer")["comment_id"]
    company.add_expense_comment(admin, eid, "receipt filed")
    thread = company.expense_comments(admin, [eid])[eid]
    assert [c["body"] for c in thread] == ["paid by transfer", "receipt filed"] and thread[0]["id"] == first
    with pg.connect() as c:
        assert c.execute(text("SELECT count(*) FROM audit_events WHERE action = 'expense_comment.added'")
                         ).scalar_one() == 2
    for sql in ("UPDATE expense_comments SET body = 'x'", "DELETE FROM expense_comments"):
        with pytest.raises(DBAPIError, match="append-only"), pg.begin() as c:
            c.execute(text(sql))
    # A client-account expense can never be commented on through this path.
    client = accounts.provision_client(admin, name="Client A")
    sid = ledger.open_service(admin, client["client_id"], "building_permits")["service_id"]
    ce = ledger.post_expense(admin, sid, ledger.categories_for(admin, "building_permits")[0]["id"], D, 100, "client")
    with pytest.raises(NotFound):
        company.add_expense_comment(admin, ce["expense_id"], "nope")
    assert company.expense_comments(admin, [ce["expense_id"]]) == {}
