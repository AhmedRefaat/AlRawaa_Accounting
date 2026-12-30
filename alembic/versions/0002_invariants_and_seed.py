"""Database-enforced invariants (triggers) and reference-data seed.

* Ledger and audit tables are append-only: UPDATE / DELETE / TRUNCATE raise.  Corrections are reversal
  rows written by the application in the same transaction (contract §3/§6).
* clients.file_number and clients.kind are immutable.
* Approved agreement versions are immutable; only draft -> approved|discarded transitions are allowed.
* Estimates: draft -> accepted|discarded, accepted -> superseded; lines are frozen once not draft.
* Receipt allocations must sum exactly to their header total at COMMIT (deferred constraint trigger).
* Seeds: data_version row, service types, expense categories, execution estimate template v1,
  the reserved company account (file 1000) with its company service, default portal publication.

Note: a database owner can still drop triggers; the audit hash chain (app.audit.verify_chain) exposes
any tampering performed that way.

Revision ID: 0002
Revises: 0001
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import sqlalchemy as sa
from alembic import op

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from app import catalog  # noqa: E402

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

IMMUTABLE = ("receipt_headers", "receipt_allocations", "expenses", "supplier_obligations",
             "supplier_payment_allocations", "audit_events", "audit_reviews")

COMPANY_FILE_NUMBER = 1000
PORTAL_DEFAULTS = {
    "status": True, "agreed_fees": True, "fees_received": True, "fees_outstanding": True,
    "pass_through": False, "expenses": False, "execution": False, "receipts_list": True,
}


def upgrade() -> None:
    # ------------------------------------------------------------------ append-only ledger & audit
    op.execute("""
    CREATE OR REPLACE FUNCTION daftar_forbid_change() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
      RAISE EXCEPTION 'append-only table %: % is not allowed (post a reversal instead)', TG_TABLE_NAME, TG_OP
        USING ERRCODE = 'check_violation', CONSTRAINT = 'append_only';
    END $$;""")
    for t in IMMUTABLE:
        op.execute(f"CREATE TRIGGER trg_{t}_append_only BEFORE UPDATE OR DELETE OR TRUNCATE ON {t} "
                   f"FOR EACH STATEMENT EXECUTE FUNCTION daftar_forbid_change();")

    # ------------------------------------------------------------------ clients identity
    op.execute("""
    CREATE OR REPLACE FUNCTION daftar_client_identity() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
      IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'clients cannot be deleted (deactivate instead)'
          USING ERRCODE = 'check_violation', CONSTRAINT = 'client_no_delete';
      END IF;
      IF NEW.file_number IS DISTINCT FROM OLD.file_number OR NEW.kind IS DISTINCT FROM OLD.kind THEN
        RAISE EXCEPTION 'file_number and kind are immutable'
          USING ERRCODE = 'check_violation', CONSTRAINT = 'file_number_immutable';
      END IF;
      RETURN NEW;
    END $$;""")
    op.execute("CREATE TRIGGER trg_clients_identity BEFORE UPDATE OR DELETE ON clients "
               "FOR EACH ROW EXECUTE FUNCTION daftar_client_identity();")

    # ------------------------------------------------------------------ agreements
    op.execute("""
    CREATE OR REPLACE FUNCTION daftar_agreement_guard() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
      IF TG_OP = 'DELETE' THEN
        IF OLD.status <> 'draft' THEN
          RAISE EXCEPTION 'only draft agreements can be deleted'
            USING ERRCODE = 'check_violation', CONSTRAINT = 'agreement_immutable';
        END IF;
        RETURN OLD;
      END IF;
      IF OLD.status <> 'draft' THEN
        RAISE EXCEPTION 'approved/discarded agreement versions are immutable'
          USING ERRCODE = 'check_violation', CONSTRAINT = 'agreement_immutable';
      END IF;
      IF NEW.service_id <> OLD.service_id OR NEW.version <> OLD.version THEN
        RAISE EXCEPTION 'agreement identity is immutable'
          USING ERRCODE = 'check_violation', CONSTRAINT = 'agreement_immutable';
      END IF;
      RETURN NEW;
    END $$;""")
    op.execute("CREATE TRIGGER trg_agreement_guard BEFORE UPDATE OR DELETE ON agreement_versions "
               "FOR EACH ROW EXECUTE FUNCTION daftar_agreement_guard();")

    # ------------------------------------------------------------------ estimates
    op.execute("""
    CREATE OR REPLACE FUNCTION daftar_estimate_guard() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
      IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'estimates cannot be deleted (discard instead)'
          USING ERRCODE = 'check_violation', CONSTRAINT = 'estimate_frozen';
      END IF;
      IF NEW.service_id <> OLD.service_id OR NEW.version <> OLD.version OR NEW.client_id <> OLD.client_id THEN
        RAISE EXCEPTION 'estimate identity is immutable'
          USING ERRCODE = 'check_violation', CONSTRAINT = 'estimate_frozen';
      END IF;
      IF OLD.status = 'draft' AND NEW.status IN ('draft', 'accepted', 'discarded') THEN
        RETURN NEW;
      END IF;
      IF OLD.status = 'accepted' AND NEW.status = 'superseded'
         AND NEW.title = OLD.title AND NEW.notes = OLD.notes
         AND NEW.accepted_by IS NOT DISTINCT FROM OLD.accepted_by
         AND NEW.accepted_at IS NOT DISTINCT FROM OLD.accepted_at THEN
        RETURN NEW;
      END IF;
      RAISE EXCEPTION 'estimate transition % -> % is not allowed', OLD.status, NEW.status
        USING ERRCODE = 'check_violation', CONSTRAINT = 'estimate_frozen';
    END $$;""")
    op.execute("CREATE TRIGGER trg_estimate_guard BEFORE UPDATE OR DELETE ON estimates "
               "FOR EACH ROW EXECUTE FUNCTION daftar_estimate_guard();")
    op.execute("""
    CREATE OR REPLACE FUNCTION daftar_estimate_line_guard() RETURNS trigger LANGUAGE plpgsql AS $$
    DECLARE st text;
    BEGIN
      SELECT status INTO st FROM estimates WHERE id = COALESCE(NEW.estimate_id, OLD.estimate_id);
      IF st IS DISTINCT FROM 'draft' THEN
        RAISE EXCEPTION 'lines of a % estimate are frozen', st
          USING ERRCODE = 'check_violation', CONSTRAINT = 'estimate_frozen';
      END IF;
      IF TG_OP = 'UPDATE' AND NEW.estimate_id <> OLD.estimate_id THEN
        RAISE EXCEPTION 'estimate line cannot move' USING ERRCODE = 'check_violation', CONSTRAINT = 'estimate_frozen';
      END IF;
      IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
      RETURN NEW;
    END $$;""")
    op.execute("CREATE TRIGGER trg_estimate_line_guard BEFORE INSERT OR UPDATE OR DELETE ON estimate_lines "
               "FOR EACH ROW EXECUTE FUNCTION daftar_estimate_line_guard();")

    # ------------------------------------------------------------------ split receipt balance (at COMMIT)
    op.execute("""
    CREATE OR REPLACE FUNCTION daftar_receipt_balanced() RETURNS trigger LANGUAGE plpgsql AS $$
    DECLARE hid bigint; total bigint; alloc bigint; cnt int;
    BEGIN
      IF TG_TABLE_NAME = 'receipt_headers' THEN hid := NEW.id; ELSE hid := NEW.header_id; END IF;
      SELECT total_pt INTO total FROM receipt_headers WHERE id = hid;
      SELECT COALESCE(SUM(amount_pt), 0), COUNT(*) INTO alloc, cnt FROM receipt_allocations WHERE header_id = hid;
      IF cnt = 0 OR alloc <> total THEN
        RAISE EXCEPTION 'receipt % allocations (%) do not equal total (%)', hid, alloc, total
          USING ERRCODE = 'check_violation', CONSTRAINT = 'receipt_allocations_balance';
      END IF;
      RETURN NULL;
    END $$;""")
    op.execute("CREATE CONSTRAINT TRIGGER trg_receipt_header_balanced AFTER INSERT ON receipt_headers "
               "DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION daftar_receipt_balanced();")
    op.execute("CREATE CONSTRAINT TRIGGER trg_receipt_alloc_balanced AFTER INSERT ON receipt_allocations "
               "DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION daftar_receipt_balanced();")

    # ------------------------------------------------------------------ seed
    conn = op.get_bind()
    conn.execute(sa.text("INSERT INTO data_version (id) VALUES (1) ON CONFLICT DO NOTHING"))
    conn.execute(sa.text("INSERT INTO app_settings (key, value) VALUES ('portal_defaults', CAST(:v AS jsonb)) "
                         "ON CONFLICT DO NOTHING"), {"v": json.dumps(PORTAL_DEFAULTS)})
    for order, (code, ar, en, basis) in enumerate(catalog.SERVICE_TYPES, start=1):
        conn.execute(sa.text(
            "INSERT INTO service_types (code, name_ar, name_en, sort_order, is_company, fee_basis) "
            "VALUES (:c, :ar, :en, :o, :co, :b) ON CONFLICT (code) DO NOTHING"),
            {"c": code, "ar": ar, "en": en, "o": order, "co": code == catalog.COMPANY, "b": basis})
    for stype, cats in catalog.CATEGORIES.items():
        for order, (code, ar, en, review) in enumerate(cats, start=1):
            conn.execute(sa.text(
                "INSERT INTO expense_categories (service_type_code, code, name_ar, name_en, sort_order, needs_review) "
                "VALUES (:s, :c, :ar, :en, :o, :r)"),
                {"s": stype, "c": code, "ar": ar, "en": en, "o": order, "r": review})
    tid = conn.execute(sa.text(
        "INSERT INTO estimate_templates (code, version, name_ar, name_en) "
        "VALUES ('execution', 1, 'مقايسة تنفيذ', 'Execution estimate') RETURNING id")).scalar_one()
    for line_no, cat_code, ar, en, unit, eligible in catalog.EXECUTION_TEMPLATE_V1:
        conn.execute(sa.text(
            "INSERT INTO estimate_template_lines (template_id, line_no, category_id, description_ar, description_en, "
            "unit, supervision_eligible) VALUES (:t, :n, (SELECT id FROM expense_categories "
            "WHERE service_type_code = 'execution' AND code = :c), :ar, :en, :u, :e)"),
            {"t": tid, "n": line_no, "c": cat_code, "ar": ar, "en": en, "u": unit, "e": eligible})
    cid = conn.execute(sa.text(
        "INSERT INTO clients (file_number, kind, name) VALUES (:f, 'company', 'الشركة') RETURNING id"),
        {"f": COMPANY_FILE_NUMBER}).scalar_one()
    conn.execute(sa.text("INSERT INTO services (client_id, service_type_code, opened_on) "
                         "VALUES (:c, 'company', CURRENT_DATE)"), {"c": cid})


def downgrade() -> None:
    op.execute("DELETE FROM services WHERE service_type_code = 'company'")
    op.execute("DROP TRIGGER IF EXISTS trg_clients_identity ON clients")
    op.execute("DELETE FROM clients WHERE kind = 'company'")
    for t in ("estimate_template_lines", "estimate_templates", "expense_categories", "service_types",
              "app_settings", "data_version"):
        op.execute(f"DELETE FROM {t}")
    op.execute("DROP TRIGGER IF EXISTS trg_receipt_header_balanced ON receipt_headers")
    op.execute("DROP TRIGGER IF EXISTS trg_receipt_alloc_balanced ON receipt_allocations")
    op.execute("DROP TRIGGER IF EXISTS trg_estimate_line_guard ON estimate_lines")
    op.execute("DROP TRIGGER IF EXISTS trg_estimate_guard ON estimates")
    op.execute("DROP TRIGGER IF EXISTS trg_agreement_guard ON agreement_versions")
    for t in IMMUTABLE:
        op.execute(f"DROP TRIGGER IF EXISTS trg_{t}_append_only ON {t}")
    for fn in ("daftar_forbid_change", "daftar_client_identity", "daftar_agreement_guard", "daftar_estimate_guard",
               "daftar_estimate_line_guard", "daftar_receipt_balanced"):
        op.execute(f"DROP FUNCTION IF EXISTS {fn}()")
