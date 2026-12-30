"""Company expenses: admin-only page, owner's category list and an append-only comment thread per expense.

* Company account categories (service type ``company``) become the owner's list, in this order:
  Rent, Fuel, Transportation, Supplies, Salaries, Electricity, Internet, Maintenance, Others. Existing codes are
  kept (``office_supplies`` → "Supplies", ``wages`` → "Salaries"), so every posted expense keeps its category;
  only labels / order change. New codes ``fuel`` and ``transportation`` are added. Admins can add more later.
* Company expenses are now ADMIN ONLY: every employee ``overhead`` grant row is removed (the module can no longer
  be granted — see :mod:`app.permissions`). Downgrade does not recreate those grants; the admin can re-grant.
* ``expense_comments``: comments on one company expense. Append-only (same ``daftar_forbid_change`` trigger as the
  ledger), so a comment can never be edited or removed; every add is also in the hash-chained audit log.

Revision ID: 0004
Revises: 0003
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import TIMESTAMP

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None

TSZ = TIMESTAMP(timezone=True)

# code, Arabic, English — order = sort order. Kept literal so this migration never changes with app code.
COMPANY_CATEGORIES = (
    ("rent", "إيجار", "Rent"),
    ("fuel", "وقود", "Fuel"),
    ("transportation", "مواصلات وانتقالات", "Transportation"),
    ("office_supplies", "مستلزمات", "Supplies"),
    ("wages", "مرتبات", "Salaries"),
    ("electricity", "كهرباء", "Electricity"),
    ("internet", "إنترنت", "Internet"),
    ("maintenance", "صيانة", "Maintenance"),
    ("other", "أخرى", "Others"),
)
OLD_LABELS = {"office_supplies": ("أدوات مكتبية", "Office supplies"), "wages": ("مرتبات", "Wages"),
              "other": ("أخرى", "Other")}
OLD_ORDER = ("rent", "wages", "electricity", "internet", "office_supplies", "maintenance", "other")


def upgrade() -> None:
    conn = op.get_bind()
    for order, (code, ar, en) in enumerate(COMPANY_CATEGORIES, start=1):
        conn.execute(sa.text(
            "INSERT INTO expense_categories (service_type_code, code, name_ar, name_en, sort_order) "
            "VALUES ('company', :c, :ar, :en, :o) "
            "ON CONFLICT (service_type_code, code) DO UPDATE "
            "SET name_ar = EXCLUDED.name_ar, name_en = EXCLUDED.name_en, sort_order = EXCLUDED.sort_order, "
            "is_active = true"), {"c": code, "ar": ar, "en": en, "o": order})

    op.execute("DELETE FROM employee_grants WHERE module = 'overhead'")

    op.create_table(
        "expense_comments",
        sa.Column("id", sa.BigInteger(), nullable=False),
        sa.Column("expense_id", sa.BigInteger(), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("author_id", sa.Integer(), nullable=False),
        sa.Column("created_at", TSZ, server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("length(btrim(body)) > 0", name=op.f("ck_expense_comments_body_not_blank")),
        sa.ForeignKeyConstraint(["expense_id"], ["expenses.id"], name=op.f("fk_expense_comments_expense_id_expenses")),
        sa.ForeignKeyConstraint(["author_id"], ["users.id"], name=op.f("fk_expense_comments_author_id_users")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_expense_comments")),
    )
    op.create_index("ix_expense_comments_expense", "expense_comments", ["expense_id", "id"])
    op.execute("CREATE TRIGGER trg_expense_comments_append_only BEFORE UPDATE OR DELETE OR TRUNCATE "
               "ON expense_comments FOR EACH STATEMENT EXECUTE FUNCTION daftar_forbid_change()")


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS trg_expense_comments_append_only ON expense_comments")
    op.drop_index("ix_expense_comments_expense", table_name="expense_comments")
    op.drop_table("expense_comments")
    conn = op.get_bind()
    for order, code in enumerate(OLD_ORDER, start=1):
        ar, en = OLD_LABELS.get(code, (None, None))
        conn.execute(sa.text(
            "UPDATE expense_categories SET sort_order = :o, name_ar = COALESCE(:ar, name_ar), "
            "name_en = COALESCE(:en, name_en) WHERE service_type_code = 'company' AND code = :c"),
            {"o": order, "ar": ar, "en": en, "c": code})
    # Categories may already be used by expenses (FK), so the added ones are only deactivated.
    conn.execute(sa.text("UPDATE expense_categories SET is_active = false "
                         "WHERE service_type_code = 'company' AND code IN ('fuel', 'transportation')"))
