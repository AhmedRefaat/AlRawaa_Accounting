"""
Client portal: a read-only view of the client's OWN file, limited to what the administration published.

Everything shown comes from :func:`app.reports.portal_statement`, which builds an allowlisted projection on the
server (own client only, publication flags applied, no staff notes, margins, fee-borne costs, suppliers, payees
or authors). This page only lays it out: a section whose key is absent from the statement is simply not
rendered — the page never computes a figure from data it was not given.
"""

from __future__ import annotations

import streamlit as st

from app import reports
from app.i18n import lang, t
from app.logging_config import get_logger
from app.money import fmt_rate
from app.ui.common import (cached, date_, datetime_, empty, esc, html_block, label, money, num, page_heading,
                           panel_head, principal, project_tag, stat, stats, table, tag)

log = get_logger("ui.portal")

STATUS_TONE = {"not_started": "slate", "in_progress": "", "waiting_client": "sand", "waiting_authority": "sand",
               "on_hold": "red", "completed": ""}


def _sum(services: list[dict], key: str) -> int | None:
    """Total of a published figure across services, or ``None`` when no service carries it (= not published)."""
    values = [s[key] for s in services if s.get(key) is not None]
    return sum(values) if values else None


def _agreed(svc: dict) -> int | None:
    return svc.get("agreed_fees_pt", svc.get("supervision_fee_pt"))


def _service_card(svc: dict) -> str:
    """One service row: name + published status on one side, published amounts on the other."""
    left = f"<b>{esc(label(svc, 'type_name'))}</b>"
    if "public_status" in svc:
        status = svc["public_status"]
        left += f' {tag(t("ua_ps_" + status), STATUS_TONE.get(status, ""))}'
        if svc.get("public_note"):
            left += f"<small>{esc(svc['public_note'])}</small>"
        if svc.get("public_updated_at"):
            left += f"<small>{esc(t('ua_portal_updated', when=datetime_(svc['public_updated_at'])))}</small>"
    figures: list[tuple[str, int | None]] = []
    if svc.get("fee_kind") == "fixed":
        figures.append((t("rp_portal_agreed_fees"), svc.get("agreed_fees_pt")))
    elif svc.get("fee_kind") == "supervision":
        figures.append((t("ua_portal_supervision", rate=fmt_rate(svc.get("rate_bp"), lang())),
                        svc.get("supervision_fee_pt")))
    figures += [(t("fees_received"), svc.get("fees_received_pt")),
                (t("rp_portal_fees_outstanding"), svc.get("fees_outstanding_pt")),
                (t("rp_pass_through_received"), svc.get("pass_through_received_pt")),
                (t("rp_portal_spent_for_you"), svc.get("spent_for_you_pt")),
                (t("rp_pass_through_remaining"), svc.get("pass_through_remaining_pt")),
                (t("rp_execution_received"), svc.get("execution_received_pt")),
                (t("rp_execution_paid"), svc.get("execution_paid_pt")),
                (t("rp_portal_approved_charges"), svc.get("approved_charges_pt")),
                (t("rp_portal_balance_due"), svc.get("balance_due_pt"))]
    right = "".join(f"<small>{esc(name)}: <strong>{money(value)}</strong></small>"
                    for name, value in figures if value is not None)
    return f'<div class="portal-svc"><span>{left}</span><span>{right}</span></div>'


def _receipts(rows: list[dict]) -> str:
    if not rows:
        return f'<div class="receipt-list"><p class="muted">{esc(t("no_payments"))}</p></div>'
    items = []
    for r in rows:
        method = t("rp_method_" + r["method"]) if r.get("method") else ""
        items.append(f'<div><span><b>{esc(t("rp_purpose_" + r["purpose"]))} · {esc(label(r, "type_name"))}</b>'
                     f'<small>{esc(date_(r["received_on"]))} · {esc(method)}</small></span>'
                     f'<strong>{money(r["amount_pt"])}</strong></div>')
    return f'<div class="receipt-list">{"".join(items)}</div>'


def _expenses(rows: list[dict]) -> str:
    body = [[esc(date_(r["business_date"])), esc(label(r, "type_name")), esc(label(r, "category")),
             money(r["amount_pt"]) + (f' {tag(t("rp_opening_flag"), "slate")}' if r.get("is_opening") else "")]
            for r in rows]
    return table([t("col_date"), t("col_service"), t("category"), t("col_amount")], body,
                 empty_html=empty(t("no_expenses")))


def render() -> None:
    p = principal()
    if p is None or not p.is_client:
        st.error(t("err_forbidden"))
        st.stop()
    data = cached(f"ua_portal@{p.id}", lambda: reports.portal_statement(p))
    services = data["services"]
    page_heading(t("file_n", n=num(data["file_number"])), t("portal_hello", name=data["name"]), t("portal_p"))

    cards = [stat(t("portal_fees_total"), _sum([{**s, "_a": _agreed(s)} for s in services], "_a"), t("fees")),
             stat(t("fees_received"), _sum(services, "fees_received_pt"), t("portal_your_payments")),
             stat(t("portal_remaining"), _sum(services, "fees_outstanding_pt"), t("fees_due"), "featured"),
             stat(t("portal_balance"), _sum(services, "pass_through_remaining_pt"), t("portal_balance_note")),
             stat(t("rp_portal_balance_due"), _sum(services, "balance_due_pt"), t("rp_client_position"))]
    stats(cards)

    head = panel_head(t("portal_services"), count=len(services), sub=t("rp_as_of", date=date_(data["as_of"])))
    project_list = data.get("projects") or []
    if not project_list:
        rows = "".join(_service_card(s) for s in services) or empty(t("no_services_yet"))
        html_block(f'<section class="panel">{head}{rows}</section>')
    else:
        # Published projects: each with its progress status and the service accounts that belong to it.
        blocks = []
        for pr in project_list:
            members = [s for s in services if s.get("project_id") == pr["id"]]
            when = (f"<small>{esc(t('ua_portal_updated', when=datetime_(pr['status_updated_at'])))}</small>"
                    if pr.get("status_updated_at") else "")
            cards = "".join(_service_card(s) for s in members) or f'<p class="muted">{esc(t("pj_no_services"))}</p>'
            blocks.append(f'<div class="portal-project"><div class="quick-row"><h3>{esc(pr["name"])}</h3>'
                          f'{project_tag(pr["status"])}</div>{when}{cards}</div>')
        loose = [s for s in services if not s.get("project_id")]
        if loose:
            blocks.append(f'<div class="portal-project"><h3>{esc(t("pj_other_services"))}</h3>'
                          f'{"".join(_service_card(s) for s in loose)}</div>')
        html_block(f'<section class="panel">{head}{"".join(blocks)}</section>')

    if "receipts" in data:
        html_block(f'<section class="panel">{panel_head(t("portal_your_payments"), count=len(data["receipts"]))}'
                   f'{_receipts(data["receipts"])}</section>')
    if "expenses" in data:
        html_block(f'<section class="panel">{panel_head(t("portal_your_expenses"), count=len(data["expenses"]))}'
                   f'{_expenses(data["expenses"])}</section>')
    html_block(f'<p class="muted" style="font-size:12px">{esc(t("portal_contact"))}</p>')


__all__ = ["render"]
