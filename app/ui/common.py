"""
Shared UI toolkit for every page.

* **Rendering** — HTML fragments that reproduce the HTML trial's markup (stat cards, panels, tables,
  empty states). All user data goes through :func:`esc`; numbers/dates go through :mod:`app.money` with
  the active language (Arabic-Indic digits in Arabic).
* **Actions** — :func:`run_action` wraps every write: domain errors become translated messages, network
  failures a retry hint, and an ambiguous COMMIT a "check before retrying" warning. Nothing leaks a traceback.
* **Idempotency** — :func:`form_token` gives each form instance a stable key until it succeeds, so a
  double-click or a retry after a dropped connection never posts twice.
* **Per-session cache** — :func:`cached` memoizes user-scoped reads in ``st.session_state`` (never global),
  invalidated when the database ``data_version`` changes (checked at most every few seconds).
"""

from __future__ import annotations

import html
import secrets
import time
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable

import streamlit as st
from sqlalchemy.exc import DBAPIError, IntegrityError, OperationalError

from app import db
from app.db import AmbiguousCommitError
from app.errors import DomainError
from app.i18n import lang, t
from app.logging_config import get_logger
from app.money import AmountError, fmt_date, fmt_datetime, fmt_int, fmt_number

log = get_logger("ui")

STYLES = Path(__file__).resolve().parents[1] / "styles"
VERSION_CHECK_SECONDS = 5.0


# ============================================================================ styles
@lru_cache(maxsize=2)
def _css(language: str) -> str:
    base = (STYLES / "daftar.css").read_text(encoding="utf-8")
    direction = (STYLES / ("rtl.css" if language == "ar" else "ltr.css")).read_text(encoding="utf-8")
    return f"<style>{base}{direction}</style>"


def inject_css() -> None:
    """One style tag per run (static files read once per process)."""
    st.html(_css(lang()))


# ============================================================================ formatting
def esc(value: Any) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def money(pt: int | None) -> str:
    """Amount + currency marker, as HTML: <bdi> keeps signs/digits in order inside RTL text."""
    return f'<bdi>{fmt_number(pt, lang())}</bdi><small>{esc(t("egp"))}</small>'


def money_text(pt: int | None) -> str:
    """Plain-text amount (for widgets/toasts)."""
    return f"{fmt_number(pt, lang())} {t('egp')}"


def num(n: int | None) -> str:
    return fmt_int(n, lang())


def date_(d, empty: str = "—") -> str:
    return fmt_date(d, lang(), empty)


def datetime_(ts, empty: str = "—") -> str:
    return fmt_datetime(ts, lang(), empty)


def label(row: dict | None, prefix: str = "name") -> str:
    """Bilingual catalogue label from ``<prefix>_ar`` / ``<prefix>_en`` keys."""
    if not row:
        return ""
    return row.get(f"{prefix}_{lang()}") or row.get(f"{prefix}_ar") or ""


def svc_label(row: dict | None, prefix: str = "name") -> str:
    """Service label: type name plus its project ("تصميم · فيلا الشروق") so two same-type services of different
    projects are told apart; plain type name for services outside a project."""
    base = label(row, prefix)
    project = (row or {}).get("project_name")
    return f"{base} · {project}" if project else base


PROJECT_TONE = {"planned": "slate", "started": "", "on_hold": "red", "waiting_client": "sand",
                "waiting_authority": "sand", "done": "", "cancelled": "red"}


def project_tag(status: str) -> str:
    """Coloured status chip for a project (shared by the client file and the client portal)."""
    return tag(t(f"pj_status_{status}"), PROJECT_TONE.get(status, ""))


# ============================================================================ HTML fragments
def html_block(markup: str) -> None:
    """Render trusted (already escaped) markup inside the prototype's scoped ``.ra`` class."""
    st.html(f'<div class="ra">{markup}</div>')


def empty(title: str, desc: str = "") -> str:
    return f'<div class="empty"><span>◇</span><h3>{esc(title)}</h3>{f"<p>{esc(desc)}</p>" if desc else ""}</div>'


def tag(text: str, tone: str = "") -> str:
    return f'<span class="tag {esc(tone)}">{esc(text)}</span>'


def stat(title: str, value: int | None, sub: str = "", tone: str = "", is_money: bool = True) -> str:
    """Summary card. ``value=None`` renders nothing — hidden numbers are never shown as zero."""
    if value is None:
        return ""
    shown = money(value) if is_money else num(value)
    if is_money and value < 0:
        tone = f"{tone} negative"
    return (f'<article class="stat {esc(tone)}"><span>{esc(title)}</span><strong>{shown}</strong>'
            f'{f"<p>{esc(sub)}</p>" if sub else ""}</article>')


def stats(cards: list[str]) -> None:
    cards = [c for c in cards if c]
    if cards:
        html_block(f'<div class="stats">{"".join(cards)}</div>')


def page_heading(eyebrow: str, title: str, desc: str = "") -> None:
    html_block(f'<div class="page-heading"><div><span class="eyebrow">{esc(eyebrow)}</span>'
               f'<h1>{esc(title)}</h1>{f"<p>{esc(desc)}</p>" if desc else ""}</div></div>')


def panel_head(title: str, right: str = "", sub: str = "", count: int | None = None) -> str:
    cnt = f'<span class="count">{num(count)}</span>' if count is not None else ""
    return (f'<div class="panel-head"><div><h2>{esc(title)}{cnt}</h2>{f"<p>{esc(sub)}</p>" if sub else ""}</div>'
            f'{right}</div>')


def dl(rows: list[tuple[str, str, bool]]) -> str:
    """Definition list for account panels: (label, value_html, highlight). Rows with value None are skipped."""
    items = "".join(f'<div class="{"highlight" if hl else ""}"><dt>{esc(k)}</dt><dd>{v}</dd></div>'
                    for k, v, hl in rows if v is not None)
    return f"<dl>{items}</dl>"


def table(headers: list[str], rows: list[list[str]], empty_html: str = "") -> str:
    """Simple prototype-style table; cells are trusted HTML (escape when building them)."""
    if not rows:
        return empty_html or empty(t("no_results"))
    head = "".join(f"<th>{esc(h)}</th>" for h in headers)
    body = "".join("<tr>" + "".join(f"<td>{c}</td>" for c in r) + "</tr>" for r in rows)
    return f'<div class="table-wrap"><table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>'


def credentials_box(username: str, password: str) -> str:
    """One-time credential handoff box (<bdi dir=ltr> keeps Latin text intact inside Arabic)."""
    return (f'<div class="creds"><div><span>{esc(t("username"))}</span><b><bdi dir="ltr">{esc(username)}</bdi></b></div>'
            f'<div><span>{esc(t("password"))}</span><b><bdi dir="ltr">{esc(password)}</bdi></b></div></div>')


# ============================================================================ flash + actions
def flash(message: str, icon: str = "✅") -> None:
    """Queue a toast for the next rerun (dialogs close on rerun, so toasts must survive it)."""
    st.session_state.setdefault("_flash", []).append((message, icon))


def show_flash() -> None:
    for msg, icon in st.session_state.pop("_flash", []):
        st.toast(msg, icon=icon)


def error_message(exc: BaseException) -> str:
    """Translate any exception into a safe, bilingual message (and log it without data)."""
    if isinstance(exc, (DomainError, AmountError)):
        return t(exc.code, **getattr(exc, "params", {}))
    if isinstance(exc, AmbiguousCommitError):
        log.error("ui.ambiguous_commit")
        return t("err_ambiguous_commit")
    if isinstance(exc, OperationalError):
        log.error("ui.network_error", exc_info=(type(exc), exc, None))
        return t("err_network")
    if isinstance(exc, IntegrityError):
        log.warning("ui.integrity_error", exc_info=(type(exc), exc, None))
        return t("err_db")
    if isinstance(exc, DBAPIError):
        # Trigger violations (append-only, frozen estimate…) surface as DB errors: show the rule message.
        log.warning("ui.db_error", exc_info=(type(exc), exc, None))
        return t("err_db")
    log.error("ui.unexpected_error", exc_info=(type(exc), exc, exc.__traceback__))
    return t("err_unexpected")


def run_action(fn: Callable[[], Any], success: str | None = None, *, show_error: bool = True,
               token_name: str | None = None) -> tuple[bool, Any]:
    """
    Execute a write and translate failures. On success: queue ``success`` toast, invalidate the session cache
    and rotate the form token ``token_name`` (so the next submission is a new request).
    """
    try:
        result = fn()
    except Exception as exc:  # noqa: BLE001 - the UI must never show a traceback
        if show_error:
            st.error(error_message(exc))
        else:
            error_message(exc)
        return False, None
    if success:
        flash(success)
    invalidate_cache()
    if token_name:
        reset_form_token(token_name)
    return True, result


def form_token(name: str) -> str:
    """Stable idempotency key for one form instance (same value across reruns until reset)."""
    key = f"_tok_{name}"
    if key not in st.session_state:
        st.session_state[key] = secrets.token_hex(16)
    return st.session_state[key]


def reset_form_token(name: str) -> None:
    st.session_state.pop(f"_tok_{name}", None)


# ============================================================================ per-session cache
def _fresh_version() -> None:
    """Clear this session's cache when the global data_version changed (1 cheap query per few seconds)."""
    now = time.monotonic()
    if now - st.session_state.get("_ver_checked", 0.0) < VERSION_CHECK_SECONDS:
        return
    st.session_state["_ver_checked"] = now
    try:
        version = db.current_version()
    except Exception:  # noqa: BLE001 - keep serving cached data while offline; next check retries
        log.warning("ui.version_check_failed")
        return
    if st.session_state.get("_ver") != version:
        st.session_state["_ver"] = version
        st.session_state["_cache"] = {}


def _key_part(value: Any) -> Any:
    """Hashable cache-key component.

    A Principal (holds dicts, so unhashable) is keyed by its user id: the cache is per
    session and any permission change is an audited write that bumps data_version, which
    clears the cache anyway. Other unhashables fall back to their repr.
    """
    if hasattr(value, "id") and hasattr(value, "role") and hasattr(value, "username"):
        return ("principal", value.id)
    try:
        hash(value)
        return value
    except TypeError:
        return repr(value)


def cached(name: str, loader: Callable[..., Any], *args, **kwargs) -> Any:
    """Memoize a user-scoped read in this session, keyed by name + arguments + data version."""
    _fresh_version()
    store: dict = st.session_state.setdefault("_cache", {})
    key = (name, tuple(_key_part(a) for a in args),
           tuple(sorted((k, _key_part(v)) for k, v in kwargs.items())))
    if key not in store:
        store[key] = loader(*args, **kwargs)
    return store[key]


def invalidate_cache() -> None:
    st.session_state["_cache"] = {}
    st.session_state["_ver_checked"] = 0.0


# ============================================================================ session helpers
def principal():
    """The authenticated :class:`app.permissions.Principal` for this rerun (set by streamlit_app.py)."""
    return st.session_state.get("principal")


def go(page_key: str, **state) -> None:
    """Navigate to a registered page (see streamlit_app.PAGES), optionally setting session state first."""
    for k, v in state.items():
        st.session_state[k] = v
    page = st.session_state.get("_pages", {}).get(page_key)
    if page is not None:
        st.switch_page(page)


def footer() -> None:
    html_block(f'<footer class="main-footer"><span>{esc(t("footer_left"))}</span>'
               f'<span>{esc(t("footer_right"))}</span></footer>')


def avatar_html(user_id: int, full_name: str) -> str:
    """The user's profile picture (cached per data version), or the first letter of the name."""
    from app import branding

    try:
        pic = cached("avatar", branding.get_avatar, user_id)
    except Exception:  # noqa: BLE001 - a missing picture must never break the shell
        log.warning("ui.avatar_load_failed")
        pic = None
    if pic:
        return f'<span class="avatar has-img"><img src="{esc(branding.data_uri(pic))}" alt=""></span>'
    return f'<span class="avatar">{esc((full_name or "?")[:1])}</span>'


def avatar_editor(p, user_id: int, full_name: str, key: str) -> None:
    """Upload / remove a profile picture for ``user_id`` (the domain allows self or admin)."""
    from app import branding

    st.markdown(f"#### {t('avatar_title')}")
    html_block(f'<div class="avatar-preview">{avatar_html(user_id, full_name)}</div>')
    st.caption(t("avatar_hint", mb=num(branding.MAX_UPLOAD_BYTES // (1024 * 1024))))
    # A fresh widget key after each save clears the uploader (popping the old key leaves the file shown).
    gen = st.session_state.get(f"{key}_gen", 0)
    upload = st.file_uploader(t("logo_choose"), type=list(branding.ACCEPTED_EXTENSIONS), key=f"{key}_file{gen}",
                              max_upload_size=branding.MAX_UPLOAD_BYTES // (1024 * 1024),
                              label_visibility="collapsed")
    save_col, remove_col = st.columns(2)
    if save_col.button(t("avatar_save"), type="primary", key=f"{key}_save", disabled=upload is None,
                       use_container_width=True):
        ok, _ = run_action(lambda: branding.set_avatar(p, user_id, upload.getvalue()), success=t("avatar_saved"))
        if ok:
            st.session_state[f"{key}_gen"] = gen + 1
            st.rerun()
    if remove_col.button(t("avatar_remove"), key=f"{key}_remove", use_container_width=True):
        ok, _ = run_action(lambda: branding.reset_avatar(p, user_id), success=t("saved"))
        if ok:
            st.rerun()


def brand_html(sub_key: str = "brand_sub") -> str:
    """Brand block (logo + name). The custom logo comes from the DB (cached per data version); otherwise the
    bundled default logo, and the ``د`` mark only if that file is missing."""
    from app import branding

    try:
        logo = cached("brand_logo", branding.get_logo)
    except Exception:  # noqa: BLE001 - a missing logo must never break the shell or the sign-in page
        log.warning("ui.logo_load_failed")
        logo = None
    uri = branding.data_uri(logo or branding.default_logo())
    mark = (f'<b class="brand-mark has-img"><img src="{esc(uri)}" alt=""></b>' if uri
            else '<b class="brand-mark">د</b>')
    return (f'<div class="brand">{mark}<span>{esc(t("brand"))}'
            f'<small>{esc(t(sub_key))}</small></span></div>')
