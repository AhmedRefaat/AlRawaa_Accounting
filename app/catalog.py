"""
Service & expense catalogue seed (contract §2 and its appendix).

* Stable codes are stored in the database; Arabic labels are kept exactly as in the HTML trial's
  ``window.PREVIEW_CATALOG``; English labels are reviewed translations.
* Labels whose meaning/translation is uncertain are seeded with ``needs_review=True``. They stay usable
  for posting, are flagged in the admin catalogue screen and are never relabelled silently.
* ``company`` (خاص بالشركة) is only ever a service of the reserved company account, never a client service.

This module is imported by the seed migration and by tests; the running app reads the catalogue from the
database (``service_types`` / ``expense_categories``).
"""

from __future__ import annotations

COMPANY = "company"
EXECUTION = "execution"

# code, Arabic, English, fee basis
SERVICE_TYPES: list[tuple[str, str, str, str]] = [
    ("building_permits", "تراخيص البناء", "Building permits", "fixed"),
    ("excavation_permit", "تصريح حفر", "Excavation permit", "fixed"),
    ("design", "تصميم", "Design", "fixed"),
    (EXECUTION, "تنفيذ", "Execution", "supervision"),
    ("water_estimate", "مقايسة مياه", "Water connection estimate", "fixed"),
    ("roof_rooms", "غرف السطح", "Roof rooms", "fixed"),
    ("other_requests", "طلبات أخرى", "Other requests", "fixed"),
    (COMPANY, "خاص بالشركة", "Company only", "none"),
]

# service type -> [(code, Arabic, English, needs_review)]
CATEGORIES: dict[str, list[tuple[str, str, str, bool]]] = {
    "building_permits": [
        ("validity_statement", "طلب بيان صلاحية", "Validity statement request", False),
        ("permit_application", "طلب ترخيص", "Permit application", False),
        ("permit_issue_fees", "رسوم إصدار رخصة", "Permit issuance fees", False),
        ("drawings", "الرسومات", "Drawings", False),
        ("insurance_policy", "وثيقة التأمين", "Insurance policy", False),
        ("decennial_fees", "رسوم المجمعة العشرية", "Decennial insurance pool fees", False),
        ("debris_contract", "عقد إزالة المخلفات", "Debris removal contract", False),
        ("soil_report", "تقرير التربة", "Soil report", False),
        ("elevator_papers", "أوراق المصعد", "Elevator documents", False),
        ("copy_print", "تصوير وطباعة", "Copying & printing", False),
        ("gratuities", "إكراميات", "Gratuities", True),
        ("civil_defense", "حماية مدنية", "Civil defense", False),
        ("traffic_dept", "إدارة المرور", "Traffic department", False),
        ("permit_renewal", "تجديد رخصة", "Permit renewal", False),
        ("arch_struct_amendment", "تعديل معماري وإنشائي", "Architectural & structural amendment", False),
        ("qnb_receipts", "إيصالات QNB", "QNB receipts", True),
        ("other", "أخرى", "Other", False),
    ],
    "excavation_permit": [
        ("excavation_request", "طلب تصريح حفر", "Excavation permit request", False),
        ("excavation_fees", "رسوم تصريح حفر", "Excavation permit fees", False),
        ("gratuities", "إكراميات", "Gratuities", True),
        # Owner's workbook items (migration 0006 adds them to existing databases).
        ("excavation_insurance_fees", "رسوم تأمين الحفر", "Excavation insurance fees", False),
        ("road_occupancy_fees", "رسوم إشغال طريق", "Road occupancy fees", False),
        ("vehicle_pass", "تصريح مرور السيارات", "Vehicle access permit", False),
        ("start_works_request", "طلب بدء تنفيذ", "Works start request", False),
        ("permit_application", "طلب ترخيص", "Permit application", False),
        ("permit_issue_fees", "رسوم إصدار رخصة", "Permit issuance fees", False),
        ("debris_contract", "عقد إزالة المخلفات", "Debris removal contract", False),
        ("qnb_receipts", "إيصالات QNB", "QNB receipts", True),
        ("army_receipts", "إيصالات الجيش", "Armed Forces receipts", True),
        ("other", "أخرى", "Other", False),
    ],
    "design": [
        ("arch_drawings", "رسومات معمارية", "Architectural drawings", False),
        ("struct_drawings", "رسومات إنشائية", "Structural drawings", False),
        ("revisions", "تعديلات", "Revisions", False),
        ("copy_print", "تصوير وطباعة", "Copying & printing", False),
        ("other", "أخرى", "Other", False),
    ],
    EXECUTION: [
        ("surveying", "أعمال مساحية", "Surveying works", False),
        ("excavation", "حفر", "Excavation", False),
        ("plain_footings", "قواعد عادية", "Plain concrete footings", False),
        ("reinforced_concrete", "خرسانات مسلحة", "Reinforced concrete", False),
        ("steel", "حديد", "Reinforcing steel", False),
        ("labour", "مصنعيات", "Labour (workmanship)", False),
        ("arab_floor", "أرضية العرب", "Arab floor (term to confirm)", True),
        ("sundries", "نثريات", "Sundries", False),
        ("other", "أخرى", "Other", False),
    ],
    "water_estimate": [
        ("water_request", "طلب توصيل مياه", "Water connection request", False),
        ("gratuities", "إكراميات", "Gratuities", True),
        ("water_estimate_fees", "رسوم مقايسة المياه", "Water estimate fees", False),
        ("meter", "العداد", "Meter", False),
        ("other", "أخرى", "Other", False),
    ],
    "roof_rooms": [
        ("roof_approval_request", "طلب موافقة على غرف السطح", "Roof rooms approval request", False),
        ("contract_request", "طلب إصدار عقد", "Contract issuance request", False),
        ("contract_fees", "رسوم العقد", "Contract fees", False),
        ("roof_fees", "رسوم غرف السطح", "Roof rooms fees", False),
        ("decennial_fees", "رسوم المجمعة العشرية", "Decennial insurance pool fees", False),
        ("gratuities", "إكراميات", "Gratuities", True),
        ("roof_permit_request", "طلب ترخيص غرف السطح", "Roof rooms permit request", False),
        ("roof_permit_issue_fees", "رسوم إصدار رخصة غرف السطح", "Roof rooms permit issuance fees", False),
        ("other", "أخرى", "Other", False),
    ],
    "other_requests": [
        ("other_requests", "طلبات أخرى", "Other requests", False),
        ("copy_print", "تصوير وطباعة", "Copying & printing", False),
        ("qnb_receipts", "إيصالات QNB", "QNB receipts", True),
        ("other", "أخرى", "Other", False),
    ],
    # RA-system §6 + owner's list (migration 0004 applies the same labels/order to existing databases).
    COMPANY: [
        ("rent", "إيجار", "Rent", False),
        ("fuel", "وقود", "Fuel", False),
        ("transportation", "مواصلات وانتقالات", "Transportation", False),
        ("office_supplies", "مستلزمات", "Supplies", False),
        ("wages", "مرتبات", "Salaries", False),
        ("electricity", "كهرباء", "Electricity", False),
        ("internet", "إنترنت", "Internet", False),
        ("maintenance", "صيانة", "Maintenance", False),
        ("gratuities", "إكراميات", "Gratuities", True),           # owner's workbook (migration 0006)
        ("other", "أخرى", "Others", False),
    ],
}

# Versioned execution estimate template (seeded from the execution categories; units are suggestions).
# line_no, category code, Arabic, English, unit, supervision eligible
EXECUTION_TEMPLATE_V1: list[tuple[int, str, str, str, str, bool]] = [
    (1, "surveying", "أعمال مساحية", "Surveying works", "", True),
    (2, "excavation", "حفر", "Excavation", "م³", True),
    (3, "plain_footings", "قواعد عادية", "Plain concrete footings", "م³", True),
    (4, "reinforced_concrete", "خرسانات مسلحة", "Reinforced concrete", "م³", True),
    (5, "steel", "حديد", "Reinforcing steel", "طن", True),
    (6, "labour", "مصنعيات", "Labour (workmanship)", "", True),
    (7, "arab_floor", "أرضية العرب", "Arab floor (term to confirm)", "م²", True),
    (8, "sundries", "نثريات", "Sundries", "", False),
]
