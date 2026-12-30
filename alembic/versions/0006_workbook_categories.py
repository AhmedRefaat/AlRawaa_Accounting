"""Expense items used in the owner's workbook that the catalogue did not have yet.

* Excavation permit (تصريح حفر): excavation insurance fees, road occupancy fees, vehicle access permit, works start
  request, permit application, permit issuance fees, debris removal contract, QNB receipts, Armed Forces receipts.
* Company account: gratuities (إكراميات).
* New items are inserted before "Other" (which moves to the end). Existing rows are never changed otherwise, so
  databases created after ``app/catalog.py`` already listed these items are unaffected (ON CONFLICT DO NOTHING).
* Downgrade only deactivates the items: posted expenses may already reference them (FK).

Revision ID: 0006
Revises: 0005
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None

# service type -> [(code, Arabic, English, needs_review)]. Literal so this migration never changes with app code.
NEW_CATEGORIES = {
    "excavation_permit": (
        ("excavation_insurance_fees", "رسوم تأمين الحفر", "Excavation insurance fees", False),
        ("road_occupancy_fees", "رسوم إشغال طريق", "Road occupancy fees", False),
        ("vehicle_pass", "تصريح مرور السيارات", "Vehicle access permit", False),
        ("start_works_request", "طلب بدء تنفيذ", "Works start request", False),
        ("permit_application", "طلب ترخيص", "Permit application", False),
        ("permit_issue_fees", "رسوم إصدار رخصة", "Permit issuance fees", False),
        ("debris_contract", "عقد إزالة المخلفات", "Debris removal contract", False),
        ("qnb_receipts", "إيصالات QNB", "QNB receipts", True),
        ("army_receipts", "إيصالات الجيش", "Armed Forces receipts", True),
    ),
    "company": (
        ("gratuities", "إكراميات", "Gratuities", True),
    ),
}


def upgrade() -> None:
    conn = op.get_bind()
    for stype, cats in NEW_CATEGORIES.items():
        top = conn.execute(sa.text("SELECT coalesce(max(sort_order), 0) FROM expense_categories "
                                   "WHERE service_type_code = :s"), {"s": stype}).scalar_one()
        for offset, (code, ar, en, review) in enumerate(cats, start=1):
            conn.execute(sa.text(
                "INSERT INTO expense_categories (service_type_code, code, name_ar, name_en, sort_order, needs_review) "
                "VALUES (:s, :c, :ar, :en, :o, :r) ON CONFLICT (service_type_code, code) DO NOTHING"),
                {"s": stype, "c": code, "ar": ar, "en": en, "o": top + offset, "r": review})
        # keep "Other" last
        conn.execute(sa.text(
            "UPDATE expense_categories SET sort_order = (SELECT max(sort_order) + 1 FROM expense_categories "
            "WHERE service_type_code = :s) WHERE service_type_code = :s AND code = 'other' "
            "AND sort_order < (SELECT max(sort_order) FROM expense_categories WHERE service_type_code = :s)"),
            {"s": stype})


def downgrade() -> None:
    conn = op.get_bind()
    for stype, cats in NEW_CATEGORIES.items():
        conn.execute(sa.text("UPDATE expense_categories SET is_active = false "
                             "WHERE service_type_code = :s AND code = ANY(:codes)"),
                     {"s": stype, "codes": [c[0] for c in cats]})
