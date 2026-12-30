"""
Money, quantity, rate and date handling (pure functions, no I/O).

* Amounts are EGP **piastres** (int). Inputs accept Western (0-9), Arabic-Indic (٠-٩) and Eastern
  Arabic-Indic/Persian (۰-۹) digits; ``.`` or ``٫`` as decimal separator; ``,`` / ``٬`` / spaces /
  NBSP as thousands separators **only in valid 3-digit groups**. Anything ambiguous
  (``1,5``, ``1.234.5``, ``1,23``) is rejected rather than guessed. Floats are never accepted.
* Rounding policy (proposed, pending owner sign-off): ROUND_HALF_UP to the piastre at estimate-line
  and supervision-fee level.
* Display: ``ar`` uses Arabic-Indic digits with ``٬``/``٫`` and ``ج.م``; ``en`` uses ``EGP 1,234.50``.
  Dates are Egyptian day-first; timestamps are shown in Africa/Cairo.
"""

from __future__ import annotations

import re
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from app.config import CAIRO

MAX_PT = 100_000_000_000          # 1 billion EGP — validated bound for posted amounts
_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")
_AR_OUT = str.maketrans("0123456789", "٠١٢٣٤٥٦٧٨٩")
_GROUPED = re.compile(r"^\d{1,3}(,\d{3})+$")


class AmountError(ValueError):
    """``code`` is a locale key: err_amount | err_amount_positive | err_amount_ambiguous | err_amount_range."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def normalize_digits(text: str) -> str:
    """Convert Arabic-Indic / Persian digits to ASCII and unify separators (keeps other characters)."""
    return (str(text).translate(_DIGITS).replace("٫", ".").replace("٬", ",").replace("\u066c", ",")
            .replace("\u00a0", " ").replace("\u202f", " ").strip())


def parse_decimal(text, *, max_places: int) -> Decimal:
    """Strict decimal parser shared by amounts, quantities and percentages."""
    if isinstance(text, float):
        raise AmountError("err_amount")            # never trust binary floating point for money
    if isinstance(text, (int, Decimal)) and not isinstance(text, bool):
        value = Decimal(text)
    else:
        s = normalize_digits(text or "")
        s = s.replace(" ", ",") if re.fullmatch(r"\d{1,3}( \d{3})+(\.\d+)?", s) else s
        if not s:
            raise AmountError("err_amount")
        if s.startswith("-"):
            raise AmountError("err_amount_positive")
        whole, dot, frac = s.partition(".")
        if "." in frac:
            raise AmountError("err_amount_ambiguous")
        if "," in whole:
            if not _GROUPED.match(whole):
                raise AmountError("err_amount_ambiguous")
            whole = whole.replace(",", "")
        if not whole.isdigit() and not (whole == "" and dot):
            raise AmountError("err_amount")
        if frac and not frac.isdigit():
            raise AmountError("err_amount")
        if dot and not frac:
            raise AmountError("err_amount")
        try:
            value = Decimal(f"{whole or '0'}.{frac}" if dot else whole)
        except InvalidOperation:
            raise AmountError("err_amount")
    if value < 0:
        raise AmountError("err_amount_positive")
    exponent = value.as_tuple().exponent
    if isinstance(exponent, int) and exponent < 0 and -exponent > max_places:
        raise AmountError("err_amount")
    return value


def parse_amount(text, *, allow_zero: bool = False) -> int:
    """User input (EGP) → piastres. Max 2 decimals, bounded, positive unless ``allow_zero``."""
    value = parse_decimal(text, max_places=2)
    pt = int(value * 100)
    if pt > MAX_PT:
        raise AmountError("err_amount_range")
    if pt == 0 and not allow_zero:
        raise AmountError("err_amount_positive")
    return pt


def parse_quantity(text) -> Decimal:
    """Estimate quantity: up to 3 decimals, ≥ 0."""
    value = parse_decimal(text, max_places=3)
    if value > Decimal("99999999999.999"):
        raise AmountError("err_amount_range")
    return value


def parse_rate_bp(text) -> int:
    """Supervision percentage ("7", "7.5", "٧٫٥") → basis points (700, 750). 0 < rate ≤ 100%."""
    value = parse_decimal(text, max_places=2)
    bp = int(value * 100)
    if not 0 < bp <= 10_000:
        raise AmountError("err_rate")
    return bp


def round_half_up(value: Decimal) -> int:
    return int(value.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def line_total_pt(quantity: Decimal | None, unit_rate_pt: int | None, lump_sum_pt: int | None) -> int:
    """Estimate line value: quantity × rate (rounded half-up to the piastre) OR lump sum."""
    if lump_sum_pt is not None:
        return int(lump_sum_pt)
    if quantity is None or unit_rate_pt is None:
        return 0
    return round_half_up(Decimal(quantity) * Decimal(unit_rate_pt))


def supervision_fee_pt(basis_pt: int, rate_bp: int) -> int:
    """basis × rate, rounded half-up to the piastre."""
    return round_half_up(Decimal(basis_pt) * Decimal(rate_bp) / Decimal(10_000))


# =====================================================================================  display
AR_MONTHS = ["يناير", "فبراير", "مارس", "أبريل", "مايو", "يونيو", "يوليو", "أغسطس", "سبتمبر", "أكتوبر",
             "نوفمبر", "ديسمبر"]
EN_MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
AR_DAYS = ["الاثنين", "الثلاثاء", "الأربعاء", "الخميس", "الجمعة", "السبت", "الأحد"]
EN_DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]


def to_lang_digits(text: str, lang: str) -> str:
    """Arabic-Indic digits and separators for ``ar`` (like Intl ar-EG); unchanged for ``en``."""
    if lang != "ar":
        return text
    return text.replace(",", "٬").replace(".", "٫").translate(_AR_OUT)


def fmt_number(pt: int | None, lang: str) -> str:
    """Piastres → '1,234.50' / '١٬٢٣٤٫٥٠' (sign kept, no currency)."""
    pt = int(pt or 0)
    sign = "-" if pt < 0 else ""
    whole, frac = divmod(abs(pt), 100)
    return to_lang_digits(f"{sign}{whole:,}.{frac:02d}", lang)


def fmt_money(pt: int | None, lang: str) -> str:
    """Piastres → 'EGP 1,234.50' (en) / '١٬٢٣٤٫٥٠ ج.م' (ar). Bidi-safe: wrap in <bdi> when embedding."""
    num = fmt_number(pt, lang)
    return f"{num} ج.م" if lang == "ar" else f"EGP {num}"


def fmt_int(n: int | None, lang: str) -> str:
    return to_lang_digits(f"{int(n or 0)}", lang)


def fmt_rate(rate_bp: int | None, lang: str) -> str:
    bp = int(rate_bp or 0)
    text = f"{bp // 100}" if bp % 100 == 0 else f"{bp / 100:.2f}".rstrip("0")
    return to_lang_digits(text, lang) + "٪" if lang == "ar" else text + "%"


def fmt_qty(q: Decimal | None, lang: str) -> str:
    if q is None:
        return ""
    text = format(Decimal(q).normalize(), "f")
    return to_lang_digits(text, lang)


def fmt_date(d: date | datetime | None, lang: str, empty: str = "—") -> str:
    """Egyptian business date, day first and unambiguous: '٣٠ ديسمبر ٢٠٢٦' / '30 Dec 2026'."""
    if not d:
        return empty
    if isinstance(d, datetime):
        d = d.astimezone(CAIRO).date() if d.tzinfo else d.date()
    if lang == "ar":
        return to_lang_digits(f"{d.day} {AR_MONTHS[d.month - 1]} {d.year}", lang)
    return f"{d.day} {EN_MONTHS[d.month - 1]} {d.year}"


def fmt_date_short(d: date | None, lang: str, empty: str = "—") -> str:
    """dd/mm/yyyy (day-first, as used in Egypt)."""
    if not d:
        return empty
    return to_lang_digits(f"{d.day:02d}/{d.month:02d}/{d.year}", lang)


def fmt_datetime(ts: datetime | None, lang: str, empty: str = "—") -> str:
    """UTC timestamp → Cairo local 'date · HH:MM'."""
    if not ts:
        return empty
    local = ts.astimezone(CAIRO) if ts.tzinfo else ts
    return f"{fmt_date(local.date(), lang)} · {to_lang_digits(local.strftime('%H:%M'), lang)}"


def long_date(d: date, lang: str) -> str:
    if lang == "ar":
        return to_lang_digits(f"{AR_DAYS[d.weekday()]}، {d.day} {AR_MONTHS[d.month - 1]} {d.year}", lang)
    return f"{EN_DAYS[d.weekday()]}, {d.day} {EN_MONTHS[d.month - 1]} {d.year}"


def parse_int(text, code: str = "err_number") -> int:
    """Integer input (file numbers) with Arabic digits accepted."""
    s = normalize_digits(text if text is not None else "").replace(",", "")
    if not s.isdigit():
        from app.errors import DomainError

        raise DomainError(code)
    return int(s)
