"""
Admin / audit / portal / account pages: import check (unit) and Streamlit AppTest smoke + key flows
(integration, real PostgreSQL via ``DAFTAR_TEST_DATABASE_URL``).

The AppTest script renders ONE page function with a prepared ``st.session_state`` (principal, language,
auth token), which is exactly what ``streamlit_app.py`` provides before ``nav.run()``.
"""

from __future__ import annotations

import importlib

import pytest
from sqlalchemy import text

PAGES = ("app.ui.admin", "app.ui.audit", "app.ui.client_portal", "app.ui.account")
ADMIN_PW = "Admin-Secret-2026"
NEW_PW = "Garden-Window-77"


# ----------------------------------------------------------------------------- unit
@pytest.mark.parametrize("name", PAGES)
def test_page_modules_import(name):
    mod = importlib.import_module(name)
    for fn in getattr(mod, "__all__", ()):
        assert callable(getattr(mod, fn)) or isinstance(getattr(mod, fn), (tuple, str))


def test_audit_diff_is_readable():
    from app.ui.audit import diff_rows

    rows = diff_rows({"amount_pt": 12550, "note": "a"}, {"amount_pt": 12550, "note": "b", "flag": True})
    by_key = {r[0]: r for r in rows}
    assert by_key["amount_pt"][1] == by_key["amount_pt"][2] and "125.50" in by_key["amount_pt"][1]
    assert by_key["amount_pt"][3] is False and by_key["note"][3] is True
    assert by_key["flag"][1] == "—" and by_key["flag"][3] is True
    assert diff_rows(None, None) == []


# ----------------------------------------------------------------------------- AppTest helpers
def _script():
    import importlib as _il

    import streamlit as _st

    _mod, _fn = _st.session_state["_target"]
    getattr(_il.import_module(_mod), _fn)()


def _app(target: tuple[str, str], principal, **state):
    from streamlit.testing.v1 import AppTest

    at = AppTest.from_function(_script, default_timeout=60)
    at.session_state["_target"] = target
    at.session_state["principal"] = principal
    at.session_state["lang"] = "en"
    for k, v in state.items():
        at.session_state[k] = v
    return at.run()


def _ok(at):
    assert not at.exception, [e.message for e in at.exception]
    assert not at.error, [e.value for e in at.error]
    return at


def _button(at, label: str):
    matches = [b for b in at.button if b.label == label]
    assert matches, f"button {label!r} not found in {[b.label for b in at.button]}"
    return matches[0]


def _html(at) -> str:
    return "".join(getattr(e.proto, "body", "") for e in at.get("html"))


@pytest.fixture(autouse=True)
def _english():
    """AppTest applies widget ``format_func`` in the test thread (no session) — pin the language there too."""
    from app.i18n import set_lang_override

    set_lang_override("en")
    yield
    set_lang_override(None)


@pytest.fixture()
def real_admin(pg, admin):
    from app import auth

    with pg.begin() as c:
        c.execute(text("UPDATE users SET password_hash = :h WHERE id = :i"),
                  {"h": auth.hash_password(ADMIN_PW), "i": admin.id})
    return admin


@pytest.fixture()
def employee(pg, company_id):
    from app import auth
    from tests.conftest import make_user

    uid = make_user(pg, "khalid", "employee", client_scope="named", full_name="Khalid")
    with pg.connect() as c:
        return auth.load_principal(c, uid)


@pytest.fixture()
def client_account(pg, real_admin):
    from app import accounts, auth

    out = accounts.provision_client(real_admin, name="Test Client", plot_number="12")
    with pg.connect() as c:
        return out, auth.load_principal(c, out["user_id"])


# ----------------------------------------------------------------------------- integration
@pytest.mark.integration
def test_users_page_permission_editor_saves(real_admin, employee, client_account):
    from app import accounts

    at = _ok(_app(("app.ui.admin", "render_users"), real_admin))
    at.selectbox(key="ua_selected_user").set_value(employee.id).run()
    _ok(at)
    uid = employee.id
    at.radio(key=f"perm{uid}_scope").set_value("all").run()
    at.selectbox(key=f"perm{uid}_preset").set_value("expense_recorder").run()
    at.button(key=f"perm{uid}_preset_btn").click().run()
    _ok(at)
    assert at.checkbox(key=f"perm{uid}_expenses_create").value is True
    assert at.checkbox(key=f"perm{uid}_expenses_own").value is True
    assert "Own entries only" in _html(at)          # live preview reflects the draft before saving
    at.text_input(key=f"perm{uid}_reauth").input(ADMIN_PW)
    _button(at, "Save permissions →").click().run()
    _ok(at)
    access = accounts.get_employee_access(real_admin, uid)
    assert access["scope"] == "all"
    assert access["defaults"]["expenses"].create and access["defaults"]["expenses"].record_scope == "own"
    assert "fees_received" not in access["defaults"]


@pytest.mark.integration
def test_users_page_reset_shows_password_once(pg, real_admin, employee):
    at = _ok(_app(("app.ui.admin", "render_users"), real_admin))
    at.selectbox(key="ua_selected_user").set_value(employee.id).run()
    at.text_input(key=f"ua_reset_reauth_{employee.id}").input(ADMIN_PW)
    _button(at, "Issue new temporary password").click().run()
    _ok(at)
    assert 'class="creds"' in _html(at)
    with pg.connect() as c:
        assert c.execute(text("SELECT must_change_password FROM users WHERE id = :i"), {"i": employee.id}).scalar()
    at.run()                                         # any next interaction: the secret is gone
    assert 'class="creds"' not in _html(at)


@pytest.mark.integration
def test_publication_and_backup_pages(real_admin, client_account):
    from app import accounts

    out, _ = client_account
    at = _ok(_app(("app.ui.admin", "render_publication"), real_admin))
    at.selectbox(key="ua_pub_client").set_value(out["client_id"]).run()
    _ok(at)
    assert out["username"] in _html(at)
    at = _ok(_app(("app.ui.admin", "render_backup"), real_admin))
    at.button(key="ua_bk_create").click().run()
    _ok(at)
    name, data = at.session_state["ua_backup_file"]
    assert name.endswith(".zip") and data[:2] == b"PK"
    assert accounts.get_portal_defaults()                            # page left the defaults readable


@pytest.mark.integration
def test_review_and_log_pages(real_admin, employee):
    from app import accounts, audit

    accounts.set_own_language(employee, "en")        # employee change -> flagged for review
    assert audit.pending_review_count(real_admin) == 1
    at = _ok(_app(("app.ui.audit", "render_review"), real_admin))
    at.checkbox(key="ua_rv_all").check()
    _button(at, "Mark selected as reviewed ✓").click().run()
    _ok(at)
    assert audit.pending_review_count(real_admin) == 0
    at = _ok(_app(("app.ui.audit", "render_log"), real_admin))
    at.button(key="ua_verify_chain").click().run()
    _ok(at)
    assert any("Log intact" in s.value for s in at.success)


@pytest.mark.integration
def test_portal_and_account_pages(real_admin, client_account):
    from app import auth

    _, client_p = client_account
    _ok(_app(("app.ui.client_portal", "render"), client_p))
    token = auth.login("admin1", ADMIN_PW).token
    at = _ok(_app(("app.ui.account", "render"), real_admin, auth_token=token))
    at.text_input[0].input(ADMIN_PW)
    at.text_input[1].input(NEW_PW)
    at.text_input[2].input(NEW_PW)
    _button(at, "Save →").click().run()
    _ok(at)
    assert at.session_state["auth_token"] != token
    assert auth.validate_session(token) is None and auth.validate_session(at.session_state["auth_token"])
