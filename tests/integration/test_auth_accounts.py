"""Integration (real PostgreSQL): login, throttling, sessions, password lifecycle and account administration."""

from __future__ import annotations

import json

import pytest
from sqlalchemy import text

from app import accounts, auth
from app.errors import Conflict, DomainError, Forbidden, NotFound
from app.permissions import Grant, Principal, describe_access
from tests.conftest import make_user

pytestmark = pytest.mark.integration

ADMIN_PW = "Admin-Secret-2026"
NEW_PW = "Garden-Window-77"


@pytest.fixture()
def real_admin(pg, admin):
    """The conftest admin with a real Argon2id password."""
    with pg.begin() as c:
        c.execute(text("UPDATE users SET password_hash = :h WHERE id = :i"),
                  {"h": auth.hash_password(ADMIN_PW), "i": admin.id})
    return admin


def _principal(pg, user_id) -> Principal:
    with pg.connect() as c:
        return auth.load_principal(c, user_id)


def _scalar(pg, sql, **params):
    with pg.connect() as c:
        return c.execute(text(sql), params).scalar()


def _exec(pg, sql, **params):
    with pg.begin() as c:
        c.execute(text(sql), params)


def _code(fn, *a, **kw) -> str:
    with pytest.raises(DomainError) as e:
        fn(*a, **kw)
    return e.value.code


def _all_audit_text(pg) -> str:
    with pg.connect() as c:
        rows = c.execute(text("SELECT action, entity_id, reason, before, after FROM audit_events")).all()
    return json.dumps([list(map(str, r)) for r in rows], ensure_ascii=False)


# ------------------------------------------------------------------------------------------- login
def test_login_success_stores_only_token_hash(pg, real_admin):
    res = auth.login("  ADMIN1 ", ADMIN_PW)
    assert res.principal.id == real_admin.id and res.principal.is_admin and not res.must_change_password
    assert len(res.token) >= 40
    with pg.connect() as c:
        stored = c.execute(text("SELECT token_hash FROM auth_sessions WHERE user_id = :u"), {"u": real_admin.id}
                           ).scalars().all()
        assert stored == [auth.token_hash(res.token)] and res.token not in stored
        assert c.execute(text("SELECT last_login_at FROM users WHERE id = :u"), {"u": real_admin.id}).scalar()
        ev = c.execute(text("SELECT actor_id, entity_id, needs_review FROM audit_events WHERE action='auth.login'")
                       ).one()
    assert ev.entity_id == str(real_admin.id) and ev.needs_review is False
    assert res.token not in _all_audit_text(pg)
    assert auth.validate_session(res.token).id == real_admin.id
    auth.logout(res.token)
    assert auth.validate_session(res.token) is None


def test_login_failures_are_generic(pg, real_admin):
    make_user(pg, "sleepy", "employee")
    _exec(pg, "UPDATE users SET password_hash = :h, is_active = false WHERE username = 'sleepy'",
          h=auth.hash_password(ADMIN_PW))
    assert _code(auth.login, "nobody", ADMIN_PW) == "err_login_failed"
    assert _code(auth.login, "admin1", "wrong-password") == "err_login_failed"
    assert _code(auth.login, "sleepy", ADMIN_PW) == "err_login_failed"     # inactive, correct password
    assert _code(auth.login, "", "") == "err_login_failed"
    assert _scalar(pg, "SELECT count(*) FROM auth_sessions") == 0
    # attacker-supplied usernames are never stored in clear
    keys = _scalar(pg, "SELECT string_agg(key, ',') FROM login_limits")
    assert "nobody" not in keys and "admin1" not in keys


def test_account_throttle_persists_and_resets(pg, real_admin, monkeypatch):
    monkeypatch.setenv("LOGIN_MAX_FAILURES", "3")
    for _ in range(3):
        assert _code(auth.login, "admin1", "bad-password") == "err_login_failed"
    # even the correct password is refused while throttled
    assert _code(auth.login, "admin1", ADMIN_PW) == "err_login_throttled"
    assert _scalar(pg, "SELECT count(*) FROM audit_events WHERE action = 'auth.login_throttled'") == 1
    # unknown usernames are throttled the same way (no existence oracle)
    for _ in range(3):
        _code(auth.login, "ghost", "x")
    assert _code(auth.login, "ghost", "x") == "err_login_throttled"
    # window passes -> allowed again, and success clears the account counter
    _exec(pg, "UPDATE login_limits SET window_start = window_start - interval '1 day'")
    assert auth.login("admin1", ADMIN_PW).principal.id == real_admin.id
    assert _scalar(pg, "SELECT count(*) FROM login_limits WHERE key LIKE 'user:%' AND failures > 0 "
                       "AND window_start > now() - interval '1 hour'") == 0


def test_global_throttle(pg, real_admin, monkeypatch):
    monkeypatch.setenv("LOGIN_GLOBAL_MAX_FAILURES", "10")
    for i in range(10):
        _code(auth.login, f"spray{i}", "Summer2026")
    assert _code(auth.login, "admin1", ADMIN_PW) == "err_login_throttled"


# ------------------------------------------------------------------------------- password lifecycle
def test_provisioned_client_forced_change_and_rotation(pg, real_admin):
    out = accounts.provision_client(real_admin, name="  Ahmed أحمد  Hassan ", plot_number="46", mobile="0100")
    temp = out["temp_password"]
    assert out["username"] == f"c{out['file_number']}"
    assert _scalar(pg, "SELECT name FROM clients WHERE id = :i", i=out["client_id"]) == "Ahmed أحمد  Hassan"
    res = auth.login(out["username"], temp)
    assert res.must_change_password and res.principal.is_client and res.principal.client_id == out["client_id"]
    other = auth.login(out["username"], temp)          # second browser session
    assert _code(auth.change_password, res.principal, res.token, "wrong-old", NEW_PW) == "err_old_password"
    assert _code(auth.change_password, res.principal, res.token, temp, "short") == "err_password_short"
    new_token = auth.change_password(res.principal, res.token, temp, NEW_PW)
    assert auth.validate_session(res.token) is None and auth.validate_session(other.token) is None
    p = auth.validate_session(new_token)
    assert p is not None and not p.must_change_password
    assert _scalar(pg, "SELECT temp_password_expires_at FROM users WHERE id = :i", i=out["user_id"]) is None
    assert _code(auth.login, out["username"], temp) == "err_login_failed"      # reused temp fails
    assert not auth.login(out["username"], NEW_PW).must_change_password
    for secret in (temp, NEW_PW, new_token, res.token):
        assert secret not in _all_audit_text(pg)


def test_expired_temp_password(pg, real_admin):
    out = accounts.provision_client(real_admin, name="Client X")
    _exec(pg, "UPDATE users SET temp_password_expires_at = now() - interval '1 minute' WHERE id = :i",
          i=out["user_id"])
    assert _code(auth.login, out["username"], "not-the-password") == "err_login_failed"
    assert _code(auth.login, out["username"], out["temp_password"]) == "err_temp_expired"
    new = accounts.reset_password(real_admin, out["user_id"], ADMIN_PW)
    assert new["username"] == out["username"] and new["temp_password"] != out["temp_password"]
    assert auth.login(out["username"], new["temp_password"]).must_change_password


def test_session_idle_and_absolute_expiry(pg, real_admin):
    t1 = auth.login("admin1", ADMIN_PW).token
    t2 = auth.login("admin1", ADMIN_PW).token
    _exec(pg, "UPDATE auth_sessions SET last_seen_at = now() - interval '31 minutes' WHERE token_hash = :h",
          h=auth.token_hash(t1))
    _exec(pg, "UPDATE auth_sessions SET expires_at = now() - interval '1 second' WHERE token_hash = :h",
          h=auth.token_hash(t2))
    assert auth.validate_session(t1) is None and auth.validate_session(t2) is None
    assert _scalar(pg, "SELECT string_agg(revoke_reason, ',' ORDER BY id) FROM auth_sessions") == \
        "expired_idle,expired_absolute"
    # activity within the idle window keeps the session alive and touches last_seen_at
    t3 = auth.login("admin1", ADMIN_PW).token
    _exec(pg, "UPDATE auth_sessions SET last_seen_at = now() - interval '20 minutes' WHERE token_hash = :h",
          h=auth.token_hash(t3))
    assert auth.validate_session(t3) is not None
    assert _scalar(pg, "SELECT last_seen_at > now() - interval '1 minute' FROM auth_sessions WHERE token_hash = :h",
                   h=auth.token_hash(t3))
    assert auth.validate_session("not-a-token") is None and auth.validate_session(None) is None


# ------------------------------------------------------------------------------- admin operations
def test_deactivate_revokes_sessions_and_guards(pg, real_admin, monkeypatch):
    staff = accounts.create_staff_user(real_admin, username="Khalid", full_name="Khalid Ali", role="employee",
                                       reauth_password=ADMIN_PW)
    assert staff["username"] == "khalid"
    tok = auth.login("khalid", staff["temp_password"]).token
    accounts.set_user_active(real_admin, staff["user_id"], False, ADMIN_PW)
    assert auth.validate_session(tok) is None
    assert _code(auth.login, "khalid", staff["temp_password"]) == "err_login_failed"
    accounts.set_user_active(real_admin, staff["user_id"], True, ADMIN_PW)
    assert auth.login("khalid", staff["temp_password"]).principal.id == staff["user_id"]

    assert _code(accounts.set_user_active, real_admin, real_admin.id, False, ADMIN_PW) == "err_self_deactivate"
    # last-admin guard (reached e.g. by a stale admin session racing another deactivation)
    other = accounts.create_staff_user(real_admin, username="boss2", full_name="Second Admin", role="admin",
                                       reauth_password=ADMIN_PW)
    _exec(pg, "UPDATE users SET is_active = false WHERE id = :i", i=real_admin.id)
    monkeypatch.setattr(auth, "reauthenticate", lambda *a, **k: None)
    assert _code(accounts.set_user_active, real_admin, other["user_id"], False, ADMIN_PW) == "err_last_admin"
    assert _scalar(pg, "SELECT is_active FROM users WHERE id = :i", i=other["user_id"]) is True


def test_reauth_required_and_wrong_password_changes_nothing(pg, real_admin):
    out = accounts.provision_client(real_admin, name="Client R")
    before_hash = _scalar(pg, "SELECT password_hash FROM users WHERE id = :i", i=out["user_id"])
    before_events = _scalar(pg, "SELECT count(*) FROM audit_events")
    assert _code(accounts.reset_password, real_admin, out["user_id"], "nope") == "err_reauth_failed"
    assert _code(accounts.create_staff_user, real_admin, username="sara", full_name="Sara", role="employee",
                 reauth_password="nope") == "err_reauth_failed"
    assert _scalar(pg, "SELECT password_hash FROM users WHERE id = :i", i=out["user_id"]) == before_hash
    assert _scalar(pg, "SELECT count(*) FROM audit_events") == before_events
    assert _scalar(pg, "SELECT count(*) FROM users WHERE username = 'sara'") == 0
    with pytest.raises(DomainError):
        auth.reauthenticate(real_admin, "still-wrong")
    auth.reauthenticate(real_admin, ADMIN_PW)


def test_create_staff_user_validation(pg, real_admin):
    for bad in ("ab", "has space", "x" * 41, "عربي"):
        assert _code(accounts.create_staff_user, real_admin, username=bad, full_name="N", role="employee",
                     reauth_password=ADMIN_PW) == "err_username"
    assert _code(accounts.create_staff_user, real_admin, username="admin1", full_name="N", role="employee",
                 reauth_password=ADMIN_PW) == "err_username_taken"
    assert _code(accounts.create_staff_user, real_admin, username="newbie", full_name="N", role="client",
                 reauth_password=ADMIN_PW) == "err_role"
    emp = _principal(pg, make_user(pg, "emp0", "employee"))
    with pytest.raises(Forbidden):
        accounts.create_staff_user(emp, username="newbie", full_name="N", role="employee", reauth_password="x")
    rows = accounts.list_users(real_admin)
    assert rows and all("password_hash" not in r for r in rows)


# ------------------------------------------------------------------------------- provisioning
def test_provision_numbers_atomicity_and_secrets(pg, real_admin):
    a = accounts.provision_client(real_admin, name="A", idempotency_key="k-1")
    b = accounts.provision_client(real_admin, name="B")
    assert (a["file_number"], b["file_number"]) == (1001, 1002)
    assert accounts.provision_client(real_admin, name="C", file_number=1500)["file_number"] == 1500
    assert accounts.provision_client(real_admin, name="D")["file_number"] == 1501
    assert _code(accounts.provision_client, real_admin, name="E", file_number=1500) == "err_file_taken"
    assert _code(accounts.provision_client, real_admin, name="E", file_number=1000) == "err_file_taken"
    assert _code(accounts.provision_client, real_admin, name="E", file_number=0) == "err_file_number"
    assert _code(accounts.provision_client, real_admin, name="   ") == "err_client_name"
    assert _code(accounts.provision_client, real_admin, name="x" * 161) == "err_client_name"
    # replay of the same submission never reveals (or re-creates) anything
    with pytest.raises(Conflict):
        accounts.provision_client(real_admin, name="A", idempotency_key="k-1")
    assert _scalar(pg, "SELECT result FROM idempotency_keys WHERE key = 'k-1'") is None
    # atomic: the user insert fails (username taken) -> no client row either
    make_user(pg, "c1700", "employee")
    assert _code(accounts.provision_client, real_admin, name="F", file_number=1700) == "err_username_taken"
    assert _scalar(pg, "SELECT count(*) FROM clients WHERE file_number = 1700") == 0
    audit_text = _all_audit_text(pg)
    with pg.connect() as c:
        idem = json.dumps([str(r) for r in c.execute(text("SELECT result FROM idempotency_keys")).all()])
    for out in (a, b):
        assert out["temp_password"] not in audit_text and out["temp_password"] not in idem
    assert _scalar(pg, "SELECT count(*) FROM audit_events WHERE action = 'client.created'") == 4
    login = accounts.client_login_for(real_admin, a["client_id"])
    assert login["username"] == "c1001" and login["must_change"] and login["active"]


def test_employee_access_save_validate_preview(pg, real_admin, company_id):
    c1 = accounts.provision_client(real_admin, name="One")["client_id"]
    c2 = accounts.provision_client(real_admin, name="Two")["client_id"]
    uid = make_user(pg, "emp1", "employee", client_scope="named")
    tok_emp = None
    _exec(pg, "UPDATE users SET password_hash = :h WHERE id = :i", h=auth.hash_password(NEW_PW), i=uid)
    tok_emp = auth.login("emp1", NEW_PW).token
    defaults = {"clients": Grant.of(["read", "create"]), "expenses": Grant.of(["read", "create"], "own")}
    overrides = {(c1, "expenses"): Grant.of(["read"])}

    def save(**kw):
        args = dict(client_scope="named", client_ids=[c1], defaults=defaults, overrides=overrides,
                    reauth_password=ADMIN_PW)
        args.update(kw)
        return accounts.set_employee_access(real_admin, uid, **args)

    assert _code(save, defaults={"expenses": Grant(create=True)}) == "err_grant"           # write without read
    assert _code(save, defaults={"cash": Grant.of(["read", "create"])}) == "err_grant"     # invalid action
    assert _code(save, client_ids=[c1, company_id]) == "err_company_scope"
    assert _code(save, overrides={(c2, "expenses"): Grant.of(["read"])}) == "err_override_scope"
    assert _code(save, client_scope="some") == "err_scope"
    assert _code(save, reauth_password="bad") == "err_reauth_failed"
    save()

    got = accounts.get_employee_access(real_admin, uid)
    assert got["scope"] == "named" and got["client_ids"] == [c1]
    assert got["defaults"] == defaults and got["overrides"] == overrides
    # existing session picks up the new permissions on the next rerun
    p = auth.validate_session(tok_emp)
    assert p.allows("expenses", "create") and not p.allows("expenses", "create", c1)
    assert p.allows("clients", "read", c1) and not p.allows("clients", "read", c2)
    preview = accounts.preview_access(real_admin, uid)
    assert preview == describe_access(p, [c1, c2])
    assert preview["modules"]["expenses"]["per_client"] == {c1: ("read",)}
    draft = accounts.preview_access(real_admin, uid, draft={"client_scope": "all", "client_ids": [],
                                                            "defaults": {"cash": Grant.of(["read"])},
                                                            "overrides": {}})
    assert draft["scope"] == "all" and draft["modules"]["cash"]["default"] == ("read",)
    ev = _scalar(pg, "SELECT after::text FROM audit_events WHERE action = 'user.access_changed'")
    assert json.loads(ev)["client_ids"] == [c1]

    # named scope -> cannot create clients even with clients.create
    with pytest.raises(Forbidden):
        accounts.provision_client(p, name="Sneaky")
    save(client_scope="all", client_ids=[], overrides={})
    p_all = auth.validate_session(tok_emp)
    made = accounts.provision_client(p_all, name="By employee")
    assert _scalar(pg, "SELECT bool_and(needs_review) FROM audit_events WHERE client_id = :c",
                   c=made["client_id"]) is True


def test_portal_visibility_and_language(pg, real_admin):
    c = accounts.provision_client(real_admin, name="Vis")
    other = accounts.provision_client(real_admin, name="Other")
    defaults = accounts.get_portal_defaults()
    assert set(defaults) == set(accounts.PORTAL_FLAGS) and defaults["agreed_fees"] is True
    assert accounts.get_client_visibility(real_admin, c["client_id"]) == defaults
    accounts.set_client_visibility(real_admin, c["client_id"], {"agreed_fees": False, "expenses": True})
    eff = accounts.get_client_visibility(real_admin, c["client_id"])
    assert eff["agreed_fees"] is False and eff["expenses"] is True and eff["status"] is True
    assert _code(accounts.set_client_visibility, real_admin, c["client_id"], {"profit": True}) == "err_portal_flags"
    assert _code(accounts.set_portal_defaults, real_admin, {"status": "yes"}) == "err_portal_flags"
    accounts.set_portal_defaults(real_admin, {"status": False})
    assert accounts.get_client_visibility(real_admin, c["client_id"])["status"] is False
    accounts.set_client_visibility(real_admin, c["client_id"], None)
    assert accounts.get_client_visibility(real_admin, c["client_id"]) == accounts.get_portal_defaults()

    client_p = _principal(pg, c["user_id"])
    assert accounts.get_client_visibility(client_p, c["client_id"])
    with pytest.raises(NotFound):
        accounts.get_client_visibility(client_p, other["client_id"])
    with pytest.raises(Forbidden):
        accounts.set_portal_defaults(client_p, {"status": True})

    accounts.set_own_language(client_p, "en")
    assert _principal(pg, c["user_id"]).lang == "en"
    assert _code(accounts.set_own_language, client_p, "fr") == "err_lang"
    accounts.update_user_profile(real_admin, c["user_id"], full_name="  Vis Name ")
    assert accounts.get_user(real_admin, c["user_id"])["full_name"] == "Vis Name"


def test_admin_resets_any_staff_password_and_users_change_their_own(pg, real_admin):
    """Admin reset works for employees AND other admins (live sessions revoked, forced change); every user can
    then change their own password; non-admins can never reset anyone."""
    for role, name in (("employee", "mona"), ("admin", "boss3")):
        acc = accounts.create_staff_user(real_admin, username=name, full_name=name.title(), role=role,
                                         reauth_password=ADMIN_PW)
        first = auth.login(name, acc["temp_password"])
        settled = auth.change_password(first.principal, first.token, acc["temp_password"], NEW_PW)
        assert auth.validate_session(settled) is not None

        reset = accounts.reset_password(real_admin, acc["user_id"], ADMIN_PW)
        assert auth.validate_session(settled) is None                       # signed out everywhere
        assert _code(auth.login, name, NEW_PW) == "err_login_failed"         # old password no longer works
        again = auth.login(name, reset["temp_password"])
        assert again.must_change_password
        mine = "Olive-Courtyard-4821"
        tok = auth.change_password(again.principal, again.token, reset["temp_password"], mine)
        assert not auth.validate_session(tok).must_change_password
        assert not auth.login(name, mine).must_change_password

    emp = _principal(pg, _scalar(pg, "SELECT id FROM users WHERE username = 'mona'"))
    with pytest.raises(Forbidden):
        accounts.reset_password(emp, real_admin.id, "Olive-Courtyard-4821")
    actions = _scalar(pg, "SELECT count(*) FROM audit_events WHERE action = 'user.password_reset'")
    assert actions == 2
