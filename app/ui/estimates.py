"""
Execution estimates page (مقايسات التنفيذ).

Why it is built this way
------------------------
* An estimate is a **plan**, never money: this page only talks to :mod:`app.settlement` estimate functions
  (snapshot from a template, editable drafts, one accepted version per service). Nothing here posts to the
  ledger, and the settlement page never adds estimate values to paid or approved costs.
* **Drafts are edited in a grid** (``st.data_editor``) with *text* cells for quantity / unit rate / lump sum so
  Arabic-Indic digits and separators are accepted and parsed strictly by :mod:`app.money` (no binary floats).
  Every save sends the full line list with the estimate's ``row_version`` (optimistic locking: a concurrent
  edit raises ``err_conflict`` instead of silently overwriting).
* **Accepted / superseded / discarded versions are read-only** (the database freezes them too). Accepting a
  draft while another version is accepted supersedes it in the same transaction and requires a reason.
* Buttons are shown only when the principal holds the right *for that client*; the domain functions re-check
  every action server-side anyway.

Session state
-------------
* ``exec_service_id`` — selected execution service (shared with the settlement page; other pages may set it via
  ``common.go("estimates", exec_service_id=...)``).
* ``est_selected_id`` — selected estimate version on this page.
* ``est_q`` — search text of the service picker.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import pandas as pd
import streamlit as st

from app import reports, settlement
from app.errors import DomainError
from app.i18n import lang, t
from app.logging_config import get_logger
from app.money import AmountError, fmt_qty, parse_amount, parse_quantity
from app.ui import common
from app.ui.common import esc, html_block, money, panel_head, tag

log = get_logger("ui.estimates")

SERVICE_KEY = "exec_service_id"
SELECTED_KEY = "est_selected_id"
STATUS_TONE = {"draft": "sand", "accepted": "", "superseded": "slate", "discarded": "red"}


# =====================================================================================  shared service picker
def _execution_services(p) -> list[dict]:
    """Execution services of every client visible to ``p`` (flattened, cached per session)."""

    def load() -> list[dict]:
        out = []
        for c in reports.client_directory(p, "", include_inactive=True, limit=1000):
            for s in c.get("services", []):
                if s.get("service_type_code") == settlement.EXECUTION:
                    out.append({"service_id": s["id"], "client_id": c["id"], "file_number": c["file_number"],
                                "client_name": c["name"], "plot_number": c.get("plot_number") or "",
                                "status": s.get("status"), "project_name": s.get("project_name")})
        return out

    return common.cached(("exec_services", p.id), load)


def pick_execution_service(p, module: str) -> dict | None:
    """
    Search + select an execution service on which ``p`` may read ``module`` (``estimates`` / ``settlement``).

    The choice is kept in ``st.session_state["exec_service_id"]`` so both pages stay on the same service.
    Returns the selected service dict or ``None`` (an empty state has already been rendered then).
    """
    services = [s for s in _execution_services(p) if p.allows(module, "read", s["client_id"])]
    if not services:
        html_block(common.empty(t("us_no_exec_services"), t("us_no_exec_services_sub")))
        return None
    q = st.text_input(t("us_search_service"), key="est_q", placeholder=t("search_ph"))
    shown = services
    if q.strip():
        term = reports.normalize_search(q)
        shown = [s for s in services if term in reports.normalize_search(
            f"{s['file_number']} {s['client_name']} {s['plot_number']}")]
    current = st.session_state.get(SERVICE_KEY)
    if current is not None and not any(s["service_id"] == current for s in shown):
        # Keep a deep-linked/previous selection visible even when the search text filters it out.
        shown = [s for s in services if s["service_id"] == current] + shown
    if not shown:
        html_block(common.empty(t("no_results"), t("no_results_sub")))
        return None
    ids = [s["service_id"] for s in shown]
    by_id = {s["service_id"]: s for s in shown}
    index = ids.index(current) if current in ids else 0

    def fmt(sid: int) -> str:
        s = by_id[sid]
        text = f"{t('file_n', n=common.num(s['file_number']))} · {s['client_name']}"
        if s["plot_number"]:
            text += f" · {s['plot_number']}"
        if s.get("project_name"):
            text += f" · {s['project_name']}"
        if s["status"] == "archived":
            text += f" · {t('us_archived')}"
        return text

    sid = st.selectbox(t("us_exec_service"), ids, index=index, format_func=fmt, key=f"_pick_{module}")
    st.session_state[SERVICE_KEY] = sid
    return by_id[sid]


# =====================================================================================  formatting helpers
def _pt_to_text(pt: int | None) -> str:
    """Piastres → editable plain text ('1250' / '1250.5'); Western digits so the user can type either script."""
    if pt is None:
        return ""
    whole, frac = divmod(int(pt), 100)
    return f"{whole}" if frac == 0 else f"{whole}.{frac:02d}".rstrip("0")


def _qty_to_text(q: Any) -> str:
    return "" if q is None else format(Decimal(q).normalize(), "f")


def _cell(value: Any) -> str:
    """data_editor returns None/NaN for empty cells; normalize to a stripped string."""
    if value is None:
        return ""
    try:
        if pd.isna(value):
            return ""
    except (TypeError, ValueError):
        pass
    return str(value).strip()


def _status_tag(status: str) -> str:
    return tag(t(f"est_status_{status}"), STATUS_TONE.get(status, ""))


# =====================================================================================  draft grid
EDIT_COLUMNS = ["category_id", "description", "unit", "quantity", "unit_rate", "lump_sum", "eligible", "notes"]


def _lines_frame(lines: list[dict]) -> pd.DataFrame:
    rows = [{"category_id": ln.get("category_id"), "description": ln.get("description") or "",
             "unit": ln.get("unit") or "", "quantity": _qty_to_text(ln.get("quantity")),
             "unit_rate": _pt_to_text(ln.get("unit_rate_pt")), "lump_sum": _pt_to_text(ln.get("lump_sum_pt")),
             "eligible": bool(ln.get("supervision_eligible", True)), "notes": ln.get("notes") or ""}
            for ln in lines]
    df = pd.DataFrame(rows, columns=EDIT_COLUMNS)
    df["category_id"] = df["category_id"].astype("Int64")
    df["eligible"] = df["eligible"].astype(bool)
    return df


def parse_grid(records: list[dict]) -> list[dict]:
    """
    Grid rows → domain line dicts (renumbered 1..n in display order). Completely blank rows are ignored.

    Raises :class:`DomainError` with the (1-based) line number for the first invalid cell.
    """
    out: list[dict] = []
    for raw in records:
        desc, unit, notes = _cell(raw.get("description")), _cell(raw.get("unit")), _cell(raw.get("notes"))
        qty_s, rate_s, lump_s = _cell(raw.get("quantity")), _cell(raw.get("unit_rate")), _cell(raw.get("lump_sum"))
        if not any((desc, unit, notes, qty_s, rate_s, lump_s)):
            continue
        no = len(out) + 1
        try:
            qty = parse_quantity(qty_s) if qty_s else None
            rate = parse_amount(rate_s, allow_zero=True) if rate_s else None
            lump = parse_amount(lump_s, allow_zero=True) if lump_s else None
        except AmountError as exc:
            raise DomainError("us_err_line_value", line_no=common.num(no), detail=t(exc.code)) from None
        cat = raw.get("category_id")
        try:
            cat = None if cat is None or pd.isna(cat) else int(cat)
        except (TypeError, ValueError):
            cat = None
        eligible = raw.get("eligible")
        out.append({"line_no": no, "category_id": cat, "description": desc, "unit": unit, "quantity": qty,
                    "unit_rate_pt": rate, "lump_sum_pt": lump,
                    "supervision_eligible": True if eligible is None or pd.isna(eligible) else bool(eligible),
                    "notes": notes})
    return out


def _totals_stats(totals: dict) -> None:
    common.stats([
        common.stat(t("us_est_total"), totals["total_pt"], t("us_est_total_sub"), "featured"),
        common.stat(t("us_est_eligible"), totals["eligible_pt"], t("us_est_eligible_sub")),
        common.stat(t("us_est_excluded"), totals["excluded_pt"], t("us_est_excluded_sub")),
    ])


def _render_draft_editor(p, est: dict) -> None:
    head, lines = est["header"], est["lines"]
    eid = head["id"]
    # Keyed by row_version so a successful save (or someone else's) resets the grid to the stored lines.
    grid_key = f"est_grid_{eid}_{head['row_version']}"
    with st.form(f"est_form_{eid}", border=False):
        c1, c2 = st.columns([2, 3])
        title = c1.text_input(t("us_est_title"), value=head.get("title") or "", max_chars=160,
                              key=f"est_title_{eid}_{head['row_version']}")
        notes = c2.text_input(t("notes"), value=head.get("notes") or "", max_chars=5000,
                              key=f"est_notes_{eid}_{head['row_version']}")
        st.caption(t("us_grid_hint"))
        edited = st.data_editor(
            _lines_frame(lines), key=grid_key, num_rows="dynamic", width="stretch", hide_index=True,
            column_order=["description", "unit", "quantity", "unit_rate", "lump_sum", "eligible", "notes"],
            column_config={
                "category_id": None,
                "description": st.column_config.TextColumn(t("us_col_description"), max_chars=200, required=True),
                "unit": st.column_config.TextColumn(t("us_col_unit"), max_chars=20),
                "quantity": st.column_config.TextColumn(t("us_col_quantity")),
                "unit_rate": st.column_config.TextColumn(t("us_col_unit_rate")),
                "lump_sum": st.column_config.TextColumn(t("us_col_lump_sum")),
                "eligible": st.column_config.CheckboxColumn(t("us_col_eligible"), default=True),
                "notes": st.column_config.TextColumn(t("us_col_notes"), max_chars=300),
            })
        saved = st.form_submit_button(t("us_save_draft"), type="primary")
    try:
        parsed = parse_grid(edited.to_dict("records"))
        _totals_stats(settlement.estimate_totals(parsed))
    except DomainError as exc:
        parsed = None
        st.warning(common.error_message(exc))
    if saved and parsed is not None:
        ok, _ = common.run_action(
            lambda: settlement.update_estimate_draft(p, eid, title=title, notes=notes, lines=parsed,
                                                     row_version=head["row_version"]),
            t("us_draft_saved"))
        if ok:
            log.info("ui.estimate.saved", estimate=eid, lines=len(parsed))
            st.rerun()


def _render_readonly_lines(est: dict) -> None:
    lg = lang()
    rows = []
    for ln in est["lines"]:
        if ln.get("lump_sum_pt") is not None:
            calc = t("us_lump")
        elif ln.get("quantity") is not None:
            calc = f"<bdi>{esc(fmt_qty(ln['quantity'], lg))}</bdi> × {money(ln['unit_rate_pt'])}"
        else:
            calc = "—"
        rows.append([common.num(ln["line_no"]), esc(ln["description"]), esc(ln.get("unit") or ""), calc,
                     money(ln["line_total_pt"]),
                     tag(t("us_yes")) if ln["supervision_eligible"] else tag(t("us_no"), "slate"),
                     esc(ln.get("notes") or "")])
    headers = ["#", t("us_col_description"), t("us_col_unit"), t("us_col_calc"), t("us_col_line_total"),
               t("us_col_eligible"), t("us_col_notes")]
    html_block(f'<section class="panel">{panel_head(t("us_est_lines"), count=len(rows))}'
               f'{common.table(headers, rows, common.empty(t("us_no_lines")))}</section>')
    _totals_stats(est["totals"])


# =====================================================================================  dialogs
def _create_dialog(p, svc: dict, versions: list[dict]) -> None:
    def body() -> None:
        templates = common.cached("est_templates", settlement.list_templates)
        sources = ["template", "copy", "empty"] if versions else ["template", "empty"]
        if not templates:
            sources.remove("template")
        source = st.radio(t("us_est_source"), sources, format_func=lambda s: t(f"us_src_{s}"), horizontal=True,
                          key="est_new_source")
        with st.form("est_new_form", border=False):
            template_id = copy_id = None
            if source == "template":
                template_id = st.selectbox(
                    t("us_template"), [tp["id"] for tp in templates],
                    format_func=lambda i: next(f"{common.label(tp)} · v{tp['version']} · "
                                               f"{t('us_n_lines', n=common.num(tp['line_count']))}"
                                               for tp in templates if tp["id"] == i))
            elif source == "copy":
                copy_id = st.selectbox(
                    t("us_copy_from"), [v["id"] for v in versions],
                    format_func=lambda i: next(f"{t('us_version_n', n=common.num(v['version']))} · "
                                               f"{t('est_status_' + v['status'])} · {common.money_text(v['total_pt'])}"
                                               for v in versions if v["id"] == i))
            title = st.text_input(t("us_est_title"), max_chars=160)
            notes = st.text_area(t("notes"), max_chars=5000, placeholder=t("notes_ph"))
            go = st.form_submit_button(t("us_create_draft"), type="primary")
        if go:
            ok, res = common.run_action(
                lambda: settlement.create_estimate(p, svc["service_id"], template_id=template_id, title=title,
                                                   notes=notes, copy_from_estimate_id=copy_id,
                                                   idempotency_key=common.form_token("est_new")),
                t("us_draft_created"), token_name="est_new")
            if ok:
                st.session_state[SELECTED_KEY] = res["estimate_id"]
                log.info("ui.estimate.created", estimate=res["estimate_id"], source=source)
                st.rerun()

    st.dialog(t("us_new_estimate"))(body)()


def _accept_dialog(p, head: dict, has_accepted: bool) -> None:
    def body() -> None:
        st.write(t("us_accept_confirm", n=common.num(head["version"])))
        if has_accepted:
            st.warning(t("us_accept_supersedes"))
        with st.form("est_accept_form", border=False):
            reason = st.text_area(t("us_reason") if has_accepted else t("us_reason_optional"), max_chars=2000)
            sure = st.checkbox(t("us_confirm_check"))
            go = st.form_submit_button(t("us_accept"), type="primary")
        if go:
            if not sure:
                st.error(t("us_err_confirm"))
                return
            ok, _ = common.run_action(lambda: settlement.accept_estimate(p, head["id"], reason), t("us_accepted"))
            if ok:
                log.info("ui.estimate.accepted", estimate=head["id"])
                st.rerun()

    st.dialog(t("us_accept_title"))(body)()


def _discard_dialog(p, head: dict) -> None:
    def body() -> None:
        st.write(t("us_discard_confirm", n=common.num(head["version"])))
        with st.form("est_discard_form", border=False):
            reason = st.text_area(t("us_reason_optional"), max_chars=2000)
            sure = st.checkbox(t("us_confirm_check"))
            go = st.form_submit_button(t("us_discard"), type="primary")
        if go:
            if not sure:
                st.error(t("us_err_confirm"))
                return
            ok, _ = common.run_action(lambda: settlement.discard_estimate(p, head["id"], reason), t("us_discarded"))
            if ok:
                st.session_state.pop(SELECTED_KEY, None)
                log.info("ui.estimate.discarded", estimate=head["id"])
                st.rerun()

    st.dialog(t("us_discard_title"))(body)()


# =====================================================================================  page
def _versions_table(versions: list[dict]) -> None:
    rows = [[t("us_version_n", n=common.num(v["version"])), esc(v.get("title") or "—"), _status_tag(v["status"]),
             common.num(v["line_count"]), money(v["total_pt"]), money(v["eligible_pt"]),
             common.date_(v.get("created_at")), common.date_(v.get("accepted_at"))]
            for v in versions]
    headers = [t("us_col_version"), t("us_est_title"), t("us_col_status"), t("us_col_lines"), t("us_est_total"),
               t("us_est_eligible"), t("us_col_created"), t("us_col_accepted")]
    html_block(f'<section class="panel">{panel_head(t("us_versions"), sub=t("us_versions_sub"), count=len(rows))}'
               f'{common.table(headers, rows, common.empty(t("us_no_estimates"), t("us_no_estimates_sub")))}'
               f'</section>')


def render() -> None:
    p = common.principal()
    common.page_heading(t("us_est_eyebrow"), t("nav_estimates"), t("us_est_p"))
    if p is None or not p.allows("estimates", "read"):
        st.error(t("err_forbidden"))
        return
    svc = pick_execution_service(p, "estimates")
    if svc is None:
        return
    sid, cid = svc["service_id"], svc["client_id"]
    can_create = p.allows("estimates", "create", cid) and svc["status"] != "archived"
    can_edit = p.allows("estimates", "edit", cid) and svc["status"] != "archived"
    can_accept = p.allows("estimates", "correct", cid) and svc["status"] != "archived"

    try:
        versions = common.cached(("est_list", p.id), lambda s: settlement.list_estimates(p, s), sid)
    except Exception as exc:  # noqa: BLE001 - translated, never a traceback
        st.error(common.error_message(exc))
        return

    if can_create and st.button(t("us_new_estimate"), key="est_new_btn", type="primary"):
        _create_dialog(p, svc, versions)
    _versions_table(versions)
    if not versions:
        return

    ids = [v["id"] for v in versions]
    by_id = {v["id"]: v for v in versions}
    current = st.session_state.get(SELECTED_KEY)
    if current not in ids:
        # Default: newest draft, else the accepted version, else the newest version.
        current = next((v["id"] for v in versions if v["status"] == "draft"),
                       next((v["id"] for v in versions if v["status"] == "accepted"), ids[0]))
    eid = st.selectbox(t("us_open_version"), ids, index=ids.index(current), key="_est_pick",
                       format_func=lambda i: f"{t('us_version_n', n=common.num(by_id[i]['version']))} · "
                                             f"{t('est_status_' + by_id[i]['status'])}"
                                             f"{' · ' + by_id[i]['title'] if by_id[i].get('title') else ''}")
    st.session_state[SELECTED_KEY] = eid
    try:
        est = common.cached(("est_get", p.id), lambda e: settlement.get_estimate(p, e), eid)
    except Exception as exc:  # noqa: BLE001
        st.error(common.error_message(exc))
        return
    head = est["header"]
    facts = common.dl([
        (t("us_col_created"), esc(common.datetime_(head.get("created_at"))), False),
        (t("us_col_accepted"), esc(common.datetime_(head["accepted_at"])) if head.get("accepted_at") else None, False),
        (t("us_col_notes"), esc(head["notes"]) if head.get("notes") else None, False),
    ])
    title = panel_head(t("us_version_n", n=common.num(head["version"])), right=_status_tag(head["status"]),
                       sub=head.get("title") or "")
    html_block(f'<section class="panel">{title}{facts}</section>')

    if head["status"] == "draft":
        if can_edit:
            _render_draft_editor(p, est)
        else:
            _render_readonly_lines(est)
        has_accepted = any(v["status"] == "accepted" for v in versions)
        cols = st.columns(3)
        if can_accept and cols[0].button(t("us_accept"), key=f"est_accept_{eid}", type="primary"):
            _accept_dialog(p, head, has_accepted)
        if can_edit and cols[1].button(t("us_discard"), key=f"est_discard_{eid}"):
            _discard_dialog(p, head)
    else:
        if head["status"] == "superseded":
            st.info(t("us_superseded_note"))
        elif head["status"] == "accepted":
            st.info(t("us_accepted_note"))
        _render_readonly_lines(est)
    if can_create:
        st.caption(t("us_copy_hint"))
