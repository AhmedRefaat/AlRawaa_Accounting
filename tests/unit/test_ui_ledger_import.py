"""
Dashboard / clients / client file / receipts / expenses pages: import checks, locale fragment checks and an
AppTest smoke-render as admin (integration, needs DAFTAR_TEST_DATABASE_URL).
"""

from __future__ import annotations

import importlib
import json
from datetime import date
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
PAGES = ("app.ui.dashboard", "app.ui.clients", "app.ui.receipts", "app.ui.expenses")


@pytest.mark.parametrize("name", PAGES)
def test_page_imports_and_exposes_render(name):
    mod = importlib.import_module(name)
    assert callable(mod.render)


def test_client_profile_entry_point():
    from app.ui import clients

    assert callable(clients.render_profile)


def test_locale_fragments_have_same_keys_and_no_duplicates():
    frag = {lg: json.loads((ROOT / "app" / "locales" / f"{lg}.uiledger.json").read_text(encoding="utf-8"))
            for lg in ("ar", "en")}
    assert set(frag["ar"]) == set(frag["en"])
    assert all(v.strip() for lg in frag for v in frag[lg].values())
    others = set()
    for fp in (ROOT / "app" / "locales").glob("en*.json"):
        if fp.name != "en.uiledger.json":
            others |= set(json.loads(fp.read_text(encoding="utf-8")))
    assert not set(frag["en"]) & others


def test_status_labels_cover_model_enums():
    from app import models as m

    en = json.loads((ROOT / "app" / "locales" / "en.uiledger.json").read_text(encoding="utf-8"))
    assert all(f"ul_pub_{s}" in en for s in m.PUBLIC_STATUSES)
    assert all(f"ul_svc_{s}" in en for s in m.SERVICE_STATUSES)


# --------------------------------------------------------------------------------------- smoke render
def _page_script():
    import importlib

    import streamlit as st

    mod = importlib.import_module(st.session_state["_page_mod"])
    getattr(mod, st.session_state.get("_page_fn", "render"))()


def _seed(p) -> dict:
    """One client with a fixed-fee service (approved agreement) and an execution service, plus activity."""
    from app import accounts, ledger

    today = date.today()
    client = accounts.provision_client(p, name="Smoke Client", plot_number="P-7")
    cid = client["client_id"]
    permits = ledger.open_service(p, cid, "building_permits", today,
                                  agreement={"agreement_date": today, "fixed_fee_pt": 1_000_000})
    ledger.approve_agreement(p, permits["agreement_id"])
    execution = ledger.open_service(p, cid, "execution", today)
    ledger.create_agreement_draft(p, execution["service_id"], agreement_date=today, rate_bp=1000)
    ledger.post_receipt(p, cid, today, "cash", reference="REF-1", allocations=[
        {"service_id": permits["service_id"], "purpose": "fees", "amount_pt": 300_000},
        {"service_id": execution["service_id"], "purpose": "execution", "amount_pt": 500_000}])
    cat = ledger.categories_for(p, "building_permits")[0]
    ledger.post_expense(p, permits["service_id"], cat["id"], today, 45_000, "client", payee="Smoke Payee")
    wrong = ledger.post_expense(p, permits["service_id"], cat["id"], today, 1_000, "fees")
    ledger.void_expense(p, wrong["expense_id"], "typo")
    return {"client_id": cid, "name": "Smoke Client"}


def _run(principal, language, mod, fn="render", **state):
    from streamlit.testing.v1 import AppTest

    at = AppTest.from_function(_page_script, default_timeout=60)
    at.session_state["principal"] = principal
    at.session_state["lang"] = language
    at.session_state["_page_mod"] = mod
    at.session_state["_page_fn"] = fn
    for k, v in state.items():
        at.session_state[k] = v
    at.run()
    assert not at.exception, (mod, fn, [e.value for e in at.exception])
    assert not at.error, (mod, fn, [e.value for e in at.error])
    return at


def _markup(at) -> str:
    return " ".join(str(getattr(h, "proto", "")) for h in at.get("html"))


@pytest.mark.integration
@pytest.mark.parametrize("language", ["ar", "en"])
def test_pages_smoke_render_as_admin(admin, language):
    seeded = _seed(admin)
    expect = {"app.ui.dashboard": "Smoke Client", "app.ui.clients": "Smoke Client",
              "app.ui.receipts": "REF-1", "app.ui.expenses": "Smoke Payee"}
    for mod in PAGES:
        at = _run(admin, language, mod)
        assert expect[mod] in _markup(at), mod
    at = _run(admin, language, "app.ui.clients", "render_profile", client_id=seeded["client_id"])
    markup = _markup(at)
    assert "Smoke Client" in markup and "REF-1" in markup and "Smoke Payee" in markup
    assert len(at.tabs) == 2


@pytest.mark.integration
def test_profile_without_selection_and_unknown_client(admin):
    at = _run(admin, "en", "app.ui.clients", "render_profile")
    assert "No client selected" in _markup(at)
    at = _run(admin, "en", "app.ui.clients", "render_profile", client_id=987654)
    assert "not found" in _markup(at).lower()


@pytest.mark.integration
def test_new_expense_dialog_posts_once(admin):
    """Open the expense dialog from the client file, submit with Arabic digits, and check it was recorded."""
    from app import reports

    seeded = _seed(admin)
    # Arabic UI: AppTest re-applies format_func outside the script run, where lang() falls back to "ar".
    at = _run(admin, "ar", "app.ui.clients", "render_profile", client_id=seeded["client_id"])
    at.button(key="cl_exp").click().run()
    assert not at.exception, [e.value for e in at.exception]
    at.text_input(key="ed_amount").input("١٢٥٫٥٠")
    at.text_input(key="ed_payee").input("Dialog Payee")
    at.button(key="FormSubmitter:ed_form-" + _submit_label(at, "ed_form")).click().run()
    assert not at.exception, [e.value for e in at.exception]
    assert not at.error, [e.value for e in at.error]
    rows = [r for r in reports.expenses_list(admin, client_id=seeded["client_id"]) if r["payee"] == "Dialog Payee"]
    assert [r["amount_pt"] for r in rows] == [12_550]


def _submit_label(at, form_key: str) -> str:
    """Streamlit keys form submit buttons as ``FormSubmitter:<form>-<label>``; find ours by prefix."""
    prefix = f"FormSubmitter:{form_key}-"
    for b in at.button:
        if b.key and b.key.startswith(prefix):
            return b.key[len(prefix):]
    raise AssertionError(f"submit button of {form_key} not found")


@pytest.mark.integration
def test_split_receipt_dialog_posts_two_lines(admin):
    """Receipts page: one transfer split over two service/purpose lines becomes one header with two lines."""
    from app import reports

    seeded = _seed(admin)
    at = _run(admin, "ar", "app.ui.receipts")
    at.button(key="rec_new").click().run()
    at.number_input(key="rd_lines").set_value(2).run()
    assert not at.exception, [e.value for e in at.exception]
    at.selectbox(key="rd_combo_1").select_index(1)
    at.text_input(key="rd_amt_0").input("1000")
    at.text_input(key="rd_amt_1").input("250.25")
    at.text_input(key="rd_ref").input("SPLIT-9")
    at.button(key="FormSubmitter:rd_form-" + _submit_label(at, "rd_form")).click().run()
    assert not at.exception, [e.value for e in at.exception]
    assert not at.error, [e.value for e in at.error]
    rows = [r for r in reports.receipts_list(admin, client_id=seeded["client_id"]) if r["reference"] == "SPLIT-9"]
    assert sorted(r["amount_pt"] for r in rows) == [25_025, 100_000]
    assert len({r["header_id"] for r in rows}) == 1
