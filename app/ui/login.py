"""
Sign-in and the forced first-login password change.

Security notes (contract §5):
* No public sign-up and no quick-login/demo buttons. Failure messages are generic.
* The session handle lives in ``st.session_state`` and in a short-lived first-party cookie
  (:mod:`app.ui.session_cookie`), so a browser refresh keeps the user signed in until the session has been
  idle for ``SESSION_IDLE_MINUTES`` (default 10). Never in the URL.
* Accounts created or reset by an admin carry a temporary password: until it is changed, the user only
  sees the change-password screen (enforced server-side too: ``Principal.must_change_password``).
* Fatma (فاطمة) gets balloons after signing in 🎈.
"""

from __future__ import annotations

import streamlit as st

from app import auth
from app.i18n import t
from app.logging_config import get_logger
from app.ui import session_cookie
from app.ui.common import brand_html, error_message, esc, html_block

log = get_logger("ui.login")


def _lang_switch() -> None:
    st.session_state["lang"] = "en" if st.session_state.get("lang", "ar") == "ar" else "ar"


def _story() -> None:
    html_block(
        f'<section class="login-story">{brand_html("brand_login_sub")}'
        f'<div><span class="eyebrow">{esc(t("login_eyebrow"))}</span><h1>{t("login_h1")}</h1>'
        f'<p>{esc(t("login_p"))}</p><div class="story-tags"><span>{esc(t("tag_clients"))}</span>'
        f'<span>{esc(t("tag_expenses"))}</span><span>{esc(t("tag_receipts"))}</span></div></div>'
        f'<footer>{esc(t("login_footer"))}</footer></section>')


def _sign_in(username: str, password: str) -> None:
    try:
        result = auth.login(username, password)
    except Exception as exc:  # noqa: BLE001 - translated (generic) message only
        st.error(error_message(exc))
        return
    p = result.principal
    st.session_state["auth_token"] = result.token
    if p.lang in ("ar", "en"):
        st.session_state["lang"] = p.lang
    st.session_state["_welcome"] = p.full_name
    st.session_state["_celebrate"] = auth.is_celebration_user(p.username, p.full_name)
    st.session_state["_cache"] = {}
    st.rerun()


def render_login() -> None:
    with st.container(key="login_shell"):
        story, form = st.columns([1.05, 1], gap="small")
        with story:
            _story()
        with form, st.container(key="login_form"):
            st.button(f"🌐 {t('lang_toggle')}", key="login_lang", on_click=_lang_switch, type="tertiary")
            html_block(f'<div class="login-head"><span class="pill">{esc(t("login_pill"))}</span>'
                       f'<h2>{esc(t("login_title"))}</h2><p class="muted">{esc(t("login_hint"))}</p></div>')
            if st.session_state.pop("_expired", False):
                st.info(t("session_expired"))
            with st.form("login", border=False):
                username = st.text_input(t("username"), autocomplete="username", max_chars=60, key="login_user")
                password = st.text_input(t("password"), type="password", autocomplete="current-password",
                                         max_chars=128, key="login_pwd")
                submitted = st.form_submit_button(t("login_btn"), type="primary", use_container_width=True)
            if submitted:
                if username.strip() and password:
                    _sign_in(username, password)
                else:
                    st.error(t("login_failed"))
            html_block(f'<p class="login-note">{esc(t("login_note"))}</p>')


def render_forced_change(principal) -> None:
    """First login (or after an admin reset): the user must choose a new password before anything else."""
    with st.container(key="login_shell"):
        story, form = st.columns([1.05, 1], gap="small")
        with story:
            _story()
        with form, st.container(key="login_form"):
            st.button(f"🌐 {t('lang_toggle')}", key="force_lang", on_click=_lang_switch, type="tertiary")
            html_block(f'<div class="login-head"><span class="pill">{esc(t("change_password"))}</span>'
                       f'<h2>{esc(t("force_change_title", name=principal.full_name))}</h2>'
                       f'<p class="muted">{esc(t("force_change_p"))}</p></div>')
            with st.form("force_change", border=False):
                old = st.text_input(t("temp_password_label"), type="password", autocomplete="current-password",
                                    max_chars=128)
                new = st.text_input(t("new_password"), type="password", autocomplete="new-password", max_chars=128)
                confirm = st.text_input(t("confirm_password"), type="password", autocomplete="new-password",
                                        max_chars=128)
                submitted = st.form_submit_button(t("save"), type="primary", use_container_width=True)
            if submitted:
                if new != confirm:
                    st.error(t("pwd_mismatch"))
                    return
                try:
                    token = auth.change_password(principal, st.session_state.get("auth_token"), old, new)
                except Exception as exc:  # noqa: BLE001
                    st.error(error_message(exc))
                    return
                st.session_state["auth_token"] = token
                st.session_state["_flash"] = [(t("password_changed"), "🔒")]
                st.rerun()
            st.button(t("logout"), key="force_logout", on_click=sign_out, type="tertiary")


def sign_out() -> None:
    """Revoke the server-side session and clear everything user-specific from this browser session."""
    token = st.session_state.get("auth_token")
    try:
        if token:
            auth.logout(token)
    except Exception:  # noqa: BLE001 - signing out locally must always work
        log.warning("ui.logout_revoke_failed")
    keep_lang = st.session_state.get("lang", "ar")
    for key in list(st.session_state.keys()):
        del st.session_state[key]
    st.session_state["lang"] = keep_lang
    session_cookie.request_clear()


def after_login_effects() -> None:
    """One-shot effects right after signing in: welcome toast and Fatma's balloons."""
    name = st.session_state.pop("_welcome", None)
    if name:
        st.toast(t("welcome_back", name=name), icon="👋")
    if st.session_state.pop("_celebrate", False):
        st.balloons()
