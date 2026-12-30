r"""
Private migration tool for the owner's workbook (``حسابات الشركة - خاص بالإدارة.xlsx``).

The workbook is confidential: it is NOT in this repository, must never be committed (``*.xlsx`` is
git-ignored) and is never published to clients. Run this tool on a trusted machine against STAGING first.

Workflow (contract §6)
----------------------
1. ``--inventory`` — list every sheet (visible / hidden / veryHidden), its detected header row and the number
   of non-blank rows. Use it to CONFIRM the column mapping below before anything else. No database needed.
2. ``--dry-run`` — parse the mapped sheets into *staged rows*: one ``import_rows`` record per workbook row with
   a content fingerprint and a status (``ok`` / ``rejected`` / ``duplicate`` / ``skipped``), stored under a new
   ``import_batches`` record. Writes a discrepancy CSV (unknown categories/services/methods, unbalanced split
   receipts, totals that disagree with the sheet's own total row, duplicates, skipped report sheets …) and a
   reconciliation CSV of workbook control totals per client/service. Nothing is posted to the ledger.
3. ``--apply BATCH_ID --approved-by USERNAME`` — after the owner reviewed the reports: re-reads the SAME file
   (SHA-256 must match), re-stages it and requires the identical result, then posts every ``ok`` row in ONE
   transaction (all-or-nothing) with an audit event per created record. Idempotent: an applied batch is a
   no-op, and an applied fingerprint can never be applied again (unique index), so re-importing the same rows
   in a later batch shows them as ``duplicate``. Refused when ``APP_ENV=production`` unless
   ``--allow-production`` is given deliberately.

Privacy: ``import_rows`` stores fingerprints, statuses and message *codes* only — never names, phones, notes or
amounts from the workbook. CSV reports DO contain file numbers and amounts: write them to the git-ignored
``data/`` folder on an encrypted disk and delete them after sign-off.

Rules that are deliberately NOT guessed
---------------------------------------
* Column headers, purpose / method / funding / basis labels come from the CONFIG section below. Any value
  not listed there rejects the row with a discrepancy; extend the config after the owner confirms.
* Services are never created implicitly by a receipt or expense; categories must match the seeded catalogue
  (or an approved alias); file ``1000`` rows are only treated as company overhead per ``COMPANY_FILE_NUMBERS``.
* Agreements are imported as **draft** versions — the admin approves them in the app.
* Report sheets (``حساب العميل``, ``حساب التنفيذ``, ``ملخص المصاريف``) are comparison reports, never transactions.
  Estimate, template, settlement and pricing sheets are inventoried and listed for manual entry (v1 does
  not auto-import them: obligations/payment links require unique traceability to daily entries).
* No balancing or opening entries are ever generated.

Usage::

    .\\.venv\\Scripts\\python -m scripts.import_workbook PATH.xlsx --inventory [--out data\\inventory.txt]
    .\\.venv\\Scripts\\python -m scripts.import_workbook PATH.xlsx --dry-run [--actor USERNAME] [--report-dir data\\import]
    .\\.venv\\Scripts\\python -m scripts.import_workbook PATH.xlsx --apply 7 --approved-by fatma [--allow-production]
    # optional: --mapping mapping.json  (overrides SHEETS / label maps; same structure as the CONFIG below)
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
import sys
import unicodedata
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

# =====================================================================================================  CONFIG
# Column mapping per sheet. Header spellings include the owner's real workbook (confirmed with ``--inventory``
# on 2026-12-30) plus earlier expected spellings; adjust here or pass ``--mapping`` if the workbook changes.
# Each field lists accepted header spellings (matched after whitespace/tatweel normalization, case-insensitive).
# ``kind`` decides the handling: clients | services | agreements | receipts | expenses (imported),
# ``manual`` (inventoried, listed for manual entry), ``report`` (comparison report — never imported), ``skip``.
SHEETS: dict[str, dict[str, Any]] = {
    "العملاء": {"kind": "clients", "required": ["file_number", "name"], "columns": {
        "file_number": ["رقم الملف", "كود العميل", "الكود", "رقم العميل"],
        "name": ["اسم العميل", "الاسم", "العميل"],
        "mobile": ["الموبايل", "رقم الموبايل", "التليفون", "رقم التليفون"],
        "plot_number": ["رقم القطعة", "القطعة"],
        "location": ["الموقع", "العنوان", "المنطقة"],
        # One combined cell ("قطعة ٢٧٤ - المجاورة الأولى - الحي العاشر"): the full text is kept as the location
        # and the number after "قطعة" becomes the plot number (searchable). Nothing else is rewritten.
        "plot_location": ["القطعة / الموقع", "القطعة/الموقع"],
    }},
    # One row per agreed service. When the row also carries agreement terms (fixed fee or supervision rate) an
    # agreement row is staged from it too ("emit_agreements"); a later sheet with the same terms only confirms it.
    "خدمات العملاء": {"kind": "services", "required": ["file_number", "service"], "emit_agreements": True,
                       "columns": {
        "file_number": ["رقم الملف", "كود العميل", "الكود"],
        "service": ["الخدمة", "نوع الخدمة", "نوع الشغل"],
        "opened_on": ["تاريخ البدء", "تاريخ الخدمة", "التاريخ", "تاريخ اتفاق الشغل"],
        "agreed_fee": ["الأتعاب المتفق عليها", "قيمة الاتفاق", "الأتعاب"],
        "agreement_date": ["تاريخ اتفاق الشغل"],
        "fixed_fee": ["الاتفاق الثابت"],
        "rate_percent": ["نسبة الإشراف"],
        "prior_basis": ["أساس نسبة سابق"],
    }},
    # Hidden sheet. When both sheets give terms for the same file/service and they differ, the agreement is
    # rejected and reported (precedence must be confirmed by the owner, never chosen by the tool).
    "اتفاقات الشغل": {"kind": "agreements", "required": ["file_number", "service", "agreement_date"], "columns": {
        "file_number": ["رقم الملف", "كود العميل", "الكود"],
        "service": ["الخدمة", "نوع الخدمة", "نوع الشغل"],
        "agreement_date": ["تاريخ الاتفاق", "التاريخ", "تاريخ اتفاق الشغل"],
        "fixed_fee": ["الأتعاب المتفق عليها", "قيمة الاتفاق", "الأتعاب", "الاتفاق الثابت"],
        "rate_percent": ["نسبة الإشراف", "النسبة", "نسبة الإشراف %"],
        "basis": ["أساس الإشراف", "أساس النسبة"],
        "prior_basis": ["أساس نسبة سابق"],
    }},
    "دفعات العملاء": {"kind": "receipts", "required": ["file_number", "service", "date", "amount", "method",
                                                       "purpose"], "total_field": "amount", "columns": {
        "file_number": ["رقم الملف", "كود العميل", "الكود"],
        "service": ["الخدمة", "نوع الخدمة", "نوع الشغل"],
        "date": ["التاريخ", "تاريخ الدفع", "تاريخ الاستلام"],
        "amount": ["المبلغ", "القيمة", "المبلغ المستلم"],
        "method": ["طريقة الدفع", "الطريقة", "طريقة الاستلام"],
        "purpose": ["الغرض", "البند", "نوع الدفعة", "الدفعة تخص"],
        "stage": ["مرحلة التنفيذ"],                     # kept in the notes (no ledger meaning of its own)
        # The workbook's own row key ("1026-4"): two identical payments on one day stay two payments.
        "source_key": ["مفتاح التفاصيل"],
        "receipt_no": ["رقم الإيصال", "رقم الايصال"],
        "receipt_total": ["إجمالي الإيصال", "اجمالي الايصال"],
        "reference": ["المرجع", "رقم التحويل"],
        "notes": ["ملاحظات"],
    }},
    "المصاريف اليومية": {"kind": "expenses", "required": ["file_number", "service", "category", "date", "amount",
                                                          "method"], "total_field": "amount", "columns": {
        "file_number": ["رقم الملف", "كود العميل", "الكود"],
        "service": ["الخدمة", "نوع الخدمة", "نوع الشغل"],
        "category": ["البند", "بند المصروف", "نوع المصروف"],
        "date": ["التاريخ", "تاريخ الصرف"],
        "amount": ["المبلغ", "القيمة"],
        "funding": ["على حساب", "التحميل", "يتحمله", "المصروف على"],
        "method": ["طريقة الدفع", "الطريقة"],
        "payee": ["المستفيد", "اسم المستفيد", "المستلم"],
        "eligible": ["يدخل في الإشراف", "خاضع للنسبة"],
        "notes": ["ملاحظات", "البيان"],
        # Kept in the expense notes, unchanged (the app records the posting user separately).
        "details": ["تفاصيل المصروف والقطعة", "تفاصيل المصروف"],
        "employee": ["اسم الموظف"],
        "source_key": ["مفتاح التفاصيل"],
    }},
    "مقايسات التنفيذ": {"kind": "manual"},
    "قوالب المقايسات": {"kind": "manual"},
    "تصفية التنفيذ": {"kind": "manual"},
    "تسعير الشغل": {"kind": "manual"},
    "حساب العميل": {"kind": "report"},
    "حساب التنفيذ": {"kind": "report"},
    "ملخص المصاريف": {"kind": "report"},
    "Sheet1": {"kind": "skip"},
}

# Label → code maps (normalized keys). Unknown labels reject the row — confirm new labels with the owner.
METHOD_LABELS = {"نقدي": "cash", "نقدا": "cash", "كاش": "cash", "cash": "cash",
                 "تحويل بنكي": "bank_transfer", "تحويل": "bank_transfer", "bank transfer": "bank_transfer",
                 "بطاقة": "card", "فيزا": "card", "بطاقة بنكية": "card", "card": "card",
                 "محفظة": "ewallet", "محفظة إلكترونية": "ewallet", "فودافون كاش": "ewallet", "ewallet": "ewallet",
                 # InstaPay is an instant bank-to-bank transfer (assumption documented in Docs/ASSUMPTIONS.md).
                 "إنستاباي": "bank_transfer", "انستاباي": "bank_transfer", "instapay": "bank_transfer"}
PURPOSE_LABELS = {"أتعاب": "fees", "اتعاب": "fees", "أتعابنا": "fees", "اتعابنا": "fees", "fees": "fees",
                  "مصاريف": "pass_through", "مصاريف العميل": "pass_through", "pass_through": "pass_through",
                  "تنفيذ": "execution", "دفعة تنفيذ": "execution", "execution": "execution"}
FUNDING_LABELS = {"العميل": "client", "على العميل": "client", "client": "client",
                  "الأتعاب": "fees", "الاتعاب": "fees", "من الأتعاب": "fees", "من أتعابنا": "fees",
                  "من اتعابنا": "fees", "fees": "fees",
                  # General company expense: rows WITHOUT a file number go to the reserved company account.
                  "مصروف عام": "company", "مصروفات عامة": "company", "company": "company"}
BASIS_LABELS = {"المدفوع": "paid", "paid": "paid", "المعتمد": "approved", "approved": "approved"}
YES_LABELS = {"نعم", "yes", "y", "1", "true", "✓"}
NO_LABELS = {"لا", "no", "n", "0", "false", ""}
# Owner-approved aliases: {"service_type_code": {"workbook label": "category code"}} / {"label": "service code"}
_OTHER_ALIAS = {"مصروفات أخرى": "other", "مصاريف أخرى": "other"}
CATEGORY_ALIASES: dict[str, dict[str, str]] = {
    "building_permits": dict(_OTHER_ALIAS), "excavation_permit": dict(_OTHER_ALIAS), "design": dict(_OTHER_ALIAS),
    "execution": dict(_OTHER_ALIAS), "water_estimate": dict(_OTHER_ALIAS), "other_requests": dict(_OTHER_ALIAS),
    "roof_rooms": {**_OTHER_ALIAS, "طلب الموافقة على غرف السطح": "roof_approval_request"},
    "company": {**_OTHER_ALIAS, "أدوات مكتبية": "office_supplies", "مواصلات": "transportation"},
}
SERVICE_ALIASES: dict[str, str] = {"مقايسة المياه": "water_estimate", "غرف سطح": "roof_rooms",
                                   "ترخيص بناء": "building_permits", "تراخيص بناء": "building_permits"}
# Workbook placeholder meaning "service not chosen yet": reported so the owner assigns it, never guessed.
UNASSIGNED_SERVICE_LABELS = {"محتاج تحديد"}
# Control totals written ABOVE the header row ("إجمالي المدفوع  907,728.33"): compared with the sum of the rows.
CONTROL_TOTAL_LABELS = {"إجمالي المدفوع", "إجمالي المستلم", "اجمالي المدفوع", "اجمالي المستلم"}
COMPANY_FILE_NUMBERS = {1000}          # rows under these files are company overhead (approved mapping)
TOTAL_ROW_LABELS = {"الإجمالي", "الاجمالي", "إجمالي", "اجمالي", "المجموع", "total"}
DATE_FORMATS = ("%d/%m/%Y", "%d-%m-%Y", "%Y-%m-%d", "%d/%m/%y")   # Egyptian day-first; never month-first
HEADER_SCAN_ROWS = 15
IMPORT_ORDER = ("clients", "services", "agreements", "receipts", "expenses")
# ===================================================================================================  /CONFIG


class ImportError_(RuntimeError):
    """Refusal with a safe, printable message (no workbook content)."""


@dataclass
class Staged:
    sheet: str
    row_number: int
    kind: str
    data: dict = field(default_factory=dict)
    fingerprint: str = ""
    status: str = "ok"
    message: str = ""
    target_table: str | None = None
    group: str | None = None


@dataclass
class Discrepancy:
    severity: str          # error | warning | info
    code: str
    sheet: str
    row_number: int
    file_number: Any = ""
    service: str = ""
    detail: str = ""


@dataclass
class StageResult:
    sha256: str
    rows: list[Staged]
    discrepancies: list[Discrepancy]
    aggregates: dict[tuple[int, str], dict[str, int]]


# ===================================================================================================  helpers
def _norm(value: Any) -> str:
    text = unicodedata.normalize("NFKC", "" if value is None else str(value))
    text = text.replace("\u0640", "")                         # tatweel
    return re.sub(r"\s+", " ", text).strip().lower()


def _clean(value: Any) -> str:
    return "" if value is None else re.sub(r"\s+", " ", str(value)).strip()


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _fingerprint(kind: str, data: dict) -> str:
    payload = json.dumps({"kind": kind, **data}, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _int(value: Any) -> int | None:
    from app.money import normalize_digits

    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if value.is_integer() else None
    text = normalize_digits(_clean(value))
    return int(text) if text.isdigit() else None


def _amount(value: Any) -> int:
    """Workbook cell → piastres. Floats go through their shortest repr; >2 decimals is rejected."""
    from app.money import parse_amount

    if isinstance(value, float):
        value = Decimal(repr(value))
        rounded = value.quantize(Decimal("0.01"))
        if value != rounded and abs(value - rounded) < Decimal("0.000001"):
            value = rounded                                   # binary floating-point artefact, not a real 3rd decimal
    elif not isinstance(value, (int, Decimal)) or isinstance(value, bool):
        value = _clean(value)
    return parse_amount(value)


def _date(value: Any) -> date | None:
    from app.money import normalize_digits

    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = normalize_digits(_clean(value))
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def _label(value: Any, mapping: dict[str, str]) -> str | None:
    return {_norm(k): v for k, v in mapping.items()}.get(_norm(value))


def apply_mapping_file(path: str | Path) -> None:
    """Override CONFIG from a JSON file (keys: SHEETS, METHOD_LABELS, …) — keeps owner changes out of code."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    g = globals()
    for key, value in data.items():
        if key not in ("SHEETS", "METHOD_LABELS", "PURPOSE_LABELS", "FUNDING_LABELS", "BASIS_LABELS",
                       "CATEGORY_ALIASES", "SERVICE_ALIASES", "COMPANY_FILE_NUMBERS", "DATE_FORMATS"):
            raise ImportError_(f"unknown mapping key {key}")
        g[key] = set(value) if key == "COMPANY_FILE_NUMBERS" else (tuple(value) if key == "DATE_FORMATS" else value)


# ===================================================================================================  reading
def _open(path: Path):
    from openpyxl import load_workbook

    return load_workbook(path, read_only=True, data_only=True)


def _detect_header(rows: list[tuple], columns: dict[str, list[str]]) -> tuple[int, dict[str, int], list[str]]:
    """Find the header row → (row index, field → column index, problems). Never picks between two matches."""
    wanted = {f: {_norm(h) for h in heads} for f, heads in columns.items()}
    best: tuple[int, dict[str, int], list[str]] = (-1, {}, [])
    for idx, row in enumerate(rows[:HEADER_SCAN_ROWS]):
        found: dict[str, list[int]] = {}
        for col, cell in enumerate(row):
            n = _norm(cell)
            if not n:
                continue
            for f, heads in wanted.items():
                if n in heads:
                    found.setdefault(f, []).append(col)
        if len(found) > len(best[1]):
            problems = [f"ambiguous_column:{f}" for f, cols in found.items() if len(cols) > 1]
            best = (idx, {f: cols[0] for f, cols in found.items()}, problems)
    return best


def inventory(path: str | Path) -> list[dict]:
    """Sheets with visibility, header guess and non-blank row counts (no DB access, no cell values stored)."""
    path = Path(path)
    wb = _open(path)
    out = []
    try:
        for ws in wb.worksheets:
            rows = [tuple(r) for r in ws.iter_rows(values_only=True)]
            non_blank = [r for r in rows if any(_clean(c) for c in r)]
            header = next((r for r in non_blank), ())
            conf = SHEETS.get(ws.title, {})
            hdr_idx, matched, problems = _detect_header(rows, conf.get("columns", {})) if conf.get("columns") \
                else (-1, {}, [])
            out.append({
                "sheet": ws.title, "state": getattr(ws, "sheet_state", "visible"),
                "kind": conf.get("kind", "unmapped"),
                "non_blank_rows": len(non_blank),
                "first_row_headers": [_clean(c) for c in header if _clean(c)],
                "mapped_header_row": hdr_idx + 1 if hdr_idx >= 0 else None,
                "mapped_fields": sorted(matched),
                "missing_required": sorted(set(conf.get("required", [])) - set(matched)),
                "problems": problems,
            })
    finally:
        wb.close()
    return out


# ===================================================================================================  staging
class _Ref:
    """Reference data from the target DB (catalogue, existing clients/services, applied fingerprints)."""

    def __init__(self, conn):
        from sqlalchemy import select

        from app import models as m

        self.service_types = {r.code: r for r in conn.execute(select(m.service_types))}
        self.service_label: dict[str, str] = {}
        for r in self.service_types.values():
            for lbl in (r.code, r.name_ar, r.name_en):
                self.service_label[_norm(lbl)] = r.code
        for lbl, code in SERVICE_ALIASES.items():
            self.service_label[_norm(lbl)] = code
        self.categories: dict[str, dict[str, int]] = {}
        for r in conn.execute(select(m.expense_categories)):
            d = self.categories.setdefault(r.service_type_code, {})
            for lbl in (r.code, r.name_ar, r.name_en):
                d[_norm(lbl)] = r.id
        for stype, aliases in CATEGORY_ALIASES.items():
            for lbl, code in aliases.items():
                cid = self.categories.get(stype, {}).get(_norm(code))
                if cid:
                    self.categories[stype][_norm(lbl)] = cid
        self.clients = {r.file_number: dict(r._mapping) for r in conn.execute(
            select(m.clients.c.id, m.clients.c.file_number, m.clients.c.name, m.clients.c.kind))}
        self.services = {(r.client_id, r.service_type_code): r.id for r in conn.execute(
            select(m.services.c.id, m.services.c.client_id, m.services.c.service_type_code)
            .where(m.services.c.status != "archived"))}
        self.applied = {r.fingerprint for r in conn.execute(
            select(m.import_rows.c.fingerprint).where(m.import_rows.c.status == "applied"))}

    def service_code(self, label: Any) -> str | None:
        return self.service_label.get(_norm(label))

    def db_service(self, file_number: int, code: str) -> int | None:
        client = self.clients.get(file_number)
        return self.services.get((client["id"], code)) if client else None


def _read_sheet(ws, conf: dict, out: list[Staged], disc: list[Discrepancy]) -> None:
    """Parse one mapped sheet into raw staged rows (field values only; validation happens later)."""
    rows = [tuple(r) for r in ws.iter_rows(values_only=True)]
    hdr, cols, problems = _detect_header(rows, conf["columns"])
    missing = sorted(set(conf.get("required", [])) - set(cols))
    for p in problems:
        disc.append(Discrepancy("error", p.split(":")[0], ws.title, hdr + 1, detail=p.split(":")[1]))
    if hdr < 0 or missing or problems:
        if missing:
            disc.append(Discrepancy("error", "missing_column", ws.title, hdr + 1, detail=",".join(missing)))
        out.append(Staged(ws.title, 0, conf["kind"], status="skipped", message="sheet_unmapped"))
        return
    total_field = conf.get("total_field")
    sheet_total: int | None = None
    sheet_sum = 0
    if total_field:
        sheet_total = _control_total(rows[:hdr], ws.title, disc)
    for offset, row in enumerate(rows[hdr + 1:], start=hdr + 2):
        values = {f: (row[c] if c < len(row) else None) for f, c in cols.items()}
        if not any(_clean(v) for v in values.values()):
            continue                                                   # formatted blank row
        if _is_placeholder(conf["kind"], values):
            # Pre-numbered row with only formula/look-up cells filled (no name / no date and amount): not data.
            out.append(Staged(ws.title, offset, conf["kind"], status="skipped", message="empty_placeholder"))
            continue
        first = next((_norm(c) for c in row if _clean(c)), "")
        if first in {_norm(x) for x in TOTAL_ROW_LABELS}:
            if total_field:
                try:
                    sheet_total = _amount(values.get(total_field))
                except Exception:  # noqa: BLE001
                    disc.append(Discrepancy("warning", "total_row_unreadable", ws.title, offset))
            continue
        st = Staged(ws.title, offset, conf["kind"], data=values)
        out.append(st)
        if conf.get("emit_agreements") and (_clean(values.get("fixed_fee")) or _clean(values.get("rate_percent"))):
            out.append(Staged(ws.title, offset, "agreements", data=dict(values)))
        if total_field:
            try:
                sheet_sum += _amount(values.get(total_field))
            except Exception:  # noqa: BLE001
                pass
    if sheet_total is not None and sheet_total != sheet_sum:
        disc.append(Discrepancy("error", "sheet_total_mismatch", ws.title, 0,
                                detail=f"sheet_total={sheet_total / 100:.2f} rows_sum={sheet_sum / 100:.2f}"))


def _control_total(above_header: list[tuple], sheet: str, disc: list[Discrepancy]) -> int | None:
    """Value next to a ``CONTROL_TOTAL_LABELS`` cell above the header (``None`` when the sheet has none)."""
    labels = {_norm(x) for x in CONTROL_TOTAL_LABELS}
    for r_idx, row in enumerate(above_header, start=1):
        for c_idx, cell in enumerate(row):
            if _norm(cell) in labels:
                value = next((v for v in row[c_idx + 1:] if _clean(v)), None)
                try:
                    return _amount(value)
                except Exception:  # noqa: BLE001
                    disc.append(Discrepancy("warning", "total_row_unreadable", sheet, r_idx))
                    return None
    return None


def _is_placeholder(kind: str, values: dict) -> bool:
    if kind == "clients":
        return not _clean(values.get("name"))
    if kind == "services":
        return not _clean(values.get("service"))
    if kind in ("receipts", "expenses"):
        return not _clean(values.get("date")) and not _clean(values.get("amount"))
    if kind == "agreements":
        return not _clean(values.get("fixed_fee")) and not _clean(values.get("rate_percent"))
    return False


def _join_notes(*parts: tuple[str, Any]) -> str:
    """Join non-empty note parts; ``(label, value)`` pairs keep a label so nothing is ambiguous later."""
    out = []
    for label, value in parts:
        text = _clean(value)
        if text:
            out.append(f"{label}: {text}" if label else text)
    return " | ".join(out)


_PLOT_RE = re.compile(r"^\s*قطعة\s*(?:رقم\s*)?([0-9\u0660-\u0669\u06F0-\u06F9]+)")


def _reject(st: Staged, disc: list[Discrepancy], code: str, severity: str = "error", detail: str = "") -> None:
    st.status, st.message = "rejected", code
    disc.append(Discrepancy(severity, code, st.sheet, st.row_number, st.data.get("file_number", ""),
                            str(st.data.get("service", "")), detail))


def _validate(rows: list[Staged], ref: _Ref, disc: list[Discrepancy]) -> None:
    """Normalize each row, check it against the catalogue / DB / batch, fingerprint and mark duplicates."""
    batch_clients: set[int] = set()
    batch_services: set[tuple[int, str]] = set()
    seen: dict[str, Staged] = {}
    seen_keys: dict[tuple, Staged] = {}
    seen_content: dict[str, Staged] = {}
    service_fee: dict[tuple[int, str], int] = {}

    def warn(st: Staged, code: str, detail: str = "") -> None:
        disc.append(Discrepancy("warning", code, st.sheet, st.row_number, st.data.get("file_number", ""),
                                str(st.data.get("service", "")), detail))

    def service_known(fn: int, code: str) -> bool:
        return (fn, code) in batch_services or ref.db_service(fn, code) is not None

    for kind in IMPORT_ORDER:
        for st in (r for r in rows if r.kind == kind and r.status == "ok"):
            raw = st.data
            fn = _int(raw.get("file_number"))
            if fn is None and kind == "expenses" and not _clean(raw.get("file_number")) and \
                    _label(raw.get("funding"), FUNDING_LABELS) == "company":
                fn = min(COMPANY_FILE_NUMBERS)                 # general expense without a file → company account
            if fn is None or fn <= 0:
                _reject(st, disc, "bad_file_number")
                continue
            data: dict[str, Any] = {"file_number": fn}
            if kind == "clients":
                name = _clean(raw.get("name"))
                if not name or len(name) > 160:
                    _reject(st, disc, "bad_name")
                    continue
                if fn in COMPANY_FILE_NUMBERS:
                    st.status, st.message = "skipped", "company_reserved"
                    continue
                mobile = raw.get("mobile")
                if isinstance(mobile, (int, float)):
                    warn(st, "mobile_numeric_cell", "leading zero may be lost; verify")
                plot, location = _clean(raw.get("plot_number")), _clean(raw.get("location"))
                combined = _clean(raw.get("plot_location"))
                if combined:
                    from app.money import normalize_digits

                    location = location or combined
                    match = _PLOT_RE.match(combined)
                    if not plot and match:
                        plot = normalize_digits(match.group(1))
                data.update(name=name, mobile=_clean(mobile if not isinstance(mobile, float) else int(mobile))[:40],
                            plot_number=plot[:60], location=location[:200])
                st.target_table = "clients"
                existing = ref.clients.get(fn)
                if existing:
                    if existing["kind"] != "client" or _norm(existing["name"]) != _norm(name):
                        _reject(st, disc, "file_exists_different")
                        continue
                    st.message = "exists_linked"
                    warn(st, "client_exists_not_updated")
                batch_clients.add(fn)
            else:
                code = ref.service_code(raw.get("service"))
                if fn in COMPANY_FILE_NUMBERS and kind == "expenses":
                    code = "company"
                if code is None:
                    unassigned = _norm(raw.get("service")) in {_norm(x) for x in UNASSIGNED_SERVICE_LABELS}
                    _reject(st, disc, "service_not_chosen" if unassigned else "unknown_service")
                    continue
                data["service"] = code
                if code == "company" and (kind != "expenses" or fn not in COMPANY_FILE_NUMBERS):
                    _reject(st, disc, "company_service_misuse")
                    continue
                if kind != "services" and fn not in batch_clients and fn not in ref.clients:
                    _reject(st, disc, "unknown_client")
                    continue
                if kind == "services":
                    if fn not in batch_clients and not (fn in ref.clients and ref.clients[fn]["kind"] == "client"):
                        _reject(st, disc, "unknown_client")
                        continue
                    opened = _date(raw.get("opened_on")) if _clean(raw.get("opened_on")) else None
                    if _clean(raw.get("opened_on")) and opened is None:
                        _reject(st, disc, "bad_date")
                        continue
                    data["opened_on"] = opened
                    if _clean(raw.get("agreed_fee")):
                        try:
                            service_fee[(fn, code)] = _amount(raw.get("agreed_fee"))
                        except Exception as exc:  # noqa: BLE001
                            warn(st, "agreed_fee_unreadable", getattr(exc, "code", ""))
                    st.target_table = "services"
                    if ref.db_service(fn, code) is not None:
                        st.message = "exists_linked"
                    batch_services.add((fn, code))
                elif kind == "agreements":
                    if not _clean(raw.get("fixed_fee")) and not _clean(raw.get("rate_percent")):
                        st.status, st.message = "skipped", "no_agreement_terms"     # empty template row
                        continue
                    if not service_known(fn, code):
                        _reject(st, disc, "service_not_registered")
                        continue
                    ad = _date(raw.get("agreement_date"))
                    if ad is None:
                        _reject(st, disc, "bad_date")
                        continue
                    has_fee, has_rate = bool(_clean(raw.get("fixed_fee"))), bool(_clean(raw.get("rate_percent")))
                    if not has_fee and not has_rate:
                        st.status, st.message = "skipped", "no_agreement_terms"     # empty template row
                        continue
                    if has_fee and has_rate:
                        _reject(st, disc, "agreement_terms_ambiguous")
                        continue
                    if _clean(raw.get("prior_basis")):
                        warn(st, "prior_basis_manual", "previous supervision basis: enter it in the app")
                    data["agreement_date"] = ad
                    try:
                        if has_fee:
                            data.update(fee_kind="fixed", fixed_fee_pt=_amount(raw.get("fixed_fee")))
                        else:
                            from app.money import parse_rate_bp

                            rate = raw.get("rate_percent")
                            if isinstance(rate, float):
                                # Excel percent cells hold fractions (0.07 = 7 %); plain numbers are percents.
                                rate = Decimal(repr(rate))
                                rate = (rate * 100 if rate < 1 else rate).normalize()
                            data.update(fee_kind="supervision", rate_bp=parse_rate_bp(rate))
                    except Exception as exc:  # noqa: BLE001
                        _reject(st, disc, getattr(exc, "code", "bad_amount"))
                        continue
                    if data["fee_kind"] == "supervision":
                        basis = _label(raw.get("basis"), BASIS_LABELS) if _clean(raw.get("basis")) else None
                        if _clean(raw.get("basis")) and basis is None:
                            _reject(st, disc, "unknown_basis")
                            continue
                        if basis is None:
                            basis = "paid"
                            warn(st, "basis_defaulted_paid", "per-agreement default; confirm")
                        data["supervision_basis"] = basis
                    st.target_table = "agreement_versions"
                else:                                                          # receipts / expenses
                    if not service_known(fn, code):
                        _reject(st, disc, "service_not_registered")
                        continue
                    d = _date(raw.get("date"))
                    if d is None:
                        _reject(st, disc, "bad_date")
                        continue
                    try:
                        amt = _amount(raw.get("amount"))
                    except Exception as exc:  # noqa: BLE001
                        _reject(st, disc, getattr(exc, "code", "bad_amount"))
                        continue
                    method = _label(raw.get("method"), METHOD_LABELS)
                    if method is None:
                        _reject(st, disc, "unknown_method")
                        continue
                    data.update(date=d, amount_pt=amt, method=method)
                    if kind == "receipts":
                        if fn in COMPANY_FILE_NUMBERS:
                            _reject(st, disc, "receipt_to_company")
                            continue
                        purpose = _label(raw.get("purpose"), PURPOSE_LABELS)
                        if purpose is None:
                            _reject(st, disc, "unknown_purpose")
                            continue
                        data.update(purpose=purpose, receipt_no=_clean(raw.get("receipt_no"))[:60],
                                    reference=_clean(raw.get("reference"))[:120],
                                    notes=_join_notes(("", raw.get("notes")), ("مرحلة التنفيذ", raw.get("stage"))))
                        if _clean(raw.get("receipt_total")):
                            try:
                                data["receipt_total_pt"] = _amount(raw.get("receipt_total"))
                            except Exception:  # noqa: BLE001
                                _reject(st, disc, "bad_receipt_total")
                                continue
                        st.target_table = "receipt_allocations"
                        st.group = f"{fn}:{data['receipt_no']}" if data["receipt_no"] else None
                    else:
                        cat = ref.categories.get(code, {}).get(_norm(raw.get("category")))
                        if cat is None:
                            _reject(st, disc, "unknown_category", detail=f"service={code}")
                            continue
                        if code == "company":
                            funding = "company"
                            warn(st, "overhead_row_review", "historic overhead: confirm period attribution")
                        else:
                            funding = _label(raw.get("funding"), FUNDING_LABELS)
                            if funding is None:
                                _reject(st, disc, "unknown_funding")
                                continue
                            if funding == "company":
                                _reject(st, disc, "company_funding_on_client_file")
                                continue
                        el_raw = _norm(raw.get("eligible"))
                        if el_raw in YES_LABELS:
                            eligible = True
                        elif el_raw in NO_LABELS:
                            eligible = False
                        else:
                            _reject(st, disc, "unknown_eligibility")
                            continue
                        if eligible and not (code == "execution" and funding == "client"):
                            _reject(st, disc, "eligibility_not_allowed")
                            continue
                        if code == "execution" and funding == "client" and not _clean(raw.get("eligible")):
                            warn(st, "eligibility_unspecified", "imported as not eligible; review")
                        data.update(category_id=cat, funding=funding, supervision_eligible=eligible,
                                    payee=_clean(raw.get("payee"))[:160],
                                    notes=_join_notes(("", raw.get("details")), ("", raw.get("notes")),
                                                      ("اسم الموظف", raw.get("employee"))))
                        st.target_table = "expenses"
            source_key = _clean(raw.get("source_key"))
            if source_key and kind in ("receipts", "expenses"):
                content_fp = _fingerprint(kind, data)
                if content_fp in seen_content:
                    warn(st, "possible_duplicate_entry", f"same content as row {seen_content[content_fp].row_number}; "
                                                         "imported as a separate entry, confirm")
                seen_content.setdefault(content_fp, st)
                data["source_key"] = source_key
            st.data = data
            fp = _fingerprint(kind, data if kind != "receipts" else {**data, "row_group": st.group or ""})
            if fp in ref.applied:
                st.status, st.message = "duplicate", "already_applied"
                st.fingerprint = fp if fp not in seen else \
                    hashlib.sha256(f"{fp}:dup:{st.sheet}:{st.row_number}".encode()).hexdigest()
                seen.setdefault(fp, st)
                disc.append(Discrepancy("info", "already_applied", st.sheet, st.row_number, fn,
                                        str(data.get("service", ""))))
                continue
            # Same content twice, or the same client file / service listed twice with different details.
            key = (kind, fn, data.get("service")) if kind in ("clients", "services") else None
            first = seen.get(fp) or (seen_keys.get(key) if key else None)
            if first is not None and kind == "agreements" and first.sheet != st.sheet:
                st.status, st.message = "duplicate", "agreement_confirmed"
                st.fingerprint = hashlib.sha256(f"{fp}:dup:{st.sheet}:{st.row_number}".encode()).hexdigest()
                disc.append(Discrepancy("info", "agreement_confirmed_by_other_sheet", st.sheet, st.row_number, fn,
                                        str(data.get("service", "")), f"same as {first.sheet} row {first.row_number}"))
                continue
            if first is not None:
                st.status, st.message = "duplicate", "duplicate_row"
                st.fingerprint = hashlib.sha256(f"{fp}:dup:{st.sheet}:{st.row_number}".encode()).hexdigest()
                disc.append(Discrepancy("error", "duplicate_row", st.sheet, st.row_number, fn,
                                        str(data.get("service", "")), f"same key as row {first.row_number}"))
                continue
            st.fingerprint = fp
            seen[fp] = st
            if key:
                seen_keys[key] = st

    # Agreement precedence: hidden agreements sheet vs. agreed fee on the services sheet.
    for st in rows:
        if st.kind == "agreements" and st.status == "ok" and st.data.get("fee_kind") == "fixed":
            other = service_fee.get((st.data["file_number"], st.data["service"]))
            if other is not None and other != st.data["fixed_fee_pt"]:
                _reject(st, disc, "agreement_conflict", detail="services sheet fee differs from agreements sheet")

    by_key: dict[tuple[int, str], dict[str, set[str]]] = {}
    for st in rows:
        if st.kind == "agreements" and st.status in ("ok", "duplicate") and "service" in st.data:
            fp = _fingerprint("agreements", st.data)
            by_key.setdefault((st.data["file_number"], st.data["service"]), {}).setdefault(st.sheet, set()).add(fp)
    for key, sheets in by_key.items():
        if len(sheets) > 1 and len({frozenset(v) for v in sheets.values()}) > 1:
            for st in rows:
                if st.kind == "agreements" and st.status == "ok" and "service" in st.data and \
                        (st.data["file_number"], st.data["service"]) == key:
                    _reject(st, disc, "agreement_conflict", detail="the two agreement sheets differ for this service")

    # Split receipts: every row of one receipt number must share date/method and add up to the stated total.
    groups: dict[str, list[Staged]] = {}
    for st in rows:
        if st.kind == "receipts" and st.group and st.status == "ok":
            groups.setdefault(st.group, []).append(st)
    for key, members in groups.items():
        total = sum(s.data["amount_pt"] for s in members)
        stated = {s.data["receipt_total_pt"] for s in members if "receipt_total_pt" in s.data}
        same = len({(s.data["date"], s.data["method"]) for s in members}) == 1
        if len(stated) > 1 or (stated and stated.pop() != total) or not same:
            for s in members:
                _reject(s, disc, "unbalanced_split_receipt", detail=f"receipt={key.split(':', 1)[1]}")


def _aggregates(rows: list[Staged]) -> dict[tuple[int, str], dict[str, int]]:
    """Workbook control totals per (file, service) over every PARSED transaction row (any status)."""
    agg: dict[tuple[int, str], dict[str, int]] = {}
    for st in rows:
        if st.kind not in ("receipts", "expenses") or "amount_pt" not in st.data:
            continue
        a = agg.setdefault((st.data["file_number"], st.data["service"]), {"receipts_pt": 0, "expenses_pt": 0})
        a["receipts_pt" if st.kind == "receipts" else "expenses_pt"] += st.data["amount_pt"]
    return agg


def stage(path: str | Path, conn) -> StageResult:
    """Read the workbook and validate it against the database (pure: writes nothing)."""
    path = Path(path)
    digest = file_sha256(path)
    rows: list[Staged] = []
    disc: list[Discrepancy] = []
    wb = _open(path)
    try:
        for ws in wb.worksheets:
            conf = SHEETS.get(ws.title)
            if conf is None:
                disc.append(Discrepancy("warning", "unknown_sheet", ws.title, 0, detail="not in mapping; skipped"))
                rows.append(Staged(ws.title, 0, "unknown", status="skipped", message="unknown_sheet"))
            elif conf["kind"] in ("report", "manual", "skip"):
                msg = {"report": "report_sheet_comparison_only", "manual": "manual_entry_required",
                       "skip": "skipped_by_mapping"}[conf["kind"]]
                disc.append(Discrepancy("info" if conf["kind"] != "manual" else "warning", msg, ws.title, 0))
                rows.append(Staged(ws.title, 0, conf["kind"], status="skipped", message=msg))
            else:
                _read_sheet(ws, conf, rows, disc)
    finally:
        wb.close()
    for name, conf in SHEETS.items():
        if conf["kind"] in IMPORT_ORDER and not any(r.sheet == name for r in rows):
            disc.append(Discrepancy("warning", "sheet_missing", name, 0))
    _validate(rows, _Ref(conn), disc)
    for st in rows:
        if not st.fingerprint:
            st.fingerprint = hashlib.sha256(f"{digest}:{st.sheet}:{st.row_number}:{st.message}".encode()).hexdigest()
    return StageResult(digest, rows, disc, _aggregates(rows))


# ===================================================================================================  reports
def write_discrepancies(path: Path, disc: list[Discrepancy]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8-sig") as fh:          # BOM so Excel shows Arabic
        w = csv.writer(fh)
        w.writerow(["severity", "code", "sheet", "row_number", "file_number", "service", "detail"])
        for d in disc:
            w.writerow([d.severity, d.code, d.sheet, d.row_number, d.file_number, d.service, d.detail])
    return path


def app_totals(conn) -> dict[tuple[int, str], dict[str, int]]:
    from sqlalchemy import func, select

    from app import models as m

    out: dict[tuple[int, str], dict[str, int]] = {}
    ra, sv, cl, ex = m.receipt_allocations, m.services, m.clients, m.expenses
    for r in conn.execute(select(cl.c.file_number, sv.c.service_type_code, func.sum(ra.c.amount_pt))
                          .select_from(ra.join(sv, sv.c.id == ra.c.service_id).join(cl, cl.c.id == sv.c.client_id))
                          .group_by(cl.c.file_number, sv.c.service_type_code)):
        out.setdefault((r[0], r[1]), {"receipts_pt": 0, "expenses_pt": 0})["receipts_pt"] = int(r[2])
    for r in conn.execute(select(cl.c.file_number, ex.c.service_type_code, func.sum(ex.c.amount_pt))
                          .select_from(ex.join(cl, cl.c.id == ex.c.client_id))
                          .group_by(cl.c.file_number, ex.c.service_type_code)):
        out.setdefault((r[0], r[1]), {"receipts_pt": 0, "expenses_pt": 0})["expenses_pt"] = int(r[2])
    return out


RECONCILIATION_HEADER = ["file_number", "service", "measure", "workbook_egp", "app_egp", "difference_egp",
                         "explanation", "reviewer", "reviewed_on", "owner_sign_off"]


def write_reconciliation(path: Path, workbook: dict, app: dict) -> Path:
    """Per client/service control totals: workbook vs app (same columns as docs/reconciliation_template.csv)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8-sig") as fh:
        w = csv.writer(fh)
        w.writerow(RECONCILIATION_HEADER)
        for key in sorted(set(workbook) | set(app), key=lambda k: (k[0], k[1])):
            wb, ap = workbook.get(key, {}), app.get(key, {})
            for measure in ("receipts_pt", "expenses_pt"):
                a, b = wb.get(measure, 0), ap.get(measure, 0)
                w.writerow([key[0], key[1], measure.replace("_pt", ""), f"{a / 100:.2f}", f"{b / 100:.2f}",
                            f"{(b - a) / 100:.2f}", "", "", "", ""])
    return path


# ===================================================================================================  batch ops
def _summary(res: StageResult) -> dict:
    by: dict[str, dict[str, int]] = {}
    for st in res.rows:
        by.setdefault(st.kind, {}).setdefault(st.status, 0)
        by[st.kind][st.status] += 1
    sev: dict[str, int] = {}
    for d in res.discrepancies:
        sev[d.severity] = sev.get(d.severity, 0) + 1
    return {"rows": by, "discrepancies": sev,
            "workbook_receipts_pt": sum(a["receipts_pt"] for a in res.aggregates.values()),
            "workbook_expenses_pt": sum(a["expenses_pt"] for a in res.aggregates.values())}


def _load_actor(conn, username: str | None):
    """Admin actor for audit (``None`` = system/CLI)."""
    from types import SimpleNamespace

    from sqlalchemy import select

    from app import models as m

    if not username:
        return None
    u = m.users
    row = conn.execute(select(u.c.id, u.c.role, u.c.is_active).where(u.c.username == username.strip().lower())).first()
    if row is None or row.role != "admin" or not row.is_active:
        raise ImportError_("approver/actor must be an active admin username")
    return SimpleNamespace(id=row.id, role="admin")


def dry_run(path: str | Path, *, actor_username: str | None = None, report_dir: str | Path | None = None) -> dict:
    """Stage the workbook into a new batch. Returns ``{batch_id, summary, discrepancies_csv, reconciliation_csv}``."""
    from sqlalchemy import insert

    from app import db
    from app import models as m
    from app.tx import write

    path = Path(path)
    actor = db.read(lambda c: _load_actor(c, actor_username), label="import.actor")
    res = db.read(lambda c: stage(path, c), label="import.stage")
    summary = _summary(res)

    def work(tx) -> int:
        bid = tx.conn.execute(insert(m.import_batches).values(
            source_name=path.name[:200], source_sha256=res.sha256, status="dry_run", summary=summary,
            created_by=actor.id if actor else None).returning(m.import_batches.c.id)).scalar_one()
        staged = [
            {"batch_id": bid, "sheet": st.sheet[:60], "row_number": st.row_number, "fingerprint": st.fingerprint,
             "target_table": st.target_table, "status": st.status, "message": st.message[:300]}
            for st in res.rows]
        if staged:
            tx.conn.execute(insert(m.import_rows), staged)
        tx.audit("import.dry_run", "import_batch", bid, after={"sha256": res.sha256, **summary})
        return bid

    bid = write(actor, "import.dry_run", work)
    out_dir = Path(report_dir) if report_dir else Path("data") / "import"
    disc_csv = write_discrepancies(out_dir / f"batch_{bid}_discrepancies.csv", res.discrepancies)
    app_now = db.read(app_totals, label="import.app_totals")
    rec_csv = write_reconciliation(out_dir / f"batch_{bid}_reconciliation.csv", res.aggregates, app_now)
    return {"batch_id": bid, "summary": summary, "discrepancies_csv": str(disc_csv),
            "reconciliation_csv": str(rec_csv), "discrepancies": res.discrepancies}


def _apply_rows(tx, res: StageResult, approver_id: int, batch_id: int) -> dict[str, int]:
    """Insert every ok row (dependency order) and return ``fingerprint → target id``."""
    from sqlalchemy import func, insert, select

    from app import models as m

    conn = tx.conn
    targets: dict[str, int] = {}
    ok = [r for r in res.rows if r.status == "ok"]
    client_ids = {r.file_number: r.id for r in conn.execute(select(m.clients.c.id, m.clients.c.file_number))}

    def service_id(fn: int, code: str) -> int:
        return conn.execute(select(m.services.c.id).where(
            m.services.c.client_id == client_ids[fn], m.services.c.service_type_code == code,
            m.services.c.status != "archived")).scalar_one()

    # first dated activity per service (used when the services sheet has no start date)
    first_seen: dict[tuple[int, str], date] = {}
    for r in ok:
        d = r.data.get("date") or r.data.get("agreement_date")
        if d and "service" in r.data:
            key = (r.data["file_number"], r.data["service"])
            first_seen[key] = min(first_seen.get(key, d), d)

    for st in (r for r in ok if r.kind == "clients"):
        d = st.data
        if st.message == "exists_linked":
            targets[st.fingerprint] = client_ids[d["file_number"]]
            continue
        cid = conn.execute(insert(m.clients).values(
            file_number=d["file_number"], kind="client", name=d["name"], mobile=d["mobile"],
            plot_number=d["plot_number"], location=d["location"], created_by=approver_id)
            .returning(m.clients.c.id)).scalar_one()
        client_ids[d["file_number"]] = cid
        targets[st.fingerprint] = cid
        tx.audit("client.imported", "client", cid, client_id=cid,
                 after={"file_number": d["file_number"], "batch_id": batch_id})

    for st in (r for r in ok if r.kind == "services"):
        d = st.data
        if st.message == "exists_linked":
            targets[st.fingerprint] = service_id(d["file_number"], d["service"])
            continue
        from app.config import cairo_today

        opened = d["opened_on"] or first_seen.get((d["file_number"], d["service"])) or cairo_today()
        sid = conn.execute(insert(m.services).values(
            client_id=client_ids[d["file_number"]], service_type_code=d["service"], opened_on=opened,
            created_by=approver_id).returning(m.services.c.id)).scalar_one()
        targets[st.fingerprint] = sid
        tx.audit("service.imported", "service", sid, client_id=client_ids[d["file_number"]],
                 after={"service_type": d["service"], "opened_on": opened, "batch_id": batch_id})

    for st in sorted((r for r in ok if r.kind == "agreements"), key=lambda r: r.data["agreement_date"]):
        d = st.data
        sid = service_id(d["file_number"], d["service"])
        version = (conn.execute(select(func.coalesce(func.max(m.agreement_versions.c.version), 0))
                                .where(m.agreement_versions.c.service_id == sid)).scalar_one()) + 1
        aid = conn.execute(insert(m.agreement_versions).values(
            service_id=sid, version=version, agreement_date=d["agreement_date"], effective_from=d["agreement_date"],
            fee_kind=d["fee_kind"], fixed_fee_pt=d.get("fixed_fee_pt"), rate_bp=d.get("rate_bp"),
            supervision_basis=d.get("supervision_basis"), status="draft",
            revision_reason=f"imported from workbook (batch {batch_id})", created_by=approver_id)
            .returning(m.agreement_versions.c.id)).scalar_one()
        targets[st.fingerprint] = aid
        tx.audit("agreement.imported", "agreement", aid, client_id=client_ids[d["file_number"]],
                 after={"service_id": sid, "version": version, "fee_kind": d["fee_kind"], "status": "draft",
                        "fixed_fee_pt": d.get("fixed_fee_pt"), "rate_bp": d.get("rate_bp"), "batch_id": batch_id})

    receipts: dict[str, list[Staged]] = {}
    for st in (r for r in ok if r.kind == "receipts"):
        receipts.setdefault(st.group or f"row:{st.fingerprint}", []).append(st)
    for members in receipts.values():
        first = members[0].data
        cid = client_ids[first["file_number"]]
        total = sum(s.data["amount_pt"] for s in members)
        hid = conn.execute(insert(m.receipt_headers).values(
            client_id=cid, received_on=first["date"], total_pt=total, method=first["method"],
            reference=first["reference"] or first["receipt_no"], notes=first["notes"],
            idempotency_key=f"imp-{members[0].fingerprint[:60]}", created_by=approver_id)
            .returning(m.receipt_headers.c.id)).scalar_one()
        for s in members:
            aid = conn.execute(insert(m.receipt_allocations).values(
                header_id=hid, client_id=cid, service_id=service_id(s.data["file_number"], s.data["service"]),
                purpose=s.data["purpose"], amount_pt=s.data["amount_pt"])
                .returning(m.receipt_allocations.c.id)).scalar_one()
            targets[s.fingerprint] = aid
        tx.audit("receipt.imported", "receipt", hid, client_id=cid,
                 after={"total_pt": total, "received_on": first["date"], "method": first["method"],
                        "allocations": [{"service": s.data["service"], "purpose": s.data["purpose"],
                                         "amount_pt": s.data["amount_pt"]} for s in members],
                        "batch_id": batch_id})

    for st in (r for r in ok if r.kind == "expenses"):
        d = st.data
        cid = client_ids[d["file_number"]]
        eid = conn.execute(insert(m.expenses).values(
            client_id=cid, service_id=service_id(d["file_number"], d["service"]), service_type_code=d["service"],
            category_id=d["category_id"], business_date=d["date"], amount_pt=d["amount_pt"], funding=d["funding"],
            supervision_eligible=d["supervision_eligible"], method=d["method"], payee=d["payee"], notes=d["notes"],
            idempotency_key=f"imp-{st.fingerprint[:60]}", created_by=approver_id)
            .returning(m.expenses.c.id)).scalar_one()
        targets[st.fingerprint] = eid
        tx.audit("expense.imported", "expense", eid, client_id=cid,
                 after={"service": d["service"], "category_id": d["category_id"], "amount_pt": d["amount_pt"],
                        "business_date": d["date"], "funding": d["funding"], "batch_id": batch_id})
    return targets


def apply_batch(path: str | Path, batch_id: int, approved_by: str, *, allow_production: bool = False,
                report_dir: str | Path | None = None) -> dict:
    """
    Apply a reviewed dry-run batch atomically. Returns ``{"batch_id", "status", "applied", "reconciliation_csv"}``
    (``status`` = ``applied`` or ``already_applied``).
    """
    from sqlalchemy import select, update

    from app import db
    from app import models as m
    from app.config import Settings, utc_now
    from app.tx import lock_row, write

    if Settings.app_env() == "production" and not allow_production:
        raise ImportError_("APP_ENV is production: re-run with --allow-production after the staging rehearsal")
    path = Path(path)
    b = m.import_batches

    def load(conn):
        return conn.execute(select(b).where(b.c.id == batch_id)).first()

    batch = db.read(load, label="import.load")
    if batch is None:
        raise ImportError_("unknown batch id")
    if batch.status == "applied":
        return {"batch_id": batch_id, "status": "already_applied", "applied": 0, "reconciliation_csv": None}
    if batch.status != "dry_run":
        raise ImportError_(f"batch status is {batch.status}; run a new dry run")
    if file_sha256(path) != batch.source_sha256:
        raise ImportError_("workbook differs from the dry-run file (sha256 mismatch); run a new dry run")
    approver = db.read(lambda c: _load_actor(c, approved_by), label="import.actor")
    res = db.read(lambda c: stage(path, c), label="import.stage")

    def work(tx) -> int:
        locked = lock_row(tx.conn, b, batch_id)
        if locked["status"] != "dry_run":
            raise ImportError_("batch was applied concurrently")
        stored = {(r.fingerprint, r.status) for r in tx.conn.execute(
            select(m.import_rows.c.fingerprint, m.import_rows.c.status).where(m.import_rows.c.batch_id == batch_id))}
        if stored != {(st.fingerprint, st.status) for st in res.rows}:
            raise ImportError_("database or mapping changed since the dry run; run a new dry run")
        targets = _apply_rows(tx, res, approver.id, batch_id)
        for fp, tid in targets.items():
            tx.conn.execute(update(m.import_rows).where(m.import_rows.c.batch_id == batch_id,
                                                        m.import_rows.c.fingerprint == fp)
                            .values(status="applied", target_id=tid))
        tx.conn.execute(update(b).where(b.c.id == batch_id).values(
            status="applied", approved_by=approver.id, applied_at=utc_now()))
        tx.audit("import.applied", "import_batch", batch_id,
                 after={"sha256": batch.source_sha256, "applied": len(targets), **_summary(res)})
        return len(targets)

    applied = write(approver, "import.apply", work)
    out_dir = Path(report_dir) if report_dir else Path("data") / "import"
    rec = write_reconciliation(out_dir / f"batch_{batch_id}_reconciliation_applied.csv", res.aggregates,
                               db.read(app_totals, label="import.app_totals"))
    return {"batch_id": batch_id, "status": "applied", "applied": applied, "reconciliation_csv": str(rec)}


# ===================================================================================================  CLI
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Private workbook migration tool (inventory / dry run / apply)")
    parser.add_argument("workbook")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--inventory", action="store_true")
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--apply", type=int, metavar="BATCH_ID")
    parser.add_argument("--approved-by", metavar="USERNAME")
    parser.add_argument("--actor", metavar="USERNAME", help="admin recorded as the dry-run actor (default: system)")
    parser.add_argument("--allow-production", action="store_true")
    parser.add_argument("--mapping", help="JSON file overriding the CONFIG section")
    parser.add_argument("--report-dir", default=str(Path("data") / "import"))
    parser.add_argument("--out", help="inventory output file (UTF-8); default stdout")
    args = parser.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")        # sheet names are Arabic
    if args.mapping:
        apply_mapping_file(args.mapping)
    try:
        if args.inventory:
            text = json.dumps(inventory(args.workbook), ensure_ascii=False, indent=2)
            if args.out:
                Path(args.out).write_text(text, encoding="utf-8")
                print(f"inventory written: {args.out}")
            else:
                print(text)
            return 0
        from app.backup import use_cli_database

        print(f"database host: {use_cli_database()}")
        if args.dry_run:
            out = dry_run(args.workbook, actor_username=args.actor, report_dir=args.report_dir)
            print(f"dry-run batch {out['batch_id']}: {json.dumps(out['summary'], ensure_ascii=False)}")
            print(f"discrepancies: {out['discrepancies_csv']}")
            print(f"reconciliation: {out['reconciliation_csv']}")
            return 0
        if not args.approved_by:
            parser.error("--apply requires --approved-by USERNAME")
        out = apply_batch(args.workbook, args.apply, args.approved_by, allow_production=args.allow_production,
                          report_dir=args.report_dir)
        print(f"batch {out['batch_id']}: {out['status']} ({out['applied']} rows)")
        if out["reconciliation_csv"]:
            print(f"reconciliation: {out['reconciliation_csv']}")
        return 0
    except ImportError_ as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
