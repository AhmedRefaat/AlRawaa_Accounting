"""
Integration (real PostgreSQL): projects (admin-managed grouping + status) and staff comments.

Invariants checked here:
* only admins create / rename / re-status projects or move services; a ``single`` project holds one service;
* the same service type may be open twice for a client only in different projects;
* moving a service between projects never changes a balance (money stays on the service);
* comments need ``comments.read`` / ``comments.create`` on the client, only the author edits, the author or an
  admin hides, nothing is deleted and the old text stays in the audit log; employee writes are flagged for review;
* the client portal shows projects + status (when the status flag is published) but never a comment.
"""

from __future__ import annotations

import json
from datetime import date

import pytest
from sqlalchemy import text

from app import ledger, projects, reports
from app.errors import DomainError, Forbidden, NotFound
from app.permissions import PRESETS, Principal
from conftest import make_user

pytestmark = pytest.mark.integration

D1 = date(2026, 10, 1)
EGP = 100


def _client(engine, file_number: int, name: str = "عميل") -> int:
    with engine.begin() as c:
        return c.execute(text("INSERT INTO clients (file_number, name) VALUES (:f, :n) RETURNING id"),
                         {"f": file_number, "n": name}).scalar_one()


def _employee(engine, username: str, company_id: int, clients, defaults) -> Principal:
    uid = make_user(engine, username, "employee", client_scope="named")
    return Principal(id=uid, username=username, full_name=username, role="employee", client_scope="named",
                     scoped_clients=frozenset(clients), defaults=defaults, company_client_id=company_id)


def _rows(engine, sql: str, **params):
    with engine.connect() as c:
        return c.execute(text(sql), params).mappings().all()


@pytest.fixture()
def setup(pg, admin):
    a, b = _client(pg, 2001), _client(pg, 2002)
    design = ledger.open_service(admin, a, "design", D1)["service_id"]
    permits = ledger.open_service(admin, a, "building_permits", D1)["service_id"]
    return {"a": a, "b": b, "design": design, "permits": permits}


def test_projects_admin_only_capacity_and_per_project_types(pg, admin, setup, company_id):
    s = setup
    editor = _employee(pg, "emp", company_id, [s["a"]], PRESETS["editor"])
    with pytest.raises(Forbidden):
        projects.create_project(editor, s["a"], "فيلا")

    villa = projects.create_project(admin, s["a"], "فيلا الشروق", "full", "started",
                                    [s["design"], s["permits"]])["project_id"]
    with pytest.raises(Forbidden):
        projects.set_project_status(editor, villa, "done")
    projects.set_project_status(admin, villa, "on_hold")
    pr = projects.list_projects(admin, s["a"])
    assert [(x["name"], x["status"]) for x in pr] == [("فيلا الشروق", "on_hold")]

    # A second design account is allowed in another project, but not in the same one / outside twice.
    annex = projects.create_project(admin, s["a"], "ملحق", "single")["project_id"]
    second = ledger.open_service(admin, s["a"], "design", D1, project_id=annex)["service_id"]
    with pytest.raises(DomainError) as e:
        ledger.open_service(admin, s["a"], "design", D1, project_id=villa)
    assert e.value.code == "err_service_exists"
    with pytest.raises(DomainError) as e:                 # single-service project is full
        ledger.open_service(admin, s["a"], "building_permits", D1, project_id=annex)
    assert e.value.code == "err_project_single_full"
    with pytest.raises(DomainError) as e:                 # moving into the full single project
        projects.assign_service(admin, s["permits"], annex)
    assert e.value.code == "err_project_single_full"
    with pytest.raises(DomainError) as e:                 # villa already has a design account
        projects.assign_service(admin, second, villa)
    assert e.value.code == "err_service_exists"

    # Projects of another client cannot receive this client's services.
    other = projects.create_project(admin, s["b"], "B")["project_id"]
    with pytest.raises(DomainError) as e:
        projects.assign_service(admin, s["permits"], other)
    assert e.value.code == "err_project_client"
    with pytest.raises(NotFound):
        ledger.open_service(admin, s["a"], "roof_rooms", D1, project_id=other)
    with pytest.raises(Forbidden):
        projects.assign_service(editor, s["permits"], None)

    actions = [r["action"] for r in _rows(pg, "SELECT action FROM audit_events ORDER BY seq")]
    assert {"project.created", "project.status_changed", "service.project_changed"} <= set(actions)


def test_moving_service_never_changes_balance(pg, admin, setup):
    s = setup
    ledger.post_receipt(admin, s["a"], D1, "cash", allocations=[
        {"service_id": s["permits"], "purpose": "pass_through", "amount_pt": 1_000 * EGP}])
    before = next(x for x in reports.client_profile(admin, s["a"])["services"] if x["service_id"] == s["permits"])
    villa = projects.create_project(admin, s["a"], "فيلا")["project_id"]
    projects.assign_service(admin, s["permits"], villa)
    profile = reports.client_profile(admin, s["a"])
    after = next(x for x in profile["services"] if x["service_id"] == s["permits"])
    assert after["project_name"] == "فيلا" and after["project_id"] == villa
    money = [k for k in before if k.endswith("_pt")]
    assert money and {k: before[k] for k in money} == {k: after[k] for k in money}
    assert [p["id"] for p in profile["projects"]] == [villa]


def test_comments_permissions_edit_hide_audit_and_review(pg, admin, setup, company_id):
    s = setup
    editor = _employee(pg, "writer", company_id, [s["a"]], PRESETS["editor"])
    viewer = _employee(pg, "reader", company_id, [s["a"]], PRESETS["viewer"])
    blind = _employee(pg, "blind", company_id, [s["a"]], {k: v for k, v in PRESETS["editor"].items()
                                                         if k != "comments"})
    villa = projects.create_project(admin, s["a"], "فيلا")["project_id"]

    cid = projects.add_comment(editor, s["a"], "  اتصلت بالعميل — ينتظر الرسومات  ", villa,
                               idempotency_key="k1")["comment_id"]
    again = projects.add_comment(editor, s["a"], "  اتصلت بالعميل — ينتظر الرسومات  ", villa,
                                 idempotency_key="k1")["comment_id"]
    assert again == cid                                   # retry after a dropped connection posts once
    with pytest.raises(Forbidden):
        projects.add_comment(viewer, s["a"], "x")
    with pytest.raises(Forbidden):
        projects.list_comments(blind, s["a"])
    with pytest.raises(NotFound):                         # out-of-scope client: no existence leak
        projects.add_comment(editor, s["b"], "x")
    with pytest.raises(DomainError) as e:
        projects.add_comment(editor, s["a"], "   ")
    assert e.value.code == "err_comment_body"

    rows = projects.list_comments(viewer, s["a"])
    assert rows[0]["body"] == "اتصلت بالعميل — ينتظر الرسومات" and rows[0]["project_name"] == "فيلا"
    assert rows[0]["author_name"] == "writer" and not rows[0]["can_edit"] and not rows[0]["can_hide"]

    with pytest.raises(Forbidden):                        # only the author edits
        projects.edit_comment(admin, cid, "تعديل المدير")
    projects.edit_comment(editor, cid, "الرسومات أُرسلت")
    with pytest.raises(Forbidden):
        projects.hide_comment(viewer, cid, "")
    projects.hide_comment(admin, cid, "مكرر")
    assert projects.list_comments(viewer, s["a"]) == []
    hidden = projects.list_comments(admin, s["a"], include_hidden=True)
    assert hidden[0]["is_hidden"] and hidden[0]["body"] == "الرسومات أُرسلت"
    with pytest.raises(DomainError) as e:
        projects.edit_comment(editor, cid, "again")
    assert e.value.code == "err_comment_hidden"
    assert _rows(pg, "SELECT count(*) AS n FROM client_comments")[0]["n"] == 1     # never deleted

    audit = _rows(pg, "SELECT action, needs_review, before::text AS b FROM audit_events "
                      "WHERE action LIKE 'comment.%' ORDER BY seq")
    assert [(r["action"], r["needs_review"]) for r in audit] == [
        ("comment.added", True), ("comment.edited", True), ("comment.hidden", False)]
    assert "ينتظر الرسومات" in audit[1]["b"]              # the old text is kept

    # Directory "last note": newest visible comment only, only for readers of comments.
    projects.add_comment(admin, s["a"], "آخر ملاحظة")
    item = next(c for c in reports.client_directory(viewer) if c["id"] == s["a"])
    assert item["last_comment"]["body"] == "آخر ملاحظة"
    item = next(c for c in reports.client_directory(blind) if c["id"] == s["a"])
    assert "last_comment" not in item


def test_portal_shows_projects_but_never_comments(pg, admin, setup):
    s = setup
    villa = projects.create_project(admin, s["a"], "فيلا", "full", "waiting_authority", [s["permits"]])["project_id"]
    projects.add_comment(admin, s["a"], "STAFF-ONLY-COMMENT", villa)
    uid = make_user(pg, "c2001", "client", client_id=s["a"])
    p = Principal(id=uid, username="c2001", full_name="client", role="client", client_id=s["a"])

    st = reports.portal_statement(p)
    assert [(x["name"], x["status"]) for x in st["projects"]] == [("فيلا", "waiting_authority")]
    assert next(x for x in st["services"] if x["service_id"] == s["permits"])["project_id"] == villa
    assert "STAFF-ONLY-COMMENT" not in json.dumps(st, default=str, ensure_ascii=False)
    with pytest.raises(Forbidden):
        projects.list_comments(p, s["a"])

    with pg.begin() as c:
        c.execute(text("INSERT INTO client_visibility (client_id, flags) VALUES (:c, CAST(:f AS jsonb))"),
                  {"c": s["a"], "f": json.dumps({"status": False})})
    st = reports.portal_statement(p)
    assert "projects" not in st or not st["projects"]
