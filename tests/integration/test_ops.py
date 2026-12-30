"""
Operations tooling against real PostgreSQL: backup → verify → restore into a second fresh database,
secret exclusion, restore refusal on non-empty targets, bootstrap/seed guards and the workbook import
(dry run with discrepancies, idempotent apply) on a SYNTHETIC workbook generated here.
"""

from __future__ import annotations

import json
import zipfile
from datetime import date
from io import BytesIO

import pytest
from sqlalchemy import create_engine, insert, select, text, update
from sqlalchemy.engine import make_url

from app import models as m
from tests.conftest import TEST_URL, make_user

pytestmark = pytest.mark.integration


# ------------------------------------------------------------------------------------------- fixtures
def _ledger_fixture(admin, company_id) -> dict:
    """A small but complete ledger written through tx.write (audited): splits, reversal, estimates, settlement."""
    from app.tx import write

    def work(tx):
        c = tx.conn
        cid = c.execute(insert(m.clients).values(file_number=1026, name="عميل تجريبي ١", plot_number="46",
                                                 created_by=admin.id).returning(m.clients.c.id)).scalar_one()
        bp = c.execute(insert(m.services).values(client_id=cid, service_type_code="building_permits",
                                                 opened_on=date(2026, 1, 5)).returning(m.services.c.id)).scalar_one()
        ex = c.execute(insert(m.services).values(client_id=cid, service_type_code="execution",
                                                 opened_on=date(2026, 2, 1)).returning(m.services.c.id)).scalar_one()
        c.execute(insert(m.agreement_versions).values(
            service_id=bp, version=1, agreement_date=date(2026, 1, 5), effective_from=date(2026, 1, 5),
            fee_kind="fixed", fixed_fee_pt=5_000_000, status="approved", approved_by=admin.id,
            approved_at=text("now()")))
        hid = c.execute(insert(m.receipt_headers).values(client_id=cid, received_on=date(2026, 1, 10),
                                                         total_pt=3_000_000, method="cash", created_by=admin.id)
                        .returning(m.receipt_headers.c.id)).scalar_one()
        c.execute(insert(m.receipt_allocations), [
            {"header_id": hid, "client_id": cid, "service_id": bp, "purpose": "fees", "amount_pt": 2_500_000},
            {"header_id": hid, "client_id": cid, "service_id": bp, "purpose": "pass_through", "amount_pt": 500_000}])
        cat = c.execute(select(m.expense_categories.c.id).where(
            m.expense_categories.c.service_type_code == "building_permits",
            m.expense_categories.c.code == "soil_report")).scalar_one()
        e1 = c.execute(insert(m.expenses).values(
            client_id=cid, service_id=bp, service_type_code="building_permits", category_id=cat,
            business_date=date(2026, 1, 12), amount_pt=450_000, funding="client", method="cash",
            created_by=admin.id).returning(m.expenses.c.id)).scalar_one()
        c.execute(insert(m.expenses).values(
            client_id=cid, service_id=bp, service_type_code="building_permits", category_id=cat,
            business_date=date(2026, 1, 12), amount_pt=-450_000, funding="client", method="cash",
            entry_type="reversal", reverses_id=e1, reason="wrong amount", created_by=admin.id))
        c.execute(insert(m.expenses).values(
            client_id=cid, service_id=bp, service_type_code="building_permits", category_id=cat,
            business_date=date(2026, 1, 12), amount_pt=400_000, funding="client", method="cash",
            created_by=admin.id))
        steel = c.execute(select(m.expense_categories.c.id).where(
            m.expense_categories.c.service_type_code == "execution",
            m.expense_categories.c.code == "steel")).scalar_one()
        pay = c.execute(insert(m.expenses).values(
            client_id=cid, service_id=ex, service_type_code="execution", category_id=steel,
            business_date=date(2026, 2, 3), amount_pt=10_000_000, funding="client", supervision_eligible=True,
            method="bank_transfer", created_by=admin.id).returning(m.expenses.c.id)).scalar_one()
        sup = c.execute(insert(m.suppliers).values(name="مورد تجريبي", created_by=admin.id)
                        .returning(m.suppliers.c.id)).scalar_one()
        ob = c.execute(insert(m.supplier_obligations).values(
            client_id=cid, service_id=ex, supplier_id=sup, category_id=steel, amount_pt=14_000_000,
            approved_on=date(2026, 2, 2), created_by=admin.id).returning(m.supplier_obligations.c.id)).scalar_one()
        c.execute(insert(m.supplier_payment_allocations).values(obligation_id=ob, expense_id=pay, service_id=ex,
                                                                amount_pt=10_000_000, created_by=admin.id))
        rent = c.execute(select(m.expense_categories.c.id).where(
            m.expense_categories.c.service_type_code == "company", m.expense_categories.c.code == "rent")).scalar_one()
        csvc = c.execute(select(m.services.c.id).where(m.services.c.client_id == company_id)).scalar_one()
        c.execute(insert(m.expenses).values(
            client_id=company_id, service_id=csvc, service_type_code="company", category_id=rent,
            business_date=date(2026, 1, 31), amount_pt=800_000, funding="company", method="cash",
            created_by=admin.id))
        # estimates: v1 accepted then superseded by accepted v2; v3 draft
        ids = []
        for v in (1, 2, 3):
            eid = c.execute(insert(m.estimates).values(client_id=cid, service_id=ex, version=v, title=f"v{v}")
                            .returning(m.estimates.c.id)).scalar_one()
            c.execute(insert(m.estimate_lines).values(estimate_id=eid, line_no=1, description="حديد",
                                                      quantity=10, unit_rate_pt=1_400_000))
            ids.append(eid)
        c.execute(update(m.estimates).where(m.estimates.c.id == ids[0]).values(status="accepted",
                                                                               accepted_by=admin.id))
        c.execute(update(m.estimates).where(m.estimates.c.id == ids[0]).values(status="superseded"))
        c.execute(update(m.estimates).where(m.estimates.c.id == ids[1]).values(status="accepted",
                                                                               accepted_by=admin.id))
        tx.audit("fixture.created", "client", cid, client_id=cid, after={"file_number": 1026})
        return {"client_id": cid}

    return write(admin, "fixture", work)


@pytest.fixture()
def restore_target(pg):
    """A second, freshly migrated database (cloned from the migrated template) for restore tests."""
    from app import db
    from app.config import Settings

    base = make_url(TEST_URL.replace("postgresql://", "postgresql+psycopg2://", 1))
    tmpl, name = f"{base.database}_tmpl", f"{base.database}_restore"
    admin_eng = create_engine(base.set(database="postgres"), isolation_level="AUTOCOMMIT")

    def fresh():
        db.reset_engine()
        with admin_eng.connect() as c:
            c.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
            c.execute(text(f'CREATE DATABASE "{name}" TEMPLATE "{tmpl}"'))

    url = base.set(database=name).render_as_string(hide_password=False)
    original = Settings.__dict__["database_url"]

    def switch(target: str):
        db.reset_engine()
        Settings.database_url = staticmethod(lambda: url) if target == "restore" else original

    yield fresh, switch
    Settings.database_url = original
    db.reset_engine()
    with admin_eng.connect() as c:
        c.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
    admin_eng.dispose()


# ------------------------------------------------------------------------------------------- backup / restore
def test_backup_verify_restore_roundtrip(pg, admin, company_id, restore_target):
    from app import audit, backup

    _ledger_fixture(admin, company_id)
    make_user(pg, "khalid", "employee", client_scope="named")
    with pg.begin() as c:
        uid = c.execute(text("SELECT id FROM users WHERE username='khalid'")).scalar_one()
        c.execute(insert(m.auth_sessions).values(token_hash="a" * 64, user_id=uid, expires_at=text("now()")))
        c.execute(insert(m.login_limits).values(key="global", window_start=text("now()"), failures=1))
    with pg.connect() as c:
        source_totals = backup.control_totals_sql(c)

    name, data = backup.create_backup(admin)
    assert name.startswith("daftar-backup-") and name.endswith(".zip")
    report = backup.verify_backup(data)
    assert report["ok"], report["problems"]
    assert report["control_totals"] == source_totals
    assert source_totals["net_receipts_pt"] == 3_000_000 and source_totals["net_expenses_pt"] == 10_400_000
    assert source_totals["net_overhead_pt"] == 800_000

    # secrets are not in the archive
    with zipfile.ZipFile(BytesIO(data)) as zf:
        names = zf.namelist()
        users = [json.loads(line) for line in zf.read("tables/users.jsonl").decode().splitlines()]
    assert not any(t in n for n in names for t in ("auth_sessions", "login_limits", "idempotency_keys"))
    assert users and all(u["password_hash"] is None for u in users)
    events = audit.events(admin, action_prefix="backup.")
    assert events[0]["action"] == "backup.created" and len(events[0]["after"]["sha256"]) == 64

    # tampering is detected
    tampered = BytesIO()
    with zipfile.ZipFile(BytesIO(data)) as src, zipfile.ZipFile(tampered, "w") as dst:
        for n in src.namelist():
            body = src.read(n)
            if n == "tables/expenses.jsonl":
                body = body.replace(b'"amount_pt":400000', b'"amount_pt":300000')
            dst.writestr(n, body)
    assert not backup.verify_backup(tampered.getvalue())["ok"]

    fresh, switch = restore_target
    fresh()
    switch("restore")
    dry = backup.restore_backup(data, dry_run=True)
    assert dry["dry_run"] is True
    from app import db
    assert db.read(lambda c: backup.target_is_empty(c)) == []           # dry run committed nothing

    out = backup.restore_backup(data)
    assert out["chain_ok"] is True
    assert out["control_totals"] == source_totals
    with db.engine().connect() as c:
        restored = backup.control_totals_sql(c)
        users = c.execute(select(m.users.c.password_hash, m.users.c.must_change_password)).all()
        statuses = sorted(r[0] for r in c.execute(select(m.estimates.c.status)))
        assert c.execute(text("SELECT count(*) FROM auth_sessions")).scalar() == 0
        # sequences were reset: a new client gets a fresh id
        c.execute(insert(m.clients).values(file_number=4242, name="x"))
        c.rollback()
    for k in ("net_receipts_pt", "net_expenses_pt", "net_overhead_pt", "net_obligations_pt", "net_payment_links_pt"):
        assert restored[k] == source_totals[k]
    assert restored["audit_seq"] == source_totals["audit_seq"] + 1          # + the backup.restored event
    assert all(h == backup.NO_PASSWORD and must for h, must in users)
    assert statuses == ["accepted", "draft", "superseded"]
    assert audit.verify_chain().ok

    # a second restore into the now non-empty database is refused
    with pytest.raises(backup.RestoreError, match="not empty"):
        backup.restore_backup(data)
    switch("source")


def test_backup_is_admin_only(pg, company_id):
    from app.backup import create_backup
    from app.errors import Forbidden
    from app.permissions import Principal

    uid = make_user(pg, "emp", "employee")
    with pytest.raises(Forbidden):
        create_backup(Principal(id=uid, username="emp", full_name="e", role="employee", client_scope="all"))


def test_restore_refuses_non_empty_database(pg, admin, company_id):
    from app import backup

    _, data = backup.create_backup(admin)
    with pytest.raises(backup.RestoreError, match="not empty"):
        backup.restore_backup(data)                       # pg itself holds the admin user + audit events


def test_verify_audit_cli(pg, admin, capsys):
    from app import audit
    from scripts import verify_audit

    audit.record(admin, "test.event", "test")
    assert verify_audit.main([]) == 0
    assert "audit chain OK" in capsys.readouterr().out


# ------------------------------------------------------------------------------------------- bootstrap
def test_bootstrap_admin_create_refuse_and_recover(pg, company_id, capsys):
    from app import auth
    from scripts import bootstrap_admin as boot

    with pytest.raises(boot.BootstrapError, match="policy"):
        boot.create_first_admin("owner", "Owner Person", "short")
    uid = boot.create_first_admin("owner", "Owner Person", "Tr0ub4dor&3-horse")
    with pg.connect() as c:
        row = c.execute(select(m.users).where(m.users.c.id == uid)).one()
    assert row.role == "admin" and auth.verify_password(row.password_hash, "Tr0ub4dor&3-horse")

    # a second first-admin is refused, also through the CLI entry point with an injected prompt
    with pytest.raises(boot.BootstrapError, match="already exists"):
        boot.create_first_admin("other", "Other Person", "Another-Long-Pass-42")
    rc = boot.main(["--username", "other", "--full-name", "Other Person"],
                   prompt=lambda _: "Another-Long-Pass-42")
    assert rc == 2
    out = capsys.readouterr()
    assert "Another-Long-Pass-42" not in out.out + out.err

    with pg.begin() as c:
        c.execute(insert(m.auth_sessions).values(token_hash="b" * 64, user_id=uid, expires_at=text("now() + interval '1 hour'")))
        c.execute(update(m.users).where(m.users.c.id == uid).values(is_active=False))
    assert boot.main(["--recover", "owner"], prompt=lambda _: "Brand-New-Secret-77") == 0
    with pg.connect() as c:
        row = c.execute(select(m.users).where(m.users.c.id == uid)).one()
        live = c.execute(text("SELECT count(*) FROM auth_sessions WHERE revoked_at IS NULL")).scalar()
        acts = [r[0] for r in c.execute(text("SELECT action FROM audit_events ORDER BY seq"))]
    assert row.is_active and auth.verify_password(row.password_hash, "Brand-New-Secret-77") and live == 0
    assert acts == ["user.bootstrap_admin", "user.admin_recovered"]

    # --add-admin creates an additional admin while others exist; the password policy still applies
    assert boot.main(["--add-admin", "--username", "Batota", "--full-name", "Batota"],
                     prompt=lambda _: "Fatma_Batota@8595#1") == 2          # contains the username
    assert boot.main(["--add-admin", "--username", "Batota", "--full-name", "Batota"],
                     prompt=lambda _: "Green-Ledger@8595#1") == 0
    with pg.connect() as c:
        added = c.execute(select(m.users).where(m.users.c.username == "batota")).one()
        last = c.execute(text("SELECT action FROM audit_events ORDER BY seq DESC LIMIT 1")).scalar()
    assert added.role == "admin" and added.is_active and last == "user.admin_added_cli"
    assert boot.main(["--add-admin", "--username", "batota", "--full-name", "Batota"],
                     prompt=lambda _: "Green-Ledger@8595#1") == 2          # username already taken


# ------------------------------------------------------------------------------------------- seed guard
def test_seed_demo_refuses_production(pg, monkeypatch):
    from scripts import seed_demo

    monkeypatch.setenv("APP_ENV", "production")
    with pytest.raises(seed_demo.SeedRefused):
        seed_demo.seed(force_nonprod=True)
    monkeypatch.setenv("APP_ENV", "development")
    with pg.begin() as c:
        c.execute(insert(m.clients).values(file_number=777, name="real"))
    with pytest.raises(seed_demo.SeedRefused):
        seed_demo.seed()


def test_seed_demo_writes_consistent_synthetic_data(pg, admin, monkeypatch):
    from app import audit, auth
    from scripts import seed_demo

    monkeypatch.setenv("APP_ENV", "development")
    result = seed_demo.seed()
    assert len(result["clients"]) == 3 and result["admin_present"]
    names = [u for u, _ in result["logins"]]
    assert "khalid" in names and "fatma" in names and all(n.startswith("c") for n in names[:3])
    with pg.connect() as c:
        row = c.execute(text("SELECT password_hash, must_change_password FROM users WHERE username='khalid'")).one()
        assert row.must_change_password
        assert auth.verify_password(row.password_hash, dict(result["logins"])["khalid"])
        assert c.execute(text("SELECT count(*) FROM agreement_versions WHERE status='approved'")).scalar() == 4
    assert audit.verify_chain().ok
    with pytest.raises(seed_demo.SeedRefused):
        seed_demo.seed()
    assert len(seed_demo.seed(force_nonprod=True)["clients"]) == 3

# ------------------------------------------------------------------------------------------- workbook import
def _synthetic_workbook(path):
    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    ws.title = "العملاء"
    ws.append(["كشف العملاء"])                               # title row above the header
    ws.append(["رقم الملف", "اسم العميل", "الموبايل", "رقم القطعة", "الموقع"])
    ws.append([2001, "عميل تجريبي ١", "01000000001", "12", "الحي الأول"])
    ws.append([2002, "عميل تجريبي ٢", "01000000002", "13", "الحي الثاني"])
    ws.append([None, None, None, None, None])                # formatted blank row
    s = wb.create_sheet("خدمات العملاء")
    s.append(["رقم الملف", "الخدمة", "تاريخ البدء", "الأتعاب المتفق عليها"])
    s.append([2001, "تراخيص البناء", date(2026, 1, 1), 50000])
    s.append([2002, "تنفيذ", "05/02/2026", None])
    a = wb.create_sheet("اتفاقات الشغل")
    a.sheet_state = "hidden"
    a.append(["رقم الملف", "الخدمة", "تاريخ الاتفاق", "الأتعاب المتفق عليها", "نسبة الإشراف", "أساس الإشراف"])
    a.append([2001, "تراخيص البناء", date(2026, 1, 1), 50000, None, None])
    a.append([2002, "تنفيذ", date(2026, 2, 5), None, 0.07, "المدفوع"])
    r = wb.create_sheet("دفعات العملاء")
    r.append(["رقم الملف", "الخدمة", "التاريخ", "المبلغ", "طريقة الدفع", "الغرض", "رقم الإيصال", "إجمالي الإيصال"])
    r.append([2001, "تراخيص البناء", date(2026, 1, 10), 25000, "نقدي", "أتعاب", "R1", 30000])
    r.append([2001, "تراخيص البناء", date(2026, 1, 10), 5000, "نقدي", "مصاريف", "R1", 30000])
    r.append([2002, "تنفيذ", date(2026, 2, 6), 90000, "تحويل بنكي", "تنفيذ", "R2", 100000])   # unbalanced
    r.append(["الإجمالي", None, None, 125000, None, None, None, None])     # disagrees with the rows (120000)
    e = wb.create_sheet("المصاريف اليومية")
    e.append(["رقم الملف", "الخدمة", "البند", "التاريخ", "المبلغ", "على حساب", "طريقة الدفع", "يدخل في الإشراف"])
    e.append([2001, "تراخيص البناء", "تقرير التربة", date(2026, 1, 12), 4500, "العميل", "نقدي", None])
    e.append([2001, "تراخيص البناء", "بند غير معروف", date(2026, 1, 13), 100, "العميل", "نقدي", None])
    e.append([2001, "تراخيص البناء", "تقرير التربة", date(2026, 1, 12), 4500, "العميل", "نقدي", None])  # duplicate
    e.append([1000, "خاص بالشركة", "إيجار", date(2026, 1, 31), 8000, None, "نقدي", None])
    e.append([2002, "تنفيذ", "حديد", date(2026, 2, 7), 1000.5, "العميل", "تحويل بنكي", "نعم"])
    rep = wb.create_sheet("حساب العميل")
    rep.append(["تقرير"])
    wb.create_sheet("Sheet1")
    wb.save(path)


def test_import_workbook_inventory_dry_run_and_idempotent_apply(pg, admin, company_id, tmp_path, monkeypatch):
    from scripts import import_workbook as iw

    monkeypatch.setenv("APP_ENV", "staging")
    xlsx = tmp_path / "synthetic.xlsx"
    _synthetic_workbook(xlsx)

    inv = {s["sheet"]: s for s in iw.inventory(xlsx)}
    assert inv["اتفاقات الشغل"]["state"] == "hidden"
    assert inv["العملاء"]["mapped_header_row"] == 2 and not inv["العملاء"]["missing_required"]

    out = iw.dry_run(xlsx, actor_username="admin1", report_dir=tmp_path)
    codes = {(d.code, d.sheet, d.row_number) for d in out["discrepancies"]}
    assert ("unbalanced_split_receipt", "دفعات العملاء", 4) in codes
    assert ("unknown_category", "المصاريف اليومية", 3) in codes
    assert ("duplicate_row", "المصاريف اليومية", 4) in codes
    assert any(c == "sheet_total_mismatch" for c, _, _ in codes)
    assert any(c == "report_sheet_comparison_only" and s == "حساب العميل" for c, s, _ in codes)
    with pg.connect() as c:
        staged = {(r.sheet, r.row_number): r.status for r in c.execute(select(m.import_rows))}
        assert c.execute(text("SELECT count(*) FROM receipt_headers")).scalar() == 0      # nothing posted
    assert staged[("دفعات العملاء", 2)] == "ok" and staged[("دفعات العملاء", 4)] == "rejected"
    assert staged[("المصاريف اليومية", 4)] == "duplicate" and staged[("حساب العميل", 0)] == "skipped"
    assert (tmp_path / f"batch_{out['batch_id']}_discrepancies.csv").exists()

    res = iw.apply_batch(xlsx, out["batch_id"], "admin1", report_dir=tmp_path)
    assert res["status"] == "applied"
    with pg.connect() as c:
        headers = c.execute(text("SELECT count(*), sum(total_pt) FROM receipt_headers")).one()
        allocs = c.execute(text("SELECT count(*) FROM receipt_allocations")).scalar()
        exp = c.execute(text("SELECT count(*), sum(amount_pt) FROM expenses")).one()
        drafts = c.execute(text("SELECT count(*) FROM agreement_versions WHERE status='draft'")).scalar()
        rate = c.execute(text("SELECT rate_bp FROM agreement_versions WHERE fee_kind='supervision'")).scalar()
    assert tuple(headers) == (1, 3_000_000) and allocs == 2
    assert tuple(exp) == (3, 450_000 + 800_000 + 100_050) and drafts == 2 and rate == 700

    # idempotent: re-applying is a no-op; a new dry run sees every posted row as already applied
    assert iw.apply_batch(xlsx, out["batch_id"], "admin1", report_dir=tmp_path)["status"] == "already_applied"
    again = iw.dry_run(xlsx, report_dir=tmp_path)
    assert again["summary"]["rows"]["receipts"].get("duplicate") == 2
    assert "ok" not in again["summary"]["rows"]["expenses"]
    iw.apply_batch(xlsx, again["batch_id"], "admin1", report_dir=tmp_path)
    with pg.connect() as c:
        assert c.execute(text("SELECT count(*) FROM expenses")).scalar() == 3
    from app import audit
    assert audit.verify_chain().ok


def test_import_apply_refuses_production_and_changed_file(pg, admin, tmp_path, monkeypatch):
    from scripts import import_workbook as iw

    xlsx = tmp_path / "w.xlsx"
    _synthetic_workbook(xlsx)
    monkeypatch.setenv("APP_ENV", "staging")
    out = iw.dry_run(xlsx, report_dir=tmp_path)
    monkeypatch.setenv("APP_ENV", "production")
    with pytest.raises(iw.ImportError_, match="production"):
        iw.apply_batch(xlsx, out["batch_id"], "admin1")
    monkeypatch.setenv("APP_ENV", "staging")
    xlsx.write_bytes(xlsx.read_bytes() + b"\0")
    with pytest.raises(iw.ImportError_, match="sha256"):
        iw.apply_batch(xlsx, out["batch_id"], "admin1")


def _owner_layout_workbook(path):
    """Synthetic workbook in the owner's real layout: control totals above the header, pre-numbered empty
    client rows, agreement terms on the services sheet (hidden sheet only confirms), workbook row keys."""
    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    ws.title = "العملاء"
    ws.append(["كشف العملاء"])
    ws.append(["رقم الملف", "اسم العميل", "الموبايل", "القطعة / الموقع"])
    ws.append([3001, "عميل تجريبي", "100000001", "قطعة ٢٧٤ - المجاورة الأولى"])
    ws.append([3002, None, None, None])                                   # pre-numbered placeholder
    s = wb.create_sheet("خدمات العملاء")
    s.append(["رقم الملف", "نوع الشغل", "تاريخ اتفاق الشغل", "الاتفاق الثابت", "نسبة الإشراف"])
    s.append([3001, "ترخيص بناء", date(2026, 3, 1), 40000, None])
    s.append([3001, "تنفيذ", None, None, 0.07])                           # no agreement date -> rejected
    a = wb.create_sheet("اتفاقات الشغل")
    a.sheet_state = "hidden"
    a.append(["رقم الملف", "نوع الشغل", "تاريخ اتفاق الشغل", "الاتفاق الثابت", "نسبة الإشراف"])
    a.append([3001, "ترخيص بناء", date(2026, 3, 1), 40000, None])         # same terms -> confirmation only
    a.append([3002, "ترخيص بناء", None, None, None])                      # template row -> placeholder
    r = wb.create_sheet("دفعات العملاء")
    r.append(["إجمالي المستلم", 20000])
    r.append([])
    r.append(["رقم الملف", "نوع الشغل", "التاريخ", "المبلغ المستلم", "طريقة الاستلام", "الدفعة تخص",
              "مفتاح التفاصيل"])
    r.append([3001, "ترخيص بناء", date(2026, 3, 2), 10000, "إنستاباي", "أتعابنا", "3001-1"])
    r.append([3001, "ترخيص بناء", date(2026, 3, 2), 10000, "إنستاباي", "أتعابنا", "3001-2"])   # same content
    e = wb.create_sheet("المصاريف اليومية")
    e.append(["إجمالي المدفوع", 6500])
    e.append([])
    e.append(["رقم الملف", "نوع الشغل", "البند", "التاريخ", "المبلغ", "المصروف على", "طريقة الدفع",
              "تفاصيل المصروف والقطعة", "اسم الموظف", "مفتاح التفاصيل"])
    e.append([3001, "ترخيص بناء", "مصروفات أخرى", date(2026, 3, 3), 1500, "من أتعابنا", "نقدي",
              "تصوير مستندات", "موظف أ", "3001-1"])
    e.append([None, "خاص بالشركة", "مواصلات", date(2026, 3, 4), 2000, "مصروف عام", "نقدي", None, None, None])
    e.append([3001, "محتاج تحديد", "مصروفات أخرى", date(2026, 3, 5), 3000, "على العميل", "نقدي",
              None, None, "3001-2"])
    e.append([None, None, None, None, None, None, None, None, None, None])  # formatted blank row
    wb.save(path)


def test_import_owner_layout(pg, admin, company_id, tmp_path, monkeypatch):
    from scripts import import_workbook as iw

    monkeypatch.setenv("APP_ENV", "staging")
    xlsx = tmp_path / "owner.xlsx"
    _owner_layout_workbook(xlsx)
    out = iw.dry_run(xlsx, actor_username="admin1", report_dir=tmp_path)
    codes = {(d.code, d.sheet) for d in out["discrepancies"]}
    rows = out["summary"]["rows"]
    assert ("service_not_chosen", "المصاريف اليومية") in codes
    assert ("possible_duplicate_entry", "دفعات العملاء") in codes
    assert ("agreement_confirmed_by_other_sheet", "اتفاقات الشغل") in codes
    assert not any(c == "sheet_total_mismatch" for c, _ in codes)        # 20000 and 6500 match the rows
    assert rows["clients"] == {"ok": 1, "skipped": 1}
    assert rows["receipts"] == {"ok": 2}

    iw.apply_batch(xlsx, out["batch_id"], "admin1", report_dir=tmp_path)
    with pg.connect() as c:
        cl = c.execute(text("SELECT plot_number, location FROM clients WHERE file_number=3001")).one()
        exp = {(r.kind, r.funding, int(r.amount_pt), r.notes) for r in c.execute(text(
            "SELECT cl.kind, x.funding, x.amount_pt, x.notes FROM expenses x JOIN clients cl ON cl.id=x.client_id"))}
        rec = c.execute(text("SELECT count(*), sum(total_pt), min(method) FROM receipt_headers")).one()
        agr = c.execute(text("SELECT count(*), max(fixed_fee_pt) FROM agreement_versions")).one()
    assert cl.plot_number == "274" and cl.location == "قطعة ٢٧٤ - المجاورة الأولى"
    assert ("client", "fees", 150_000, "تصوير مستندات | اسم الموظف: موظف أ") in exp
    assert ("company", "company", 200_000) in {e[:3] for e in exp} and len(exp) == 2
    assert tuple(rec) == (2, 2_000_000, "bank_transfer") and tuple(agr) == (1, 4_000_000)
