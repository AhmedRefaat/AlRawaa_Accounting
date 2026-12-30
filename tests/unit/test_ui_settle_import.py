"""
Estimates / execution settlement / company account pages: import checks, grid parsing and an AppTest
smoke-render as admin (integration, needs DAFTAR_TEST_DATABASE_URL).
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
PAGES = ("app.ui.estimates", "app.ui.settlement", "app.ui.overhead")


@pytest.mark.parametrize("name", PAGES)
def test_page_imports_and_exposes_render(name):
    import importlib

    mod = importlib.import_module(name)
    assert callable(mod.render)


def test_locale_fragments_have_same_keys_and_no_duplicates():
    frag = {lg: json.loads((ROOT / "app" / "locales" / f"{lg}.uisettle.json").read_text(encoding="utf-8"))
            for lg in ("ar", "en")}
    assert set(frag["ar"]) == set(frag["en"])
    others = set()
    for fp in (ROOT / "app" / "locales").glob("en*.json"):
        if fp.name != "en.uisettle.json":
            others |= set(json.loads(fp.read_text(encoding="utf-8")))
    assert not set(frag["en"]) & others


def test_parse_grid_renumbers_and_parses():
    from app.ui.estimates import parse_grid

    rows = [
        {"description": "Concrete", "unit": "m3", "quantity": "2.5", "unit_rate": "1,000", "lump_sum": "",
         "eligible": True, "notes": "", "category_id": None},
        {"description": "", "unit": "", "quantity": "", "unit_rate": "", "lump_sum": "", "eligible": True,
         "notes": "", "category_id": None},
        {"description": "Permit", "unit": "", "quantity": "", "unit_rate": "", "lump_sum": "500", "eligible": False,
         "notes": "x", "category_id": None},
    ]
    lines = parse_grid(rows)
    assert [ln["line_no"] for ln in lines] == [1, 2]
    assert lines[0]["unit_rate_pt"] == 100000 and lines[1]["lump_sum_pt"] == 50000
    assert lines[1]["supervision_eligible"] is False


def test_parse_grid_reports_bad_line():
    from app.errors import DomainError
    from app.ui.estimates import parse_grid

    with pytest.raises(DomainError) as exc:
        parse_grid([{"description": "Bad", "unit": "", "quantity": "1", "unit_rate": "abc", "lump_sum": "",
                     "eligible": True, "notes": "", "category_id": None}])
    assert exc.value.code == "us_err_line_value"


# --------------------------------------------------------------------------------------- smoke render
def _page_script():
    import importlib

    import streamlit as st

    importlib.import_module(st.session_state["_page_mod"]).render()


def _seed(p):
    from app import accounts, ledger, settlement

    client = accounts.provision_client(p, name="Test Client")
    svc = ledger.open_service(p, client["client_id"], "execution")
    sid = svc["service_id"]
    templates = settlement.list_templates()
    settlement.create_estimate(p, sid, template_id=templates[0]["id"] if templates else None, title="v1")
    sup = settlement.create_supplier(p, "Contractor A", kind="contractor")
    settlement.post_obligation(p, sid, supplier_id=sup["supplier_id"], obligation_date=date.today(),
                               amount_pt=500000, description="Works")
    exec_cats = ledger.categories_for(p, "execution")
    if exec_cats:
        ledger.post_expense(p, sid, exec_cats[0]["id"], date.today(), 200000, "client", payee="Contractor A")
    co_cats = ledger.categories_for(p, "company")
    if co_cats:
        ledger.post_overhead(p, co_cats[0]["id"], date.today(), 30000, payee="Office")
    return sid


@pytest.mark.integration
@pytest.mark.parametrize("language", ["ar", "en"])
def test_pages_smoke_render_as_admin(admin, language):
    from streamlit.testing.v1 import AppTest

    sid = _seed(admin)
    for mod in PAGES:
        at = AppTest.from_function(_page_script, default_timeout=60)
        at.session_state["principal"] = admin
        at.session_state["lang"] = language
        at.session_state["_page_mod"] = mod
        at.session_state["exec_service_id"] = sid
        at.run()
        assert not at.exception, (mod, [e.value for e in at.exception])
        assert not at.error, (mod, [e.value for e in at.error])
        assert len(at.get("html")) > 0, mod
        markup = " ".join(str(getattr(h, "proto", "")) for h in at.get("html"))
        expect = {"app.ui.estimates": "v1", "app.ui.settlement": "Contractor A", "app.ui.overhead": "Office"}[mod]
        assert expect in markup, mod
