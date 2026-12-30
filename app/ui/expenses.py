"""
Daily expenses page (المصروفات) and the shared expense dialogs.

Why it is built this way
------------------------
* Every expense belongs to exactly **one client service** and states who bears it: the client's account
  (charges / execution costs) or our fees (reduces the fee margin). The dialog therefore asks client → service
  → item, and the item list comes from the service type (:func:`app.ledger.categories_for`).
* The supervision-basis checkbox is only offered on execution services for client-funded costs; the ledger
  additionally requires an approved supervision agreement in force on the expense date.
* Record scope ``own``: employees limited to their own expenses only ever see rows they created (the list asks
  the report layer with ``mine_only`` and the report layer enforces it again).
* Money is append-only: a wrong expense is **voided** (reversed with a reason); voiding also releases any
  supplier-payment links atomically inside the ledger.
* Amounts are parsed by :func:`app.money.parse_amount`; every submission is idempotent via
  :func:`common.form_token`.

Session state
-------------
* ``exp_client`` / ``exp_type`` / ``exp_from`` / ``exp_to`` — list filters; ``exp_void_pick`` — entry to void.
* ``exp_csv`` — prepared CSV ``(params, filename, bytes)`` waiting for download.
* ``ed_client`` / ``ed_service`` — client and service inside the new-expense dialog.
* ``_tok_exp_new`` / ``_tok_evoid_<id>`` — idempotency tokens (managed by :mod:`app.ui.common`).
"""

from __future__ import annotations

import streamlit as st

from app import ledger, reports
from app.catalog import COMPANY, EXECUTION, SERVICE_TYPES
from app.i18n import lang, t
from app.logging_config import get_logger
from app.money import AmountError, parse_amount
from app.ui import common
from app.ui.common import esc, html_block, money, panel_head, tag
from app.ui.receipts import (ENTRY_METHODS, MIN_DATE, entry_tags, date_input, method_label, pick_client)

log = get_logger("ui.expenses")

FUNDING_LABELS = {"client": "alloc_client", "fees": "alloc_fees"}


# =====================================================================================  shared helpers
def can_record(p) -> bool:
    return p.is_staff and p.allows("expenses", "create")


def own_only(p, client_id: int | None = None) -> bool:
    """Is the user limited to expenses they recorded themselves?"""
    return not p.is_admin and p.record_scope("expenses", client_id) == "own"


def can_void_expense(p, r: dict) -> bool:
    """Show the void action? (original, not reversed, ``expenses.correct``, own rows under own scope)."""
    return (r.get("entry_type") == "original" and not r.get("is_reversed")
            and (not r.get("is_opening") or p.is_admin)
            and p.allows("expenses", "correct", r["client_id"])
            and (r.get("is_mine") or not own_only(p, r["client_id"])))


def funding_label(funding: str) -> str:
    return t(FUNDING_LABELS.get(funding, f"rp_funding_{funding}"))


def _type_name(code: str) -> str:
    for c, ar, en, _ in SERVICE_TYPES:
        if c == code:
            return ar if lang() == "ar" else en
    return code


# =====================================================================================  dialogs
def expense_dialog(p, client_id: int | None = None, service_id: int | None = None) -> None:
    """New expense. ``client_id`` fixes the client (client file); ``service_id`` pre-selects the service."""

    def body() -> None:
        cid = pick_client(p, "ed_client", t("client_select"), fixed=client_id)
        if cid is None:
            html_block(common.empty(t("no_results"), t("no_results_sub")))
            return
        try:
            services = common.cached(("ul_esvc", p.id), lambda c: ledger.services_for_entry(p, c, "expense"), cid)
        except Exception as exc:  # noqa: BLE001 - translated message
            st.error(common.error_message(exc))
            return
        if not services:
            st.info(t("svc_hint_none"))
            return
        by_id = {s["id"]: s for s in services}
        ids = list(by_id)
        sid = st.selectbox(t("service"), ids, index=ids.index(service_id) if service_id in by_id else 0,
                           format_func=lambda i: common.svc_label(by_id[i]), key="ed_service")
        svc = by_id[sid]
        try:
            cats = common.cached("ul_cats", lambda code: ledger.categories_for(p, code), svc["service_type_code"])
        except Exception as exc:  # noqa: BLE001
            st.error(common.error_message(exc))
            return
        if not cats:
            st.info(t("ul_no_categories"))
            return
        cat_by_id = {c["id"]: c for c in cats}
        is_exec = svc["service_type_code"] == EXECUTION
        with st.form("ed_form", border=False):
            c1, c2 = st.columns(2)
            with c1:
                category = st.selectbox(t("category"), list(cat_by_id), key="ed_cat",
                                        format_func=lambda i: common.label(cat_by_id[i]))
                amount = st.text_input(t("amount_egp"), key="ed_amount", placeholder="0")
            with c2:
                spent_on = date_input(t("pay_date"), "ed_date")
                method = st.selectbox(t("method"), ENTRY_METHODS, format_func=method_label, key="ed_method")
            funding = st.radio(t("allocation"), list(FUNDING_LABELS), format_func=funding_label, key="ed_funding")
            eligible = False
            if is_exec:
                eligible = st.checkbox(t("eligible"), key="ed_eligible", help=t("ul_eligible_help"))
            payee = st.text_input(t("payee"), max_chars=160, key="ed_payee")
            notes = st.text_area(t("notes"), max_chars=4000, placeholder=t("notes_ph"), key="ed_notes")
            st.caption(t("svc_hint_ok", type=common.svc_label(svc), name=p.full_name))
            submit = st.form_submit_button(t("save_expense"), type="primary")
        if not submit:
            return
        try:
            amount_pt = parse_amount(amount)
        except AmountError as exc:
            st.error(common.error_message(exc))
            return
        ok, res = common.run_action(
            lambda: ledger.post_expense(p, sid, category, spent_on, amount_pt, funding, payee=payee, notes=notes,
                                        supervision_eligible=eligible,
                                        idempotency_key=common.form_token("exp_new"), method=method),
            t("ul_expense_saved"), token_name="exp_new")
        if ok:
            log.info("ui.expense.posted", expense=res["expense_id"], service=sid)
            st.rerun()

    st.dialog(t("f_expense"), width="large")(body)()


def void_expense_dialog(p, r: dict) -> None:
    """Reverse one expense with a mandatory reason (supplier-payment links are released by the ledger)."""
    eid = r["id"]

    def body() -> None:
        st.write(t("ul_void_expense_confirm", date=common.date_(r["business_date"]), item=common.label(r, "category")))
        st.caption(t("ul_void_note"))
        if r.get("linked_pt"):
            st.warning(t("ul_void_linked"))
        with st.form(f"ev_form_{eid}", border=False):
            reason = st.text_area(t("ul_reason"), max_chars=2000)
            sure = st.checkbox(t("ul_confirm_check"))
            submit = st.form_submit_button(t("ul_void"), type="primary")
        if not submit:
            return
        if not sure:
            st.error(t("ul_err_confirm"))
            return
        token = f"evoid_{eid}"
        ok, _ = common.run_action(
            lambda: ledger.void_expense(p, eid, reason, idempotency_key=common.form_token(token)),
            t("ul_voided"), token_name=token)
        if ok:
            log.info("ui.expense.voided", expense=eid)
            st.session_state.pop("exp_void_pick", None)
            st.rerun()

    st.dialog(t("ul_void_expense"))(body)()


# =====================================================================================  list rendering
def expense_rows(p, rows: list[dict], *, with_client: bool = True) -> tuple[list[str], list[list[str]]]:
    """Table headers + escaped cells for expense rows."""
    headers = [t("col_date")] + ([t("col_client")] if with_client else []) + [
        t("col_service"), t("col_expense"), t("col_amount"), t("col_alloc"), t("col_details")]
    if p.is_admin:
        headers.append(t("col_by"))
    out = []
    for r in rows:
        details = esc(r.get("payee") or "")
        if r.get("reason"):
            details += f'<small class="muted">{esc(r["reason"])}</small>'
        alloc = esc(funding_label(r["funding"]))
        if r.get("supervision_eligible"):
            alloc += tag(t("ul_in_basis"), "sand")
        cells = [common.date_(r["business_date"])]
        if with_client:
            cells.append(f'{esc(r["client_name"])}<small class="muted"> · '
                         f'{esc(t("file_n", n=common.num(r["file_number"])))}</small>')
        cells += [esc(common.label(r, "type_name")), esc(common.label(r, "category")) + entry_tags(r),
                  money(r["amount_pt"]), alloc, details or "—"]
        if p.is_admin:
            cells.append(esc(r.get("created_by_name") or "—"))
        out.append(cells)
    return headers, out


def void_picker(p, rows: list[dict], key: str) -> None:
    """"Choose entry → void" control under an expense list."""
    voidable = {r["id"]: r for r in rows if can_void_expense(p, r)}
    if not voidable:
        return
    with st.expander(t("ul_correct_entry")):
        eid = st.selectbox(t("choose_entry"), list(voidable), key=key,
                           format_func=lambda i: f"{common.date_(voidable[i]['business_date'])} · "
                                                 f"{common.label(voidable[i], 'category')} · "
                                                 f"{voidable[i]['client_name']} · "
                                                 f"{common.money_text(voidable[i]['amount_pt'])}")
        if st.button(t("ul_void"), key=f"{key}_btn"):
            void_expense_dialog(p, voidable[eid])


# =====================================================================================  page
def render() -> None:
    p = common.principal()
    common.inject_css()
    mine = own_only(p)
    desc = t("exp_p_admin") if p.is_admin else (t("exp_p_emp") if mine else t("exp_p_scoped"))
    common.page_heading(t("exp_eyebrow"), t("nav_my_expenses") if mine else t("nav_expenses"), desc)
    if not (p.is_staff and p.allows("expenses", "read")):
        html_block(common.empty(t("err_forbidden")))
        return

    if can_record(p) and st.button(t("add_expense"), type="primary", key="exp_new"):
        expense_dialog(p)

    types = [c for c, *_ in SERVICE_TYPES if c != COMPANY]
    c1, c2, c3, c4 = st.columns([2, 2, 1, 1])
    with c1:
        client_id = pick_client(p, "exp_client", t("filter_client"), allow_all=True)
    with c2:
        stype = st.selectbox(t("service_type"), [None] + types, key="exp_type",
                             format_func=lambda c: t("filter_all") if c is None else _type_name(c))
    with c3:
        d_from = st.date_input(t("filter_from"), value=None, min_value=MIN_DATE, key="exp_from", format="DD/MM/YYYY")
    with c4:
        d_to = st.date_input(t("filter_to"), value=None, min_value=MIN_DATE, key="exp_to", format="DD/MM/YYYY")

    try:
        rows = common.cached(
            ("ul_expenses", p.id),
            lambda c, s, f, to, m: reports.expenses_list(p, client_id=c, service_type=s, date_from=f, date_to=to,
                                                        mine_only=m, limit=500),
            client_id, stype, d_from, d_to, mine)
    except Exception as exc:  # noqa: BLE001
        st.error(common.error_message(exc))
        return

    total = sum(r["amount_pt"] for r in rows)
    common.stats([
        common.stat(t("stat_my_spent") if mine else t("stat_visible_expenses"), total, t("ul_filtered_sub")),
        common.stat(t("stat_my_count") if mine else t("ul_entries_count"), len(rows), "", is_money=False),
    ])
    headers, cells = expense_rows(p, rows)
    title = t("latest_my_expenses") if mine else t("exp_recorded")
    html_block(f'<section class="panel">{panel_head(title, count=len(rows))}'
               f'{common.table(headers, cells, common.empty(t("no_expenses"), t("no_expenses_sub")))}</section>')
    if len(rows) >= 500:
        st.caption(t("ul_list_capped", n=common.num(500)))

    void_picker(p, rows, "exp_void_pick")
    _export(p, client_id, stype, d_from, d_to, mine)


def _export(p, client_id, stype, d_from, d_to, mine) -> None:
    """Two-step CSV export (prepare → download); only with ``expenses.export``."""
    if not p.allows("expenses", "export"):
        return
    params = (client_id, stype, d_from, d_to, mine)
    prepared = st.session_state.get("exp_csv")
    if prepared and prepared[0] != params:
        prepared = None
    if prepared is None:
        if st.button(t("ul_prepare_csv"), key="exp_csv_btn"):
            try:
                name, data = reports.export_csv(p, "expenses", client_id=client_id, service_type=stype,
                                                date_from=d_from, date_to=d_to, mine_only=mine or None)
            except Exception as exc:  # noqa: BLE001
                st.error(common.error_message(exc))
                return
            st.session_state["exp_csv"] = (params, name, data)
            log.info("ui.expenses.exported")
            st.rerun()
        return
    _, name, data = prepared
    st.download_button(t("download_csv"), data, file_name=name, mime="text/csv", key="exp_csv_dl")
