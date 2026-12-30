"""
Clients directory (العملاء) and the client file (ملف العميل).

Why it is built this way
------------------------
* **Directory** — search by name (Arabic-folded), file number or plot via :func:`app.reports.client_directory`,
  shown as client cards like the HTML trial. "New client" creates the file AND its portal login atomically
  (:func:`app.accounts.provision_client`); the temporary password is shown exactly once and never logged.
* **Client file** — one tab per service, each an *independent account*: cash in/out and cash balance on one
  side, agreed fee / outstanding fees / fee margin (and supplier outstanding for execution) on the other, with
  the contract labels from :mod:`app.reports` (cash balance is not profit). Fields the user may not see are
  simply absent from the report output and are never rendered as zero.
* **Agreements** are versioned: drafts can be approved (``agreements.correct``; a revision needs a reason) or
  discarded; approved versions are immutable.
* **Writes** go through :mod:`app.ledger` / :mod:`app.accounts` inside :func:`common.run_action` with an
  idempotency token; buttons are hidden without the right for *this* client, and the domain re-checks.
* Receipt / expense dialogs and void pickers are shared with the list pages (:mod:`app.ui.receipts`,
  :mod:`app.ui.expenses`).

Session state
-------------
* ``client_id`` — selected client of the file page (set via ``common.go("client", client_id=..., _crumb=name)``).
* ``cl_q`` / ``cl_inactive`` — directory search text and "show disabled files" toggle.
* ``cl_new`` — open the new-client dialog on arrival (set by the dashboard quick action).
* ``cl_creds`` — one-time credentials of the client just created (popped as soon as they are dismissed).
* ``ul_draft_<service_id>`` — ``(agreement_id, row_version)`` of a draft created in this session (fallback when
  the ledger offers no agreement list).
* ``_tok_*`` — idempotency tokens (managed by :mod:`app.ui.common`).
"""

from __future__ import annotations

import streamlit as st

from app import accounts, ledger, reports
from app.catalog import COMPANY, EXECUTION, SERVICE_TYPES
from app.config import cairo_today
from app.errors import NotFound
from app.i18n import lang, t
from app.logging_config import get_logger
from app.money import AmountError, fmt_rate, parse_amount, parse_int, parse_rate_bp
from app.ui import common, expenses, receipts
from app.ui import projects as pj_ui
from app.ui.common import esc, html_block, money, panel_head, tag

log = get_logger("ui.clients")

CLIENT_KEY = "client_id"
CREDS_KEY = "cl_creds"
GRID_COLUMNS = 3
STATUS_TONE = {"active": "", "completed": "slate", "archived": "red"}

# Account panel layout: (field, highlight). Labels/formulas come from the report output itself.
CASH_FIELDS = (("fees_received_pt", False), ("pass_through_received_pt", False), ("execution_received_pt", False),
               ("total_received_pt", False), ("fee_borne_pt", False), ("client_borne_pt", False),
               ("execution_paid_pt", False), ("total_paid_pt", False), ("cash_balance_pt", True))
FEE_FIELDS = (("entitlement_pt", False), ("supervision_basis_pt", False), ("fee_paid_basis_pt", False),
              ("fee_approved_basis_pt", False), ("outstanding_fees_pt", True), ("estimated_fee_margin_pt", True),
              ("realized_fee_cash_pt", False), ("pass_through_remaining_pt", False),
              ("approved_obligations_total_pt", False), ("linked_payments_pt", False),
              ("supplier_outstanding_pt", True), ("execution_client_position_pt", False))
FORMULA_FIELDS = ("cash_balance_pt", "outstanding_fees_pt", "estimated_fee_margin_pt", "supplier_outstanding_pt")


# =====================================================================================  helpers
def _type_label(code: str) -> str:
    for c, ar, en, _ in SERVICE_TYPES:
        if c == code:
            return ar if lang() == "ar" else en
    return code


def _initial(name: str) -> str:
    return (name or "?").strip()[:1] or "?"


def _open_client(c: dict) -> None:
    common.go("client", **{CLIENT_KEY: c["id"], "_crumb": c["name"]})


def _show_credentials(creds: dict) -> None:
    """Render the one-time login handoff (username + temporary password)."""
    st.success(t("ul_client_created", n=common.num(creds["file_number"])))
    html_block(f'<h3>{esc(t("creds_title"))}</h3>'
               f'{common.credentials_box(creds["username"], creds["temp_password"])}'
               f'<p class="form-hint">{esc(t("creds_note"))}</p>')


# =====================================================================================  directory
def _new_client_dialog(p) -> None:
    def body() -> None:
        creds = st.session_state.get(CREDS_KEY)
        if creds:
            _show_credentials(creds)
            c1, c2 = st.columns(2)
            if c1.button(t("done"), key="cl_creds_done", type="primary"):
                st.session_state.pop(CREDS_KEY, None)
                st.rerun()
            if c2.button(t("open_file"), key="cl_creds_open"):
                st.session_state.pop(CREDS_KEY, None)
                _open_client({"id": creds["client_id"], "name": creds["name"]})
            return
        with st.form("cl_new_form", border=False):
            name = st.text_input(t("client_name"), max_chars=160)
            c1, c2 = st.columns(2)
            with c1:
                plot = st.text_input(t("plot"), max_chars=60, placeholder=t("plot_ph"))
                mobile = st.text_input(t("phone"), max_chars=40)
            with c2:
                location = st.text_input(t("ul_location"), max_chars=200)
                file_text = st.text_input(t("ul_file_number_optional"), max_chars=7) if p.is_admin else ""
            notes = st.text_area(t("notes"), max_chars=4000, placeholder=t("notes_ph"))
            st.caption(t("client_hint"))
            submit = st.form_submit_button(t("save"), type="primary")
        if not submit:
            return
        try:
            file_number = parse_int(file_text, "err_file_number") if file_text.strip() else None
        except Exception as exc:  # noqa: BLE001 - DomainError → translated message
            st.error(common.error_message(exc))
            return
        ok, res = common.run_action(
            lambda: accounts.provision_client(p, name=name, plot_number=plot, mobile=mobile, location=location,
                                              notes=notes, file_number=file_number,
                                              idempotency_key=common.form_token("cl_new")),
            t("ul_client_saved"), token_name="cl_new")
        if ok:
            log.info("ui.client.created", client=res["client_id"])
            # Kept only until dismissed; the password is never written anywhere else.
            st.session_state[CREDS_KEY] = {**res, "name": name.strip()}
            st.rerun(scope="fragment")

    st.dialog(t("f_new_client"), width="medium")(body)()


def _client_card(c: dict) -> None:
    services = "".join(f"<span>{esc(common.svc_label(s))}</span>" for s in c.get("services", [])
                       if s.get("status") != "archived") or f"<span>{esc(t('no_services_yet'))}</span>"
    sub = " · ".join(x for x in (c.get("plot_number"), c.get("location")) if x)
    inactive = tag(t("inactive"), "red") if not c.get("is_active", True) else ""
    with st.container(key=f"cc_{c['id']}"):
        html_block(f'<div class="cc"><div class="client-card-top"><span class="avatar">{esc(_initial(c["name"]))}'
                   f'</span><span class="file-chip">{esc(t("file_n", n=common.num(c["file_number"])))}</span></div>'
                   f'<h3>{esc(c["name"])} {inactive}</h3><p>{esc(sub) or "&nbsp;"}</p>'
                   f'<div class="tags">{services}</div>{pj_ui.card_note(c.get("last_comment"))}</div>')
        if st.button(t("open_file"), key=f"open_{c['id']}", use_container_width=True):
            _open_client(c)


def render() -> None:
    """Client directory with search and the new-client dialog."""
    p = common.principal()
    common.inject_css()
    common.page_heading(t("clients_eyebrow"), t("nav_clients"), t("clients_p"))
    if not (p.is_staff and p.allows("clients", "read")):
        html_block(common.empty(t("err_forbidden")))
        return

    c1, c2, c3 = st.columns([4, 1, 1], vertical_alignment="bottom")
    with c1:
        q = st.text_input(t("ul_search"), key="cl_q", placeholder=t("search_ph"), label_visibility="collapsed")
    with c2:
        include_inactive = st.toggle(t("ul_show_inactive"), key="cl_inactive")
    with c3:
        if p.can_create_clients() and st.button(t("add_client"), type="primary", key="cl_add"):
            _new_client_dialog(p)
    if st.session_state.pop("cl_new", False) and p.can_create_clients():
        _new_client_dialog(p)
    elif st.session_state.get(CREDS_KEY):
        # The dialog was closed with ✕ before the credentials were dismissed: show them once more here.
        _show_credentials(st.session_state.pop(CREDS_KEY))

    try:
        clients = common.cached(("ul_dir", p.id), lambda s, inc: reports.client_directory(p, s, inc, 200),
                                q.strip(), include_inactive)
    except Exception as exc:  # noqa: BLE001
        st.error(common.error_message(exc))
        return

    st.caption(t("n_files", n=common.num(len(clients))))
    if not clients:
        html_block(common.empty(t("no_results"), t("no_results_sub")))
        return
    for start in range(0, len(clients), GRID_COLUMNS):
        cols = st.columns(GRID_COLUMNS)
        for col, c in zip(cols, clients[start:start + GRID_COLUMNS]):
            with col:
                _client_card(c)


# =====================================================================================  client-file dialogs
def _edit_client_dialog(p, client: dict) -> None:
    cid = client["id"]
    may_identity = p.allows("clients", "edit", cid)
    may_contact = p.allows("contact", "edit", cid) and "mobile" in client

    def body() -> None:
        with st.form("cl_edit_form", border=False):
            vals = {}
            if may_identity:
                vals["name"] = st.text_input(t("client_name"), client["name"], max_chars=160)
                vals["plot_number"] = st.text_input(t("plot"), client.get("plot_number") or "", max_chars=60)
            if may_contact:
                vals["mobile"] = st.text_input(t("phone"), client.get("mobile") or "", max_chars=40)
                vals["location"] = st.text_input(t("ul_location"), client.get("location") or "", max_chars=200)
            if may_identity:
                vals["notes"] = st.text_area(t("notes"), client.get("notes") or "", max_chars=4000)
            submit = st.form_submit_button(t("save"), type="primary")
        if not submit:
            return
        # Send only the fields that changed (each field needs its own right).
        changed = {k: v for k, v in vals.items() if v != (client.get(k) or "")}
        if not changed:
            st.info(t("ul_nothing_changed"))
            return
        ok, _ = common.run_action(lambda: ledger.update_client(p, cid, **changed), t("saved"))
        if ok:
            log.info("ui.client.updated", client=cid, fields=",".join(sorted(changed)))
            if "name" in changed:
                st.session_state["_crumb"] = changed["name"].strip()
            st.rerun()

    st.dialog(t("edit_client"))(body)()


def _active_dialog(p, client: dict) -> None:
    cid, active = client["id"], not client["is_active"]

    def body() -> None:
        st.write(t("ul_activate_confirm") if active else t("ul_deactivate_confirm"))
        with st.form("cl_active_form", border=False):
            reason = st.text_area(t("ul_reason"), max_chars=2000)
            submit = st.form_submit_button(t("ul_activate") if active else t("ul_deactivate"), type="primary")
        if submit:
            ok, _ = common.run_action(lambda: ledger.set_client_active(p, cid, active, reason), t("saved"))
            if ok:
                log.info("ui.client.active_set", client=cid, active=active)
                st.rerun()

    st.dialog(t("ul_activate") if active else t("ul_deactivate"))(body)()


def _open_service_dialog(p, client: dict) -> None:
    cid = client["id"]

    def body() -> None:
        # Outside the form so changing the project reruns the dialog and refreshes the free service types:
        # a type may be open once per project (and once outside any project).
        project_id = pj_ui.project_picker(client, "cl_svc_project")
        taken = {s["service_type_code"] for s in client["services"]
                 if s["status"] != "archived" and s.get("project_id") == project_id}
        codes = [c for c, *_ in SERVICE_TYPES if c != COMPANY and c not in taken]
        if not codes:
            st.info(t("ul_all_services_open"))
            return
        with st.form("cl_svc_form", border=False):
            code = st.selectbox(t("service_type"), codes, format_func=_type_label)
            opened = receipts.date_input(t("ul_opened_on"), "cl_svc_date")
            notes = st.text_area(t("notes"), max_chars=4000, placeholder=t("notes_ph"))
            st.caption(t("service_hint"))
            submit = st.form_submit_button(t("save"), type="primary")
        if submit:
            ok, res = common.run_action(
                lambda: ledger.open_service(p, cid, code, opened, notes=notes, project_id=project_id,
                                            idempotency_key=common.form_token(f"svc_{cid}")),
                t("ul_service_opened"), token_name=f"svc_{cid}")
            if ok:
                log.info("ui.service.opened", service=res["service_id"], client=cid, type=code)
                st.rerun()

    st.dialog(t("f_service"))(body)()


def _agreement_dialog(p, s: dict) -> None:
    """New draft agreement version (fixed fee, or supervision rate for execution)."""
    sid = s["service_id"]
    supervision = s["service_type_code"] == EXECUTION
    revision = bool(s.get("agreement"))

    def body() -> None:
        with st.form(f"ag_form_{sid}", border=False):
            c1, c2 = st.columns(2)
            with c1:
                signed = receipts.date_input(t("contract_date"), f"ag_date_{sid}")
            with c2:
                effective = st.date_input(t("ul_effective_from"), value=cairo_today(), min_value=receipts.MIN_DATE,
                                          key=f"ag_eff_{sid}", format="DD/MM/YYYY")
            if supervision:
                rate_text = st.text_input(t("rate"), key=f"ag_rate_{sid}", placeholder="10")
                basis = st.radio(t("basis"), ("paid", "approved"), format_func=lambda b: t(f"rp_basis_{b}"),
                                 horizontal=True, key=f"ag_basis_{sid}")
                eligible = st.text_area(t("ul_eligible_note"), max_chars=2000, key=f"ag_el_{sid}")
                excluded = st.text_area(t("ul_excluded_note"), max_chars=2000, key=f"ag_ex_{sid}")
            else:
                fee_text = st.text_input(t("agreed_fees"), key=f"ag_fee_{sid}", placeholder="0")
            why = st.text_area(t("ul_revision_reason"), max_chars=2000, key=f"ag_why_{sid}") if revision else ""
            submit = st.form_submit_button(t("ul_save_draft"), type="primary")
        if not submit:
            return
        try:
            if supervision:
                terms = {"rate_bp": parse_rate_bp(rate_text), "supervision_basis": basis,
                         "eligible_basis_note": eligible, "excluded_basis_note": excluded}
            else:
                terms = {"fixed_fee_pt": parse_amount(fee_text, allow_zero=True)}
        except AmountError as exc:
            st.error(common.error_message(exc))
            return
        token = f"ag_{sid}"
        ok, res = common.run_action(
            lambda: ledger.create_agreement_draft(p, sid, agreement_date=signed, effective_from=effective,
                                                  revision_reason=why, idempotency_key=common.form_token(token),
                                                  **terms),
            t("ul_draft_saved"), token_name=token)
        if ok:
            st.session_state[f"ul_draft_{sid}"] = (res["agreement_id"], res["row_version"])
            log.info("ui.agreement.drafted", agreement=res["agreement_id"], service=sid)
            st.rerun()

    st.dialog(t("ul_new_agreement"))(body)()


def _draft_action_dialog(p, s: dict, draft: dict, approve: bool) -> None:
    """Approve (``agreements.correct``) or discard (``agreements.edit``) the open draft."""
    sid, aid = s["service_id"], draft["id"]
    revision = bool(s.get("agreement"))

    def body() -> None:
        st.write(t("ul_approve_confirm") if approve else t("ul_discard_confirm"))
        if approve and revision:
            st.warning(t("ul_revision_warning"))
        with st.form(f"agx_form_{aid}", border=False):
            label = t("ul_reason") if (approve and revision) or not approve else t("ul_reason_optional")
            reason = st.text_area(label, max_chars=2000)
            sure = st.checkbox(t("ul_confirm_check"))
            submit = st.form_submit_button(t("ul_approve") if approve else t("ul_discard"), type="primary")
        if not submit:
            return
        if not sure:
            st.error(t("ul_err_confirm"))
            return
        if approve:
            fn = lambda: ledger.approve_agreement(p, aid, reason, row_version=draft.get("row_version"))  # noqa: E731
        else:
            fn = lambda: ledger.discard_agreement_draft(p, aid, reason)  # noqa: E731
        ok, _ = common.run_action(fn, t("ul_agreement_approved") if approve else t("ul_draft_discarded"))
        if ok:
            st.session_state.pop(f"ul_draft_{sid}", None)
            log.info("ui.agreement.approved" if approve else "ui.agreement.discarded", agreement=aid)
            st.rerun()

    st.dialog(t("ul_approve") if approve else t("ul_discard"))(body)()


# =====================================================================================  service tab
def _money_or_none(s: dict, field: str) -> str | None:
    return money(s[field]) if s.get(field) is not None else None


def _account_panel(s: dict) -> None:
    """Two-column account: cash movements | fees & obligations (only the fields present in ``s``)."""
    labels = s.get("labels", {})

    def rows(fields):
        return [(t(labels.get(f, "rp_" + f)), _money_or_none(s, f), hl) for f, hl in fields if f in s]

    cash, fees = rows(CASH_FIELDS), rows(FEE_FIELDS)
    if "first_transfer_date" in s:
        cash.append((t(labels.get("first_transfer_date", "rp_first_transfer")),
                     f'<span class="date-value">{common.date_(s["first_transfer_date"])}</span>', False))
    if not cash and not fees:
        html_block(f'<section class="panel"><p class="footnote">{esc(t("ul_no_figures"))}</p></section>')
        return
    cols = ""
    if cash:
        cols += f'<div><h3>{esc(t("ul_cash_account"))}</h3>{common.dl(cash)}</div>'
    if fees:
        title = t("ul_supervision_account") if s.get("is_execution") else t("ul_fees_account")
        cols += f'<div><h3>{esc(title)}</h3>{common.dl(fees)}</div>'
    notes = [f"<b>{esc(t(labels.get(f, '')))}</b>: {esc(t(s['formulas'][f]))}"
             for f in FORMULA_FIELDS if f in s.get("formulas", {}) and f in s]
    foot = f'<p class="footnote">{"<br>".join(notes)}</p>' if notes else ""
    head = panel_head(t("account_of", type=common.svc_label(s, "type_name")),
                      sub=t("rp_as_of", date=common.date_(st.session_state.get("_ul_as_of"))))
    banner = (f'<div class="warn-banner">{esc(t("rp_agreement_pending"))}</div>'
              if s.get("agreement_pending") else "")
    html_block(f'<section class="panel">{head}{banner}<div class="account-columns">{cols}</div>{foot}</section>')


def _find_draft(p, s: dict) -> dict | None:
    """Locate the open draft agreement of a service: ledger list API if available, else this session's draft."""
    lister = getattr(ledger, "list_agreements", None)
    if lister is not None:
        try:
            versions = common.cached(("ul_agreements", p.id), lambda sid: lister(p, sid), s["service_id"])
        except Exception as exc:  # noqa: BLE001
            st.error(common.error_message(exc))
            return None
        return next((v for v in versions if v.get("status") == "draft"), None)
    known = st.session_state.get(f"ul_draft_{s['service_id']}")
    return {"id": known[0], "row_version": known[1]} if known else None


def _agreement_section(p, s: dict) -> None:
    """Approved terms + draft workflow buttons (only for users who may read agreements)."""
    if "agreement" not in s:
        return
    cid, ag = s["client_id"], s["agreement"]
    if ag:
        if ag["fee_kind"] == "fixed":
            fee = [(t("agreed_fees"), money(ag["fixed_fee_pt"]), True)]
        else:
            fee = [(t("rate"), f"<bdi>{esc(fmt_rate(ag['rate_bp'], lang()))}</bdi>", True),
                   (t("basis"), esc(t(f"rp_basis_{ag['supervision_basis']}")), False),
                   (t("ul_eligible_note"), esc(ag.get("eligible_basis_note")) or None, False),
                   (t("ul_excluded_note"), esc(ag.get("excluded_basis_note")) or None, False)]
        body = common.dl([(t("ul_version"), common.num(ag["version"]), False),
                          (t("contract_date"), common.date_(ag["agreement_date"]), False),
                          (t("ul_effective_from"), common.date_(ag["effective_from"]), False)] + fee)
    else:
        body = f'<p class="footnote">{esc(t("ul_no_agreement"))}</p>'
    pending = tag(t("ul_draft_pending"), "sand") if s.get("has_draft_agreement") else ""
    html_block(f'<section class="panel">{panel_head(t("agreement"), pending)}<div class="panelpad">{body}</div></section>')

    sid = s["service_id"]
    cols = st.columns(3)
    if not s.get("has_draft_agreement"):
        if s["status"] != "archived" and p.allows("agreements", "create", cid):
            if cols[0].button(t("ul_new_agreement") if not ag else t("ul_revise_agreement"), key=f"ag_new_{sid}"):
                _agreement_dialog(p, s)
        return
    draft = _find_draft(p, s)
    if draft is None:
        st.caption(t("ul_draft_elsewhere"))
        return
    if p.allows("agreements", "correct", cid) and cols[0].button(t("ul_approve"), key=f"ag_ok_{sid}", type="primary"):
        _draft_action_dialog(p, s, draft, approve=True)
    if p.allows("agreements", "edit", cid) and cols[1].button(t("ul_discard"), key=f"ag_x_{sid}"):
        _draft_action_dialog(p, s, draft, approve=False)


def _service_settings(p, s: dict) -> None:
    """Client-visible progress status (``status.edit``), internal status and staff notes (``clients.edit``)."""
    sid, cid = s["service_id"], s["client_id"]
    may_status = "public_status" in s and p.allows("status", "edit", cid)
    may_edit = p.allows("clients", "edit", cid)
    if not (may_status or may_edit):
        return
    with st.expander(t("ul_service_settings")):
        if may_status:
            with st.form(f"pub_form_{sid}", border=False):
                options = list(ledger.PUBLIC_STATUSES)
                cur = s.get("public_status")
                pub = st.selectbox(t("ul_public_status"), options, index=options.index(cur) if cur in options else 0,
                                   format_func=lambda x: t(f"ul_pub_{x}"))
                note = st.text_input(t("ul_public_note"), s.get("public_note") or "", max_chars=300,
                                     help=t("ul_public_note_help"))
                if st.form_submit_button(t("ul_publish")):
                    ok, _ = common.run_action(lambda: ledger.set_public_status(p, sid, pub, note), t("saved"))
                    if ok:
                        log.info("ui.service.public_status", service=sid, status=pub)
                        st.rerun()
        if may_edit:
            with st.form(f"svc_status_form_{sid}", border=False):
                options = list(ledger.SERVICE_STATUSES)
                status = st.selectbox(t("ul_service_status"), options, index=options.index(s["status"]),
                                      format_func=lambda x: t(f"ul_svc_{x}"))
                reason = st.text_input(t("ul_reason_archive"), max_chars=2000)
                if st.form_submit_button(t("save")):
                    if status == s["status"]:
                        st.info(t("ul_nothing_changed"))
                    else:
                        ok, _ = common.run_action(lambda: ledger.set_service_status(p, sid, status, reason),
                                                  t("saved"))
                        if ok:
                            log.info("ui.service.status", service=sid, status=status)
                            st.rerun()
            with st.form(f"svc_notes_form_{sid}", border=False):
                notes = st.text_area(t("ul_staff_notes"), s.get("notes") or "", max_chars=4000)
                if st.form_submit_button(t("save")):
                    ok, _ = common.run_action(lambda: ledger.update_service_notes(p, sid, notes), t("saved"))
                    if ok:
                        st.rerun()


def _transactions(p, s: dict) -> None:
    """Receipts and expenses of this service (newest first) with the void pickers."""
    sid = s["service_id"]
    try:
        rows = common.cached(("ul_tx", p.id), lambda x: reports.service_transactions(p, x, "all", 100), sid)
    except Exception as exc:  # noqa: BLE001
        st.error(common.error_message(exc))
        return
    rec = [r for r in rows if r["row_kind"] == "receipt"]
    exp = [r for r in rows if r["row_kind"] == "expense"]
    cells = []
    for r in rows:
        if r["row_kind"] == "receipt":
            kind = tag(t("ul_in"), "")
            what = esc(t(f"rp_purpose_{r['purpose']}"))
            who = esc(r.get("reference") or "")
            extra = esc(receipts.method_label(r["method"]))
        else:
            kind = tag(t("ul_out"), "slate")
            what = esc(common.label(r, "category"))
            who = esc(r.get("payee") or "")
            extra = esc(expenses.funding_label(r["funding"]))
            if r.get("supervision_eligible"):
                extra += tag(t("ul_in_basis"), "sand")
        if r.get("reason"):
            who += f'<small class="muted">{esc(r["reason"])}</small>'
        cells.append([common.date_(r["date"]), kind, what + receipts.entry_tags(r), money(r["amount_pt"]), extra,
                      who or "—"])
    headers = [t("col_date"), t("ul_direction"), t("col_details"), t("col_amount"), t("ul_col_how"), t("ul_col_note")]
    html_block(f'<section class="panel">{panel_head(t("ul_service_activity"), count=len(rows))}'
               f'{common.table(headers, cells, common.empty(t("ul_no_activity"), t("ul_no_activity_sub")))}</section>')
    receipts.void_picker(p, rec, f"tx_rv_{sid}")
    expenses.void_picker(p, exp, f"tx_ev_{sid}")


def _service_tab(p, client: dict, s: dict) -> None:
    sid, cid = s["service_id"], client["id"]
    status = tag(t(f"ul_svc_{s['status']}"), STATUS_TONE.get(s["status"], ""))
    if s.get("public_status"):
        status += tag(t(f"ul_pub_{s['public_status']}"), "sand")
    opened = t("ul_opened_n", date=common.date_(s["opened_on"]))
    html_block(f'<div class="quick-row">{status}<span class="muted">{esc(opened)}</span></div>')
    if s.get("public_note"):
        st.caption(f'{t("ul_public_note")}: {s["public_note"]}')

    # Per-service actions (pre-select this service in the shared dialogs).
    postable = client["is_active"] and s["status"] != "archived"
    b = st.columns(4)
    if postable and (p.allows("fees_received", "create", cid) or p.allows("pass_through", "create", cid)):
        if b[0].button(t("add_receipt"), key=f"svc_rcpt_{sid}"):
            receipts.receipt_dialog(p, client_id=cid, service_id=sid)
    if postable and p.allows("expenses", "create", cid):
        if b[1].button(t("add_expense"), key=f"svc_exp_{sid}"):
            expenses.expense_dialog(p, client_id=cid, service_id=sid)
    if s.get("is_execution"):
        if p.allows("estimates", "read", cid) and b[2].button(t("nav_estimates"), key=f"svc_est_{sid}"):
            common.go("estimates", exec_service_id=sid)
        if p.allows("settlement", "read", cid) and b[3].button(t("nav_settlement"), key=f"svc_set_{sid}"):
            common.go("settlement", exec_service_id=sid)

    _account_panel(s)
    _agreement_section(p, s)
    _transactions(p, s)
    _service_settings(p, s)


# =====================================================================================  client file page
def render_profile() -> None:
    """Client file: header, actions and one tab per service."""
    p = common.principal()
    common.inject_css()
    cid = st.session_state.get(CLIENT_KEY)
    focus = st.session_state.pop("_focus", None)        # one-shot, set by the search page
    if not p.is_staff or cid is None:
        html_block(common.empty(t("ul_no_client_selected"), t("ul_no_client_selected_sub")))
        if st.button(t("back_clients"), key="cl_back_empty"):
            common.go("clients")
        return
    try:
        client = common.cached(("ul_profile", p.id), lambda c: reports.client_profile(p, c), cid)
    except NotFound:
        html_block(common.empty(t("err_not_found"), t("no_results_sub")))
        if st.button(t("back_clients"), key="cl_back_nf"):
            common.go("clients")
        return
    except Exception as exc:  # noqa: BLE001
        st.error(common.error_message(exc))
        return
    st.session_state["_ul_as_of"] = client["as_of"]

    if st.button(t("back_clients"), key="cl_back"):
        common.go("clients")
    sub = " · ".join(x for x in (client.get("plot_number"), client.get("location"), client.get("mobile")) if x)
    common.page_heading(t("file_n", n=common.num(client["file_number"])), client["name"], sub)
    if not client["is_active"]:
        html_block(f'<div class="warn-banner">{esc(t("ul_client_inactive"))}</div>')
    if client.get("notes"):
        st.caption(f'{t("ul_staff_notes")}: {client["notes"]}')

    # Client-level actions, each gated by the right on THIS client.
    actions = st.columns(5)
    if (p.allows("clients", "edit", cid) or p.allows("contact", "edit", cid)) and \
            actions[0].button(t("edit_client"), key="cl_edit"):
        _edit_client_dialog(p, client)
    if client["is_active"] and p.allows("agreements", "create", cid) and \
            actions[1].button(t("add_service"), key="cl_svc"):
        _open_service_dialog(p, client)
    if client["is_active"] and (p.allows("fees_received", "create", cid) or p.allows("pass_through", "create", cid)) \
            and client["services"] and actions[2].button(t("add_receipt"), key="cl_rcpt"):
        receipts.receipt_dialog(p, client_id=cid)
    if client["is_active"] and p.allows("expenses", "create", cid) and client["services"] and \
            actions[3].button(t("add_expense"), key="cl_exp"):
        expenses.expense_dialog(p, client_id=cid)
    if p.allows("clients", "edit", cid) and \
            actions[4].button(t("ul_activate") if not client["is_active"] else t("ul_deactivate"), key="cl_active"):
        _active_dialog(p, client)

    pj_ui.render_last_note(p, client)
    pj_ui.render_projects(p, client)

    services = client["services"]
    if not services:
        desc = t("client_no_services_admin") if p.allows("agreements", "create", cid) else t("client_no_services_emp")
        html_block(common.empty(t("client_no_services"), desc))
    else:
        labels = [common.svc_label(s, "type_name") + (f" · {t('ul_svc_archived')}" if s["status"] == "archived" else "")
                  for s in services]
        # A search hit on a service selects its tab. The chosen default is kept per client so later reruns keep
        # the same tabs element (and therefore the tab the user is on) instead of jumping back to the first.
        tab_key = f"_svc_tab_{cid}"
        if focus and focus[0] == "service":
            hit = next((i for i, s in enumerate(services) if s["service_id"] == focus[1]), None)
            if hit is not None:
                st.session_state[tab_key] = labels[hit]
        default = st.session_state.get(tab_key)
        with st.container(key="cl_svc_tabs"):
            tabs = st.tabs(labels, default=default if default in labels else None)
            for tab, s in zip(tabs, services):
                with tab:
                    _service_tab(p, client, s)
    pj_ui.render_comments(p, client)
    if focus:
        _apply_focus(focus, services)


def _apply_focus(focus: tuple[str, int], services: list[dict]) -> None:
    """Search result → bring the hit into view once: scroll to the service tabs (the tab itself is selected via
    ``st.tabs(default=...)``) or scroll to + highlight the project card / comment. Only integers reach the
    script (no user text), so the injected JS is static."""
    kind, oid = focus[0], int(focus[1])
    target = ""
    if kind == "service":
        found = any(s["service_id"] == oid for s in services)
        target = "cl_svc_tabs" if found else ""
    elif kind == "project":
        target = f"pj_card_{oid}"
    elif kind == "comment":
        target = f"cm_{oid}"
    if not target:
        return
    log.info("ui.client.focus", kind=kind)
    st.html(f"""<style>.st-key-{target} .project-card,.st-key-{target} .comment{{
                 animation:srFocus 2.8s ease-out forwards;border-color:#e9b949}}</style>
<script>(function(){{
  var target="st-key-{target}", block="{"start" if kind == "service" else "center"}", n=0;
  function step(){{
    var el=document.querySelector("."+target);
    if(!el){{ if(++n<50) setTimeout(step,100); return; }}
    el.scrollIntoView({{behavior:"smooth",block:block}});
  }}
  setTimeout(step,150);
}})();</script>""", unsafe_allow_javascript=True)
