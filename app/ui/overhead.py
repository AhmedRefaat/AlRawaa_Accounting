"""
Company expenses page (مصروفات الشركة) — ADMIN ONLY: company expenses, categories, comments, company result.

Why it is built this way
------------------------
* **Overhead lives only on the company account** (reserved file 1000, service ``company``). It never appears in
  a client account or the portal and is deducted **once** in the company result (contract §2, §3).
* The overhead list, totals by category and the period filter come from :func:`app.reports.overhead_report`,
  which already applies the ``overhead`` record scope (own / all). Posting and voiding go through
  :func:`app.ledger.post_overhead` / :func:`app.ledger.void_expense` (append-only: a void is a reversal row with a
  reason; nothing is deleted).
* The **company result** (:func:`app.reports.company_result`) is shown on two clearly labelled bases —
  *estimated* (fee margin of all services to date − overhead) and *realized* (fee cash in the period −
  overhead) — with the accountant-approval note, because contract entitlements are not period figures.
  It is only rendered for principals allowed to see it (fee margin across ALL clients + overhead).
* Exports are generated only on an explicit click (each export is audited by the domain / audit module).

Session state
-------------
* ``oh_from`` / ``oh_to`` — period filter (date inputs).
* ``oh_dialog`` — pending void request ``("void", expense_id)`` raised inside a popover.
* ``oh_export`` / ``cr_export`` — prepared ``(file_name, bytes)`` downloads for the current period.
"""

from __future__ import annotations

import csv
import io
from datetime import date

import streamlit as st

from app import audit, company, ledger, reports
from app.config import cairo_today
from app.i18n import t
from app.logging_config import get_logger
from app.models import METHODS
from app.money import AmountError, parse_amount
from app.ui import common
from app.ui.common import esc, html_block, money, panel_head, tag

log = get_logger("ui.overhead")

DIALOG_KEY = "oh_dialog"
COMPANY = "company"


# =====================================================================================  helpers
def _period() -> tuple[date, date]:
    today = cairo_today()
    c1, c2 = st.columns(2)
    d_from = c1.date_input(t("filter_from"), value=date(today.year, 1, 1), max_value=today, key="oh_from",
                           format="DD/MM/YYYY")
    d_to = c2.date_input(t("filter_to"), value=today, max_value=today, key="oh_to", format="DD/MM/YYYY")
    if d_from > d_to:
        st.warning(t("us_err_period"))
        d_from, d_to = d_to, d_from
    return d_from, d_to


def _categories(p) -> list[dict]:
    """Active company overhead categories (bilingual), from the ledger catalogue reader."""
    return common.cached(("oh_categories", p.id), lambda: ledger.categories_for(p, COMPANY))


def _egp(pt: int | None) -> str:
    """Plain CSV amount in EGP with two decimals (no locale digits: spreadsheets must parse it)."""
    if pt is None:
        return ""
    sign = "-" if pt < 0 else ""
    return f"{sign}{abs(pt) // 100}.{abs(pt) % 100:02d}"


# =====================================================================================  dialogs
def _new_overhead_dialog(p) -> None:
    def body() -> None:
        cats = _categories(p)
        if not cats:
            st.info(t("us_no_categories"))
            return
        by = {c["id"]: c for c in cats}
        with st.form("oh_new_form", border=False):
            c1, c2 = st.columns(2)
            when = c1.date_input(t("pay_date"), value=cairo_today(), max_value=cairo_today(), format="DD/MM/YYYY")
            amount = c2.text_input(t("amount_egp"), placeholder="0.00")
            cat = st.selectbox(t("category"), list(by), format_func=lambda i: common.label(by[i]))
            method = st.selectbox(t("method"), list(METHODS), format_func=lambda m_: t(f"rp_method_{m_}"))
            payee = st.text_input(t("payee"), max_chars=160)
            notes = st.text_area(t("notes"), max_chars=4000, placeholder=t("notes_ph"))
            go = st.form_submit_button(t("save_expense"), type="primary")
        if not go:
            return
        try:
            amount_pt = parse_amount(amount)
        except AmountError as exc:
            st.error(t(exc.code))
            return
        ok, _ = common.run_action(lambda: ledger.post_overhead(
            p, cat, when, amount_pt, payee, notes, common.form_token("oh_new"), method=method),
            t("us_overhead_posted"), token_name="oh_new")
        if ok:
            log.info("ui.overhead.posted", category=cat)
            st.rerun()

    st.dialog(t("us_new_overhead"))(body)()


def _void_dialog(p, row: dict) -> None:
    def body() -> None:
        html_block(common.dl([(t("col_date"), esc(common.date_(row["business_date"])), False),
                              (t("category"), esc(common.label(row, "category")), False),
                              (t("col_amount"), money(row["amount_pt"]), True)]))
        with st.form("oh_void_form", border=False):
            reason = st.text_area(t("us_reason"), max_chars=2000)
            sure = st.checkbox(t("us_confirm_check"))
            go = st.form_submit_button(t("us_void"), type="primary")
        if go:
            if not sure:
                st.error(t("us_err_confirm"))
                return
            ok, _ = common.run_action(lambda: ledger.void_expense(p, row["id"], reason), t("us_voided"))
            if ok:
                log.info("ui.overhead.voided", expense=row["id"])
                st.rerun()

    st.dialog(t("us_void_overhead"))(body)()


def _new_category_dialog(p) -> None:
    def body() -> None:
        cats = _categories(p)
        if cats:
            st.caption(t("cx_categories_list") + ": " + " · ".join(common.label(c) for c in cats))
        with st.form("cx_cat_form", border=False):
            name_ar = st.text_input(t("cx_category_ar"), max_chars=company.CATEGORY_NAME_MAX)
            name_en = st.text_input(t("cx_category_en"), max_chars=company.CATEGORY_NAME_MAX)
            go = st.form_submit_button(t("save"), type="primary")
        if go:
            ok, _ = common.run_action(lambda: company.create_category(
                p, name_ar, name_en, idempotency_key=common.form_token("cx_cat")),
                t("cx_category_added"), token_name="cx_cat")
            if ok:
                log.info("ui.company.category_added")
                st.rerun()

    st.dialog(t("cx_new_category_title"))(body)()


# =====================================================================================  comment thread
def _expense_label(r: dict) -> str:
    return (f"{common.date_(r['business_date'])} · {common.label(r, 'category')} · "
            f"{common.money_text(r['amount_pt'])}" + (f" · {r['payee']}" if r.get("payee") else ""))


def _comments_section(p, rows: list[dict], threads: dict[int, list[dict]]) -> None:
    """Pick one company expense → its recording note, the append-only comment thread and an add form."""
    originals = [r for r in rows if r["entry_type"] == "original"]
    if not originals:
        return
    by = {r["id"]: r for r in originals}
    with st.expander(f"💬 {t('cx_comments')}", expanded=False):
        st.caption(t("cx_comments_hint"))
        pick = st.selectbox(t("cx_pick_expense"), list(by), key="cx_pick",
                            format_func=lambda i: _expense_label(by[i])
                            + (f" · 💬 {common.num(len(threads.get(i, [])))}" if threads.get(i) else ""))
        row = by[pick]
        items = []
        if (row.get("notes") or "").strip():
            items.append(f'<div class="comment"><p>{esc(row["notes"])}</p><small>{esc(t("cx_initial_note"))} · '
                         f'{esc(row.get("created_by_name") or "")} · {esc(common.date_(row["business_date"]))}'
                         f'</small></div>')
        for c in threads.get(pick, []):
            items.append(f'<div class="comment"><p>{esc(c["body"])}</p><small>{esc(c["author_name"])} · '
                         f'{esc(common.datetime_(c["created_at"]))}</small></div>')
        html_block("".join(items) or common.empty(t("cx_no_comments"), ""))
        with st.form(f"cx_cm_form_{pick}", clear_on_submit=True, border=False):
            text_ = st.text_area(t("cx_add_comment"), max_chars=company.COMMENT_MAX, placeholder=t("cx_comment_ph"))
            go = st.form_submit_button(t("cx_add_comment"), type="primary")
        if go:
            ok, _ = common.run_action(lambda: company.add_expense_comment(
                p, pick, text_, idempotency_key=common.form_token(f"cx_cm_{pick}")),
                t("cx_comment_added"), token_name=f"cx_cm_{pick}")
            if ok:
                log.info("ui.company.comment_added", expense=pick)
                st.rerun()


# =====================================================================================  overhead section
def _overhead_section(p, d_from: date, d_to: date) -> None:
    rep = common.cached(("oh_report", p.id), lambda a, b: reports.overhead_report(p, a, b), d_from, d_to)
    sub = t("us_scope_own") if rep.get("record_scope") == "own" else t("us_period", a=common.date_(d_from),
                                                                         b=common.date_(d_to))
    common.stats([common.stat(t("company_overhead"), rep["total_pt"], sub, "featured"),
                  common.stat(t("us_entries"), sum(int(c["entries"]) for c in rep["categories"]), "", "",
                              is_money=False)])

    cat_rows = [[esc(common.label(c, "category")), common.num(c["entries"]), money(c["total_pt"])]
                for c in rep["categories"]]
    html_block(f'<section class="panel">{panel_head(t("company_by_cat"), count=len(cat_rows))}'
               f'{common.table([t("category"), t("us_entries"), t("col_amount")], cat_rows)}</section>')

    ids = tuple(r["id"] for r in rep["rows"] if r["entry_type"] == "original")
    threads = common.cached(("cx_threads", p.id), lambda i: company.expense_comments(p, i), ids)
    rows = []
    for r in rep["rows"]:
        if r["entry_type"] == "reversal":
            state = tag(t("rp_entry_reversal"), "red")
        elif r["is_reversed"]:
            state = tag(t("us_voided_tag"), "slate")
        else:
            state = tag(t("rp_entry_original"))
        n_comments = len(threads.get(r["id"], []))
        line = [esc(common.date_(r["business_date"])), esc(common.label(r, "category")), money(r["amount_pt"]),
                esc(t(f"rp_method_{r['method']}")), esc(r.get("payee") or "—"),
                esc(r.get("reason") or r.get("notes") or ""), common.num(n_comments) if n_comments else "—", state]
        if p.is_admin:
            line.insert(7, esc(r.get("created_by_name") or ""))
        rows.append(line)
    headers = [t("col_date"), t("category"), t("col_amount"), t("method"), t("us_payee"), t("us_col_notes"),
               t("cx_col_comments"), t("us_col_status")]
    if p.is_admin:
        headers.insert(7, t("col_by"))
    html_block(f'<section class="panel">{panel_head(t("company_expenses"), sub=t("company_p"), count=len(rows))}'
               f'{common.table(headers, rows, common.empty(t("no_expenses"), t("us_no_overhead_sub")))}</section>')

    cols = st.columns(4)
    if p.allows("overhead", "create") and cols[0].button(t("us_new_overhead"), key="oh_new_btn", type="primary"):
        _new_overhead_dialog(p)
    if p.is_admin and cols[3].button(t("cx_new_category"), key="cx_cat_btn"):
        _new_category_dialog(p)
    voidable = [r for r in rep["rows"] if r["entry_type"] == "original" and not r["is_reversed"]
                and (rep.get("record_scope") != "own" or r.get("is_mine"))]
    if p.allows("overhead", "correct") and voidable:
        with cols[1].popover(t("us_void_overhead")):
            by = {r["id"]: r for r in voidable}
            pick = st.selectbox(t("us_entry"), list(by), key="oh_void_pick",
                                format_func=lambda i: f"{common.date_(by[i]['business_date'])} · "
                                                      f"{common.label(by[i], 'category')} · "
                                                      f"{common.money_text(by[i]['amount_pt'])}")
            if st.button(t("us_void"), key="oh_void_btn"):
                st.session_state[DIALOG_KEY] = ("void", pick)
                st.rerun()
    if p.allows("overhead", "export"):
        with cols[2]:
            if st.button(t("us_prepare_export"), key="oh_exp_btn"):
                ok, res = common.run_action(lambda: reports.export_csv(p, "overhead", date_from=d_from,
                                                                       date_to=d_to))
                if ok:
                    st.session_state["oh_export"] = res
            if st.session_state.get("oh_export"):
                name, data = st.session_state["oh_export"]
                st.download_button(t("download_csv"), data, file_name=name, mime="text/csv", key="oh_dl")

    request = st.session_state.pop(DIALOG_KEY, None)
    if request and request[0] == "void" and p.allows("overhead", "correct"):
        row = next((r for r in voidable if r["id"] == request[1]), None)
        if row:
            _void_dialog(p, row)
    _comments_section(p, rep["rows"], threads)


# =====================================================================================  company result
def _result_csv(res: dict) -> bytes:
    """CSV of the company result figures exactly as displayed (UTF-8 BOM for Excel)."""
    est, real = res["estimated"], res["realized"]
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow([t("us_col_basis"), t("us_col_item"), t("rp_col_amount")])
    w.writerow([t(est["label"]), t("rp_company_fee_margin"), _egp(est["total_fee_margin_pt"])])
    w.writerow([t(est["label"]), t("rp_unagreed_fee_borne"), _egp(est["unagreed_fee_borne_pt"])])
    w.writerow([t(est["label"]), t("rp_overhead"), _egp(est["overhead_pt"])])
    w.writerow([t(est["label"]), t("rp_company_result"), _egp(est["result_pt"])])
    w.writerow([t(real["label"]), t("rp_fees_received"), _egp(real["fees_received_pt"])])
    w.writerow([t(real["label"]), t("rp_fee_borne"), _egp(real["fee_borne_pt"])])
    w.writerow([t(real["label"]), t("rp_realized_fee_cash"), _egp(real["realized_fee_cash_pt"])])
    w.writerow([t(real["label"]), t("rp_overhead"), _egp(real["overhead_pt"])])
    w.writerow([t(real["label"]), t("rp_company_result"), _egp(real["result_pt"])])
    w.writerow([])
    w.writerow([t("filter_from"), res["date_from"].isoformat() if res.get("date_from") else ""])
    w.writerow([t("filter_to"), res["date_to"].isoformat() if res.get("date_to") else ""])
    w.writerow([t(res["period_note"])])
    return ("\ufeff" + buf.getvalue()).encode("utf-8")


def _result_section(p, d_from: date, d_to: date) -> None:
    res = common.cached(("co_result", p.id), lambda a, b: reports.company_result(p, a, b), d_from, d_to)
    est, real = res["estimated"], res["realized"]
    common.stats([
        common.stat(t("rp_company_result"), est["result_pt"], t("rp_basis_estimated"), "featured"),
        common.stat(t("rp_company_result"), real["result_pt"], t("rp_basis_realized")),
        common.stat(t("rp_overhead"), est["overhead_pt"], t("us_overhead_once")),
    ])
    est_dl = common.dl([
        (t("rp_company_fee_margin"), money(est["total_fee_margin_pt"]), False),
        (t("rp_unagreed_fee_borne"), money(-est["unagreed_fee_borne_pt"]) if est["unagreed_fee_borne_pt"] else None,
         False),
        (t("rp_overhead"), money(-est["overhead_pt"]), False),
        (t("rp_company_result"), money(est["result_pt"]), True),
    ])
    real_dl = common.dl([
        (t("rp_fees_received"), money(real["fees_received_pt"]), False),
        (t("rp_fee_borne"), money(-real["fee_borne_pt"]), False),
        (t("rp_realized_fee_cash"), money(real["realized_fee_cash_pt"]), False),
        (t("rp_overhead"), money(-real["overhead_pt"]), False),
        (t("rp_company_result"), money(real["result_pt"]), True),
    ])
    est_sub = t("us_services_counted", n=common.num(est["services_counted"]))
    if res.get("services_pending_agreement"):
        est_sub += " · " + t("us_pending_agreements", n=common.num(res["services_pending_agreement"]))
    html_block(
        f'<div class="account-columns">'
        f'<section class="panel">{panel_head(t(est["label"]), sub=est_sub)}{est_dl}</section>'
        f'<section class="panel">{panel_head(t(real["label"]), sub=t("us_period", a=common.date_(d_from), b=common.date_(d_to)))}'
        f'{real_dl}</section></div>'
        f'<p class="footnote">{esc(t(res["period_note"]))}</p>')

    if p.allows("fee_margin", "export") and p.allows("overhead", "export"):
        if st.button(t("us_prepare_export"), key="cr_exp_btn"):
            payload = _result_csv(res)
            ok, _ = common.run_action(lambda: audit.record(
                p, "export.company_result", "report", "company_result",
                after={"date_from": str(d_from), "date_to": str(d_to)}))
            if ok:
                st.session_state["cr_export"] = (f"company_result_{d_from.isoformat()}_{d_to.isoformat()}.csv",
                                                 payload)
                log.info("report.exported", report="company_result")
        if st.session_state.get("cr_export"):
            name, data = st.session_state["cr_export"]
            st.download_button(t("download_csv"), data, file_name=name, mime="text/csv", key="cr_dl")


# =====================================================================================  page
def render() -> None:
    p = common.principal()
    common.page_heading(t("company_file"), t("cx_heading"), t("company_p"))
    if p is None or not p.is_admin:   # company expenses are admin only (employees never reach this page)
        st.error(t("err_forbidden"))
        return
    st.caption(t("cx_admin_only"))
    can_overhead = True
    can_result = p.can_see_company_result()
    d_from, d_to = _period()
    # Prepared downloads belong to one period; drop them when the period changes.
    if st.session_state.get("_oh_period") != (d_from, d_to):
        st.session_state["_oh_period"] = (d_from, d_to)
        st.session_state.pop("oh_export", None)
        st.session_state.pop("cr_export", None)

    if can_result:
        html_block(f'<h2 class="section-title">{esc(t("company_net"))}</h2>')
        try:
            _result_section(p, d_from, d_to)
        except Exception as exc:  # noqa: BLE001 - translated, never a traceback
            st.error(common.error_message(exc))
    if can_overhead:
        try:
            _overhead_section(p, d_from, d_to)
        except Exception as exc:  # noqa: BLE001
            st.error(common.error_message(exc))
