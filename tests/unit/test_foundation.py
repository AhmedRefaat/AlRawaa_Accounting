"""Unit tests: money parsing/formatting, i18n catalogue parity, permission evaluation."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from app import i18n
from app.money import (AmountError, fmt_date, fmt_money, fmt_rate, line_total_pt, parse_amount, parse_quantity,
                       parse_rate_bp, supervision_fee_pt)
from app.permissions import Grant, Principal, validate_grant


@pytest.mark.parametrize("text,pt", [
    ("1250", 125000), ("1,250.5", 125050), ("١٢٥٠", 125000), ("١٬٢٥٠٫٧٥", 125075), ("۱۲۵۰", 125000),
    ("0.01", 1), ("25 000", 2500000), (" 30000 ", 3000000), (Decimal("10.10"), 1010), (7, 700),
])
def test_parse_amount_accepts_arabic_and_western(text, pt):
    assert parse_amount(text) == pt


@pytest.mark.parametrize("text,code", [
    ("1,5", "err_amount_ambiguous"), ("1.234.5", "err_amount_ambiguous"), ("1,23", "err_amount_ambiguous"),
    ("1.234", "err_amount"), ("abc", "err_amount"), ("", "err_amount"), ("-5", "err_amount_positive"),
    ("0", "err_amount_positive"), ("2000000000", "err_amount_range"), (1.5, "err_amount"), ("5.", "err_amount"),
])
def test_parse_amount_rejects_ambiguous(text, code):
    with pytest.raises(AmountError) as exc:
        parse_amount(text)
    assert exc.value.code == code


def test_rates_quantities_and_rounding():
    assert parse_rate_bp("7") == 700 and parse_rate_bp("٧٫٥") == 750
    with pytest.raises(AmountError):
        parse_rate_bp("0")
    assert parse_quantity("2.125") == Decimal("2.125")
    assert supervision_fee_pt(10_000_000, 700) == 700_000           # 7% of 100,000 EGP = 7,000 EGP
    assert supervision_fee_pt(14_000_000, 700) == 980_000           # approved basis 140,000 -> 9,800
    assert supervision_fee_pt(5, 1_000) == 1                        # 0.5 piastre rounds half-up
    assert line_total_pt(Decimal("1.5"), 3, None) == 5              # 4.5 -> 5
    assert line_total_pt(None, None, 12345) == 12345


def test_formatting_ar_en():
    assert fmt_money(123450, "en") == "EGP 1,234.50"
    assert fmt_money(123450, "ar") == "1,234.50 ج.م"
    assert fmt_money(-500, "en") == "EGP -5.00"
    assert fmt_date(date(2026, 12, 30), "ar") == "30 ديسمبر 2026"
    assert fmt_date(date(2026, 12, 30), "en") == "30 Dec 2026"
    assert fmt_rate(750, "en") == "7.5%" and fmt_rate(700, "ar") == "7%"


def test_arabic_ui_uses_western_digits_only():
    arabic_digits = set("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹٬٫٪")
    assert not arabic_digits & set("".join(map(str, i18n.catalog("ar").values())))


def test_locales_have_identical_keys():
    ar, en = i18n.catalog("ar"), i18n.catalog("en")
    assert set(ar) == set(en), sorted(set(ar) ^ set(en))[:20]
    assert all(v.strip() for v in ar.values()) and all(v.strip() for v in en.values())


def test_validate_grant():
    validate_grant("expenses", Grant.of(["read", "create"], record_scope="own"))
    with pytest.raises(ValueError):
        validate_grant("expenses", Grant.of(["create"]))          # write without read
    with pytest.raises(ValueError):
        validate_grant("cash", Grant.of(["read", "edit"]))        # action not applicable
    with pytest.raises(ValueError):
        validate_grant("agreements", Grant.of(["read"], record_scope="own"))


def test_principal_scope_and_overrides():
    p = Principal(id=2, username="e", full_name="E", role="employee", client_scope="named",
                  scoped_clients=frozenset({10, 11}), company_client_id=1,
                  defaults={"expenses": Grant.of(["read", "create"])},
                  overrides={(11, "expenses"): Grant.of(["read"])})
    assert p.allows("expenses", "create", 10)
    assert not p.allows("expenses", "create", 11)                 # override replaces default
    assert not p.allows("expenses", "read", 12)                   # out of scope
    assert not p.allows("expenses", "read", 1)                    # company never in client scope
    assert not p.allows("fee_margin", "read", 10)                 # visibility never inferred
    assert p.scope_filter() == frozenset({10, 11})
    assert not p.can_create_clients()
    client = Principal(id=3, username="c1001", full_name="C", role="client", client_id=10)
    assert not client.allows("clients", "read", 10) and client.scope_filter() == frozenset()


def test_pooled_neon_url_gets_no_startup_options():
    from app.db import connect_args_for

    pooled = "postgresql+psycopg2://u:p@ep-x-pooler.c-11.us-east-2.aws.neon.tech/neondb?sslmode=require"
    direct = pooled.replace("-pooler", "")
    assert "options" not in connect_args_for(pooled)                 # PgBouncer rejects startup options
    assert "statement_timeout" in connect_args_for(direct)["options"]
    assert connect_args_for(pooled)["sslmode"] == "require"
