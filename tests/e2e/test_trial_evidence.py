"""
Parity evidence: screenshots of the static HTML trial (``Docs/دفتر الشركة - نموذج تجريبي.html``) at the same
desktop/mobile sizes as the app screenshots, written to ``Docs/evidence/trial_*.png``.

The trial is a client-side demo with quick-login buttons (the real app deliberately has none). It needs no
database, but it is grouped with the e2e suite because it produces evidence for the same comparison.
"""

from __future__ import annotations

import pytest

from .conftest import DESKTOP, EVIDENCE, MOBILE, ROOT

pytestmark = pytest.mark.e2e

TRIAL = ROOT / "Docs" / "دفتر الشركة - نموذج تجريبي.html"


def _shot(page, name: str) -> None:
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    page.wait_for_timeout(300)
    page.screenshot(path=str(EVIDENCE / f"{name}.png"), full_page=True)


@pytest.mark.parametrize("size_name,size", [("desktop", DESKTOP), ("mobile", MOBILE)])
def test_trial_screenshots(page, size_name, size):
    assert TRIAL.exists()
    page.set_viewport_size(size)
    page.goto(TRIAL.as_uri())
    page.locator('button[data-demo="fatma"]').wait_for()
    _shot(page, f"trial_login_{size_name}")

    page.locator('button[data-demo="fatma"]').click()
    nav_clients = page.locator('button[data-page="clients"]').first
    if not nav_clients.is_visible():
        page.locator('button[type="submit"]').first.click()
    page.locator('button[data-page="dashboard"]').first.wait_for(state="attached")
    _shot(page, f"trial_dashboard_{size_name}")

    page.evaluate("document.querySelector('button[data-page=\"clients\"]').click()")
    page.locator("button.customer-card").first.wait_for()
    _shot(page, f"trial_clients_{size_name}")

    page.locator("button.customer-card").first.click()
    page.locator("button.back").first.wait_for(state="attached")
    _shot(page, f"trial_client_profile_{size_name}")
