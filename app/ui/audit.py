"""
Admin audit pages: the review queue of changes made by employee/client accounts and the append-only log.

* **Review is informational** (owner extra #2): marking an event "reviewed" only records that the admin saw it
  (``audit_reviews``). It never approves, blocks or undoes the change — corrections are separate ledger entries.
* **The log cannot be edited from here** (or anywhere in the app): ``audit_events`` is append-only in the
  database. The "verify integrity" button recomputes the SHA-256 hash chain (:func:`app.audit.verify_chain`)
  and reports the first broken link, which also exposes tampering done directly in the database.
* Before/after payloads are rendered as a readable field-by-field diff. Amount fields (``*_pt``) are shown as
  EGP; nested values as compact JSON. Secrets never reach audit payloads (scrubbed in :mod:`app.tx`).
"""

from __future__ import annotations

import json
from datetime import date, datetime, time, timedelta
from typing import Any

import streamlit as st

from app import accounts, reports
from app import audit as audit_log
from app.config import CAIRO
from app.i18n import catalog, lang, t
from app.logging_config import get_logger
from app.ui.common import (cached, datetime_, esc, flash, html_block, money_text, num, page_heading, panel_head, principal,
                           run_action, table, tag)

log = get_logger("ui.audit")

PAGE_SIZE = 100
LOG_CURSOR = "ua_log_before_seq"      # keyset cursor of the log browser (None = newest page)
LOG_FILTER_SIG = "ua_log_filter_sig"  # resets the cursor when filters change


# ============================================================================ helpers
def pcached(name: str, loader, p, *args, **kwargs):
    """Per-session cache keyed by principal id (``Principal`` itself is unhashable)."""
    return cached(f"{name}@{p.id}", lambda *a, **kw: loader(p, *a, **kw), *args, **kwargs)


def _admin_or_stop():
    p = principal()
    if p is None or not p.is_admin:
        st.error(t("err_admin_only"))
        st.stop()
    return p


def action_label(code: str | None) -> str:
    """Translated action name when the catalogue has one (``ua_ev_<code>``), else the technical code."""
    if not code:
        return "—"
    key = "ua_ev_" + code.replace(".", "_")
    return t(key) if key in catalog(lang()) else code


def _who(ev: dict) -> str:
    if ev.get("actor_username"):
        role = t("role_" + ev["actor_role"]) if ev.get("actor_role") in ("admin", "employee", "client") else \
            (ev.get("actor_role") or "")
        return f'{esc(ev.get("actor_name") or "")} <small><bdi dir="ltr">{esc(ev["actor_username"])}</bdi> · {esc(role)}</small>'
    return esc(t("ua_system"))


def _client(ev: dict) -> str:
    if ev.get("file_number") is None:
        return "—"
    return f'{esc(num(ev["file_number"]))} · {esc(ev.get("client_name") or "")}'


def fmt_value(key: str, value: Any) -> str:
    """Readable rendering of one payload value (plain text; caller escapes)."""
    if value is None:
        return "—"
    if isinstance(value, bool):
        return t("rp_yes") if value else t("ua_no")
    if isinstance(value, int) and str(key).endswith("_pt"):
        return money_text(value)
    if isinstance(value, (dict, list)):
        text = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
    else:
        text = str(value)
    return text if len(text) <= 400 else text[:400] + "…"


def diff_rows(before: Any, after: Any) -> list[tuple[str, str, str, bool]]:
    """``(field, before, after, changed)`` for every key of the before/after payloads."""
    if not isinstance(before, dict) and not isinstance(after, dict):
        if before is None and after is None:
            return []
        return [(t("ua_value"), fmt_value("", before), fmt_value("", after), before != after)]
    b = before if isinstance(before, dict) else {}
    a = after if isinstance(after, dict) else {}
    keys = list(dict.fromkeys([*b.keys(), *a.keys()]))
    return [(k, fmt_value(k, b.get(k)), fmt_value(k, a.get(k)), b.get(k) != a.get(k)) for k in keys]


def diff_html(ev: dict) -> str:
    rows = [[f'<bdi dir="ltr">{esc(k)}</bdi>' + (" " + tag(t("ua_changed"), "sand") if ch else ""),
             f'<bdi>{esc(bv)}</bdi>', f'<bdi>{esc(av)}</bdi>']
            for k, bv, av, ch in diff_rows(ev.get("before"), ev.get("after"))]
    body = table([t("ua_field"), t("ua_before"), t("ua_after")], rows,
                 empty_html=f'<p class="muted" style="padding:10px 24px">{esc(t("ua_no_payload"))}</p>')
    reason = (f'<p class="muted" style="padding:8px 24px"><b>{esc(t("rp_col_reason"))}:</b> {esc(ev["reason"])}</p>'
              if ev.get("reason") else "")
    return body + reason


def event_head(ev: dict) -> str:
    entity = f'{esc(ev.get("entity_type") or "")}{" #" + esc(ev["entity_id"]) if ev.get("entity_id") else ""}'
    return (f'<div class="panel-head"><div><h2>{esc(action_label(ev["action"]))} '
            f'<small class="file-chip"><bdi dir="ltr">#{esc(num(ev["seq"]))}</bdi></small></h2>'
            f'<p>{_who(ev)} · {esc(datetime_(ev["occurred_at"]))} · {_client(ev)} · <bdi dir="ltr">{entity}</bdi></p>'
            f'</div></div>')


def _day_start(d: date | None) -> datetime | None:
    return datetime.combine(d, time.min, tzinfo=CAIRO) if d else None


def _user_options(p, roles: tuple[str, ...]) -> tuple[list[int | None], dict[int, dict]]:
    users = [u for u in pcached("ua_users", accounts.list_users, p) if u["role"] in roles]
    return [None, *[u["id"] for u in users]], {u["id"]: u for u in users}


def _client_options(p) -> tuple[list[int | None], dict[int, dict]]:
    clients = pcached("ua_clients", reports.client_directory, p, "", True, 1000)
    return [None, *[c["id"] for c in clients]], {c["id"]: c for c in clients}


def _user_fmt(by_id: dict[int, dict]):
    return lambda u: t("filter_all") if u is None else f"{by_id[u]['username']} — {by_id[u]['full_name']}"


def _client_fmt(by_id: dict[int, dict]):
    return lambda c: t("filter_all") if c is None else f"{num(by_id[c]['file_number'])} · {by_id[c]['name']}"


# ============================================================================ review queue
def render_review() -> None:
    """Unreviewed changes by employee/client accounts; the admin marks them seen (never undoes them)."""
    p = _admin_or_stop()
    page_heading(t("ua_audit_eyebrow"), t("nav_review"), t("ua_review_p"))

    u_opts, u_by = _user_options(p, ("employee", "client"))
    c_opts, c_by = _client_options(p)
    f1, f2 = st.columns(2)
    actor = f1.selectbox(t("col_user"), u_opts, format_func=_user_fmt(u_by), key="ua_rv_user")
    client = f2.selectbox(t("filter_client"), c_opts, format_func=_client_fmt(c_by), key="ua_rv_client")

    queue = pcached("ua_review_queue", audit_log.review_queue, p, PAGE_SIZE, actor, client)
    total = pcached("ua_review_count", audit_log.pending_review_count, p)
    html_block(f'<div class="warn-banner">{esc(t("ua_review_info", n=num(total)))}</div>')
    if not queue:
        html_block(f'<section class="panel">{panel_head(t("nav_review"))}'
                   f'<div class="empty"><span>✓</span><h3>{esc(t("ua_review_empty"))}</h3></div></section>')
        return

    with st.form("ua_review_form", border=False):
        select_all = st.checkbox(t("ua_select_all", n=num(len(queue))), key="ua_rv_all")
        for ev in queue:
            with st.container(border=True):
                html_block(event_head(ev) + diff_html(ev))
                st.checkbox(t("ua_mark_this"), key=f"ua_rv_{ev['id']}")
        note = st.text_input(t("ua_review_note"), max_chars=300, placeholder=t("ua_review_note_ph"))
        submitted = st.form_submit_button(t("ua_mark_reviewed"), type="primary")
    if submitted:
        ids = [ev["id"] for ev in queue if select_all or st.session_state.get(f"ua_rv_{ev['id']}")]
        ok, count = run_action(lambda: audit_log.mark_reviewed(p, ids, note))
        if ok:
            for ev in queue:
                st.session_state.pop(f"ua_rv_{ev['id']}", None)
            st.session_state.pop("ua_rv_all", None)
            flash(t("ua_reviewed_n", n=num(count)))
            st.rerun()


# ============================================================================ log browser
def render_log() -> None:
    """Append-only activity log with filters, per-client history and hash-chain verification."""
    p = _admin_or_stop()
    page_heading(t("ua_audit_eyebrow"), t("nav_audit"), t("ua_log_p"))
    _integrity_panel()
    tab_log, tab_client = st.tabs([t("ua_tab_log"), t("ua_tab_client_history")])
    with tab_log:
        _log_browser(p)
    with tab_client:
        _client_history(p)


def _integrity_panel() -> None:
    c1, c2 = st.columns([3, 1], vertical_alignment="center")
    c1.caption(t("ua_verify_hint"))
    if c2.button(t("ua_verify_btn"), key="ua_verify_chain", use_container_width=True):
        ok, report = run_action(audit_log.verify_chain)
        if ok:
            if report.ok:
                st.success(t("ua_verify_ok", n=num(report.checked)))
            else:
                st.error(t("ua_verify_bad", seq=num(report.first_bad_seq or 0), n=num(report.checked),
                           problem=t("ua_chain_" + (report.problem or "head"))))
            log.info("ui.audit_verified", ok=report.ok, checked=report.checked)


def _log_browser(p) -> None:
    u_opts, u_by = _user_options(p, ("admin", "employee", "client"))
    c_opts, c_by = _client_options(p)
    f1, f2, f3 = st.columns(3)
    client = f1.selectbox(t("filter_client"), c_opts, format_func=_client_fmt(c_by), key="ua_log_client")
    actor = f2.selectbox(t("col_user"), u_opts, format_func=_user_fmt(u_by), key="ua_log_user")
    action = f3.text_input(t("ua_action_filter"), key="ua_log_action", max_chars=60,
                           placeholder=t("ua_action_filter_ph")).strip()
    f4, f5, f6 = st.columns(3)
    d_from = f4.date_input(t("filter_from"), value=None, key="ua_log_from", format="DD/MM/YYYY")
    d_to = f5.date_input(t("filter_to"), value=None, key="ua_log_to", format="DD/MM/YYYY")
    only_open = f6.toggle(t("ua_only_unreviewed"), key="ua_log_open")

    sig = (client, actor, action, d_from, d_to, only_open)
    if st.session_state.get(LOG_FILTER_SIG) != sig:
        st.session_state[LOG_FILTER_SIG] = sig
        st.session_state[LOG_CURSOR] = None
    before = st.session_state.get(LOG_CURSOR)
    filters = {"client_id": client, "actor_id": actor, "action_prefix": action or None,
               "only_unreviewed": only_open, "date_from": _day_start(d_from),
               "date_to": _day_start(d_to + timedelta(days=1)) if d_to else None,
               "limit": PAGE_SIZE, "before_seq": before}
    events = pcached("ua_events", audit_log.events, p, **filters)
    _events_table(events)

    n1, n2 = st.columns(2)
    if before is not None and n1.button(t("ua_newest"), key="ua_log_newest"):
        st.session_state[LOG_CURSOR] = None
        st.rerun()
    if len(events) == PAGE_SIZE and n2.button(t("ua_older"), key="ua_log_older"):
        st.session_state[LOG_CURSOR] = events[-1]["seq"]
        st.rerun()
    _event_detail(events, "ua_log_detail")


def _events_table(events: list[dict]) -> None:
    rows = []
    for ev in events:
        if ev.get("reviewed_at"):
            state = tag(t("ua_reviewed"), "")
        elif ev.get("needs_review"):
            state = tag(t("ua_needs_review"), "sand")
        else:
            state = ""
        rows.append([f'<bdi dir="ltr">{esc(num(ev["seq"]))}</bdi>', esc(datetime_(ev["occurred_at"])), _who(ev),
                     esc(action_label(ev["action"])), _client(ev), esc(ev.get("reason") or ""), state])
    html_block(f'<section class="panel">{panel_head(t("ua_events"), count=len(events))}'
               f'{table(["#", t("col_when"), t("col_user"), t("col_action"), t("col_client"), t("rp_col_reason"), t("ua_status")], rows)}'
               f'</section>')


def _event_detail(events: list[dict], key: str) -> None:
    """Pick one event of the current page to see its before/after diff (and review note if any)."""
    if not events:
        return
    by_id = {ev["id"]: ev for ev in events}
    eid = st.selectbox(t("ua_event_detail"), list(by_id), index=None, placeholder=t("choose"), key=key,
                       format_func=lambda i: f"#{by_id[i]['seq']} · {action_label(by_id[i]['action'])} · "
                                             f"{datetime_(by_id[i]['occurred_at'])}")
    if eid is None:
        return
    ev = by_id[eid]
    review = ""
    if ev.get("reviewed_at"):
        review = (f'<p class="muted" style="padding:8px 24px">{esc(t("ua_reviewed_at", when=datetime_(ev["reviewed_at"])))}'
                  f'{" · " + esc(ev["review_note"]) if ev.get("review_note") else ""}</p>')
    html_block(f'<section class="panel">{event_head(ev)}{diff_html(ev)}{review}</section>')


def _client_history(p) -> None:
    c_opts, c_by = _client_options(p)
    cid = st.selectbox(t("filter_client"), c_opts[1:], index=None, placeholder=t("choose"), key="ua_hist_client",
                       format_func=_client_fmt(c_by))
    if cid is None:
        st.caption(t("ua_history_hint"))
        return
    history = pcached("ua_client_history", audit_log.client_history, p, cid, 500)
    _events_table(history)
    _event_detail(history, "ua_hist_detail")


__all__ = ["render_review", "render_log", "action_label", "diff_rows", "fmt_value"]
