"""
Daftar Al-Sharika (دفتر الشركة) — Streamlit entry point.

    streamlit run streamlit_app.py

Per rerun:
1. page config, correlation id, CSS for the active language (Arabic RTL / English LTR);
2. **session gate** — the opaque token in ``st.session_state`` (restored from a short-lived cookie after a
   browser refresh, see :mod:`app.ui.session_cookie`) is verified against ``auth_sessions`` on EVERY
   rerun (revocation, idle and absolute expiry take effect immediately) and the Principal is reloaded, so
   permission changes apply on the user's next click;
3. forced password change for temporary passwords;
4. ``st.navigation`` with only the pages this principal may open (hidden native menu; the prototype's green
   sidebar drives ``st.switch_page``). Every page and every domain call re-checks permissions server-side.
"""

from __future__ import annotations

import importlib
import time
from dataclasses import dataclass
from typing import Callable

import streamlit as st

st.set_page_config(page_title="دفتر الشركة · Company Ledger", page_icon="📒", layout="wide",
                   initial_sidebar_state="collapsed")

from sqlalchemy.exc import OperationalError  # noqa: E402

from app import auth  # noqa: E402
from app.config import ConfigError  # noqa: E402
from app.i18n import t  # noqa: E402
from app.logging_config import get_logger, new_correlation_id, set_correlation_id  # noqa: E402
from app.permissions import Principal  # noqa: E402
from app.ui import common, session_cookie  # noqa: E402
from app.ui.common import esc, html_block, num  # noqa: E402
from app.ui.login import after_login_effects, render_forced_change, render_login, sign_out  # noqa: E402

log = get_logger("app")


@dataclass(frozen=True)
class PageDef:
    key: str
    module: str
    func: str
    title_key: str
    icon: str
    visible: Callable[[Principal], bool]
    in_nav: bool = True


def _any(p: Principal, *pairs: tuple[str, str]) -> bool:
    return any(p.allows(mod, act) for mod, act in pairs)


# Order = sidebar order. ``visible`` decides both the menu entry and whether the page can be opened at all.
PAGES: list[PageDef] = [
    PageDef("dashboard", "app.ui.dashboard", "render", "nav_dashboard", "⌂", lambda p: p.is_staff),
    PageDef("clients", "app.ui.clients", "render", "nav_clients", "▤", lambda p: p.allows("clients", "read")),
    PageDef("search", "app.ui.search", "render", "nav_search", "⌕",
            lambda p: p.is_staff and p.allows("clients", "read")),
    PageDef("client", "app.ui.clients", "render_profile", "nav_client_file", "▤",
            lambda p: p.allows("clients", "read"), in_nav=False),
    PageDef("receipts", "app.ui.receipts", "render", "nav_receipts", "↙",
            lambda p: _any(p, ("fees_received", "read"), ("pass_through", "read"))),
    PageDef("expenses", "app.ui.expenses", "render", "nav_expenses", "◫", lambda p: p.allows("expenses", "read")),
    PageDef("estimates", "app.ui.estimates", "render", "nav_estimates", "▦", lambda p: p.allows("estimates", "read")),
    PageDef("settlement", "app.ui.settlement", "render", "nav_settlement", "⚖",
            lambda p: p.allows("settlement", "read")),
    PageDef("company", "app.ui.overhead", "render", "nav_company", "◈", lambda p: p.is_admin),   # company expenses
    PageDef("review", "app.ui.audit", "render_review", "nav_review", "✓", lambda p: p.is_admin),
    PageDef("audit", "app.ui.audit", "render_log", "nav_audit", "☰", lambda p: p.is_admin),
    PageDef("users", "app.ui.admin", "render_users", "nav_users", "⚙", lambda p: p.is_admin),
    PageDef("publication", "app.ui.admin", "render_publication", "nav_publication", "◐", lambda p: p.is_admin),
    PageDef("backup", "app.ui.admin", "render_backup", "nav_backup", "⛁", lambda p: p.is_admin),
    PageDef("portal", "app.ui.client_portal", "render", "nav_portal", "⌂", lambda p: p.is_client),
    PageDef("account", "app.ui.account", "render", "nav_account", "◉", lambda p: True),
]


def _runner(page: PageDef) -> Callable[[], None]:
    """Lazy import: a page module is only loaded when opened (faster cold start)."""

    def run() -> None:
        started = time.perf_counter()
        getattr(importlib.import_module(page.module), page.func)()
        log.debug("page.rendered", page=page.key, ms=round((time.perf_counter() - started) * 1000))

    run.__name__ = f"page_{page.key}"
    return run


def _toggle_language(p: Principal) -> None:
    new = "en" if st.session_state.get("lang", "ar") == "ar" else "ar"
    st.session_state["lang"] = new
    try:
        from app import accounts

        accounts.set_own_language(p, new)
    except Exception:  # noqa: BLE001 - a preference must never block the UI
        log.warning("ui.lang_persist_failed")


def _logo_editor(p: Principal) -> None:
    """Admin-only 📌 button laid over the logo (shown on hover via CSS) → upload a new logo or restore default."""
    from app import branding

    with st.popover("📌", key="logo_pin", help=t("logo_change")):
        st.markdown(f"**{t('logo_change')}**")
        st.caption(t("logo_hint", mb=num(branding.MAX_UPLOAD_BYTES // (1024 * 1024))))
        upload = st.file_uploader(t("logo_choose"), type=list(branding.ACCEPTED_EXTENSIONS), key="logo_file",
                                  max_upload_size=branding.MAX_UPLOAD_BYTES // (1024 * 1024), label_visibility="collapsed")
        if upload is not None:
            st.image(upload.getvalue(), width=72)
        save_col, reset_col = st.columns(2)
        if save_col.button(t("logo_save"), type="primary", key="logo_save", disabled=upload is None,
                           use_container_width=True):
            try:
                branding.set_logo(p, upload.getvalue())
            except Exception as exc:  # noqa: BLE001 - translated message only
                st.error(common.error_message(exc))
            else:
                common.invalidate_cache()
                st.session_state.pop("logo_file", None)
                common.flash(t("logo_saved"), "🖼️")
                st.rerun()
        if reset_col.button(t("logo_reset"), key="logo_reset", use_container_width=True):
            try:
                branding.reset_logo(p)
            except Exception as exc:  # noqa: BLE001
                st.error(common.error_message(exc))
            else:
                common.invalidate_cache()
                st.rerun()


def _sidebar(p: Principal, visible: list[PageDef], current: str, pages: dict) -> None:
    with st.container(key="sidebar"):
        with st.container(key="brand_box"):
            html_block(common.brand_html())
            if p.is_admin:
                _logo_editor(p)
        html_block(f'<span class="nav-label">{esc(t("workspace"))}</span>')
        pending = 0
        if p.is_admin:
            from app import audit

            pending = common.cached("pending_reviews", audit.pending_review_count, p)
        # Nav buttons get their own container so mobile CSS can turn them into a horizontal scroll strip.
        with st.container(key="sb_nav"):
            for page in visible:
                if not page.in_nav:
                    continue
                title = t(page.title_key)
                if page.key == "expenses" and p.record_scope("expenses") == "own":
                    title = t("nav_my_expenses")
                text = f"{page.icon}\u2003{title}"
                if page.key == "review" and pending:
                    text += f"  ·  {num(pending)}"
                active = current == page.key or (current == "client" and page.key == "clients")
                if st.button(text, key=f"nav_{page.key}", type="primary" if active else "secondary",
                             use_container_width=True):
                    st.switch_page(pages[page.key])
        with st.container(key="sb_bottom"):
            html_block(f'<div class="local-status"><i></i>{esc(t("online"))}</div>'
                       f'<div class="sb-user">{common.avatar_html(p.id, p.full_name)}'
                       f'<span><b>{esc(p.full_name)}</b><small>{esc(t("role_" + p.role))} · '
                       f'<bdi>{esc(p.username)}</bdi></small></span></div>')
            st.button(f"🌐\u2003{t('lang_toggle')}", key="lang_btn", on_click=_toggle_language, args=(p,),
                      use_container_width=True)
            st.button(f"↪\u2003{t('logout')}", key="logout_btn", on_click=sign_out, use_container_width=True)


def _topbar(p: Principal, title: str) -> None:
    crumb = esc(title)
    extra = st.session_state.get("_crumb")
    if extra:
        crumb += f"<i>/</i>{esc(extra)}"
    html_block(f'<header class="topbar"><span>{esc(t("company"))} <i>/</i> {crumb}</span>'
               f'<span class="pill">{esc(t("role_" + p.role))}</span></header>')


def _quick_search(pages: dict) -> None:
    """Search box under the top bar on every staff page: Enter → the Search page with the query filled in.

    Runs before ``nav.run()``, so writing the search page's widget key ``sr_q`` is allowed in this run.
    """
    with st.form("qs_form", clear_on_submit=True, border=False):
        box, go = st.columns([6, 1], vertical_alignment="bottom")
        q = box.text_input(t("sr_label"), placeholder=t("sr_quick_ph"), label_visibility="collapsed",
                           max_chars=120, key="qs_q")
        submitted = go.form_submit_button("⌕", help=t("sr_label"), use_container_width=True)
    if submitted and (q or "").strip():
        st.session_state["sr_q"] = q.strip()
        log.info("ui.quick_search")
        st.switch_page(pages["search"])


def _authenticate() -> Principal | None:
    """Principal of the session handle in ``st.session_state`` or — after a browser refresh — in the cookie."""
    token = st.session_state.get("auth_token")
    restored = False
    if not token:
        token = session_cookie.restore_token()
        if not token:
            return None
        restored = True
    p = auth.validate_session(token)
    if p is None:
        log.info("session.invalid_or_expired", restored=restored)
        sign_out()
        st.session_state["_expired"] = True
        return None
    if restored:
        st.session_state["auth_token"] = token
        if p.lang in ("ar", "en"):
            st.session_state["lang"] = p.lang
        log.info("session.restored_after_refresh")
    return p


def main() -> None:
    set_correlation_id(new_correlation_id())
    st.session_state.setdefault("lang", "ar")
    common.inject_css()

    p = _authenticate()
    session_cookie.apply_pending_clear()
    if p is None:
        render_login()
        return
    session_cookie.remember(st.session_state["auth_token"])   # every rerun = activity: slide the idle window
    st.session_state["principal"] = p
    if p.must_change_password:
        render_forced_change(p)
        return

    visible = [pg for pg in PAGES if pg.visible(p)]
    pages = {pg.key: st.Page(_runner(pg), title=t(pg.title_key), url_path=pg.key,
                             default=(pg.key == ("portal" if p.is_client else "dashboard")))
             for pg in visible}
    st.session_state["_pages"] = pages
    nav = st.navigation(list(pages.values()), position="hidden")
    current = next((pg for pg in visible if nav.url_path == pg.key), visible[0])
    st.session_state["_crumb"] = st.session_state.get("_crumb") if current.key == "client" else None

    with st.container(key="app_shell"):
        side, main_col = st.columns([1, 5], gap="small")
        with side:
            _sidebar(p, visible, current.key, pages)
        with main_col, st.container(key="main"):
            _topbar(p, t(current.title_key))
            if "search" in pages and current.key != "search":
                with st.container(key="qs_form_box"):
                    _quick_search(pages)
            with st.container(key="workspace"):
                nav.run()
                common.footer()
    after_login_effects()
    common.show_flash()


try:
    main()
except (OperationalError, ConfigError) as exc:
    log.error("app.unavailable", exc_info=(type(exc), exc, None))
    st.error(t("err_network") if isinstance(exc, OperationalError) else t("err_config"))
    if st.button("↻ " + t("retry")):
        st.rerun()
except Exception as exc:  # noqa: BLE001
    # st.rerun()/st.stop()/switch_page use control-flow exceptions which must propagate.
    if type(exc).__name__ in ("RerunException", "StopException", "RerunData"):
        raise
    log.error("app.unhandled", exc_info=(type(exc), exc, exc.__traceback__))
    st.error(t("err_unexpected"))
