"""
"My account": every signed-in user (admin, employee or client) can see their profile, change their password
choose the interface language and set their profile picture (shown in the sidebar).

* Changing the password calls :func:`app.auth.change_password`, which revokes ALL sessions of the user (including
  this one) and returns a fresh session token. The new token replaces ``st.session_state["auth_token"]`` — the key
  the shell (``streamlit_app._authenticate``) verifies on every rerun — so the user stays signed in here while
  every other browser is signed out.
* Password fields live in a ``clear_on_submit`` form; nothing typed is logged or kept in session state.
* The language choice is stored on the user (:func:`app.accounts.set_own_language`) and applied immediately.
"""

from __future__ import annotations

import streamlit as st

from app import accounts, auth
from app.config import Settings
from app.i18n import t
from app.logging_config import get_logger
from app.ui.common import (avatar_editor, dl, error_message, esc, flash, html_block, num, page_heading, panel_head,
                           principal)

log = get_logger("ui.account")

LANG_CHOICES = ("ar", "en")
TOKEN_KEY = "auth_token"   # session handle verified by streamlit_app on every rerun (see app/ui/login.py)


def _profile(p) -> None:
    rows = [(t("full_name"), esc(p.full_name), True),
            (t("username"), f'<bdi dir="ltr">{esc(p.username)}</bdi>', False),
            (t("role"), esc(t("role_" + p.role)), False),
            (t("ua_language"), esc(t("ua_lang_" + (p.lang if p.lang in LANG_CHOICES else "ar"))), False)]
    if p.is_employee:
        scope = t("ua_scope_all") if p.client_scope == "all" else \
            t("ua_preview_scope_named", n=num(len(p.scoped_clients)))
        rows.append((t("ua_scope"), esc(scope), False))
    html_block(f'<section class="panel">{panel_head(t("ua_my_profile"))}'
               f'<div class="account-columns"><div>{dl(rows)}</div>'
               f'<div><h3>{esc(t("ua_profile_who_edits"))}</h3><p class="muted">{esc(t("ua_profile_who_edits_p"))}</p>'
               f'</div></div></section>')


def _on_language(p) -> None:
    """Persist the chosen language for this user and apply it from the next rerun on."""
    choice = st.session_state.get("ua_acc_lang")
    if choice not in LANG_CHOICES:
        return
    try:
        accounts.set_own_language(p, choice)
    except Exception as exc:  # noqa: BLE001 - the preference is optional; still switch for this session
        flash(error_message(exc), "⚠️")
    st.session_state["lang"] = choice


def _language(p) -> None:
    current = st.session_state.get("lang", p.lang if p.lang in LANG_CHOICES else "ar")
    # Keep the radio in sync when the language was switched from the sidebar button meanwhile.
    st.session_state["ua_acc_lang"] = current
    st.radio(t("ua_language"), LANG_CHOICES, horizontal=True,
             format_func=lambda c: t("ua_lang_" + c), key="ua_acc_lang", on_change=_on_language, args=(p,))


def _change_password(p) -> None:
    st.markdown(f"#### {t('change_password')}")
    st.caption(t("ua_pwd_hint", n=num(Settings.min_password_length())))
    with st.form("ua_change_password", clear_on_submit=True, border=True):
        old = st.text_input(t("old_password"), type="password", autocomplete="current-password", max_chars=128)
        new = st.text_input(t("new_password"), type="password", autocomplete="new-password", max_chars=128)
        confirm = st.text_input(t("confirm_password"), type="password", autocomplete="new-password", max_chars=128)
        submitted = st.form_submit_button(t("save"), type="primary")
    if not submitted:
        return
    if not old or not new:
        st.error(t("ua_pwd_required"))
        return
    if new != confirm:
        st.error(t("pwd_mismatch"))
        return
    try:
        token = auth.change_password(p, st.session_state.get(TOKEN_KEY), old, new)
    except Exception as exc:  # noqa: BLE001 - translated message only
        st.error(error_message(exc))
        return
    st.session_state[TOKEN_KEY] = token
    st.session_state["_cache"] = {}
    log.info("ui.password_changed")
    flash(t("password_changed"), "🔒")
    st.rerun()


def render() -> None:
    p = principal()
    if p is None:
        st.stop()
    page_heading(t("ua_account_eyebrow"), t("nav_account"), t("ua_account_p"))
    _profile(p)
    left, right = st.columns(2, gap="large")
    with left:
        _change_password(p)
    with right:
        st.markdown(f"#### {t('ua_language')}")
        st.caption(t("ua_language_hint"))
        _language(p)
        st.caption(t("ua_sessions_note"))
        avatar_editor(p, p.id, p.full_name, "ua_avatar")


__all__ = ["render"]
