"""
Client file → projects panel and staff comments (used by :mod:`app.ui.clients`).

Why it is built this way
------------------------
* **Projects** group a client's service accounts (``single`` = one service, ``full`` = all or part of the
  services) and carry a progress status that the client also sees in the portal. Only admins create/rename
  projects, change their status or move services (domain: :mod:`app.projects`); everybody who can open the
  client file sees the panel. Balances stay on the service tabs — a project never adds or moves money.
* **Comments** are staff-only reminders. The newest one is shown as a "last note" banner at the top of the file
  (and on the directory card) so an employee sees at a glance where things stand; the full timeline with add /
  edit / hide is at the bottom. Edits and hides keep the old text in the audit log (admin: *Activity log*).
* Every write goes through :func:`common.run_action` (translated errors, cache invalidation) with an
  idempotency token where a double click could duplicate a row.

Session state
-------------
* ``pj_show_hidden`` — admin toggle: include hidden comments in the timeline.
* ``pj_edit_<comment_id>`` — the comment currently being edited inline.
* ``_tok_pj_new_<client>`` / ``_tok_cm_<client>`` — idempotency tokens (see :mod:`app.ui.common`).
"""

from __future__ import annotations

import streamlit as st

from app import projects
from app.i18n import t
from app.logging_config import get_logger
from app.ui import common
from app.ui.common import esc, html_block, panel_head, tag

log = get_logger("ui.projects")

NO_PROJECT = 0          # selectbox value for "not in a project / general comment"
SNIPPET = 140           # characters of the last note shown on directory cards


# =====================================================================================  helpers
def _kind_label(kind: str) -> str:
    return t(f"pj_kind_{kind}")


def _project_options(client: dict) -> dict[int, str]:
    return {pr["id"]: pr["name"] for pr in client.get("projects", [])}


def project_picker(client: dict, key: str, *, label_key: str = "pj_project", none_key: str = "pj_none") -> int | None:
    """Selectbox "no project / <project>…"; returns the project id or ``None``. Hidden when there are none."""
    opts = _project_options(client)
    if not opts:
        return None
    choice = st.selectbox(t(label_key), [NO_PROJECT, *opts], key=key,
                          format_func=lambda i: t(none_key) if i == NO_PROJECT else opts[i])
    return None if choice == NO_PROJECT else choice


def _comment_meta(c: dict) -> str:
    bits = [c.get("author_name") or "—", common.datetime_(c["created_at"])]
    if c.get("edited_at"):
        bits.append(t("cm_edited"))
    if c.get("project_name"):
        bits.append(c["project_name"])
    return " · ".join(bits)


def snippet(text: str, limit: int = SNIPPET) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def card_note(c: dict | None) -> str:
    """Directory-card fragment with the newest comment (escaped HTML), or ``""``."""
    if not c:
        return ""
    return (f'<div class="last-note small"><b>{esc(t("cm_last"))}</b> {esc(snippet(c["body"], 90))}'
            f'<small>{esc(c.get("author_name") or "")} · {esc(common.date_(c["created_at"]))}</small></div>')


# =====================================================================================  last note banner
def _comments(p, cid: int, include_hidden: bool = False) -> list[dict]:
    return common.cached(("pj_comments", p.id), lambda c, h: projects.list_comments(p, c, include_hidden=h),
                         cid, include_hidden)


def render_last_note(p, client: dict) -> None:
    """Newest visible comment right under the client header (only with ``comments.read``)."""
    cid = client["id"]
    if not p.allows("comments", "read", cid):
        return
    try:
        rows = _comments(p, cid)
    except Exception as exc:  # noqa: BLE001
        st.error(common.error_message(exc))
        return
    if rows:
        c = rows[0]
        html_block(f'<div class="last-note"><b>{esc(t("cm_last"))}</b><p>{esc(c["body"])}</p>'
                   f'<small>{esc(_comment_meta(c))}</small></div>')


# =====================================================================================  projects panel
def _new_project_dialog(p, client: dict) -> None:
    cid = client["id"]
    services = [s for s in client["services"] if s["status"] != "archived"]

    def body() -> None:
        with st.form(f"pj_new_form_{cid}", border=False):
            n1, n2 = st.columns([3, 1])
            name = n1.text_input(t("pj_name"), max_chars=projects.NAME_MAX, placeholder=t("pj_name_ph"))
            code = n2.text_input(t("pj_code"), max_chars=projects.CODE_MAX, placeholder=t("pj_code_auto"),
                                 help=t("pj_code_help"))
            c1, c2 = st.columns(2)
            kind = c1.radio(t("pj_kind"), projects.PROJECT_KINDS, format_func=_kind_label, horizontal=True,
                            index=1)
            status = c2.selectbox(t("pj_status"), projects.PROJECT_STATUSES,
                                  format_func=lambda s: t(f"pj_status_{s}"))
            chosen = st.multiselect(t("pj_services"), [s["service_id"] for s in services],
                                    format_func=lambda i: common.svc_label(
                                        next(s for s in services if s["service_id"] == i), "type_name"),
                                    placeholder=t("choose"), help=t("pj_services_help"))
            st.caption(t("pj_kind_help"))
            submit = st.form_submit_button(t("save"), type="primary")
        if not submit:
            return
        token = f"pj_new_{cid}"
        ok, res = common.run_action(
            lambda: projects.create_project(p, cid, name, kind, status, chosen, code=code or None,
                                            idempotency_key=common.form_token(token)),
            t("pj_created"), token_name=token)
        if ok:
            log.info("ui.project.created", project=res["project_id"], client=cid, services=len(chosen))
            st.rerun()

    st.dialog(t("pj_new"), width="medium")(body)()


def _manage_project(p, client: dict, pr: dict, members: list[dict]) -> None:
    """Admin controls of one project: status, name/kind and which services belong to it."""
    pid = pr["id"]
    with st.expander(t("pj_manage")):
        with st.form(f"pj_status_form_{pid}", border=False):
            options = list(projects.PROJECT_STATUSES)
            status = st.selectbox(t("pj_status"), options, index=options.index(pr["status"]),
                                  format_func=lambda s: t(f"pj_status_{s}"), key=f"pj_st_{pid}")
            if st.form_submit_button(t("pj_save_status"), type="primary"):
                if status == pr["status"]:
                    st.info(t("ul_nothing_changed"))
                else:
                    ok, _ = common.run_action(lambda: projects.set_project_status(p, pid, status), t("saved"))
                    if ok:
                        log.info("ui.project.status", project=pid, status=status)
                        st.rerun()
        with st.form(f"pj_edit_form_{pid}", border=False):
            c1, c3, c2 = st.columns([2, 1, 2])
            name = c1.text_input(t("pj_name"), pr["name"], max_chars=projects.NAME_MAX, key=f"pj_nm_{pid}")
            code = c3.text_input(t("pj_code"), pr["code"], max_chars=projects.CODE_MAX, key=f"pj_cd_{pid}",
                                 help=t("pj_code_help"))
            kinds = list(projects.PROJECT_KINDS)
            kind = c2.radio(t("pj_kind"), kinds, index=kinds.index(pr["kind"]), format_func=_kind_label,
                            horizontal=True, key=f"pj_kd_{pid}")
            services = client["services"]
            current = [s["service_id"] for s in members]
            chosen = st.multiselect(t("pj_services"), [s["service_id"] for s in services], default=current,
                                    format_func=lambda i: common.label(
                                        next(s for s in services if s["service_id"] == i), "type_name")
                                    + _other_project_hint(next(s for s in services if s["service_id"] == i), pid),
                                    key=f"pj_sv_{pid}", placeholder=t("choose"), help=t("pj_services_help"))
            if st.form_submit_button(t("save")):
                _save_project(p, pr, name, kind, current, chosen, code)


def _other_project_hint(s: dict, pid: int) -> str:
    return f" ({s['project_name']})" if s.get("project_id") and s["project_id"] != pid else ""


def _save_project(p, pr: dict, name: str, kind: str, current: list[int], chosen: list[int], code: str = "") -> None:
    """Apply rename/code/kind and the membership diff; services leave first so a 'single' project can swap."""
    pid = pr["id"]
    steps = []
    code = code.strip() or pr["code"]          # blank keeps the current code
    fields = {k: v for k, v in (("name", name.strip()), ("kind", kind), ("code", code)) if v != pr[k]}
    removed = [sid for sid in current if sid not in chosen]
    added = [sid for sid in chosen if sid not in current]
    if kind == "single" and fields.get("kind"):
        steps += [lambda sid=sid: projects.assign_service(p, sid, None) for sid in removed]
        steps.append(lambda: projects.update_project(p, pid, **fields))
    else:
        if fields:
            steps.append(lambda: projects.update_project(p, pid, **fields))
        steps += [lambda sid=sid: projects.assign_service(p, sid, None) for sid in removed]
    steps += [lambda sid=sid: projects.assign_service(p, sid, pid) for sid in added]
    if not steps:
        st.info(t("ul_nothing_changed"))
        return
    for step in steps:
        ok, _ = common.run_action(step)
        if not ok:
            return                     # earlier steps are saved (each is its own audited change)
    log.info("ui.project.updated", project=pid, added=len(added), removed=len(removed))
    common.flash(t("saved"))
    st.rerun()


def render_projects(p, client: dict) -> None:
    """Projects of the client with status, kind and services; admins manage them here."""
    cid = client["id"]
    plist = client.get("projects", [])
    if not plist and not p.is_admin:
        return
    right = ""
    html_block(f'<section class="panel">{panel_head(t("pj_title"), right, t("pj_sub"), count=len(plist))}'
               + ("" if plist else f'<p class="footnote panelpad">{esc(t("pj_none_yet"))}</p>') + "</section>")
    if p.is_admin and client["is_active"] and st.button(t("pj_new"), key=f"pj_new_btn_{cid}"):
        _new_project_dialog(p, client)
    for pr in plist:
        members = [s for s in client["services"] if s.get("project_id") == pr["id"]]
        chips = "".join(f"<span>{esc(common.label(s, 'type_name'))}"
                        f"{' · ' + esc(t('ul_svc_archived')) if s['status'] == 'archived' else ''}</span>"
                        for s in members) or f'<span>{esc(t("pj_no_services"))}</span>'
        updated = t("pj_updated", date=common.date_(pr.get("status_updated_at"))) if pr.get("status_updated_at") \
            else ""
        with st.container(key=f"pj_card_{pr['id']}"):
            html_block(f'<div class="project-card"><div class="quick-row"><h3>{esc(pr["name"])}</h3>'
                       f'<code class="pj-code"><bdi>{esc(pr.get("code", ""))}</bdi></code>'
                       f'{common.project_tag(pr["status"])}{tag(_kind_label(pr["kind"]), "slate")}</div>'
                       f'<div class="tags">{chips}</div><small class="muted">{esc(updated)}</small></div>')
            if p.is_admin:
                _manage_project(p, client, pr, members)


# =====================================================================================  comments timeline
def _edit_form(p, c: dict) -> None:
    key = f"pj_edit_{c['id']}"
    with st.form(f"cm_edit_form_{c['id']}", border=False):
        body = st.text_area(t("cm_body"), c["body"], max_chars=projects.COMMENT_MAX, key=f"cm_eb_{c['id']}")
        b1, b2 = st.columns(2)
        save = b1.form_submit_button(t("save"), type="primary")
        cancel = b2.form_submit_button(t("cancel"))
    if cancel:
        st.session_state.pop(key, None)
        st.rerun()
    if save:
        ok, _ = common.run_action(lambda: projects.edit_comment(p, c["id"], body), t("cm_saved"))
        if ok:
            st.session_state.pop(key, None)
            log.info("ui.comment.edited", comment=c["id"])
            st.rerun()


def _hide_dialog(p, c: dict) -> None:
    def body() -> None:
        st.write(t("cm_hide_confirm"))
        with st.form(f"cm_hide_form_{c['id']}", border=False):
            reason = st.text_input(t("ul_reason_optional"), max_chars=2000)
            submit = st.form_submit_button(t("cm_hide"), type="primary")
        if submit:
            ok, _ = common.run_action(lambda: projects.hide_comment(p, c["id"], reason), t("cm_hidden_ok"))
            if ok:
                log.info("ui.comment.hidden", comment=c["id"])
                st.rerun()

    st.dialog(t("cm_hide"))(body)()


def render_comments(p, client: dict) -> None:
    """Timeline of staff comments with the add form (``comments.create``) and own edit / hide."""
    cid = client["id"]
    if not p.allows("comments", "read", cid):
        return
    show_hidden = p.is_admin and st.session_state.get("pj_show_hidden", False)
    try:
        rows = _comments(p, cid, show_hidden)
    except Exception as exc:  # noqa: BLE001
        st.error(common.error_message(exc))
        return
    html_block(f'<section class="panel">{panel_head(t("cm_title"), sub=t("cm_sub"), count=len(rows))}</section>')

    if p.allows("comments", "create", cid):
        token = f"cm_{cid}"
        with st.form(f"cm_add_form_{cid}", border=False, clear_on_submit=True):
            body = st.text_area(t("cm_body"), max_chars=projects.COMMENT_MAX, placeholder=t("cm_body_ph"),
                                key=f"cm_new_{cid}")
            project_id = project_picker(client, f"cm_pj_{cid}", none_key="cm_general")
            submit = st.form_submit_button(t("cm_add"), type="primary")
        if submit:
            ok, res = common.run_action(
                lambda: projects.add_comment(p, cid, body, project_id, idempotency_key=common.form_token(token)),
                t("cm_saved"), token_name=token)
            if ok:
                log.info("ui.comment.added", comment=res["comment_id"], client=cid)
                st.rerun()
    if p.is_admin:
        st.toggle(t("cm_show_hidden"), key="pj_show_hidden")

    if not rows:
        html_block(common.empty(t("cm_empty"), t("cm_empty_sub")))
        return
    for c in rows:
        with st.container(key=f"cm_{c['id']}"):
            hidden = tag(t("cm_hidden_tag"), "red") if c["is_hidden"] else ""
            html_block(f'<div class="comment{" is-hidden" if c["is_hidden"] else ""}"><p>{esc(c["body"])}</p>'
                       f'<small>{esc(_comment_meta(c))} {hidden}</small></div>')
            if st.session_state.get(f"pj_edit_{c['id']}"):
                _edit_form(p, c)
                continue
            b1, b2, _ = st.columns([1, 1, 4])
            if c.get("can_edit") and b1.button(t("cm_edit"), key=f"cm_e_{c['id']}"):
                st.session_state[f"pj_edit_{c['id']}"] = True
                st.rerun()
            if c.get("can_hide") and b2.button(t("cm_hide"), key=f"cm_h_{c['id']}"):
                _hide_dialog(p, c)
