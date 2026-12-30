"""
Client payments page (مدفوعات العملاء) and the shared receipt dialogs.

Why it is built this way
------------------------
* A receipt is **one transfer split over services**: a header (date, method, reference) plus 1..n allocation
  lines ``{service, purpose, amount}``. The dialog offers each line as one "service · purpose" choice built from
  :func:`app.ledger.services_for_entry`, so the user can only pick combinations they may post (fees vs.
  charge funds vs. execution funds are separate permission modules).
* Amounts are typed as text and parsed strictly by :func:`app.money.parse_amount` (Arabic-Indic or Western
  digits, no floats). Every submission carries a :func:`common.form_token` idempotency key, so a double-click
  or a retry after a dropped connection never records the transfer twice.
* Money is append-only: a wrong receipt is **voided** (reversed with a reason), never edited or deleted. The
  void button is shown only for original, not-yet-reversed receipts the user may ``correct``; the ledger
  re-checks every right server-side anyway.
* The list shows only allocation lines the principal may read (the report layer filters per purpose); CSV
  export is offered only with an ``export`` right and is audited by :func:`app.reports.export_csv`.

Session state
-------------
* ``rec_client`` / ``rec_from`` / ``rec_to`` — list filters; ``rec_void_pick`` — entry chosen for voiding.
* ``rec_csv`` — prepared CSV ``(filename, bytes)`` waiting for download (cleared when filters change).
* ``rd_client`` / ``rd_lines`` — client and number of lines inside the new-receipt dialog.
* ``_tok_rcpt_new`` / ``_tok_rvoid_<id>`` — idempotency tokens (managed by :mod:`app.ui.common`).
"""

from __future__ import annotations

from datetime import date

import streamlit as st

from app import ledger, reports
from app.config import cairo_today
from app.i18n import t
from app.logging_config import get_logger
from app.money import AmountError, parse_amount
from app.permissions import PURPOSE_MODULE
from app.ui import common
from app.ui.common import esc, html_block, money, panel_head, tag

log = get_logger("ui.receipts")

MIN_DATE = date(2000, 1, 1)
MAX_LINES = 8                                   # UI cap per receipt (ledger allows up to 20)
ENTRY_METHODS = tuple(m for m in ledger.METHODS if m != ledger.OPENING)


# =====================================================================================  shared helpers
def can_record(p) -> bool:
    """May ``p`` record a receipt on at least one client (fees or charge/execution funds)?"""
    return p.is_staff and (p.allows("fees_received", "create") or p.allows("pass_through", "create"))


def can_read(p) -> bool:
    return p.is_staff and (p.allows("fees_received", "read") or p.allows("pass_through", "read"))


def client_options(p) -> list[dict]:
    """Active clients visible to ``p`` (cached per session; used by every client picker on these pages)."""
    return common.cached(("ul_clients", p.id), lambda: reports.client_directory(p, "", limit=1000))


def client_caption(c: dict) -> str:
    """Plain-text label of a client for select boxes: "File 12 · Name · plot"."""
    text = f"{t('file_n', n=common.num(c['file_number']))} · {c['name']}"
    if c.get("plot_number"):
        text += f" · {c['plot_number']}"
    return text


def pick_client(p, key: str, label: str, *, allow_all: bool = False, fixed: int | None = None) -> int | None:
    """Client select box. ``allow_all`` adds an "All" option (returns None); ``fixed`` skips the widget."""
    if fixed is not None:
        return fixed
    clients = client_options(p)
    by_id = {c["id"]: c for c in clients}
    ids: list = ([None] if allow_all else []) + list(by_id)
    if not ids:
        return None
    return st.selectbox(label, ids, key=key,
                        format_func=lambda i: t("filter_all") if i is None else client_caption(by_id[i]))


def method_label(method: str) -> str:
    return t(f"rp_method_{method}")


def purpose_label(purpose: str) -> str:
    return t(f"rp_purpose_{purpose}")


def date_input(label: str, key: str, value: date | None = None) -> date:
    """Business-date picker limited to the ledger's valid range (2000-01-01 … today in Cairo)."""
    today = cairo_today()
    return st.date_input(label, value=value or today, min_value=MIN_DATE, max_value=today, key=key,
                         format="DD/MM/YYYY")


def entry_tags(r: dict) -> str:
    """Status tags of a ledger row: reversal / reversed / opening balance."""
    out = ""
    if r.get("entry_type") == "reversal":
        out += tag(t("rp_entry_reversal"), "red")
    elif r.get("is_reversed"):
        out += tag(t("ul_reversed"), "slate")
    if r.get("is_opening"):
        out += tag(t("rp_opening_flag"), "sand")
    return out


def can_void_receipt(p, r: dict) -> bool:
    """Show the void action? (original, not reversed, right to correct its purpose, opening → admin only)."""
    return (r.get("entry_type") == "original" and not r.get("is_reversed")
            and (not r.get("is_opening") or p.is_admin)
            and p.allows(PURPOSE_MODULE[r["purpose"]], "correct", r["client_id"]))


# =====================================================================================  dialogs
def receipt_dialog(p, client_id: int | None = None, service_id: int | None = None) -> None:
    """New (split) receipt. ``client_id`` fixes the client (client file); ``service_id`` pre-selects line 1."""

    def body() -> None:
        cid = pick_client(p, "rd_client", t("client_select"), fixed=client_id)
        if cid is None:
            html_block(common.empty(t("no_results"), t("no_results_sub")))
            return
        try:
            services = common.cached(("ul_rsvc", p.id), lambda c: ledger.services_for_entry(p, c, "receipt"), cid)
        except Exception as exc:  # noqa: BLE001 - shown as a translated message
            st.error(common.error_message(exc))
            return
        combos = [(s["id"], pu) for s in services for pu in s["purposes"]]
        if not combos:
            st.info(t("ul_no_receipt_services"))
            return
        names = {s["id"]: common.svc_label(s) for s in services}
        default = next((i for i, c in enumerate(combos) if c[0] == service_id), 0)
        n = int(st.number_input(t("ul_lines"), min_value=1, max_value=MAX_LINES, value=1, step=1, key="rd_lines",
                                help=t("ul_lines_help")))
        with st.form("rd_form", border=False):
            c1, c2 = st.columns(2)
            with c1:
                received = date_input(t("rec_date"), "rd_date")
            with c2:
                method = st.selectbox(t("rec_method"), ENTRY_METHODS, format_func=method_label, key="rd_method")
            lines = []
            for i in range(n):
                a, b = st.columns([3, 2])
                with a:
                    combo = st.selectbox(t("ul_line_n", n=common.num(i + 1)), range(len(combos)),
                                         index=default if i == 0 else 0, key=f"rd_combo_{i}",
                                         format_func=lambda k: f"{names[combos[k][0]]} · {purpose_label(combos[k][1])}")
                with b:
                    amount = st.text_input(t("amount_egp"), key=f"rd_amt_{i}", placeholder="0")
                lines.append((combos[combo], amount))
            reference = st.text_input(t("ul_reference"), max_chars=120, key="rd_ref")
            notes = st.text_area(t("notes"), max_chars=4000, placeholder=t("notes_ph"), key="rd_notes")
            submit = st.form_submit_button(t("save_receipt"), type="primary")
        if not submit:
            return
        allocations = []
        try:
            for (sid, purpose), text in lines:
                allocations.append({"service_id": sid, "purpose": purpose, "amount_pt": parse_amount(text)})
        except AmountError as exc:
            st.error(common.error_message(exc))
            return
        ok, res = common.run_action(
            lambda: ledger.post_receipt(p, cid, received, method, reference=reference, notes=notes,
                                        allocations=allocations, idempotency_key=common.form_token("rcpt_new")),
            t("ul_receipt_saved"), token_name="rcpt_new")
        if ok:
            log.info("ui.receipt.posted", receipt=res["receipt_id"], lines=len(allocations))
            st.rerun()

    st.dialog(t("f_receipt"), width="large")(body)()


def void_receipt_dialog(p, r: dict) -> None:
    """Reverse a whole receipt (all its allocation lines) with a mandatory reason."""
    hid = r["header_id"]

    def body() -> None:
        st.write(t("ul_void_receipt_confirm", date=common.date_(r["received_on"]), client=r["client_name"]))
        st.caption(t("ul_void_note"))
        with st.form(f"rv_form_{hid}", border=False):
            reason = st.text_area(t("ul_reason"), max_chars=2000)
            sure = st.checkbox(t("ul_confirm_check"))
            submit = st.form_submit_button(t("ul_void"), type="primary")
        if not submit:
            return
        if not sure:
            st.error(t("ul_err_confirm"))
            return
        token = f"rvoid_{hid}"
        ok, _ = common.run_action(
            lambda: ledger.void_receipt(p, hid, reason, idempotency_key=common.form_token(token)),
            t("ul_voided"), token_name=token)
        if ok:
            log.info("ui.receipt.voided", receipt=hid)
            st.session_state.pop("rec_void_pick", None)
            st.rerun()

    st.dialog(t("ul_void_receipt"))(body)()


# =====================================================================================  list rendering
def receipt_rows(p, rows: list[dict], *, with_client: bool = True) -> tuple[list[str], list[list[str]]]:
    """Table headers + escaped cells for receipt allocation rows."""
    headers = [t("col_rec_date")] + ([t("col_client")] if with_client else []) + [
        t("col_service"), t("col_kind"), t("col_amount"), t("col_rec_method"), t("col_details")]
    if p.is_admin:
        headers.append(t("col_by"))
    out = []
    for r in rows:
        details = esc(r.get("reference") or "")
        if r.get("reason"):
            details += f'<small class="muted">{esc(r["reason"])}</small>'
        cells = [common.date_(r["received_on"])]
        if with_client:
            cells.append(f'{esc(r["client_name"])}<small class="muted"> · '
                         f'{esc(t("file_n", n=common.num(r["file_number"])))}</small>')
        cells += [esc(common.label(r, "type_name")), esc(purpose_label(r["purpose"])) + entry_tags(r),
                  money(r["amount_pt"]), esc(method_label(r["method"])), details or "—"]
        if p.is_admin:
            cells.append(esc(r.get("created_by_name") or "—"))
        out.append(cells)
    return headers, out


def void_picker(p, rows: list[dict], key: str) -> None:
    """"Choose entry → void" control under a list (receipts grouped by header)."""
    heads: dict[int, dict] = {}
    for r in rows:
        if can_void_receipt(p, r):
            heads.setdefault(r["header_id"], r)
    if not heads:
        return
    with st.expander(t("ul_correct_entry")):
        hid = st.selectbox(t("choose_entry"), list(heads), key=key,
                           format_func=lambda h: f"{common.date_(heads[h]['received_on'])} · "
                                                 f"{heads[h]['client_name']} · "
                                                 f"{common.money_text(heads[h].get('header_total_pt', heads[h]['amount_pt']))}")
        if st.button(t("ul_void"), key=f"{key}_btn"):
            void_receipt_dialog(p, heads[hid])


# =====================================================================================  page
def render() -> None:
    p = common.principal()
    common.inject_css()
    common.page_heading(t("rec_eyebrow"), t("nav_receipts"), t("rec_p"))
    if not can_read(p):
        html_block(common.empty(t("err_forbidden")))
        return

    if can_record(p) and st.button(t("add_receipt"), type="primary", key="rec_new"):
        receipt_dialog(p)

    c1, c2, c3 = st.columns([2, 1, 1])
    with c1:
        client_id = pick_client(p, "rec_client", t("filter_client"), allow_all=True)
    with c2:
        d_from = st.date_input(t("filter_from"), value=None, min_value=MIN_DATE, key="rec_from", format="DD/MM/YYYY")
    with c3:
        d_to = st.date_input(t("filter_to"), value=None, min_value=MIN_DATE, key="rec_to", format="DD/MM/YYYY")

    try:
        rows = common.cached(("ul_receipts", p.id),
                             lambda c, f, to: reports.receipts_list(p, client_id=c, date_from=f, date_to=to, limit=500),
                             client_id, d_from, d_to)
    except Exception as exc:  # noqa: BLE001 - translated, never a traceback
        st.error(common.error_message(exc))
        return

    total = sum(r["amount_pt"] for r in rows)
    headers, cells = receipt_rows(p, rows)
    right = f'<span class="pill">{esc(t("total_x", x=common.money_text(total)))}</span>' if rows else ""
    html_block(f'<section class="panel">{panel_head(t("rec_recorded"), right, count=len(rows))}'
               f'{common.table(headers, cells, common.empty(t("no_receipts"), t("no_receipts_sub")))}</section>')
    if len(rows) >= 500:
        st.caption(t("ul_list_capped", n=common.num(500)))

    void_picker(p, rows, "rec_void_pick")
    _export(p, client_id, d_from, d_to)


def _export(p, client_id, d_from, d_to) -> None:
    """Two-step CSV export (prepare → download) so the audited export only runs on request."""
    if not (p.allows("fees_received", "export") or p.allows("pass_through", "export")):
        return
    params = (client_id, d_from, d_to)
    prepared = st.session_state.get("rec_csv")
    if prepared and prepared[0] != params:
        prepared = None
    if prepared is None:
        if st.button(t("ul_prepare_csv"), key="rec_csv_btn"):
            try:
                name, data = reports.export_csv(p, "receipts", client_id=client_id, date_from=d_from, date_to=d_to)
            except Exception as exc:  # noqa: BLE001
                st.error(common.error_message(exc))
                return
            st.session_state["rec_csv"] = (params, name, data)
            log.info("ui.receipts.exported")
            st.rerun()
        return
    _, name, data = prepared
    st.download_button(t("download_csv"), data, file_name=name, mime="text/csv", key="rec_csv_dl")
