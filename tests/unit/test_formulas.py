"""Pure formula layer of app.reports (no database): contract §3 figures, rounding and edge cases."""

from __future__ import annotations

from datetime import date

import pytest

from app import reports as r
from app.reports import ServiceTotals

EGP = 100  # piastres


def fixture_a() -> ServiceTotals:
    """Contract fixture: 30,000 split 25,000 fees + 5,000 pass-through; fixed fee 50,000; 1,000 fee-borne; 4,500 client."""
    return ServiceTotals(fees_received_pt=25_000 * EGP, pass_through_received_pt=5_000 * EGP,
                         fee_borne_pt=1_000 * EGP, client_borne_pt=4_500 * EGP,
                         fee_kind="fixed", fixed_fee_pt=50_000 * EGP)


def fixture_b(basis: str = "paid") -> ServiceTotals:
    """Execution: 7%, eligible paid 100,000 + excluded 6,000; eligible obligation 140,000, 100,000 linked once."""
    return ServiceTotals(execution_paid_eligible_pt=100_000 * EGP, execution_paid_excluded_pt=6_000 * EGP,
                         approved_obligations_eligible_pt=140_000 * EGP,
                         approved_obligations_client_borne_pt=140_000 * EGP,
                         approved_obligations_total_pt=140_000 * EGP, linked_payments_pt=100_000 * EGP,
                         standalone_execution_charges_pt=6_000 * EGP, execution_received_pt=120_000 * EGP,
                         fee_kind="supervision", rate_bp=700, supervision_basis=basis)


def test_contract_fixture_a():
    t = fixture_a()
    assert r.cash_balance(t) == 24_500 * EGP
    assert r.fee_entitlement(t) == 50_000 * EGP
    assert r.estimated_fee_margin(t) == 49_000 * EGP
    assert r.outstanding_fees(t) == 25_000 * EGP
    assert r.pass_through_remaining(t) == 500 * EGP
    assert r.realized_fee_cash(t) == 24_000 * EGP
    out = r.compute(t)
    assert out["total_received_pt"] == 30_000 * EGP and out["total_paid_pt"] == 5_500 * EGP
    assert out["agreement_pending"] is False and "supervision_basis_pt" not in out


def test_contract_fixture_b_paid_basis():
    t = fixture_b("paid")
    assert r.fee_entitlement(t) == 7_000 * EGP
    out = r.compute(t)
    assert out["execution_paid_pt"] == 106_000 * EGP
    assert out["supervision_basis_pt"] == 100_000 * EGP
    assert r.supplier_outstanding(t) == 40_000 * EGP
    # contractor payment counted once: 140,000 obligation + 6,000 unlinked − 120,000 received
    assert r.execution_client_position(t) == 26_000 * EGP


def test_contract_fixture_b_approved_basis():
    t = fixture_b("approved")
    assert r.fee_entitlement(t) == 9_800 * EGP
    out = r.compute(t)
    assert out["fee_paid_basis_pt"] == 7_000 * EGP and out["fee_approved_basis_pt"] == 9_800 * EGP
    assert out["entitlement_pt"] == 9_800 * EGP


@pytest.mark.parametrize("basis_pt,rate_bp,expected", [
    (1, 5000, 1),          # 0.5 pt → rounds half UP
    (3, 5000, 2),          # 1.5 → 2
    (10, 750, 1),          # 0.75 → 1
    (10, 740, 1),          # 0.74 → 1
    (10, 40, 0),           # 0.04 → 0
    (333_333, 700, 23_333),  # 23,333.31 → 23,333
    (7_143, 700, 500),     # 500.01 → 500
    (5, 1000, 1),          # 0.5 → 1
    (0, 700, 0),
])
def test_supervision_rounding_half_up(basis_pt, rate_bp, expected):
    t = ServiceTotals(execution_paid_eligible_pt=basis_pt, fee_kind="supervision", rate_bp=rate_bp,
                      supervision_basis="paid")
    assert r.fee_entitlement(t) == expected


def test_no_agreement_means_no_entitlement_not_zero():
    t = ServiceTotals(fees_received_pt=1_000, fee_borne_pt=300)
    assert r.fee_entitlement(t) is None
    assert r.outstanding_fees(t) is None and r.estimated_fee_margin(t) is None
    assert r.realized_fee_cash(t) == 700           # still meaningful without an agreement
    assert r.compute(t)["agreement_pending"] is True


def test_negative_outstanding_is_fee_credit_and_negative_cash_kept():
    t = ServiceTotals(fees_received_pt=60_000, fee_kind="fixed", fixed_fee_pt=50_000, client_borne_pt=80_000)
    assert r.outstanding_fees(t) == -10_000
    assert r.cash_balance(t) == -20_000
    assert r.pass_through_remaining(t) == -80_000


def test_cash_balance_includes_every_bucket():
    t = ServiceTotals(fees_received_pt=1, pass_through_received_pt=2, execution_received_pt=4, fee_borne_pt=8,
                      client_borne_pt=16, execution_paid_eligible_pt=32, execution_paid_excluded_pt=64)
    assert r.cash_balance(t) == 7 - 120


def test_supervision_basis_amount_defaults_to_paid():
    t = ServiceTotals(execution_paid_eligible_pt=10, approved_obligations_eligible_pt=20)
    assert r.supervision_basis_amount(t) == 10
    assert r.supervision_basis_amount(t, "approved") == 20


def test_first_transfer_ignores_reversed():
    assert r.first_transfer([]) is None
    assert r.first_transfer([(date(2026, 1, 5), True)]) is None
    assert r.first_transfer([(date(2026, 1, 5), True), (date(2026, 3, 1), False),
                             (date(2026, 2, 1), False)]) == date(2026, 2, 1)


def test_company_result_counts_overhead_once_and_keeps_unagreed_line():
    out = r.company_result_figures([49_000, 7_000, None], overhead_pt=10_000, unagreed_fee_borne_pt=500)
    assert out == {"total_fee_margin_pt": 56_000, "unagreed_fee_borne_pt": 500, "overhead_pt": 10_000,
                   "services_counted": 2, "result_pt": 45_500}


def test_normalize_search_arabic_folding_and_digits():
    assert r.normalize_search("أحمد") == r.normalize_search("احمد") == r.normalize_search("إحمد")
    assert r.normalize_search("فاطمة") == r.normalize_search("فاطمه")
    assert r.normalize_search("مُصطفى") == r.normalize_search("مصطفي")
    assert r.normalize_search("محـــمد") == "محمد"
    assert r.normalize_search(" ١٠٢٦ ") == "1026"
    assert r.normalize_search("ABC  Def") == "abc def"


def test_labels_are_specific_and_bilingual():
    from app.i18n import catalog

    assert r.labels_for("supervision")["entitlement_pt"] == "rp_entitlement_supervision"
    assert r.labels_for("fixed")["entitlement_pt"] == "rp_entitlement_fixed"
    ar, en = catalog("ar"), catalog("en")
    keys = set(r.LABELS.values()) | set(r.FORMULAS.values()) | {"rp_entitlement_supervision"}
    assert keys <= set(ar) and keys <= set(en)
    assert ar["rp_cash_balance"] != ar["rp_estimated_fee_margin"]


def test_csv_neutralizes_formula_injection_but_keeps_negative_amounts():
    from app.reports import _csv_bytes

    out = _csv_bytes(["h"], [['=HYPERLINK("http://x")', "+1+1", "@SUM(A1)", "-12.00", "-cmd|x", "\tx", "عادي", 5]])
    import csv
    import io

    row = list(csv.reader(io.StringIO(out.decode("utf-8-sig"))))[1]
    assert row == ["'=HYPERLINK(\"http://x\")", "'+1+1", "'@SUM(A1)", "-12.00", "'-cmd|x", "'\tx", "عادي", "5"]
