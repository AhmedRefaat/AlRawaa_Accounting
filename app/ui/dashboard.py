"""
Home dashboard (الرئيسية) for staff.

Why it is built this way
------------------------
* All numbers come from :func:`app.reports.dashboard`, which already removed every figure the principal may
  not see. A missing key means "hidden", so cards are rendered with :func:`common.stat`, which renders nothing
  for ``None`` — a hidden number is never shown as zero.
* Cash balance, fee margin and outstanding fees are different things and keep their contract labels
  (``rp_*`` keys): the cash balance is *not* profit.
* The company result (estimated vs realized basis) appears only for users allowed to see it.
* Quick actions open the same dialogs as the list pages, and are shown only with the matching right.

Session state
-------------
* Reads only; quick actions may set ``cl_new`` (open the new-client dialog on the clients page).
"""

from __future__ import annotations

import streamlit as st

from app import reports
from app.config import cairo_today
from app.i18n import lang, t
from app.logging_config import get_logger
from app.money import long_date
from app.ui import common, expenses, receipts
from app.ui.common import esc, html_block, money, panel_head

log = get_logger("ui.dashboard")

# Account totals shown as cards, in display order: (field, label key, sub-text key, tone).
TOTAL_CARDS = (
    ("total_received_pt", "stat_received", "stat_received_sub", ""),
    ("total_paid_pt", "stat_spent", "stat_spent_sub", ""),
    ("cash_balance_pt", "stat_cash", "stat_cash_sub", ""),
    ("outstanding_fees_pt", "rp_outstanding_fees", "ul_outstanding_sub", ""),
    ("estimated_fee_margin_pt", "rp_estimated_fee_margin", "ul_margin_sub", "featured"),
    ("supplier_outstanding_pt", "rp_supplier_outstanding", "ul_supplier_sub", ""),
)


def _recent_list(items: list[str], empty_key: str) -> str:
    if not items:
        return f'<div class="receipt-list"><p class="muted">{esc(t(empty_key))}</p></div>'
    return f'<div class="receipt-list">{"".join(items)}</div>'


def _recent_receipts(rows: list[dict]) -> str:
    items = [f'<div><div><b>{esc(r["client_name"])}</b><small>{common.date_(r["received_on"])} · '
             f'{esc(common.label(r, "type_name"))} · {esc(t("rp_purpose_" + r["purpose"]))}</small></div>'
             f'<strong>{money(r["amount_pt"])}</strong></div>' for r in rows]
    return _recent_list(items, "no_receipts")


def _recent_expenses(rows: list[dict]) -> str:
    items = [f'<div><div><b>{esc(common.label(r, "category"))}</b><small>{common.date_(r["business_date"])} · '
             f'{esc(r["client_name"])} · {esc(common.label(r, "type_name"))}</small></div>'
             f'<strong>{money(r["amount_pt"])}</strong></div>' for r in rows]
    return _recent_list(items, "no_expenses")


def _company_result(cr: dict) -> None:
    """Estimated vs realized company result, side by side (account-columns)."""
    labels = cr["labels"]

    def column(basis: dict, fields: tuple[str, ...]) -> str:
        rows = [(t(labels[f]), money(basis[f]) if basis.get(f) is not None else None, f == "result_pt")
                for f in fields]
        return f'<div><h3>{esc(t(basis["label"]))}</h3>{common.dl(rows)}</div>'

    est = column(cr["estimated"], ("total_fee_margin_pt", "unagreed_fee_borne_pt", "overhead_pt", "result_pt"))
    real = column(cr["realized"], ("realized_fee_cash_pt", "overhead_pt", "result_pt"))
    note = esc(t(cr["period_note"]))
    if cr.get("services_pending_agreement"):
        note += " · " + esc(t("ul_pending_agreements_n", n=common.num(cr["services_pending_agreement"])))
    html_block(f'<section class="panel">{panel_head(t("rp_company_result"), sub=t("rp_as_of", date=common.date_(cr["as_of"])))}'
               f'<div class="account-columns">{est}{real}</div><p class="footnote">{note}</p></section>')


def _quick_actions(p) -> None:
    """Shortcut panel (prototype "ابدأ من هنا"); every button is gated by the matching right."""
    with st.container(key="quick_dash"):
        html_block(f'<span class="eyebrow">{esc(t("quick_eyebrow"))}</span><h2>{esc(t("quick_title"))}</h2>')
        if p.can_create_clients() and st.button(f'＋ {t("quick_client")}', key="q_client", help=t("quick_client_sub")):
            common.go("clients", cl_new=True)
        if st.button(f'▤ {t("quick_open")}', key="q_open", help=t("quick_open_sub")):
            common.go("clients")
        if receipts.can_record(p) and st.button(f'↓ {t("quick_receipt")}', key="q_receipt",
                                                help=t("quick_receipt_sub")):
            receipts.receipt_dialog(p)
        if expenses.can_record(p) and st.button(f'↑ {t("f_expense")}', key="q_expense"):
            expenses.expense_dialog(p)


def render() -> None:
    p = common.principal()
    common.inject_css()
    first = (p.full_name or p.username).split(" ")[0]
    common.page_heading(long_date(cairo_today(), lang()), t("hello", name=first),
                        t("dash_admin_p") if p.is_admin else t("dash_emp_p"))
    if not p.is_staff:
        html_block(common.empty(t("err_forbidden")))
        return
    try:
        data = common.cached(("ul_dash", p.id), lambda: reports.dashboard(p))
    except Exception as exc:  # noqa: BLE001 - translated, never a traceback
        st.error(common.error_message(exc))
        return

    counts, totals = data["counts"], data["totals"]
    common.stats([
        common.stat(t("stat_clients"), counts.get("clients"), t("stat_clients_sub"), is_money=False),
        common.stat(t("ul_active_services"), counts.get("active_services"),
                    t("ul_services_total", n=common.num(counts.get("services", 0))), is_money=False),
        common.stat(t("ul_pending_agreements"), counts.get("pending_agreements"), t("rp_agreement_pending"),
                    tone="negative" if counts.get("pending_agreements") else "", is_money=False),
    ])
    common.stats([common.stat(t(lbl), totals.get(field), t(sub), tone) for field, lbl, sub, tone in TOTAL_CARDS])

    mine = data.get("my_expenses")
    if mine is not None and expenses.own_only(p):
        common.stats([common.stat(t("stat_my_spent"), mine["total_pt"], t("stat_my_spent_sub")),
                      common.stat(t("stat_my_count"), mine["count"], t("stat_my_count_sub"), is_money=False)])
    st.caption(t("rp_as_of", date=common.date_(data["as_of"])))

    if data.get("company_result"):
        _company_result(data["company_result"])

    left, right = st.columns([2, 1])
    with left:
        if "recent_receipts" in data:
            html_block(f'<section class="panel">{panel_head(t("ul_latest_receipts"))}'
                       f'{_recent_receipts(data["recent_receipts"])}</section>')
            if st.button(t("view_all"), key="dash_all_receipts"):
                common.go("receipts")
        if "recent_expenses" in data:
            title = t("latest_my_expenses") if expenses.own_only(p) else t("latest_expenses")
            html_block(f'<section class="panel">{panel_head(title)}{_recent_expenses(data["recent_expenses"])}'
                       f'</section>')
            if st.button(t("view_all"), key="dash_all_expenses"):
                common.go("expenses")
    with right:
        _quick_actions(p)
        html_block(f'<div class="tip"><b>{esc(t("tip_title"))}</b><p>{esc(t("tip_body"))}</p></div>')
