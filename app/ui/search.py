"""
Search page (staff) — one box for client name, file number, project code, land (plot) number, service or comment.

* Results come from :func:`app.search.search`, which filters by the user's privileges **in SQL**, so nothing
  outside the user's scope is ever fetched. Results are memoized per session/query/data version (fast re-runs).
* Clicking *Open* goes to the client file focused on the hit: ``_focus = (kind, id)`` is read by
  :func:`app.ui.clients.render_profile`, which opens the service tab or scrolls to and highlights the project
  card / comment.
* The quick-search box in the top bar (``streamlit_app``) writes ``sr_q`` and switches here.
"""

from __future__ import annotations

import re

import streamlit as st

from app import search as search_mod
from app.i18n import t
from app.logging_config import get_logger
from app.ui import common
from app.ui.common import esc, html_block

log = get_logger("ui.search")

QUERY_KEY = "sr_q"
CLIENT_KEY = "client_id"           # same key as app.ui.clients


def _mark(text: str, words: list[str]) -> str:
    """Escape ``text`` and highlight literal (case-insensitive) occurrences of the query words."""
    out = esc(text)
    for w in sorted({w for w in words if len(w) > 1}, key=len, reverse=True):
        out = re.sub(re.escape(esc(w)), lambda mt: f"<mark>{mt.group(0)}</mark>", out, flags=re.IGNORECASE)
    return out


def _open(row: dict, focus: tuple[str, int] | None) -> None:
    log.info("ui.search.open", kind=focus[0] if focus else "client", client=row["client_id"])
    common.go("client", **{CLIENT_KEY: row["client_id"], "_crumb": row["client_name"], "_focus": focus})


def _client_line(r: dict) -> str:
    bits = [esc(t("file_n", n=common.num(r["file_number"])))]
    if r.get("plot_number"):
        bits.append(f'{esc(t("sr_plot"))} <bdi>{esc(r["plot_number"])}</bdi>')
    inactive = f' {common.tag(t("sr_inactive"), "red")}' if not r["is_active"] else ""
    return " · ".join(bits) + inactive


def _row(markup: str, key: str, on_open) -> None:
    """One result: text on the start side, an *Open* button on the end side."""
    with st.container(key=f"sr_row_{key}"):
        info, act = st.columns([6, 1], vertical_alignment="center")
        with info:
            html_block(f'<div class="sr-row">{markup}</div>')
        if act.button(t("sr_open"), key=f"sr_open_{key}", use_container_width=True):
            on_open()


def _group(title: str, rows: list, more: bool) -> bool:
    if not rows:
        return False
    count = common.num(len(rows)) + ("+" if more else "")
    html_block(f'<div class="sr-group">{esc(title)}<span class="count">{esc(count)}</span></div>')
    return True


def render() -> None:
    p = common.principal()
    common.inject_css()
    common.page_heading(t("sr_eyebrow"), t("sr_title"), t("sr_desc"))
    q = st.text_input(t("sr_label"), key=QUERY_KEY, placeholder=t("sr_ph"), label_visibility="collapsed",
                      max_chars=120)
    if not (q or "").strip():
        html_block(f'<p class="sr-hint">{esc(t("sr_hint"))}</p>')
        return
    try:
        res = common.cached(("sr", p.id), lambda query: search_mod.search(p, query), q.strip())
    except Exception as exc:  # noqa: BLE001 - translated message only
        st.error(common.error_message(exc))
        return
    if res["too_short"]:
        html_block(f'<p class="sr-hint">{esc(t("sr_too_short"))}</p>')
        return
    total = sum(len(res[k]) for k in search_mod.KINDS)
    if not total:
        html_block(common.empty(t("sr_none"), t("sr_none_sub")))
        return
    words = [w for w in q.split() if w]
    if any(res["more"].values()):
        st.caption(t("sr_more_hint"))

    if _group(t("sr_clients"), res["clients"], res["more"]["clients"]):
        for r in res["clients"]:
            _row(f'<b>{_mark(r["client_name"], words)}</b><small>{_client_line(r)}</small>',
                 f'c{r["client_id"]}', lambda r=r: _open(r, None))

    if _group(t("sr_projects"), res["projects"], res["more"]["projects"]):
        for r in res["projects"]:
            _row(f'<b>{_mark(r["project_name"], words)}</b> <code class="pj-code"><bdi>{_mark(r["project_code"], words)}'
                 f'</bdi></code> {common.project_tag(r["project_status"])}'
                 f'<small>{esc(r["client_name"])} · {_client_line(r)}</small>',
                 f'p{r["project_id"]}', lambda r=r: _open(r, ("project", r["project_id"])))

    if _group(t("sr_services"), res["services"], res["more"]["services"]):
        for r in res["services"]:
            archived = f' {common.tag(t("ul_svc_archived"), "slate")}' if r["status"] == "archived" else ""
            project = (f' · {esc(r["project_name"])} <code class="pj-code"><bdi>{esc(r["project_code"])}</bdi></code>'
                       if r.get("project_id") else "")
            _row(f'<b>{esc(common.label(r))}</b>{archived}'
                 f'<small>{esc(r["client_name"])} · {_client_line(r)}{project}</small>',
                 f's{r["service_id"]}', lambda r=r: _open(r, ("service", r["service_id"])))

    if _group(t("sr_comments"), res["comments"], res["more"]["comments"]):
        for r in res["comments"]:
            project = f' · {esc(r["project_name"])}' if r.get("project_id") else ""
            _row(f'<span class="sr-snip">{_mark(r["snippet"], words)}</span>'
                 f'<small>{esc(r["client_name"])} · {esc(t("file_n", n=common.num(r["file_number"])))}{project}'
                 f' · {esc(common.datetime_(r["created_at"]))}</small>',
                 f'm{r["comment_id"]}', lambda r=r: _open(r, ("comment", r["comment_id"])))
