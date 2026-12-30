"""
Browser end-to-end flows for Daftar (contract §8 acceptance gates: AR/EN sign-in, dashboard, portal, mobile
and desktop, client isolation, employee scope + admin review queue, Fatma's balloons).

Run (needs local PostgreSQL; starts its own Streamlit on port 8611 against database ``daftar_t_e2e``):

    $env:DAFTAR_TEST_DATABASE_URL="postgresql://postgres@127.0.0.1:55432/daftar_test"
    .\\.venv\\Scripts\\python -m pytest tests\\e2e -q -p no:cacheprovider

Screenshots for the parity evidence are written to ``Docs/evidence/app_*.png``.
"""

from __future__ import annotations

import re

import pytest

from .conftest import (ADMIN_USER, BASE_URL, DESKTOP, FATAMA_USER, MOBILE, T, assert_healthy,
                                direction, main_text, nav, no_horizontal_overflow, open_login, settle, shot,
                                sign_in, sign_out, submit_login)

pytestmark = pytest.mark.e2e

OTHER_CLIENT_NAMES = ("عميل تجريبي ٢", "Demo Client 3")
STAFF_ONLY_KEYS = ("rp_company_fee_margin", "rp_estimated_fee_margin", "rp_supplier_outstanding",
                   "supplier_kind_supplier", "ul_margin_sub", "nav_clients", "nav_users", "nav_review")


def test_wrong_password_is_generic_and_no_demo_logins(page, accounts):
    open_login(page)
    # The password field's show/hide eye icon is a button too; it is not an action.
    buttons = [b.strip() for b in page.locator("button").all_inner_texts() if b.strip() != "visibility"]
    assert len(buttons) == 2, f"login page must only have language + sign-in buttons, got {len(buttons)}"
    text = main_text(page).lower()
    for word in ("demo", "quick", "تجريبي", "دخول سريع"):
        assert word not in text
    expected = T("err_login_failed")
    submit_login(page, "viewer.demo", "definitely-wrong-password")
    page.get_by_text(expected).wait_for(timeout=20_000)
    submit_login(page, "no.such.user", "definitely-wrong-password")
    settle(page)
    assert page.get_by_text(expected).count() == 1
    assert page.locator(".st-key-sidebar").count() == 0
    assert_healthy(page)

    # English login (anonymous language toggle).
    assert T("login_btn", "ar") in page.locator('[data-testid="stFormSubmitButton"]').inner_text()
    page.locator(".st-key-login_lang button").click()
    page.locator('[data-testid="stFormSubmitButton"]', has_text=T("login_btn", "en")).wait_for(timeout=20_000)
    settle(page)
    assert direction(page) == "ltr"
    assert T("login_title", "en") in main_text(page)
    submit_login(page, "no.such.user", "definitely-wrong-password")
    page.get_by_text(T("err_login_failed", "en")).wait_for(timeout=20_000)


def test_admin_language_rtl_ltr_and_persistence(page, accounts):
    sign_in(page, accounts, ADMIN_USER)
    assert direction(page) == "rtl"
    assert T("nav_dashboard", "ar") in main_text(page)
    assert_healthy(page)

    page.locator(".st-key-lang_btn button").click()
    page.locator(".st-key-nav_dashboard button", has_text=T("nav_dashboard", "en")).wait_for(timeout=20_000)
    settle(page)
    assert direction(page) == "ltr"
    body = main_text(page)
    for key in ("nav_dashboard", "nav_clients", "logout"):
        assert T(key, "en") in body
    assert T("nav_clients", "ar") not in body
    assert_healthy(page)
    shot(page, "app_dashboard_en_desktop")

    # Persisted per user: sign out and back in -> still English.
    sign_out(page)
    sign_in(page, accounts, ADMIN_USER, goto=False)
    assert direction(page) == "ltr"
    assert T("nav_clients", "en") in main_text(page)
    page.set_viewport_size(MOBILE)
    settle(page)
    shot(page, "app_dashboard_en_mobile")
    page.set_viewport_size(DESKTOP)

    # Back to Arabic (also persisted) so the other flows start in the default language.
    page.locator(".st-key-lang_btn button").click()
    page.locator(".st-key-nav_dashboard button", has_text=T("nav_dashboard", "ar")).wait_for(timeout=20_000)
    settle(page)
    assert direction(page) == "rtl"
    sign_out(page)
    sign_in(page, accounts, ADMIN_USER, goto=False)
    assert direction(page) == "rtl"


def _assert_portal_is_private(page, own_name: str) -> None:
    body = main_text(page)
    assert own_name in body
    for name in OTHER_CLIENT_NAMES:
        assert name not in body, "another client's name leaked into the portal"
    for key in STAFF_ONLY_KEYS:
        for language in ("ar", "en"):
            assert T(key, language) not in body, f"staff-only label {key} visible to a client"
    assert "مورد تجريبي" not in body, "supplier name visible to a client"
    for key in ("clients", "users", "review", "dashboard", "expenses", "audit", "backup"):
        assert page.locator(f".st-key-nav_{key}").count() == 0, f"staff nav {key} visible to a client"
    assert page.locator(".st-key-nav_portal").count() == 1
    assert_healthy(page)


def test_admin_creates_client_and_client_sees_only_own_portal(page, accounts):
    sign_in(page, accounts, ADMIN_USER)
    shot(page, "app_dashboard_ar_desktop")
    nav(page, "clients")
    page.locator(".st-key-cl_add button").wait_for()
    assert_healthy(page)
    shot(page, "app_clients_ar_desktop")

    page.locator(".st-key-cl_add button").click()
    dialog = page.locator('[data-testid="stDialog"]')
    dialog.wait_for(timeout=20_000)
    new_name = "عميل آلي للاختبار"
    dialog.locator('input[type="text"]').first.fill(new_name)
    dialog.locator('[data-testid="stFormSubmitButton"] button').click()
    creds = dialog.locator(".creds bdi")
    creds.first.wait_for(timeout=30_000)
    username, temp = creds.nth(0).inner_text().strip(), creds.nth(1).inner_text().strip()
    assert re.fullmatch(r"c\d{4,}", username), "client username must be c<file number>"
    assert len(temp) >= 16
    assert_healthy(page)
    page.locator(".st-key-cl_creds_done button").click()
    dialog.wait_for(state="detached", timeout=20_000)
    settle(page)
    # Shown once: after dismissing, the temporary password is nowhere on the page.
    assert temp not in main_text(page)

    # Client profile evidence (seeded client 1001 has services, receipts and expenses).
    page.locator("[class*='st-key-cc_']", has_text="عميل تجريبي ١").locator("button").click()
    page.locator(".st-key-cl_back button").wait_for(timeout=20_000)
    settle(page)
    assert_healthy(page)
    shot(page, "app_client_profile_ar_desktop")
    sign_out(page)

    accounts.passwords[username] = temp
    accounts.temporary.add(username)
    sign_in(page, accounts, username, goto=False)   # forced change happens inside
    _assert_portal_is_private(page, new_name)

    # Staff page URLs: a reload keeps the session (short-lived cookie), but the hidden pages must not open.
    for path in ("clients", "users"):
        page.goto(f"{BASE_URL}/{path}")
        page.locator(".st-key-sidebar").wait_for(timeout=30_000)
        settle(page)
        _assert_portal_is_private(page, new_name)
        assert page.locator(".st-key-cl_add").count() == 0
        assert page.locator(".st-key-ua_new_user").count() == 0


def test_seeded_client_portal_shows_own_data_only(page, accounts):
    sign_in(page, accounts, "c1001")
    _assert_portal_is_private(page, "عميل تجريبي ١")
    shot(page, "app_portal_ar_desktop")


def test_employee_scope_and_writes_reach_admin_review_queue(page, accounts):
    sign_in(page, accounts, "khalid")            # seeded expense_recorder, all clients; forced change first
    for key in ("dashboard", "clients", "expenses", "account"):
        assert page.locator(f".st-key-nav_{key}").count() == 1, f"khalid should see {key}"
    for key in ("receipts", "estimates", "settlement", "company", "review", "audit", "users", "publication",
                "backup", "portal"):
        assert page.locator(f".st-key-nav_{key}").count() == 0, f"khalid must not see {key}"
    assert T("nav_my_expenses") in page.locator(".st-key-nav_expenses").inner_text()
    nav(page, "clients")
    assert page.locator(".st-key-cl_add").count() == 0, "read-only client access must not offer new client"
    assert_healthy(page)

    nav(page, "expenses")
    page.locator(".st-key-exp_new button").click()
    dialog = page.locator('[data-testid="stDialog"]')
    dialog.locator(".st-key-ed_amount input").wait_for(timeout=20_000)
    dialog.locator(".st-key-ed_amount input").fill("١٢٣٤")      # Arabic-Indic digits round-trip
    dialog.locator('[data-testid="stFormSubmitButton"] button').click()
    dialog.wait_for(state="detached", timeout=30_000)
    settle(page)
    assert_healthy(page)
    shown = main_text(page)
    assert any(v in shown for v in ("1,234", "١٬٢٣٤", "١,٢٣٤")), "posted amount not listed"
    sign_out(page)

    sign_in(page, accounts, ADMIN_USER, goto=False)
    assert "·" in page.locator(".st-key-nav_review").inner_text(), "pending review badge missing"
    nav(page, "review")
    page.locator(".warn-banner").wait_for(timeout=20_000)
    body = main_text(page)
    assert "خالد (تجريبي)" in body
    assert T("ua_ev_expense_posted") in body and "expense #" in body
    assert_healthy(page)


def test_named_scope_editor_sees_only_assigned_client(page, accounts):
    sign_in(page, accounts, "editor.demo")       # seeded editor, named scope = first demo client only
    nav(page, "clients")
    body = main_text(page)
    assert "عميل تجريبي ١" in body
    for name in OTHER_CLIENT_NAMES:
        assert name not in body, "unassigned client visible to a named-scope employee"
    assert_healthy(page)


BALLOON_PROBE = """
window.__balloons = false;
new MutationObserver(() => {
  if (document.querySelector('[data-testid="stBalloons"]')) window.__balloons = true;
}).observe(document, {subtree: true, childList: true});
"""


def _balloons_seen(page) -> bool:
    try:
        page.wait_for_function("() => window.__balloons === true", timeout=15_000)
        return True
    except Exception:  # noqa: BLE001 - timeout = no balloons
        return False


@pytest.mark.parametrize("username", [FATAMA_USER, "fatma"])
def test_fatma_gets_balloons_on_sign_in(page, accounts, username):
    # e2e.ft is "Fatama Hassan" (permanent password); seeded "fatma" must change her temporary password first.
    page.add_init_script(BALLOON_PROBE)
    sign_in(page, accounts, username)
    assert _balloons_seen(page), "no st.balloons() after Fatma signed in"
    assert_healthy(page)


def test_no_balloons_for_other_users(page, accounts):
    page.add_init_script(BALLOON_PROBE)
    sign_in(page, accounts, ADMIN_USER)
    assert not _balloons_seen(page)


def test_mobile_and_desktop_evidence_without_horizontal_overflow(page, accounts):
    open_login(page)
    shot(page, "app_login_ar_desktop")
    page.set_viewport_size(MOBILE)
    open_login(page)
    assert direction(page) == "rtl"
    width, inner = no_horizontal_overflow(page)
    assert width <= inner + 2, f"login overflows horizontally on mobile ({width} > {inner})"
    shot(page, "app_login_ar_mobile")

    sign_in(page, accounts, ADMIN_USER, goto=False)
    width, inner = no_horizontal_overflow(page)
    assert width <= inner + 2, f"dashboard overflows horizontally on mobile ({width} > {inner})"
    assert_healthy(page)
    shot(page, "app_dashboard_ar_mobile")
    nav(page, "clients")
    width, inner = no_horizontal_overflow(page)
    assert width <= inner + 2, f"clients overflow horizontally on mobile ({width} > {inner})"
    shot(page, "app_clients_ar_mobile")
    page.locator("[class*='st-key-cc_']", has_text="عميل تجريبي ١").locator("button").click()
    page.locator(".st-key-cl_back button").wait_for(timeout=20_000)
    settle(page)
    width, inner = no_horizontal_overflow(page)
    assert width <= inner + 2, f"client profile overflows horizontally on mobile ({width} > {inner})"
    shot(page, "app_client_profile_ar_mobile")
    sign_out(page)

    sign_in(page, accounts, "c1001", goto=False)
    width, inner = no_horizontal_overflow(page)
    assert width <= inner + 2, f"client portal overflows horizontally on mobile ({width} > {inner})"
    _assert_portal_is_private(page, "عميل تجريبي ١")
    shot(page, "app_portal_ar_mobile")
