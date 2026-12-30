"""
Shared pytest fixtures.

Integration tests run against a REAL PostgreSQL server (never SQLite, never Neon production):

    DAFTAR_TEST_DATABASE_URL=postgresql://postgres@127.0.0.1:55432/daftar_test

The harness migrates a template database ``<name>_tmpl`` once per run with Alembic, then before every
test drops and re-creates ``<name>`` from that template (fast, and each test sees a pristine, fully
migrated database with triggers and seeds). Tests marked ``integration`` are skipped when the variable
is not set, so ``pytest tests/unit`` works without a database.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

TEST_URL = os.getenv("DAFTAR_TEST_DATABASE_URL", "")


def pytest_configure(config):
    config.addinivalue_line("markers", "integration: needs DAFTAR_TEST_DATABASE_URL (real PostgreSQL)")
    config.addinivalue_line("markers", "e2e: browser tests (Playwright) against a running app")


def pytest_collection_modifyitems(config, items):
    if TEST_URL:
        return
    skip = pytest.mark.skip(reason="DAFTAR_TEST_DATABASE_URL not set (real PostgreSQL required)")
    for item in items:
        if "integration" in item.keywords or "e2e" in item.keywords:
            item.add_marker(skip)


def _admin_engine():
    url = make_url(TEST_URL.replace("postgresql://", "postgresql+psycopg2://", 1)
                   if TEST_URL.startswith("postgresql://") else TEST_URL)
    return url, create_engine(url.set(database="postgres"), isolation_level="AUTOCOMMIT")


@pytest.fixture(scope="session")
def _template_db():
    """Create and migrate ``<db>_tmpl`` once per test session."""
    url, admin = _admin_engine()
    name, tmpl = url.database, f"{url.database}_tmpl"
    with admin.connect() as c:
        c.execute(text(f'DROP DATABASE IF EXISTS "{tmpl}" WITH (FORCE)'))
        c.execute(text(f'CREATE DATABASE "{tmpl}"'))
    env = {**os.environ, "MIGRATION_DATABASE_URL": url.set(database=tmpl).render_as_string(hide_password=False)}
    env.pop("DAFTAR_TEST_DATABASE_URL", None)
    subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], cwd=ROOT, env=env, check=True,
                   capture_output=True)
    yield admin, name, tmpl
    admin.dispose()


@pytest.fixture()
def pg(_template_db):
    """A pristine migrated database for this test; yields the SQLAlchemy engine used by the app."""
    from app import db

    admin, name, tmpl = _template_db
    db.reset_engine()
    with admin.connect() as c:
        c.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        c.execute(text(f'CREATE DATABASE "{name}" TEMPLATE "{tmpl}"'))
    yield db.engine()
    db.reset_engine()


# ----------------------------------------------------------------------------- domain helpers
@pytest.fixture()
def company_id(pg):
    from app import models as m

    with pg.connect() as c:
        return c.execute(text("SELECT id FROM clients WHERE kind = 'company'")).scalar_one()


def make_user(engine, username: str, role: str = "admin", *, client_id=None, client_scope="all",
              full_name: str | None = None) -> int:
    """Insert a user row directly (fixtures only — the app provisions users via app.accounts)."""
    with engine.begin() as c:
        return c.execute(text(
            "INSERT INTO users (username, full_name, role, password_hash, client_id, client_scope, "
            "must_change_password) VALUES (:u, :n, :r, 'x', :c, :s, false) RETURNING id"),
            {"u": username, "n": full_name or username, "r": role, "c": client_id, "s": client_scope}).scalar_one()


@pytest.fixture()
def admin(pg, company_id):
    """An admin :class:`app.permissions.Principal` backed by a real users row."""
    from app.permissions import Principal

    uid = make_user(pg, "admin1", "admin")
    return Principal(id=uid, username="admin1", full_name="Admin One", role="admin", company_client_id=company_id)
