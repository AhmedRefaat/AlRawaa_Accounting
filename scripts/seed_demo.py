r"""Synthetic demo data for LOCAL DEVELOPMENT / STAGING only (never production, never real names).

    .\.venv\Scripts\python -m scripts.seed_demo                 # PowerShell
    .venv/bin/python -m scripts.seed_demo                       # POSIX
    ... --force-nonprod    # add another demo set to a non-production DB that already has clients

Refuses when APP_ENV is ``production`` (always) or when the database already contains non-company clients
(unless ``--force-nonprod`` on a non-production environment).

It does NOT create an admin: run ``python -m scripts.bootstrap_admin`` first (or afterwards). If an admin
exists, demo agreements are approved by that admin; otherwise they stay drafts for review.

Everything is written in ONE audited transaction (system actor, action ``demo.seed``) with raw inserts that
the database invariants (triggers, CHECKs, FKs) still validate. Demo logins get one-time temporary passwords
(must change on first sign-in, expire per TEMP_PASSWORD_HOURS) which are printed ONCE to stdout - this is a
developer tool; do not use the output anywhere real.
"""
from __future__ import annotations

import argparse
import sys
from datetime import date, timedelta
from typing import Sequence

from sqlalchemy import func, insert, select, text, update

DEMO_EMPLOYEES = [
    # username, full name, preset, scope ("all" | "named" -> first demo client only)
    ("khalid", "خالد (تجريبي)", "expense_recorder", "all"),
    ("viewer.demo", "مشاهد تجريبي", "viewer", "all"),
    ("editor.demo", "محرر تجريبي", "editor", "named"),
    ("fatma", "فاطمة (تجريبي)", "viewer", "named"),
]

DEMO_CLIENTS = [
    # name, plot
    ("عميل تجريبي ١", "قطعة ١١"),
    ("عميل تجريبي ٢", "قطعة ٢٢"),
    ("Demo Client 3", "Plot 33"),
]


class SeedRefused(RuntimeError):
    """Seeding is not allowed in this environment / database state."""


def _cat(conn, m, service_type: str, code: str) -> int:
    c = m.expense_categories.c
    row = conn.execute(select(c.id).where(c.service_type_code == service_type, c.code == code)).first()
    if row is None:
        row = conn.execute(select(c.id).where(c.service_type_code == service_type).order_by(c.id)).first()
    return row[0]


def check_allowed(force_nonprod: bool = False) -> None:
    """Raise :class:`SeedRefused` before anything is written."""
    from app import db
    from app import models as m
    from app.config import Settings

    env = Settings.app_env()
    if env == "production":
        raise SeedRefused("APP_ENV is production: demo data is never written to production")
    company = Settings.company_file_number()
    existing = db.read(lambda c: c.execute(select(func.count()).select_from(m.clients).where(
        m.clients.c.file_number != company)).scalar_one(), label="seed.check")
    if existing and not force_nonprod:
        raise SeedRefused(f"database already has {existing} client(s); use --force-nonprod on a non-production DB")


def seed(force_nonprod: bool = False) -> dict:
    """Write one synthetic demo set. Returns ``{"clients": [...], "logins": [(username, temp_password)], ...}``."""
    check_allowed(force_nonprod)

    from app import models as m
    from app.auth import generate_temp_password, hash_password
    from app.config import Settings, utc_now
    from app.permissions import PRESETS
    from app.tx import write

    logins: list[tuple[str, str]] = []
    expires = utc_now() + timedelta(hours=Settings.temp_password_hours())

    def new_login(conn, *, username: str, full_name: str, role: str, client_id=None, scope="named") -> int:
        temp = generate_temp_password()
        logins.append((username, temp))
        return conn.execute(insert(m.users).values(
            username=username, full_name=full_name, role=role, client_id=client_id, client_scope=scope,
            password_hash=hash_password(temp), must_change_password=True, temp_password_expires_at=expires,
        ).returning(m.users.c.id)).scalar_one()

    def work(tx) -> dict:
        c = tx.conn
        u = m.users.c
        admin_id = c.execute(select(u.id).where(u.role == "admin", u.is_active.is_(True)).order_by(u.id)).scalar()
        company_no = Settings.company_file_number()
        start = (c.execute(select(func.max(m.clients.c.file_number)).where(
            m.clients.c.file_number != company_no)).scalar() or 1000) + 1
        start = max(start, 1001)
        taken = set(c.execute(select(u.username)).scalars())

        client_ids: list[int] = []
        for i, (name, plot) in enumerate(DEMO_CLIENTS):
            fno = start + i
            cid = c.execute(insert(m.clients).values(
                file_number=fno, name=name, plot_number=plot, notes="SYNTHETIC DEMO DATA", created_by=admin_id,
            ).returning(m.clients.c.id)).scalar_one()
            client_ids.append(cid)
            new_login(c, username=f"c{fno}", full_name=name, role="client", client_id=cid)

        staff: dict[str, int] = {}
        for username, full_name, preset, scope in DEMO_EMPLOYEES:
            key = username
            if username in taken:
                username = f"{username}{start}"
            uid = new_login(c, username=username, full_name=full_name, role="employee", scope=scope)
            staff[key] = uid
            if scope == "named":
                c.execute(insert(m.employee_client_scope).values(user_id=uid, client_id=client_ids[0]))
            for module, g in PRESETS[preset].items():
                c.execute(insert(m.employee_grants).values(
                    user_id=uid, module=module, can_read=g.read, can_create=g.create, can_edit=g.edit,
                    can_correct=g.correct, can_export=g.export, record_scope=g.record_scope))
        by = admin_id or staff["editor.demo"]          # receipts / settlement author
        recorder = staff["khalid"]                     # expenses are "his own" rows

        approved = {"status": "approved", "approved_by": admin_id, "approved_at": func.now()} if admin_id else {}
        d0 = date(2026, 1, 5)
        summary = {"services": 0, "receipts": 0, "expenses": 0}
        for n, cid in enumerate(client_ids):
            bp = c.execute(insert(m.services).values(
                client_id=cid, service_type_code="building_permits", opened_on=d0, created_by=admin_id,
            ).returning(m.services.c.id)).scalar_one()
            summary["services"] += 1
            c.execute(insert(m.agreement_versions).values(
                service_id=bp, version=1, agreement_date=d0, effective_from=d0, fee_kind="fixed",
                fixed_fee_pt=(40_000 + 5_000 * n) * 100, created_by=admin_id, **approved))
            hid = c.execute(insert(m.receipt_headers).values(
                client_id=cid, received_on=d0 + timedelta(days=5), total_pt=3_000_000, method="cash",
                created_by=by).returning(m.receipt_headers.c.id)).scalar_one()
            c.execute(insert(m.receipt_allocations), [
                {"header_id": hid, "client_id": cid, "service_id": bp, "purpose": "fees", "amount_pt": 2_500_000},
                {"header_id": hid, "client_id": cid, "service_id": bp, "purpose": "pass_through",
                 "amount_pt": 500_000}])
            summary["receipts"] += 1
            c.execute(insert(m.expenses).values(
                client_id=cid, service_id=bp, service_type_code="building_permits",
                category_id=_cat(c, m, "building_permits", "soil_report"), business_date=d0 + timedelta(days=7),
                amount_pt=450_000, funding="client", method="cash", notes="مصروف تجريبي",
                created_by=recorder))
            summary["expenses"] += 1

        # execution service with estimate, supplier obligation and a linked payment on the first client
        cid = client_ids[0]
        ex = c.execute(insert(m.services).values(
            client_id=cid, service_type_code="execution", opened_on=date(2026, 2, 1), created_by=admin_id,
        ).returning(m.services.c.id)).scalar_one()
        summary["services"] += 1
        c.execute(insert(m.agreement_versions).values(
            service_id=ex, version=1, agreement_date=date(2026, 2, 1), effective_from=date(2026, 2, 1),
            fee_kind="supervision", rate_bp=1000, supervision_basis="paid", created_by=admin_id, **approved))
        hid = c.execute(insert(m.receipt_headers).values(
            client_id=cid, received_on=date(2026, 2, 2), total_pt=20_000_000, method="bank_transfer",
            created_by=by).returning(m.receipt_headers.c.id)).scalar_one()
        c.execute(insert(m.receipt_allocations).values(header_id=hid, client_id=cid, service_id=ex,
                                                       purpose="execution", amount_pt=20_000_000))
        summary["receipts"] += 1
        steel = _cat(c, m, "execution", "steel")
        pay = c.execute(insert(m.expenses).values(
            client_id=cid, service_id=ex, service_type_code="execution", category_id=steel,
            business_date=date(2026, 2, 3), amount_pt=10_000_000, funding="client", supervision_eligible=True,
            method="bank_transfer", notes="دفعة حديد تجريبية", created_by=recorder,
        ).returning(m.expenses.c.id)).scalar_one()
        summary["expenses"] += 1
        est = c.execute(insert(m.estimates).values(client_id=cid, service_id=ex, version=1, title="مقايسة تجريبية")
                        .returning(m.estimates.c.id)).scalar_one()
        c.execute(insert(m.estimate_lines), [
            {"estimate_id": est, "line_no": 1, "description": "حديد", "quantity": 10, "unit_rate_pt": 1_400_000},
            {"estimate_id": est, "line_no": 2, "description": "أسمنت", "quantity": 100, "unit_rate_pt": 30_000}])
        if admin_id:
            c.execute(update(m.estimates).where(m.estimates.c.id == est).values(status="accepted",
                                                                                accepted_by=admin_id))
        sup = c.execute(insert(m.suppliers).values(name="مورد تجريبي", created_by=by)
                        .returning(m.suppliers.c.id)).scalar_one()
        ob = c.execute(insert(m.supplier_obligations).values(
            client_id=cid, service_id=ex, supplier_id=sup, category_id=steel, amount_pt=14_000_000,
            approved_on=date(2026, 2, 2), created_by=by).returning(m.supplier_obligations.c.id)).scalar_one()
        c.execute(insert(m.supplier_payment_allocations).values(obligation_id=ob, expense_id=pay, service_id=ex,
                                                                amount_pt=10_000_000, created_by=by))

        # company overhead
        company_id = c.execute(select(m.clients.c.id).where(m.clients.c.file_number == company_no)).scalar_one()
        csvc = c.execute(select(m.services.c.id).where(m.services.c.client_id == company_id)
                         .order_by(m.services.c.id)).scalar()
        c.execute(insert(m.expenses).values(
            client_id=company_id, service_id=csvc, service_type_code="company",
            category_id=_cat(c, m, "company", "rent"), business_date=date(2026, 1, 31), amount_pt=800_000,
            funding="company", method="cash", notes="إيجار تجريبي", created_by=by))
        summary["expenses"] += 1

        tx.audit("demo.seeded", "client", client_ids[0], after={
            "clients": len(client_ids), "logins": len(logins), **summary, "agreements_approved": bool(admin_id)})
        return {"clients": client_ids, "admin_present": bool(admin_id), **summary}

    result = write(None, "demo.seed", work)
    result["logins"] = logins
    return result


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Write SYNTHETIC demo data (never production).")
    parser.add_argument("--force-nonprod", action="store_true",
                        help="allow seeding a non-production DB that already has clients")
    args = parser.parse_args(argv)

    from app.backup import use_cli_database

    host = use_cli_database()
    try:
        result = seed(force_nonprod=args.force_nonprod)
    except SeedRefused as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    print(f"demo data written to {host}: {len(result['clients'])} clients, {result['services']} services, "
          f"{result['receipts']} receipts, {result['expenses']} expenses")
    if not result["admin_present"]:
        print("no admin yet: agreements/estimates left as drafts. Create the first admin with:")
        print("  python -m scripts.bootstrap_admin --username <name> --full-name \"<full name>\"")
    print("one-time temporary passwords (shown ONCE, dev/staging only; must be changed at first sign-in):")
    for username, temp in result["logins"]:
        print(f"  {username:<16} {temp}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
