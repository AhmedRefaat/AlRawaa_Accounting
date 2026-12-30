"""
Keep the user signed in across a browser refresh, for as long as the session is not idle.

A browser refresh starts a new Streamlit session (empty ``st.session_state``). To survive it, the opaque
session handle is also kept in a first-party browser cookie:

* **Written** on every rerun of a signed-in page with ``Max-Age`` = the idle limit, so the cookie disappears
  after ``SESSION_IDLE_MINUTES`` (default 10) without activity. The server is still the authority:
  :func:`app.auth.validate_session` rejects idle (``last_seen_at``), expired (absolute limit), revoked and
  deactivated sessions whatever the browser sends.
* **Read** once per Streamlit session from ``st.context.cookies`` (the cookies of the request that opened the
  connection). That snapshot never changes during the session, so it is only consulted while restoring —
  after a sign-out the (already revoked) cookie value is ignored.
* **Cleared** on sign-out and when the server rejects the restored handle.

Trade-off: the cookie is set from JavaScript (Streamlit cannot send ``Set-Cookie`` headers), so it cannot be
``HttpOnly``. It holds only the random handle (the DB stores its SHA-256), is ``SameSite=Lax`` and ``Secure``
on HTTPS, and lives at most the idle limit. All rendered user data is HTML-escaped (``common.esc``).
"""

from __future__ import annotations

import json
import re
import time

import streamlit as st

from app.config import Settings
from app.logging_config import get_logger

log = get_logger("ui.session_cookie")

COOKIE_NAME = "daftar_session"
_TOKEN_RE = re.compile(r"^[A-Za-z0-9_\-]{20,200}$")   # shape of secrets.token_urlsafe handles
_CHECKED_KEY = "_cookie_checked"
_CLEAR_KEY = "_cookie_clear"


def _script(value: str, max_age: int) -> None:
    """Set (or with ``max_age`` 0, delete) the cookie in the browser. The nonce forces re-execution."""
    js = (f"<script>/*{time.time_ns()}*/(function(){{var s=location.protocol==='https:'?'; Secure':'';"
          f"document.cookie={json.dumps(COOKIE_NAME + '=')}+encodeURIComponent({json.dumps(value)})+"
          f"'; Max-Age={int(max_age)}; Path=/; SameSite=Lax'+s;}})();</script>")
    st.html(js, unsafe_allow_javascript=True)


def restore_token() -> str | None:
    """The handle stored in the browser cookie — only on the first run of a Streamlit session."""
    if st.session_state.get(_CHECKED_KEY):
        return None
    st.session_state[_CHECKED_KEY] = True
    try:
        raw = st.context.cookies.get(COOKIE_NAME)
    except Exception:  # noqa: BLE001 - no request context (e.g. bare mode): nothing to restore
        return None
    if raw and _TOKEN_RE.match(raw):
        log.info("session.cookie_found")
        return raw
    return None


def remember(token: str) -> None:
    """Refresh the cookie for the signed-in user (called on every rerun = every activity)."""
    _script(token, Settings.session_idle_minutes() * 60)


def request_clear() -> None:
    """Ask the next rerun to delete the cookie (callbacks cannot render elements themselves)."""
    st.session_state[_CHECKED_KEY] = True     # never restore the old (revoked) value in this session
    st.session_state[_CLEAR_KEY] = True


def apply_pending_clear() -> None:
    if st.session_state.pop(_CLEAR_KEY, False):
        _script("", 0)


__all__ = ["COOKIE_NAME", "apply_pending_clear", "remember", "request_clear", "restore_token"]
