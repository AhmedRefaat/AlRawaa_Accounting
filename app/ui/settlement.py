"""
Execution settlement page (تصفية التنفيذ).

What the screen answers, per execution service (contract §2 / §3):

* **Estimated vs approved vs paid** — accepted estimate value (plan only), approved supplier/contractor
  charges (obligations) and execution costs actually paid through the daily ledger.
* **Supervision fee** on both bases side by side (paid / approved) with the agreement's chosen basis marked.
* **Client position** — approved client-borne charges + *unlinked* client-funded execution expenses − execution
  funds received (positive = client owes). The supervision fee is a separate line.
* **Suppliers, obligations and payment links** — record approved charges, link posted daily expenses to them
  (partial/split payments allowed, remaining caps shown), void charges / unlink payments with a reason.

One source of cash outflow
--------------------------
Every payment is a posted daily expense. A link only says "this expense paid that much of that charge", so:

* linked amounts are listed once, under *Linked payments*;
* the *Unlinked execution expenses* list shows only each expense's **remaining unlinked part**;
* the summary figures come from :func:`app.reports.execution_settlement`, which counts a linked payment inside
  its obligation and never again as a standalone charge.

All figures and permission checks come from :mod:`app.reports` / :mod:`app.settlement`; this module only renders
and collects input (no SQL, no authorization logic beyond hiding buttons the user cannot use).

Session state
-------------
* ``exec_service_id`` — selected execution service (shared with the estimates page; search text in ``est_q``).
* ``set_dialog`` — pending dialog request ``(kind, id)`` raised by a button inside a popover; the dialog is
  opened at page level on the next run so it never renders inside a closed popover.
"""

from __future__ import annotations

import streamlit as st

from app import reports, settlement
from app.config import cairo_today
from app.i18n import lang, t
from app.logging_config import get_logger
from app.money import AmountError, fmt_rate, parse_amount
from app.ui import common
from app.ui.common import esc, html_block, money, panel_head, tag
from app.ui.estimates import pick_execution_service

log = get_logger("ui.settlement")


# =====================================================================================  helpers
def _yes_no(flag: bool) -> str:
    return tag(t("us_yes")) if flag else tag(t("us_no"), "slate")


def _borne(flag: bool) -> str:
    return tag(t("us_borne_client")) if flag else tag(t("us_borne_company"), "sand")


def _funding(code: str) -> str:
    return tag(t(f"rp_funding_{code}"), "" if code == "client" else "sand")


DIALOG_KEY = "set_dialog"


def _request_dialog(kind: str, ident: int) -> None:
    """Ask for a dialog from inside a popover; :func:`_open_requested_dialog` opens it at page level."""
    st.session_state[DIALOG_KEY] = (kind, ident)
    st.rerun()


def _load(name: str, p, fn, service_id: int):
    """Session-cached read of a per-service list (key includes the principal so sessions never mix)."""
    return common.cached((name, p.id), lambda s: fn(p, s), service_id)


# =====================================================================================  summary
def _summary(rep: dict) -> None:
    lb = rep.get("labels", {})

    def card(key: str, sub: str = "", tone: str = "") -> str:
        return common.stat(t(lb.get(key, key)), rep.get(key), sub, tone)

    # Estimated vs approved vs paid — None values (hidden by permissions) render nothing, never zero.
    common.stats([
        card("estimated_costs_pt", t("us_sub_estimate")),
        card("approved_costs_pt", t("us_sub_approved"), "featured"),
        card("paid_costs_pt", t("us_sub_paid")),
        card("supplier_outstanding_pt", t("rp_f_supplier")),
    ])
    as_of = t("rp_as_of", date=common.date_(rep.get("as_of")))

    # Costs panel
    costs = common.dl([
        (t(lb.get("approved_costs_pt", "rp_obligations_total")), money(rep["approved_costs_pt"]), False),
        (t("rp_obligations_eligible"), money(rep.get("approved_obligations_eligible_pt")), False),
        (t("rp_obligations_client_borne"), money(rep.get("approved_obligations_client_borne_pt")), False),
        (t("rp_linked_payments"), money(rep["linked_payments_pt"]), False),
        (t("rp_supplier_outstanding"), money(rep["supplier_outstanding_pt"]), True),
        (t("rp_execution_paid_eligible"), money(rep["paid_eligible_pt"]) if "paid_eligible_pt" in rep else None, False),
        (t("rp_execution_paid_excluded"), money(rep["paid_excluded_pt"]) if "paid_excluded_pt" in rep else None, False),
        (t("rp_standalone_charges"), money(rep["standalone_execution_charges_pt"])
         if "standalone_execution_charges_pt" in rep else None, False),
    ])
    panels = [f'<section class="panel">{panel_head(t("us_costs_panel"), sub=as_of)}{costs}'
              f'<p class="footnote">{esc(t("us_once_note"))}</p></section>']

    # Supervision fee panel (needs agreements.read; paid-basis lines also need expense totals)
    if "agreement_pending" in rep:
        if rep["agreement_pending"]:
            fee = f'<p class="footnote">{esc(t("rp_agreement_pending"))}</p>'
        elif "rate_bp" in rep:
            chosen = rep.get("supervision_basis") or "paid"
            fee = common.dl([
                (t("us_rate"), f"<bdi>{esc(fmt_rate(rep['rate_bp'], lang()))}</bdi>", False),
                (t("us_chosen_basis"), esc(t(f"rp_basis_{chosen}")), False),
                (t("us_basis_paid"), money(rep["basis_paid_pt"]) if "basis_paid_pt" in rep else None, False),
                (t("rp_fee_paid_basis"), money(rep["fee_paid_basis_pt"]) if "fee_paid_basis_pt" in rep else None,
                 chosen == "paid"),
                (t("us_basis_approved"), money(rep["basis_approved_pt"]), False),
                (t("rp_fee_approved_basis"), money(rep["fee_approved_basis_pt"]), chosen == "approved"),
                (t("rp_supervision_fee_line"), money(rep["supervision_fee_pt"])
                 if "supervision_fee_pt" in rep else None, True),
            ])
        else:
            fee = f'<p class="footnote">{esc(t("us_fixed_fee_note"))}</p>'
        panels.append(f'<section class="panel">{panel_head(t("us_fee_panel"), sub=t("rp_f_entitlement"))}{fee}'
                      f'</section>')

    # Client position panel (needs pass_through + expense totals)
    if "execution_received_pt" in rep:
        pos_rows = [
            (t("rp_obligations_client_borne"), money(rep.get("approved_obligations_client_borne_pt")), False),
            (t("rp_standalone_charges"), money(rep["standalone_execution_charges_pt"])
             if "standalone_execution_charges_pt" in rep else None, False),
            (t("rp_execution_received"), money(rep["execution_received_pt"]), False),
        ]
        if "client_position_pt" in rep:
            pos_rows.append((f'{t("rp_client_position")} · {t(rep["client_position_label"])}',
                             money(abs(rep["client_position_pt"])), True))
        panels.append(f'<section class="panel">{panel_head(t("us_client_panel"), sub=t("rp_f_client_position"))}'
                      f'{common.dl(pos_rows)}</section>')
    html_block(f'<div class="account-columns">{"".join(panels)}</div>')


# =====================================================================================  dialogs
def _supplier_dialog(p, supplier: dict | None) -> None:
    """Create (supplier=None) or edit/deactivate a supplier."""
    editing = supplier is not None

    def body() -> None:
        with st.form("sup_form", border=False):
            name = st.text_input(t("us_supplier_name"), value=supplier["name"] if editing else "", max_chars=160)
            kinds = ["supplier", "contractor"]
            kind = st.selectbox(t("us_supplier_kind"), kinds, format_func=lambda k: t(f"supplier_kind_{k}"),
                                index=kinds.index(supplier["kind"]) if editing else 0)
            phone = st.text_input(t("phone"), value=supplier["phone"] if editing else "", max_chars=40)
            notes = st.text_area(t("notes"), value=supplier["notes"] if editing else "", max_chars=5000)
            active = st.checkbox(t("us_supplier_active"), value=supplier["is_active"]) if editing else True
            go = st.form_submit_button(t("save"), type="primary")
        if not go:
            return
        if editing:
            ok, _ = common.run_action(lambda: settlement.update_supplier(
                p, supplier["id"], name=name, phone=phone, notes=notes, kind=kind, is_active=active), t("saved"))
        else:
            ok, _ = common.run_action(lambda: settlement.create_supplier(
                p, name, phone, notes, kind=kind, idempotency_key=common.form_token("sup_new")),
                t("us_supplier_created"), token_name="sup_new")
        if ok:
            log.info("ui.supplier.saved", editing=editing)
            st.rerun()

    st.dialog(t("us_edit_supplier") if editing else t("us_new_supplier"))(body)()


def _obligation_dialog(p, svc: dict) -> None:
    def body() -> None:
        suppliers = common.cached(("sup_list", p.id), lambda: settlement.list_suppliers(p))
        if not suppliers:
            st.info(t("us_need_supplier"))
            return
        sup_ids = [s["id"] for s in suppliers]
        sup_by = {s["id"]: s for s in suppliers}
        with st.form("ob_form", border=False):
            sup = st.selectbox(t("us_supplier"), sup_ids,
                               format_func=lambda i: f"{sup_by[i]['name']} · {t('supplier_kind_' + sup_by[i]['kind'])}")
            c1, c2 = st.columns(2)
            when = c1.date_input(t("us_approved_on"), value=cairo_today(), max_value=cairo_today(),
                                 format="DD/MM/YYYY")
            amount = c2.text_input(t("amount_egp"), placeholder="0.00")
            desc = st.text_input(t("us_col_description"), max_chars=200)
            borne = st.checkbox(t("us_client_borne_q"), value=True)
            eligible = st.checkbox(t("us_eligible_q"), value=True, help=t("us_eligible_help"))
            go = st.form_submit_button(t("us_post_obligation"), type="primary")
        if not go:
            return
        try:
            amount_pt = parse_amount(amount)
        except AmountError as exc:
            st.error(t(exc.code))
            return
        ok, _ = common.run_action(lambda: settlement.post_obligation(
            p, svc["service_id"], supplier_id=sup, obligation_date=when, amount_pt=amount_pt, description=desc,
            supervision_eligible=eligible and borne, client_borne=borne,
            idempotency_key=common.form_token("ob_new")), t("us_obligation_posted"), token_name="ob_new")
        if ok:
            log.info("ui.obligation.posted", service=svc["service_id"])
            st.rerun()

    st.dialog(t("us_new_obligation"))(body)()


def _void_obligation_dialog(p, ob: dict) -> None:
    def body() -> None:
        html_block(common.dl([(t("us_supplier"), esc(ob["supplier_name"]), False),
                              (t("us_col_description"), esc(ob["description"]), False),
                              (t("col_amount"), money(ob["amount_pt"]), True),
                              (t("us_linked"), money(ob["linked_pt"]), False)]))
        if ob["linked_pt"]:
            st.warning(t("us_void_releases_links"))
        with st.form("ob_void_form", border=False):
            reason = st.text_area(t("us_reason"), max_chars=2000)
            sure = st.checkbox(t("us_confirm_check"))
            go = st.form_submit_button(t("us_void"), type="primary")
        if go:
            if not sure:
                st.error(t("us_err_confirm"))
                return
            ok, _ = common.run_action(lambda: settlement.void_obligation(p, ob["id"], reason), t("us_voided"))
            if ok:
                log.info("ui.obligation.voided", obligation=ob["id"])
                st.rerun()

    st.dialog(t("us_void_obligation"))(body)()


def _link_dialog(p, open_obs: list[dict], expenses: list[dict]) -> None:
    """Link (part of) a posted expense to an obligation; only compatible expenses are offered."""

    def body() -> None:
        ob_by = {o["id"]: o for o in open_obs}
        ob_id = st.selectbox(
            t("us_obligation"), list(ob_by),
            format_func=lambda i: f"{ob_by[i]['supplier_name']} · {ob_by[i]['description']} · "
                                  f"{t('us_left')} {common.money_text(ob_by[i]['outstanding_pt'])}",
            key="lnk_ob")
        ob = ob_by[ob_id]
        # Funding must match who bears the charge, and eligibility must match (enforced server-side too).
        want = "client" if ob["client_borne"] else "fees"
        fits = [e for e in expenses if e["funding"] == want and e["supervision_eligible"] == ob["supervision_eligible"]]
        if not fits:
            st.info(t("us_no_compatible_expense"))
            return
        ex_by = {e["id"]: e for e in fits}
        with st.form("lnk_form", border=False):
            ex_id = st.selectbox(
                t("us_payment"), list(ex_by),
                format_func=lambda i: f"{common.date_(ex_by[i]['business_date'])} · "
                                      f"{common.money_text(ex_by[i]['amount_pt'])} · {t('us_left')} "
                                      f"{common.money_text(ex_by[i]['remaining_pt'])}"
                                      f"{' · ' + ex_by[i]['payee'] if ex_by[i].get('payee') else ''}")
            st.caption(t("us_link_caps", ob=common.money_text(ob["outstanding_pt"]),
                         ex=common.money_text(ex_by[ex_id]["remaining_pt"])))
            amount = st.text_input(t("us_link_amount"), placeholder=t("us_link_amount_ph"))
            go = st.form_submit_button(t("us_link"), type="primary")
        if not go:
            return
        cap = min(ob["outstanding_pt"], ex_by[ex_id]["remaining_pt"])
        try:
            amount_pt = parse_amount(amount) if amount.strip() else cap
        except AmountError as exc:
            st.error(t(exc.code))
            return
        if amount_pt > cap:
            st.error(t("err_over_allocated"))
            return
        ok, _ = common.run_action(lambda: settlement.link_payment(
            p, ob_id, ex_id, amount_pt, idempotency_key=common.form_token("lnk_new")),
            t("us_linked_ok"), token_name="lnk_new")
        if ok:
            log.info("ui.payment.linked", obligation=ob_id, expense=ex_id)
            st.rerun()

    st.dialog(t("us_link_payment"))(body)()


def _unlink_dialog(p, link: dict, ob: dict | None) -> None:
    def body() -> None:
        html_block(common.dl([
            (t("us_obligation"), esc(f"{ob['supplier_name']} · {ob['description']}") if ob else "—", False),
            (t("us_payment"), f"{esc(common.date_(link['expense_date']))} · "
                              f"{money(link['expense_amount_pt']) if link['expense_amount_pt'] is not None else '—'}",
             False),
            (t("us_linked"), money(link["amount_pt"]), True)]))
        with st.form("unlnk_form", border=False):
            reason = st.text_area(t("us_reason"), max_chars=2000)
            sure = st.checkbox(t("us_confirm_check"))
            go = st.form_submit_button(t("us_unlink"), type="primary")
        if go:
            if not sure:
                st.error(t("us_err_confirm"))
                return
            ok, _ = common.run_action(lambda: settlement.unlink_payment(p, link["allocation_id"], reason),
                                      t("us_unlinked_ok"))
            if ok:
                log.info("ui.payment.unlinked", allocation=link["allocation_id"])
                st.rerun()

    st.dialog(t("us_unlink_payment"))(body)()


# =====================================================================================  sections
def _obligations_section(p, svc: dict, obligations: list[dict], can_create: bool, can_correct: bool) -> None:
    rows = []
    for o in obligations:
        state = tag(t("us_voided_tag"), "red") if o["voided"] else (
            tag(t("us_paid_tag")) if o["outstanding_pt"] == 0 else tag(t("us_open_tag"), "sand"))
        rows.append([esc(common.date_(o["approved_on"])), esc(o["supplier_name"]), esc(o["description"]),
                     money(o["amount_pt"]), money(o["linked_pt"]),
                     money(o["outstanding_pt"]) if not o["voided"] else "—",
                     _borne(o["client_borne"]), _yes_no(o["supervision_eligible"]), state])
    headers = [t("us_approved_on"), t("us_supplier"), t("us_col_description"), t("col_amount"), t("us_linked"),
               t("us_outstanding"), t("us_borne_by"), t("us_col_eligible"), t("us_col_status")]
    html_block(f'<section class="panel">{panel_head(t("us_obligations"), sub=t("us_obligations_sub"), count=len(rows))}'
               f'{common.table(headers, rows, common.empty(t("us_no_obligations")))}</section>')
    cols = st.columns(3)
    if can_create and cols[0].button(t("us_new_obligation"), key="ob_new_btn", type="primary"):
        _obligation_dialog(p, svc)
    live = [o for o in obligations if not o["voided"]]
    if can_correct and live:
        with cols[1].popover(t("us_void_obligation")):
            by = {o["id"]: o for o in live}
            pick = st.selectbox(t("us_obligation"), list(by), key="ob_void_pick",
                                format_func=lambda i: f"{by[i]['supplier_name']} · {by[i]['description']} · "
                                                      f"{common.money_text(by[i]['amount_pt'])}")
            if st.button(t("us_void"), key="ob_void_btn"):
                _request_dialog("void", pick)


def _links_section(p, links: list[dict], obligations: list[dict], expenses: list[dict], can_create: bool,
                   can_correct: bool) -> None:
    ob_by = {o["id"]: o for o in obligations}
    rows = [[esc(common.date_(ln["expense_date"])),
             money(ln["expense_amount_pt"]) if ln["expense_amount_pt"] is not None else "—",
             esc(ob_by[ln["obligation_id"]]["supplier_name"]) if ln["obligation_id"] in ob_by else "—",
             esc(ob_by[ln["obligation_id"]]["description"]) if ln["obligation_id"] in ob_by else "—",
             money(ln["amount_pt"])] for ln in links]
    headers = [t("us_payment_date"), t("us_payment_amount"), t("us_supplier"), t("us_col_description"),
               t("us_linked")]
    html_block(f'<section class="panel">{panel_head(t("us_links"), sub=t("us_links_sub"), count=len(rows))}'
               f'{common.table(headers, rows, common.empty(t("us_no_links")))}</section>')
    cols = st.columns(3)
    open_obs = [o for o in obligations if not o["voided"] and o["outstanding_pt"] > 0]
    if can_create and open_obs and expenses and cols[0].button(t("us_link_payment"), key="lnk_btn", type="primary"):
        _link_dialog(p, open_obs, expenses)
    if can_correct and links:
        with cols[1].popover(t("us_unlink_payment")):
            by = {ln["allocation_id"]: ln for ln in links}
            pick = st.selectbox(
                t("us_link_row"), list(by), key="unlnk_pick",
                format_func=lambda i: f"{common.date_(by[i]['expense_date'])} · "
                                      f"{ob_by.get(by[i]['obligation_id'], {}).get('supplier_name', '—')} · "
                                      f"{common.money_text(by[i]['amount_pt'])}")
            if st.button(t("us_unlink"), key="unlnk_btn"):
                _request_dialog("unlink", pick)


def _unlinked_section(expenses: list[dict]) -> None:
    rows = [[esc(common.date_(e["business_date"])), esc(e.get("payee") or "—"), _funding(e["funding"]),
             _yes_no(e["supervision_eligible"]), money(e["amount_pt"]), money(e["linked_pt"]),
             money(e["remaining_pt"])] for e in expenses]
    headers = [t("col_date"), t("us_payee"), t("col_alloc"), t("us_col_eligible"), t("us_payment_amount"),
               t("us_linked"), t("us_unlinked_part")]
    html_block(f'<section class="panel">{panel_head(t("us_unlinked"), sub=t("us_unlinked_sub"), count=len(rows))}'
               f'{common.table(headers, rows, common.empty(t("us_no_unlinked")))}</section>')


def _suppliers_section(p, can_create: bool, can_correct: bool) -> list[dict]:
    suppliers = common.cached(("sup_all", p.id), lambda: settlement.list_suppliers(p, include_inactive=True))
    rows = [[esc(s["name"]), esc(t(f"supplier_kind_{s['kind']}")), f'<bdi dir="ltr">{esc(s["phone"] or "—")}</bdi>',
             tag(t("active")) if s["is_active"] else tag(t("inactive"), "slate")] for s in suppliers]
    headers = [t("us_supplier_name"), t("us_supplier_kind"), t("phone"), t("us_col_status")]
    html_block(f'<section class="panel">{panel_head(t("us_suppliers"), sub=t("us_suppliers_sub"), count=len(rows))}'
               f'{common.table(headers, rows, common.empty(t("us_no_suppliers")))}</section>')
    cols = st.columns(3)
    if can_create and cols[0].button(t("us_new_supplier"), key="sup_new_btn"):
        _supplier_dialog(p, None)
    if can_correct and suppliers:
        with cols[1].popover(t("us_edit_supplier")):
            by = {s["id"]: s for s in suppliers}
            pick = st.selectbox(t("us_supplier"), list(by), key="sup_edit_pick",
                                format_func=lambda i: by[i]["name"])
            if st.button(t("edit_user"), key="sup_edit_btn"):
                _request_dialog("supplier", pick)
    return suppliers


def _open_requested_dialog(p, obligations: list[dict], links: list[dict], suppliers: list[dict],
                           can_correct: bool, can_edit_suppliers: bool) -> None:
    """Open a dialog requested from a popover on the previous run (one-shot; stale ids are ignored)."""
    request = st.session_state.pop(DIALOG_KEY, None)
    if not request:
        return
    kind, ident = request
    if kind == "void" and can_correct:
        ob = next((o for o in obligations if o["id"] == ident and not o["voided"]), None)
        if ob:
            _void_obligation_dialog(p, ob)
    elif kind == "unlink" and can_correct:
        link = next((ln for ln in links if ln["allocation_id"] == ident), None)
        if link:
            _unlink_dialog(p, link, next((o for o in obligations if o["id"] == link["obligation_id"]), None))
    elif kind == "supplier" and can_edit_suppliers:
        sup = next((s for s in suppliers if s["id"] == ident), None)
        if sup:
            _supplier_dialog(p, sup)


# =====================================================================================  page
def render() -> None:
    p = common.principal()
    common.page_heading(t("us_set_eyebrow"), t("nav_settlement"), t("us_set_p"))
    if p is None or not p.allows("settlement", "read"):
        st.error(t("err_forbidden"))
        return
    svc = pick_execution_service(p, "settlement")
    if svc is None:
        return
    sid, cid = svc["service_id"], svc["client_id"]
    writable = svc["status"] != "archived"
    can_create = writable and p.allows("settlement", "create", cid)
    can_correct = writable and p.allows("settlement", "correct", cid)

    try:
        rep = _load("set_report", p, reports.execution_settlement, sid)
        obligations = _load("set_obligations", p, settlement.list_obligations, sid)
        links = _load("set_links", p, settlement.list_payment_links, sid)
        expenses = _load("set_unlinked", p, settlement.unlinked_execution_expenses, sid)
    except Exception as exc:  # noqa: BLE001 - translated, never a traceback
        st.error(common.error_message(exc))
        return

    _summary(rep)
    _obligations_section(p, svc, obligations, can_create, can_correct)
    _links_section(p, links, obligations, expenses, can_create, can_correct)
    _unlinked_section(expenses)
    # Supplier master data is shared across clients: the domain checks "on at least one client".
    sup_create, sup_correct = p.allows("settlement", "create"), p.allows("settlement", "correct")
    suppliers = _suppliers_section(p, sup_create, sup_correct)
    _open_requested_dialog(p, obligations, links, suppliers, can_correct, sup_correct)
