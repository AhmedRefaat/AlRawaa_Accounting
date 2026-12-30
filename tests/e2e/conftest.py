"""
Browser end-to-end fixtures (Playwright + a real Streamlit server + real PostgreSQL).

Why a dedicated database and server: the e2e suite must exercise the app exactly as a user does — CSS, reruns,
dialogs, sessions — so it starts ``streamlit run streamlit_app.py`` as a subprocess against its OWN database
``daftar_t_e2e`` (never ``daftar_dev`` / ``daftar_test``) on port 8611 (never the developer's 8601).

Session setup (once): drop/create the DB → ``alembic upgrade head`` → first admin via
``scripts.bootstrap_admin.main`` → synthetic data via ``scripts.seed_demo.seed`` (its one-time passwords are
captured) → one extra "Fatama" employee for the balloons check → start Streamlit and wait for its health
endpoint. Teardown terminates exactly that Popen handle.

Bootstrap/seed run in-process and point the app at the e2e DB by patching ``Settings.database_url``
(``backup.use_cli_database``); the original is restored afterwards so later integration tests in the same
pytest run still use their own databases.

Accounts with temporary passwords are handled by :func:`sign_in`, which completes the forced password change
when it appears and records the new password in :class:`Accounts`, so tests are order-independent.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

ROOT = Path(__file__).resolve().parents[2]
TEST_URL = os.getenv("DAFTAR_TEST_DATABASE_URL", "")
E2E_DB = "daftar_t_e2e"
PORT = 8611
BASE_URL = f"http://127.0.0.1:{PORT}"
ARTIFACTS = Path(__file__).resolve().parent / "_artifacts"
EVIDENCE = ROOT / "Docs" / "evidence"

# Synthetic secrets for a throw-away local database only.
ADMIN_USER = "e2e.admin"
ADMIN_NAME = "E2E Admin"
ADMIN_PW = "Ledger-E2E-Adm1n-Secret"
FATAMA_USER = "e2e.ft"
FATAMA_NAME = "Fatama Hassan"
FATAMA_PW = "Ledger-E2E-Balloons-77"
NEW_PW_SUFFIX = "-Changed-E2E-91"

DESKTOP = {"width": 1440, "height": 900}
MOBILE = {"width": 390, "height": 844}


@dataclass
class Accounts:
    """Current password per username (updated when a forced change happens)."""

    passwords: dict[str, str] = field(default_factory=dict)
    temporary: set[str] = field(default_factory=set)

    def new_password_for(self, username: str) -> str:
        return f"Pw-{len(username)}x{NEW_PW_SUFFIX}"


def _urls():
    url = make_url(TEST_URL.replace("postgresql://", "postgresql+psycopg2://", 1)
                   if TEST_URL.startswith("postgresql://") else TEST_URL)
    return url.set(database="postgres"), url.set(database=E2E_DB)


def _prepare_database() -> tuple[dict[str, str], set[str]]:
    """Fresh migrated DB with first admin, demo seed and a Fatama employee. Returns (passwords, temporary)."""
    from app import db
    from app.config import Settings

    server, target = _urls()
    admin = create_engine(server, isolation_level="AUTOCOMMIT")
    with admin.connect() as c:
        c.execute(text(f'DROP DATABASE IF EXISTS "{E2E_DB}" WITH (FORCE)'))
        c.execute(text(f'CREATE DATABASE "{E2E_DB}"'))
    admin.dispose()
    dsn = target.render_as_string(hide_password=False).replace("+psycopg2", "")
    env = {**os.environ, "MIGRATION_DATABASE_URL": dsn}
    env.pop("DAFTAR_TEST_DATABASE_URL", None)
    subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], cwd=ROOT, env=env, check=True,
                   capture_output=True)

    original_url = Settings.__dict__["database_url"]
    saved_env = {k: os.environ.get(k) for k in ("MIGRATION_DATABASE_URL", "APP_ENV")}
    os.environ["MIGRATION_DATABASE_URL"] = dsn
    os.environ["APP_ENV"] = "development"
    try:
        from scripts import bootstrap_admin, seed_demo

        rc = bootstrap_admin.main(["--username", ADMIN_USER, "--full-name", ADMIN_NAME],
                                  prompt=lambda _: ADMIN_PW)
        assert rc == 0, "bootstrap_admin refused"
        result = seed_demo.seed()
        passwords = {ADMIN_USER: ADMIN_PW, **dict(result["logins"])}
        temporary = set(dict(result["logins"]))
        _create_fatama()
        passwords[FATAMA_USER] = FATAMA_PW
    finally:
        Settings.database_url = original_url
        for k, v in saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        db.reset_engine()
    return passwords, temporary


def _create_fatama() -> None:
    """An employee whose full name contains "Fatama" (permanent password, viewer of nothing)."""
    from sqlalchemy import func, insert

    from app import models as m
    from app.auth import hash_password
    from app.tx import write

    def work(tx):
        uid = tx.conn.execute(insert(m.users).values(
            username=FATAMA_USER, full_name=FATAMA_NAME, role="employee", client_scope="named",
            password_hash=hash_password(FATAMA_PW), must_change_password=False,
            password_changed_at=func.now()).returning(m.users.c.id)).scalar_one()
        tx.audit("user.created", "user", uid, after={"username": FATAMA_USER, "role": "employee"},
                 reason="e2e fixture")
        return uid

    write(None, "e2e.fixture_user", work)


def _port_free(port: int) -> bool:
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        return s.connect_ex(("127.0.0.1", port)) != 0


def _wait_ready(proc: subprocess.Popen, timeout: float = 90.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"streamlit exited early (code {proc.returncode}); see {ARTIFACTS / 'streamlit.log'}")
        try:
            with urllib.request.urlopen(f"{BASE_URL}/_stcore/health", timeout=2) as r:
                if r.status == 200:
                    return
        except OSError:
            pass
        time.sleep(0.5)
    raise RuntimeError("streamlit did not become ready in time")


@pytest.fixture(scope="session")
def e2e_app():
    """Prepared database + running Streamlit server. Yields :class:`Accounts`."""
    if not TEST_URL:
        pytest.skip("DAFTAR_TEST_DATABASE_URL not set (real PostgreSQL required)")
    if not _port_free(PORT):
        pytest.fail(f"port {PORT} is busy; stop whatever uses it (the e2e suite never kills foreign processes)")
    passwords, temporary = _prepare_database()
    _, target = _urls()
    env = {**os.environ, "DATABASE_URL": target.render_as_string(hide_password=False).replace("+psycopg2", ""),
           "APP_ENV": "development", "PYTHONIOENCODING": "utf-8"}
    for k in ("DAFTAR_TEST_DATABASE_URL", "MIGRATION_DATABASE_URL"):
        env.pop(k, None)
    ARTIFACTS.mkdir(exist_ok=True)
    log_file = open(ARTIFACTS / "streamlit.log", "wb")
    proc = subprocess.Popen(
        [sys.executable, "-m", "streamlit", "run", "streamlit_app.py", "--server.headless", "true",
         "--server.port", str(PORT), "--server.address", "127.0.0.1", "--browser.gatherUsageStats", "false"],
        cwd=ROOT, env=env, stdout=log_file, stderr=subprocess.STDOUT)
    try:
        _wait_ready(proc)
        yield Accounts(passwords=passwords, temporary=temporary)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)
        log_file.close()


@pytest.fixture()
def accounts(e2e_app) -> Accounts:
    return e2e_app


@pytest.fixture(scope="session")
def browser_context_args(browser_context_args):
    return {**browser_context_args, "viewport": DESKTOP, "locale": "ar-EG"}


# ============================================================================ page helpers
def T(key: str, language: str = "ar", **kw) -> str:
    from app.i18n import t

    return t(key, language, **kw)


def settle(page, timeout: float = 20_000) -> None:
    """Wait until the current Streamlit rerun finished (status widget gone, no stale elements)."""
    page.wait_for_timeout(250)
    page.wait_for_function(
        """() => !document.querySelector('[data-testid="stStatusWidgetRunningIcon"]')
               && !document.querySelector('[data-stale="true"]')""", timeout=timeout)


def open_login(page) -> None:
    page.goto(BASE_URL)
    page.locator('input[autocomplete="username"]').wait_for(timeout=30_000)
    settle(page)


def submit_login(page, username: str, password: str) -> None:
    page.locator('input[autocomplete="username"]').fill(username)
    page.locator('input[autocomplete="current-password"]').fill(password)
    page.locator('[data-testid="stFormSubmitButton"] button').click()


def sign_in(page, accounts: Accounts, username: str, *, goto: bool = True) -> None:
    """Sign in (completing a forced password change if needed) and wait for the app shell."""
    if goto:
        open_login(page)
    submit_login(page, username, accounts.passwords[username])
    shell = page.locator(".st-key-sidebar")
    forced = page.locator('input[autocomplete="new-password"]')
    shell.or_(forced.first).first.wait_for(timeout=30_000)
    if forced.count():
        assert username in accounts.temporary, f"{username} unexpectedly asked to change password"
        change_password(page, accounts, username)
    shell.wait_for(timeout=30_000)
    settle(page)


def change_password(page, accounts: Accounts, username: str) -> None:
    new = accounts.new_password_for(username)
    page.locator('input[autocomplete="current-password"]').fill(accounts.passwords[username])
    boxes = page.locator('input[autocomplete="new-password"]')
    boxes.nth(0).fill(new)
    boxes.nth(1).fill(new)
    page.locator('[data-testid="stFormSubmitButton"] button').click()
    page.locator(".st-key-sidebar").wait_for(timeout=30_000)
    accounts.passwords[username] = new
    accounts.temporary.discard(username)


def sign_out(page) -> None:
    page.locator(".st-key-logout_btn button").click()
    page.locator('input[autocomplete="username"]').wait_for(timeout=30_000)
    settle(page)


def nav(page, key: str) -> None:
    page.locator(f".st-key-nav_{key} button").click()
    settle(page)


def main_text(page) -> str:
    return page.locator(".stApp").inner_text()


def assert_healthy(page) -> None:
    assert page.locator('[data-testid="stException"]').count() == 0, "Streamlit exception rendered"
    body = main_text(page)
    for key in ("err_unexpected", "err_network", "err_config"):
        for language in ("ar", "en"):
            assert T(key, language) not in body, f"app error shown: {key}"


def direction(page) -> str:
    return page.evaluate("getComputedStyle(document.querySelector('.stApp')).direction")


def no_horizontal_overflow(page) -> tuple[int, int]:
    """(widest scroll width among the document and Streamlit's own scroll containers, viewport width).

    Streamlit scrolls inside ``stMain``/``stAppViewContainer``, so the document alone can hide overflow.
    """
    return page.evaluate("""() => {
        const els = [document.scrollingElement,
                     ...document.querySelectorAll('.stApp,[data-testid="stAppViewContainer"],[data-testid="stMain"]')];
        return [Math.max(...els.map(e => e.scrollWidth)), window.innerWidth];
    }""")


def shot(page, name: str) -> Path:
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    path = EVIDENCE / f"{name}.png"
    settle(page)
    # Toasts are transient and would cover content in the evidence images.
    page.add_style_tag(content='[data-testid="stToastContainer"]{display:none !important}')
    page.wait_for_timeout(400)
    # Streamlit scrolls inside its own container, so full_page=True alone only captures one screen:
    # grow the viewport to the content height (same width) for the capture, then restore it.
    size = page.viewport_size
    height = page.evaluate("""() => Math.max(document.scrollingElement.scrollHeight,
        ...[...document.querySelectorAll('[data-testid="stMain"],[data-testid="stAppViewContainer"]')]
            .map(e => e.scrollHeight))""")
    page.set_viewport_size({"width": size["width"], "height": min(max(height, size["height"]), 8000)})
    settle(page)
    page.wait_for_timeout(300)
    page.screenshot(path=str(path), full_page=True)
    page.set_viewport_size(size)
    settle(page)
    return path


@pytest.fixture(scope="session")
def browser_type_launch_args(browser_type_launch_args, playwright):
    """Fall back to the installed Google Chrome when Playwright's bundled Chromium is not downloaded."""
    args = dict(browser_type_launch_args)
    if "channel" not in args and not Path(playwright.chromium.executable_path).exists():
        args["channel"] = "chrome"
    return args
