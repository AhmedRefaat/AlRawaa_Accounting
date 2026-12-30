"""
Integration (real PostgreSQL): project codes and the global staff search.

Invariants checked here:
* project codes are automatic ``<file>-<n>``, admin-editable, unique regardless of case, and a taken code is a
  friendly error (never a crash); Arabic digits typed in a code are stored as 0-9;
* search filters by privilege in SQL — a named-scope employee never sees another client's client / project /
  service / comment hit, comments additionally need ``comments.read``, the company account never appears and
  client logins are refused;
* Arabic folding (أ/ا, ة/ه, ى/ي, harakat) and Arabic digits match; multi-word queries narrow results.
"""

from __future__ import annotations

from datetime import date

import pytest
from sqlalchemy import text

from app import ledger, projects
from app import search as sr
from app.errors import DomainError, Forbidden
from app.permissions import PRESETS, Principal
from conftest import make_user

pytestmark = pytest.mark.integration

D1 = date(2026, 10, 1)


def _client(engine, file_number: int, name: str, plot: str = "") -> int:
    with engine.begin() as c:
        return c.execute(text("INSERT INTO clients (file_number, name, plot_number) VALUES (:f, :n, :p) RETURNING id"),
                         {"f": file_number, "n": name, "p": plot}).scalar_one()


def _employee(engine, username: str, company_id: int, clients, defaults) -> Principal:
    uid = make_user(engine, username, "employee", client_scope="named")
    return Principal(id=uid, username=username, full_name=username, role="employee", client_scope="named",
                     scoped_clients=frozenset(clients), defaults=defaults, company_client_id=company_id)


def _ids(res, kind, key):
    return {r[key] for r in res[kind]}


def test_project_codes_auto_unique_and_admin_editable(pg, admin):
    a = _client(pg, 3001, "أحمد")
    first = projects.create_project(admin, a, "فيلا")
    second = projects.create_project(admin, a, "ملحق")
    assert (first["code"], second["code"]) == ("3001-1", "3001-2")

    with pytest.raises(DomainError) as e:                 # taken, in any letter case
        projects.update_project(admin, second["project_id"], code="3001-1")
    assert e.value.code == "err_project_code_taken"
    with pytest.raises(DomainError) as e:
        projects.update_project(admin, second["project_id"], code="bad code")
    assert e.value.code == "err_project_code"

    assert projects.update_project(admin, second["project_id"], code="VILLA-٧") == {"code": "VILLA-7"}
    with pytest.raises(DomainError) as e:
        projects.create_project(admin, a, "ثالث", code="villa-7")
    assert e.value.code == "err_project_code_taken"
    # The admin took "3001-3" elsewhere → the next automatic code skips it.
    b = _client(pg, 3002, "سارة")
    projects.create_project(admin, b, "x", code="3001-3")
    assert projects.create_project(admin, a, "ثالث")["code"] == "3001-4"
    codes = [p["code"] for p in projects.list_projects(admin, a)]
    assert sorted(codes) == ["3001-1", "3001-4", "VILLA-7"]


def test_search_respects_privileges_and_folds_arabic(pg, admin, company_id):
    a = _client(pg, 4001, "محمد أحمد", plot="قطعة ٣٥")
    b = _client(pg, 4002, "محمد علي", plot="35-ب")
    for cid in (a, b):
        ledger.open_service(admin, cid, "design", D1)
    pa = projects.create_project(admin, a, "فيلا الشروق")["project_id"]
    projects.create_project(admin, b, "فيلا التجمع")
    ca = projects.add_comment(admin, a, "تم تقديم ملف التَّرخيص للبلدية", pa)["comment_id"]
    projects.add_comment(admin, b, "الترخيص متأخر")
    hidden = projects.add_comment(admin, a, "ترخيص سري")["comment_id"]
    projects.hide_comment(admin, hidden, "")

    # Admin: everything, Arabic folding (احمد ≈ أحمد, الترخيص with harakat), Arabic digits, hidden excluded.
    res = sr.search(admin, "احمد")
    assert _ids(res, "clients", "client_id") == {a}
    assert _ids(sr.search(admin, "٤٠٠٢"), "clients", "client_id") == {b}
    assert _ids(sr.search(admin, "35"), "clients", "client_id") == {a, b}          # plot ٣٥ and 35-ب
    assert _ids(sr.search(admin, "فيلا"), "projects", "client_id") == {a, b}
    assert _ids(sr.search(admin, "4001-1"), "projects", "project_id") == {pa}
    hits = sr.search(admin, "ترخيص")["comments"]
    assert {r["client_id"] for r in hits} == {a, b} and hidden not in {r["comment_id"] for r in hits}
    assert all("…" in r["snippet"] or "ترخيص" in r["snippet"] or "التَّرخيص" in r["snippet"] for r in hits)
    # Multi-word narrows: service word + client word.
    svc = sr.search(admin, "تصميم علي")["services"]
    assert {r["client_id"] for r in svc} == {b}
    assert sr.search(admin, "علي")["services"] == []     # a client word alone does not list every service
    assert sr.search(admin, "م")["too_short"] is True

    # Named-scope employee on client A only: nothing of B, in any group.
    editor = _employee(pg, "ed", company_id, [a], PRESETS["editor"])
    for q in ("محمد", "فيلا", "ترخيص", "تصميم", "35"):
        res = sr.search(editor, q)
        assert all(r["client_id"] == a for k in sr.KINDS for r in res[k]), q
    assert _ids(sr.search(editor, "ترخيص"), "comments", "comment_id") == {ca}

    # Without comments.read the comment group is empty (but clients still found).
    no_comments = _employee(pg, "nc", company_id, [a, b], {k: v for k, v in PRESETS["editor"].items()
                                                          if k != "comments"})
    res = sr.search(no_comments, "ترخيص")
    assert res["comments"] == []
    # Without clients.read: nothing at all.
    blind = _employee(pg, "bl", company_id, [a, b], {"comments": PRESETS["editor"]["comments"]})
    res = sr.search(blind, "محمد")
    assert all(res[k] == [] for k in sr.KINDS)

    # The company account is never a hit; client logins are refused.
    assert company_id not in _ids(sr.search(admin, "الشركة"), "clients", "client_id")
    client_p = Principal(id=999, username="c", full_name="c", role="client", client_id=a)
    with pytest.raises(Forbidden):
        sr.search(client_p, "محمد")
