"""Integration (real PostgreSQL): database-enforced invariants and the audit hash chain."""

from __future__ import annotations

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app import audit
from app.permissions import Principal
from app.tx import write

pytestmark = pytest.mark.integration


def _client(engine, file_number=1001, name="عميل تجريبي"):
    with engine.begin() as c:
        return c.execute(text("INSERT INTO clients (file_number, name) VALUES (:f, :n) RETURNING id"),
                         {"f": file_number, "n": name}).scalar_one()


def test_seed_present(pg):
    with pg.connect() as c:
        assert c.execute(text("SELECT count(*) FROM service_types")).scalar_one() == 8
        assert c.execute(text("SELECT file_number FROM clients WHERE kind='company'")).scalar_one() == 1000
        assert c.execute(text("SELECT count(*) FROM estimate_template_lines")).scalar_one() == 8
        assert c.execute(text("SELECT value->>'agreed_fees' FROM app_settings WHERE key='portal_defaults'")
                         ).scalar_one() == "true"


def test_file_number_immutable_and_no_delete(pg):
    cid = _client(pg)
    with pytest.raises(DBAPIError, match="immutable"):
        with pg.begin() as c:
            c.execute(text("UPDATE clients SET file_number = 9 WHERE id = :i"), {"i": cid})
    with pytest.raises(DBAPIError, match="cannot be deleted"):
        with pg.begin() as c:
            c.execute(text("DELETE FROM clients WHERE id = :i"), {"i": cid})
    with pg.begin() as c:                         # other columns stay editable
        c.execute(text("UPDATE clients SET name = 'x' WHERE id = :i"), {"i": cid})


def test_receipt_must_balance_and_is_append_only(pg):
    cid = _client(pg)
    with pg.begin() as c:
        sid = c.execute(text("INSERT INTO services (client_id, service_type_code, opened_on) "
                             "VALUES (:c, 'building_permits', CURRENT_DATE) RETURNING id"), {"c": cid}).scalar_one()
    with pytest.raises(DBAPIError, match="do not equal total"):
        with pg.begin() as c:
            h = c.execute(text("INSERT INTO receipt_headers (client_id, received_on, total_pt, method) "
                               "VALUES (:c, CURRENT_DATE, 3000000, 'cash') RETURNING id"), {"c": cid}).scalar_one()
            c.execute(text("INSERT INTO receipt_allocations (header_id, client_id, service_id, purpose, amount_pt) "
                           "VALUES (:h, :c, :s, 'fees', 2500000)"), {"h": h, "c": cid, "s": sid})
    with pg.begin() as c:
        h = c.execute(text("INSERT INTO receipt_headers (client_id, received_on, total_pt, method) "
                           "VALUES (:c, CURRENT_DATE, 3000000, 'cash') RETURNING id"), {"c": cid}).scalar_one()
        for purpose, amt in (("fees", 2500000), ("pass_through", 500000)):
            c.execute(text("INSERT INTO receipt_allocations (header_id, client_id, service_id, purpose, amount_pt) "
                           "VALUES (:h, :c, :s, :p, :a)"), {"h": h, "c": cid, "s": sid, "p": purpose, "a": amt})
    for sql in ("UPDATE receipt_headers SET total_pt = 1", "DELETE FROM receipt_allocations",
                "TRUNCATE receipt_allocations CASCADE", "DELETE FROM audit_events"):
        with pytest.raises(DBAPIError, match="append-only"):
            with pg.begin() as c:
                c.execute(text(sql))


def test_audit_chain_review_and_tamper_detection(pg, admin):
    from conftest import make_user

    emp_id = make_user(pg, "emp1", "employee")
    emp = Principal(id=emp_id, username="emp1", full_name="Emp", role="employee", client_scope="all")
    cid = _client(pg)

    write(admin, "t.admin", lambda tx: tx.audit("client.updated", "client", cid, client_id=cid,
                                                before={"name": "a"}, after={"name": "b", "password": "secret"}))
    write(emp, "t.emp", lambda tx: tx.audit("expense.created", "expense", 5, client_id=cid, after={"amount_pt": 100}))

    report = audit.verify_chain()
    assert report.ok and report.checked == 2
    hist = audit.client_history(admin, cid)
    assert [e["action"] for e in hist] == ["expense.created", "client.updated"]
    assert "password" not in hist[1]["after"]                   # secrets are scrubbed from the trail

    queue = audit.review_queue(admin)
    assert [e["actor_username"] for e in queue] == ["emp1"]     # only non-admin changes need review
    with pytest.raises(Exception):
        audit.review_queue(emp)                                 # employees cannot read the audit trail
    assert audit.mark_reviewed(admin, [queue[0]["id"]], "seen") == 1
    assert audit.review_queue(admin) == [] and audit.pending_review_count(admin) == 0
    assert audit.verify_chain().ok                              # review itself was audited and chained

    # A database owner who disables the triggers and edits history is still detected by the chain.
    with pg.begin() as c:
        c.execute(text("ALTER TABLE audit_events DISABLE TRIGGER USER"))
        c.execute(text("UPDATE audit_events SET after = '{\"amount_pt\": 1}'::jsonb WHERE seq = 2"))
        c.execute(text("ALTER TABLE audit_events ENABLE TRIGGER USER"))
    bad = audit.verify_chain()
    assert not bad.ok and bad.first_bad_seq == 2 and bad.problem == "hash"
