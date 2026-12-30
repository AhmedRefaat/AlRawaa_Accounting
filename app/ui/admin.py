"""
Administration pages: users & permissions, client-portal publication and on-demand backups.

Why these pages look the way they do (contract §5)
-------------------------------------------------
* **Every rule is enforced in the domain layer** (:mod:`app.accounts`, :mod:`app.backup`). The pages only collect
  input, call one domain function through :func:`common.run_action` and translate errors. They hold no SQL and
  make no authorization decision of their own (the admin check here only avoids rendering a useless page).
* **Sensitive actions require re-authentication**: creating staff, resetting passwords, (de)activating accounts
  and saving permissions all ask for the admin's own password, which the domain verifies before the transaction.
  Password inputs live in ``clear_on_submit`` forms so they never survive a rerun.
* **Temporary passwords are shown exactly once**: the plain value returned by the domain is rendered in the
  same script run and is never written to ``st.session_state``, a log or the audit trail — the next interaction
  (or leaving the page) makes it disappear for good. Only the Argon2id hash is stored in the database.
* **The permission editor previews exactly what enforcement will do**: the draft is evaluated by
  :func:`app.accounts.preview_access`, i.e. the same :class:`~app.permissions.Principal` logic used on every
  request, so the preview cannot drift from reality.
"""

from __future__ import annotations

from typing import Any

import streamlit as st

from app import accounts, backup, reports
from app.config import Settings
from app.i18n import t
from app.logging_config import get_logger
from app.permissions import ACTIONS, CLIENT_MODULES, MODULES, PRESETS, RECORD_SCOPED, Grant
from app.ui import common
from app.ui.common import (cached, credentials_box, datetime_, esc, html_block, num, page_heading, panel_head,
                           principal, run_action, table, tag)

log = get_logger("ui.admin")

LANG_CHOICES = ("ar", "en")


# ============================================================================ shared helpers
def pcached(name: str, loader, p, *args):
    """
    :func:`common.cached` for principal-scoped reads. ``Principal`` holds dicts and is therefore unhashable, so
    the cache key uses the principal's id (the cache itself is per browser session) while the loader still
    receives the full principal — authorization stays in the domain function.
    """
    return cached(f"{name}@{p.id}", lambda *a: loader(p, *a), *args)


def _admin_or_stop():
    """Pages are only registered for admins; this guard keeps a stale deep link from rendering anything."""
    p = principal()
    if p is None or not p.is_admin:
        st.error(t("err_admin_only"))
        st.stop()
    return p


def _clients(p) -> list[dict]:
    """Every client file (active or not) for selectors — admin scope, cached per session."""
    return pcached("ua_clients", reports.client_directory, p, "", True, 1000)


def _client_label(clients_by_id: dict[int, dict], cid: int) -> str:
    c = clients_by_id.get(cid)
    if c is None:
        return f"#{cid}"
    return f"{num(c['file_number'])} · {c['name']}"


def _reauth_input(key: str) -> str:
    """The admin's own password, re-checked by the domain before the sensitive action."""
    return st.text_input(t("ua_reauth_label"), type="password", key=key, autocomplete="current-password",
                         max_chars=128, help=t("auth_reauth_prompt"))


def _show_temp_password(username: str, password: str, title_key: str) -> None:
    """One-time credential handoff: rendered in this run only (never stored in session state)."""
    hours = Settings.temp_password_hours()
    html_block(f'<section class="panel">{panel_head(t(title_key), sub=t("auth_temp_once"))}'
               f'<div style="padding:16px 24px">{credentials_box(username, password)}'
               f'<p class="footnote">{esc(t("ua_temp_explain", hours=num(hours)))}</p></div></section>')


def _role_tag(role: str) -> str:
    return tag(t("role_" + role), {"admin": "", "employee": "sand", "client": "slate"}.get(role, ""))


def _status_tags(u: dict) -> str:
    parts = [tag(t("ua_active"), "") if u["is_active"] else tag(t("inactive"), "red")]
    if u.get("must_change_password"):
        parts.append(tag(t("ua_must_change"), "sand"))
    return " ".join(parts)


# ============================================================================ users page
def render_users() -> None:
    """Users & permissions: list, create staff, manage one account (profile, permissions, security)."""
    p = _admin_or_stop()
    page_heading(t("ua_users_eyebrow"), t("nav_users"), t("users_p"))

    if st.button(t("new_user"), key="ua_new_user", type="primary"):
        # Decorated at call time so the dialog title follows the active language.
        st.dialog(t("ua_create_title"), width="medium")(_create_user_dialog)()

    users = pcached("ua_users", accounts.list_users, p)
    staff = [u for u in users if u["role"] in ("admin", "employee")]
    logins = [u for u in users if u["role"] == "client"]

    tab_staff, tab_clients = st.tabs([f"{t('staff')} ({num(len(staff))})", f"{t('client_logins')} ({num(len(logins))})"])
    with tab_staff:
        rows = [[f'<bdi dir="ltr">{esc(u["username"])}</bdi>', esc(u["full_name"]), _role_tag(u["role"]),
                 _status_tags(u), esc(datetime_(u["last_login_at"], t("never")))] for u in staff]
        html_block(f'<section class="panel">{panel_head(t("staff"), count=len(staff))}'
                   f'{table([t("username"), t("full_name"), t("role"), t("ua_status"), t("last_login")], rows)}'
                   f'</section>')
    with tab_clients:
        rows = [[f'<bdi dir="ltr">{esc(u["username"])}</bdi>', esc(num(u["file_number"]) if u["file_number"] else "—"),
                 esc(u["full_name"]), _status_tags(u), esc(datetime_(u["last_login_at"], t("never")))]
                for u in logins]
        html_block(f'<section class="panel">{panel_head(t("client_logins"), count=len(logins))}'
                   f'{table([t("username"), t("file_number"), t("full_name"), t("ua_status"), t("last_login")], rows)}'
                   f'</section>')

    if not users:
        return
    by_id = {u["id"]: u for u in users}
    uid = st.selectbox(t("ua_manage_user"), list(by_id), key="ua_selected_user", index=None,
                       placeholder=t("choose"),
                       format_func=lambda i: f"{by_id[i]['username']} — {by_id[i]['full_name']} "
                                             f"({t('role_' + by_id[i]['role'])})")
    if uid is None:
        return
    user = by_id[uid]
    tabs = [t("ua_tab_profile")] + ([t("ua_tab_permissions")] if user["role"] == "employee" else []) + \
           [t("ua_tab_security")]
    panes = st.tabs(tabs)
    with panes[0]:
        _profile_editor(p, user)
    if user["role"] == "employee":
        with panes[1]:
            _permission_editor(p, user)
    with panes[-1]:
        _security_panel(p, user)


def _create_user_dialog() -> None:
    """Create an employee/admin; on success the temporary password is shown here once, then gone."""
    p = principal()
    st.caption(t("ua_create_hint"))
    with st.form("ua_create_user", clear_on_submit=True, border=False):
        username = st.text_input(t("username"), max_chars=40, help=t("err_username"))
        full_name = st.text_input(t("full_name"), max_chars=160)
        role = st.radio(t("role"), ["employee", "admin"], format_func=lambda r: t("role_" + r), horizontal=True)
        lang_ = st.radio(t("ua_language"), LANG_CHOICES, format_func=lambda c: t("ua_lang_" + c), horizontal=True)
        reauth = _reauth_input("ua_create_reauth")
        submitted = st.form_submit_button(t("ua_create_btn"), type="primary", use_container_width=True)
    if not submitted:
        return
    ok, out = run_action(lambda: accounts.create_staff_user(p, username=username, full_name=full_name, role=role,
                                                            lang=lang_, reauth_password=reauth),
                         success=t("saved"))
    if ok:
        _show_temp_password(out["username"], out["temp_password"], "creds_title_staff")
        st.caption(t("creds_staff_note"))
        if role == "employee":
            st.info(t("ua_new_employee_no_rights"))
        if st.button(t("done"), type="primary", key="ua_create_done"):
            st.rerun()


# ---------------------------------------------------------------------------- profile
def _profile_editor(p, user: dict) -> None:
    html_block(f'<p class="muted">{esc(t("ua_profile_hint"))}</p>')
    with st.form(f"ua_profile_{user['id']}", border=False):
        full_name = st.text_input(t("full_name"), value=user["full_name"], max_chars=160)
        current = user["lang"] if user["lang"] in LANG_CHOICES else "ar"
        lang_ = st.radio(t("ua_language"), LANG_CHOICES, index=LANG_CHOICES.index(current),
                         format_func=lambda c: t("ua_lang_" + c), horizontal=True)
        submitted = st.form_submit_button(t("save"), type="primary")
    if submitted:
        ok, _ = run_action(lambda: accounts.update_user_profile(p, user["id"], full_name=full_name, lang=lang_),
                           success=t("saved"))
        if ok:
            st.rerun()


# ---------------------------------------------------------------------------- security
def _security_panel(p, user: dict) -> None:
    """Reset password (one-time display) and activate/deactivate — both re-authenticated."""
    rows = [(t("username"), f'<bdi dir="ltr">{esc(user["username"])}</bdi>', False),
            (t("role"), esc(t("role_" + user["role"])), False),
            (t("ua_status"), _status_tags(user), False),
            (t("last_login"), esc(datetime_(user["last_login_at"], t("never"))), False),
            (t("ua_password_changed_at"), esc(datetime_(user["password_changed_at"], t("never"))), False)]
    if user.get("must_change_password") and user.get("temp_password_expires_at"):
        rows.append((t("ua_temp_expires_at"), esc(datetime_(user["temp_password_expires_at"])), True))
    html_block(f'<section class="panel"><div class="account-columns"><div>{common.dl(rows)}</div>'
               f'<div><h3>{esc(t("ua_security_rules"))}</h3><p class="muted">{esc(t("ua_security_rules_p"))}</p>'
               f'</div></div></section>')

    left, right = st.columns(2, gap="medium")
    with left:
        st.markdown(f"**{t('reset_login')}**")
        st.caption(t("ua_reset_hint"))
        with st.form(f"ua_reset_{user['id']}", clear_on_submit=True, border=True):
            reauth = _reauth_input(f"ua_reset_reauth_{user['id']}")
            submitted = st.form_submit_button(t("ua_reset_btn"), type="primary")
        if submitted:
            ok, out = run_action(lambda: accounts.reset_password(p, user["id"], reauth), success=t("saved"))
            if ok:
                _show_temp_password(out["username"], out["temp_password"],
                                    "creds_title" if user["role"] == "client" else "creds_title_staff")
                st.caption(t("creds_note") if user["role"] == "client" else t("creds_staff_note"))
    with right:
        active = bool(user["is_active"])
        st.markdown(f"**{t('ua_deactivate_title') if active else t('ua_reactivate_title')}**")
        st.caption(t("ua_deactivate_hint") if active else t("ua_reactivate_hint"))
        is_self = user["id"] == p.id
        with st.form(f"ua_active_{user['id']}", clear_on_submit=True, border=True):
            reauth = _reauth_input(f"ua_active_reauth_{user['id']}")
            submitted = st.form_submit_button(t("ua_deactivate_btn") if active else t("ua_reactivate_btn"),
                                              disabled=active and is_self)
        if active and is_self:
            st.caption(t("err_self_deactivate"))
        if submitted:
            ok, _ = run_action(lambda: accounts.set_user_active(p, user["id"], not active, reauth),
                               success=t("ua_deactivated") if active else t("ua_reactivated"))
            if ok:
                st.rerun()


# ---------------------------------------------------------------------------- permission editor
# Widget state for one employee lives under keys prefixed ``perm<uid>_``. It is seeded from the saved access
# whenever the scope widget's key is missing — Streamlit drops widget state of widgets that were not rendered
# in a run (e.g. after opening another user), and re-seeding then resets the WHOLE draft consistently instead of
# leaving switches at "off" (which a save would turn into a silent revocation). Cleared after save/discard.
def _k(uid: int, *parts: Any) -> str:
    return f"perm{uid}_" + "_".join(str(x) for x in parts)


def _seed_editor(uid: int, access: dict) -> None:
    ss = st.session_state
    ss[_k(uid, "scope")] = access["scope"]
    ss[_k(uid, "clients")] = list(access["client_ids"])
    for mod, actions in MODULES.items():
        g = access["defaults"].get(mod, Grant())
        for act in actions:
            ss[_k(uid, mod, act)] = g.has(act)
        if mod in RECORD_SCOPED:
            ss[_k(uid, mod, "own")] = g.record_scope == "own"
    ss[_k(uid, "ovr")] = dict(access["overrides"])


def _clear_editor(uid: int) -> None:
    prefix = f"perm{uid}_"
    for key in [k for k in st.session_state if isinstance(k, str) and k.startswith(prefix)]:
        del st.session_state[key]


def _apply_preset(uid: int, name: str) -> None:
    """Preset = convenience only: it just ticks switches; the admin can still adjust and must save."""
    preset = PRESETS.get(name, {})
    for mod, actions in MODULES.items():
        g = preset.get(mod, Grant())
        for act in actions:
            st.session_state[_k(uid, mod, act)] = g.has(act)
        if mod in RECORD_SCOPED:
            st.session_state[_k(uid, mod, "own")] = g.record_scope == "own"


def _draft(uid: int) -> dict:
    """Current editor state in the shape :func:`accounts.set_employee_access` expects."""
    ss = st.session_state
    defaults: dict[str, Grant] = {}
    for mod, actions in MODULES.items():
        chosen = [a for a in actions if ss.get(_k(uid, mod, a))]
        own = mod in RECORD_SCOPED and ss.get(_k(uid, mod, "own"), False)
        if chosen:
            defaults[mod] = Grant.of(chosen, "own" if own else "all")
    scope = ss.get(_k(uid, "scope"), "named")
    ids = [int(c) for c in ss.get(_k(uid, "clients"), [])] if scope == "named" else []
    return {"client_scope": scope, "client_ids": ids, "defaults": defaults,
            "overrides": dict(ss.get(_k(uid, "ovr"), {}))}


def _frozen(draft: dict) -> tuple:
    """Hashable form of a draft (cache key for the preview)."""
    return (draft["client_scope"], tuple(draft["client_ids"]), tuple(sorted(draft["defaults"].items())),
            tuple(sorted(draft["overrides"].items())))


def _preview_loader(p, uid: int, frozen: tuple) -> dict:
    scope, ids, dflt, ovr = frozen
    return accounts.preview_access(p, uid, draft={"client_scope": scope, "client_ids": list(ids),
                                                  "defaults": dict(dflt), "overrides": dict(ovr)})


def _actions_text(actions) -> str:
    return "، ".join(t("ua_act_" + a) for a in actions) if actions else "—"


def _on_override_pick(uid: int) -> None:
    """Pre-fill the override switches with the existing override (or the default grant) for the picked pair."""
    ss = st.session_state
    cid, mod = ss.get(_k(uid, "o_client")), ss.get(_k(uid, "o_module"))
    if cid is None or mod is None:
        return
    existing = ss.get(_k(uid, "ovr"), {}).get((cid, mod))
    for act in ACTIONS:
        if existing is not None:
            ss[_k(uid, "o", act)] = existing.has(act)
        else:
            ss[_k(uid, "o", act)] = bool(ss.get(_k(uid, mod, act)))
    ss[_k(uid, "o", "own")] = (existing.record_scope == "own") if existing is not None else \
        bool(ss.get(_k(uid, mod, "own")))


def _set_override(uid: int) -> None:
    ss = st.session_state
    cid, mod = ss.get(_k(uid, "o_client")), ss.get(_k(uid, "o_module"))
    if cid is None or mod is None:
        return
    chosen = [a for a in MODULES[mod] if ss.get(_k(uid, "o", a))]
    own = mod in RECORD_SCOPED and ss.get(_k(uid, "o", "own"), False)
    # An override with no actions is kept on purpose: it is an explicit deny for that client.
    ss.setdefault(_k(uid, "ovr"), {})[(int(cid), mod)] = Grant.of(chosen, "own" if own else "all")


def _remove_override(uid: int, key: tuple[int, str]) -> None:
    st.session_state.get(_k(uid, "ovr"), {}).pop(key, None)


def _permission_editor(p, user: dict) -> None:
    uid = user["id"]
    if _k(uid, "scope") not in st.session_state:
        _seed_editor(uid, pcached("ua_access", accounts.get_employee_access, p, uid))
    clients = _clients(p)
    by_id = {c["id"]: c for c in clients}
    html_block(f'<p class="muted">{esc(t("ua_perm_intro"))}</p>')

    # ---- 1. client scope
    st.markdown(f"**{t('ua_perm_step_scope')}**")
    scope = st.radio(t("ua_scope"), ["all", "named"], key=_k(uid, "scope"), horizontal=True,
                     format_func=lambda s: t("ua_scope_" + s))
    known = set(by_id)
    # Keep ids that are no longer listed (e.g. beyond the directory limit) visible instead of silently dropping them.
    options = [c["id"] for c in clients] + [c for c in st.session_state.get(_k(uid, "clients"), []) if c not in known]
    # Always rendered (disabled for "all") so the named list survives toggling the scope back and forth.
    st.multiselect(t("ua_scope_clients"), options, key=_k(uid, "clients"), disabled=scope != "named",
                   format_func=lambda c: _client_label(by_id, c), placeholder=t("choose"))
    if scope == "named" and not st.session_state.get(_k(uid, "clients")):
        st.warning(t("ua_scope_empty"))
    elif scope == "all":
        st.caption(t("ua_scope_all_hint"))

    # ---- 2. presets
    st.markdown(f"**{t('ua_perm_step_preset')}**")
    pc1, pc2 = st.columns([3, 1], vertical_alignment="bottom")
    with pc1:
        preset = st.selectbox(t("ua_preset"), ["none", *PRESETS], key=_k(uid, "preset"),
                              format_func=lambda n: t("ua_preset_" + n))
    with pc2:
        st.button(t("ua_apply_preset"), key=_k(uid, "preset_btn"), on_click=_apply_preset, args=(uid, preset),
                  use_container_width=True)
    st.caption(t("ua_preset_hint"))

    # ---- 3. module / field-group switches
    st.markdown(f"**{t('ua_perm_step_modules')}**")
    st.caption(t("ua_perm_modules_hint"))
    head = st.columns([3, 1, 1, 1, 1, 1, 1.4])
    head[0].caption(t("ua_module"))
    for i, act in enumerate(ACTIONS, start=1):
        head[i].caption(t("ua_act_" + act))
    head[6].caption(t("ua_record_scope"))
    for mod, actions in MODULES.items():
        if mod == "overhead":
            st.divider()
            st.caption(t("ua_overhead_separate"))
        cols = st.columns([3, 1, 1, 1, 1, 1, 1.4], vertical_alignment="center")
        cols[0].markdown(f"**{t('ua_mod_' + mod)}**  \n<small>{esc(t('ua_mod_' + mod + '_hint'))}</small>",
                         unsafe_allow_html=True)
        for i, act in enumerate(ACTIONS, start=1):
            if act in actions:
                cols[i].checkbox(t("ua_act_" + act), key=_k(uid, mod, act), label_visibility="collapsed")
            else:
                cols[i].markdown("<span style='color:#c4ccbd'>—</span>", unsafe_allow_html=True)
        if mod in RECORD_SCOPED:
            cols[6].checkbox(t("ua_own_only"), key=_k(uid, mod, "own"))
        draft_mod = [a for a in actions if st.session_state.get(_k(uid, mod, a))]
        if draft_mod and "read" not in draft_mod:
            st.warning(t("ua_write_needs_read", module=t("ua_mod_" + mod)))

    # ---- 4. per-client overrides
    st.markdown(f"**{t('ua_perm_step_overrides')}**")
    st.caption(t("ua_override_hint"))
    override_clients = ([c for c in st.session_state.get(_k(uid, "clients"), [])] if scope == "named"
                        else [c["id"] for c in clients])
    oc1, oc2 = st.columns(2)
    with oc1:
        st.selectbox(t("filter_client"), override_clients, key=_k(uid, "o_client"), index=None,
                     placeholder=t("choose"), format_func=lambda c: _client_label(by_id, c),
                     on_change=_on_override_pick, args=(uid,))
    with oc2:
        st.selectbox(t("ua_module"), list(CLIENT_MODULES), key=_k(uid, "o_module"), index=None,
                     placeholder=t("choose"), format_func=lambda m_: t("ua_mod_" + m_),
                     on_change=_on_override_pick, args=(uid,))
    o_mod = st.session_state.get(_k(uid, "o_module"))
    if o_mod and st.session_state.get(_k(uid, "o_client")) is not None:
        ocols = st.columns(len(MODULES[o_mod]) + (1 if o_mod in RECORD_SCOPED else 0) + 1,
                           vertical_alignment="bottom")
        for i, act in enumerate(MODULES[o_mod]):
            ocols[i].checkbox(t("ua_act_" + act), key=_k(uid, "o", act))
        if o_mod in RECORD_SCOPED:
            ocols[-2].checkbox(t("ua_own_only"), key=_k(uid, "o", "own"))
        ocols[-1].button(t("ua_set_override"), key=_k(uid, "o_set"), on_click=_set_override, args=(uid,))
    overrides = st.session_state.get(_k(uid, "ovr"), {})
    if overrides:
        for key in sorted(overrides, key=lambda k: (by_id.get(k[0], {}).get("file_number", 0), k[1])):
            g = overrides[key]
            r1, r2 = st.columns([5, 1], vertical_alignment="center")
            scope_note = f" · {t('ua_own_only')}" if g.record_scope == "own" else ""
            r1.markdown(f"{esc(_client_label(by_id, key[0]))} — **{esc(t('ua_mod_' + key[1]))}**: "
                        f"{esc(_actions_text(g.actions()) if g.actions() else t('ua_explicit_deny'))}{scope_note}")
            r2.button(t("ua_remove"), key=_k(uid, "o_rm", key[0], key[1]), on_click=_remove_override,
                      args=(uid, key))
            if scope == "named" and key[0] not in st.session_state.get(_k(uid, "clients"), []):
                st.warning(t("err_override_scope"))
    else:
        st.caption(t("ua_no_overrides"))

    # ---- 5. live preview (exactly what enforcement will do)
    draft = _draft(uid)
    st.markdown(f"**{t('ua_perm_step_preview')}**")
    try:
        preview = pcached("ua_preview", _preview_loader, p, uid, _frozen(draft))
    except Exception as exc:  # noqa: BLE001 - invalid draft: show the domain's translated reason
        st.warning(common.error_message(exc))
        preview = None
    if preview is not None:
        _render_preview(preview, by_id)

    # ---- 6. save (re-authenticated) / discard
    with st.form(_k(uid, "save_form"), clear_on_submit=True, border=True):
        reauth = _reauth_input(_k(uid, "reauth"))
        c1, c2 = st.columns(2)
        save = c1.form_submit_button(t("ua_save_access"), type="primary", use_container_width=True)
        discard = c2.form_submit_button(t("ua_discard"), use_container_width=True)
    if discard:
        _clear_editor(uid)
        st.rerun()
    if save:
        ok, _ = run_action(lambda: accounts.set_employee_access(
            p, uid, client_scope=draft["client_scope"], client_ids=draft["client_ids"], defaults=draft["defaults"],
            overrides=draft["overrides"], reauth_password=reauth), success=t("ua_access_saved"))
        if ok:
            _clear_editor(uid)
            st.rerun()


def _render_preview(preview: dict, by_id: dict[int, dict]) -> None:
    if preview["scope"] == "all":
        scope_text = t("ua_preview_scope_all")
    else:
        scope_text = t("ua_preview_scope_named", n=num(len(preview["clients"])))
    rows = []
    for mod, info in preview["modules"].items():
        per_client = "<br>".join(f"{esc(_client_label(by_id, cid))}: {esc(_actions_text(acts))}"
                                 for cid, acts in sorted(info["per_client"].items())) or "—"
        record = (t("ua_own_only") if info["record_scope"] == "own" else t("filter_all")) \
            if mod in RECORD_SCOPED and info["default"] else "—"
        rows.append([f"<b>{esc(t('ua_mod_' + mod))}</b>",
                     esc(_actions_text(info["default"])) if info["default"] else tag(t("ua_hidden"), "red"),
                     esc(record), per_client])
    html_block(f'<section class="panel">{panel_head(t("ua_preview_title"), sub=scope_text)}'
               f'{table([t("ua_module"), t("ua_preview_default"), t("ua_record_scope"), t("ua_preview_per_client")], rows)}'
               f'</section>')


# ============================================================================ publication page
FLAG_ORDER = accounts.PORTAL_FLAGS


def render_publication() -> None:
    """Company-wide portal defaults plus per-client overrides (inherit or custom)."""
    p = _admin_or_stop()
    page_heading(t("ua_pub_eyebrow"), t("nav_publication"), t("ua_pub_p"))

    defaults = cached("ua_portal_defaults", accounts.get_portal_defaults)
    st.markdown(f"#### {t('ua_pub_defaults')}")
    st.caption(t("ua_pub_defaults_hint"))
    with st.form("ua_pub_defaults", border=True):
        new_defaults = {f: st.toggle(t("ua_pf_" + f), value=bool(defaults.get(f)), help=t("ua_pf_" + f + "_hint"))
                        for f in FLAG_ORDER}
        if st.form_submit_button(t("save"), type="primary"):
            ok, _ = run_action(lambda: accounts.set_portal_defaults(p, new_defaults), success=t("saved"))
            if ok:
                st.rerun()

    st.markdown(f"#### {t('ua_pub_client')}")
    st.caption(t("ua_pub_client_hint"))
    clients = _clients(p)
    by_id = {c["id"]: c for c in clients}
    cid = st.selectbox(t("filter_client"), list(by_id), index=None, placeholder=t("choose"), key="ua_pub_client",
                       format_func=lambda c: _client_label(by_id, c))
    if cid is None:
        _client_logins_table(p)
        return
    login = pcached("ua_client_login", accounts.client_login_for, p, cid)
    if login:
        state = t("ua_active") if login["active"] else t("login_disabled")
        html_block(f'<div class="warn-banner"><span>{esc(t("portal_login"))}:</span>'
                   f'<b><bdi dir="ltr">{esc(login["username"])}</bdi></b><span>· {esc(state)} · '
                   f'{esc(t("last_login"))}: {esc(datetime_(login["last_login_at"], t("never")))}</span></div>')
    else:
        st.info(t("no_login"))

    override = pcached("ua_vis_override", accounts.get_client_visibility_override, p, cid)
    with st.form(f"ua_pub_client_{cid}", border=True):
        mode = st.radio(t("ua_pub_mode"), ["inherit", "custom"], index=0 if override is None else 1,
                        horizontal=True, format_func=lambda m_: t("ua_pub_mode_" + m_))
        st.caption(t("ua_pub_custom_hint"))
        base = {**defaults, **(override or {})}
        custom = {f: st.toggle(t("ua_pf_" + f), value=bool(base.get(f)), key=f"ua_pub_{cid}_{f}")
                  for f in FLAG_ORDER}
        if st.form_submit_button(t("save"), type="primary"):
            flags = None if mode == "inherit" else custom
            ok, _ = run_action(lambda: accounts.set_client_visibility(p, cid, flags), success=t("saved"))
            if ok:
                st.rerun()

    effective = pcached("ua_vis_effective", accounts.get_client_visibility, p, cid)
    rows = [[esc(t("ua_pf_" + f)), tag(t("ua_shown"), "") if effective.get(f) else tag(t("ua_hidden"), "red"),
             esc(t("ua_pub_src_custom") if override and f in override else t("ua_pub_src_default"))]
            for f in FLAG_ORDER]
    html_block(f'<section class="panel">{panel_head(t("ua_pub_effective"), sub=t("ua_pub_effective_hint"))}'
               f'{table([t("ua_pub_field"), t("ua_pub_state"), t("ua_pub_source")], rows)}</section>')


def _client_logins_table(p) -> None:
    """Overview of client portal usernames while no client is selected."""
    logins = [u for u in pcached("ua_users", accounts.list_users, p) if u["role"] == "client"]
    rows = [[esc(num(u["file_number"]) if u["file_number"] else "—"), esc(u["full_name"]),
             f'<bdi dir="ltr">{esc(u["username"])}</bdi>', _status_tags(u)] for u in logins]
    html_block(f'<section class="panel">{panel_head(t("client_logins"), count=len(logins))}'
               f'{table([t("file_number"), t("client_name"), t("username"), t("ua_status")], rows)}</section>')


# ============================================================================ backup page
BACKUP_STATE = "ua_backup_file"   # (filename, zip bytes) of the backup created in THIS session only


def _problem_text(code: str) -> str:
    kind, _, table_name = code.partition(":")
    return t("ua_bk_problem_" + kind, table=table_name) if table_name else t("ua_bk_problem_" + kind)


def render_backup() -> None:
    """Create a secret-free backup ZIP on demand, verify an uploaded backup, explain the restore runbook."""
    p = _admin_or_stop()
    page_heading(t("ua_bk_eyebrow"), t("nav_backup"), t("ua_bk_p"))

    # ---- create
    html_block(f'<section class="panel">{panel_head(t("ua_bk_create_title"), sub=t("ua_bk_create_hint"))}'
               f'<div style="padding:14px 24px"><p class="muted">{esc(t("ua_bk_contents"))}</p></div></section>')
    if st.button(t("ua_bk_create_btn"), type="primary", key="ua_bk_create"):
        with st.spinner(t("ua_bk_working")):
            ok, out = run_action(lambda: backup.create_backup(p), success=t("ua_bk_created"))
        if ok:
            st.session_state[BACKUP_STATE] = out
            log.info("ui.backup_ready", size=len(out[1]))
    ready = st.session_state.get(BACKUP_STATE)
    if ready:
        filename, data = ready
        st.success(t("ua_bk_ready", name=filename, size=num(max(1, len(data) // 1024))))
        c1, c2 = st.columns(2)
        c1.download_button(t("ua_bk_download"), data=data, file_name=filename, mime="application/zip",
                           key="ua_bk_dl", on_click="ignore", type="primary", use_container_width=True)
        if c2.button(t("ua_bk_forget"), key="ua_bk_forget", use_container_width=True):
            st.session_state.pop(BACKUP_STATE, None)
            st.rerun()
        st.caption(t("ua_bk_store_hint"))

    # ---- verify
    st.markdown(f"#### {t('ua_bk_verify_title')}")
    st.caption(t("ua_bk_verify_hint"))
    upload = st.file_uploader(t("ua_bk_upload"), type=["zip"], key="ua_bk_upload")
    if upload is not None and st.button(t("ua_bk_verify_btn"), key="ua_bk_verify"):
        ok, result = run_action(lambda: backup.verify_backup(upload.getvalue()))
        if ok:
            _render_verify(result)

    # ---- restore (CLI only, by design)
    html_block(f'<section class="panel">{panel_head(t("ua_bk_restore_title"))}'
               f'<div style="padding:14px 24px"><p class="muted">{esc(t("ua_bk_restore_p"))}</p>'
               f'<p class="footnote"><bdi dir="ltr">docs/RUNBOOK.md · python -m scripts.restore_db</bdi></p>'
               f'</div></section>')


def _render_verify(result: dict) -> None:
    manifest = result.get("manifest") or {}
    if result["ok"]:
        st.success(t("ua_bk_verify_ok"))
    else:
        st.error(t("ua_bk_verify_bad"))
        for code in result["problems"]:
            st.markdown(f"- {_problem_text(code)}")
    info = [(t("ua_bk_created_at"), f'<bdi dir="ltr">{esc(manifest.get("created_at", "—"))}</bdi>', False),
            (t("ua_bk_revision"), f'<bdi dir="ltr">{esc(manifest.get("alembic_revision", "—"))}</bdi>', False),
            (t("ua_bk_tables"), esc(num(len(result.get("counts", {})))), False),
            (t("ua_bk_rows"), esc(num(sum(result.get("counts", {}).values()))), True)]
    rows = [[f'<bdi dir="ltr">{esc(name)}</bdi>', esc(num(n))] for name, n in sorted(result.get("counts", {}).items())]
    totals = [[f'<bdi dir="ltr">{esc(k)}</bdi>', f'<bdi dir="ltr">{esc(v)}</bdi>']
              for k, v in sorted((result.get("control_totals") or {}).items())]
    html_block(f'<section class="panel">{panel_head(t("ua_bk_verify_result"))}'
               f'<div class="account-columns"><div>{common.dl(info)}'
               f'{table([t("ua_bk_table"), t("ua_bk_rows")], rows)}</div>'
               f'<div><h3>{esc(t("ua_bk_control_totals"))}</h3>{table([t("ua_bk_total"), t("ua_bk_value")], totals)}'
               f'</div></div></section>')


__all__ = ["render_users", "render_publication", "render_backup"]
