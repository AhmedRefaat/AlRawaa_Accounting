"""
Runtime configuration.

Resolution order for every setting:
    1. Streamlit secrets (``.streamlit/secrets.toml`` locally, the Secrets panel on Community Cloud)
    2. Environment variables (optionally loaded from a local, git-ignored ``.env``)
    3. Safe defaults (only for non-secret values)

There is deliberately NO default database: the app refuses to start without ``DATABASE_URL`` so a
misconfigured deployment can never silently write business data to an ephemeral local file.
"""

from __future__ import annotations

import os
from datetime import date, datetime, timezone
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo

try:  # python-dotenv only helps local development; never required in the cloud.
    from dotenv import load_dotenv

    load_dotenv()
except Exception:  # pragma: no cover
    pass

BASE_DIR = Path(__file__).resolve().parent.parent
LOGS_DIR = BASE_DIR / "logs"
CAIRO = ZoneInfo("Africa/Cairo")


class ConfigError(RuntimeError):
    """Raised when a required setting is missing or invalid (message never contains the value)."""


def _secret(name: str, default: str | None = None) -> str | None:
    """Read ``name`` from Streamlit secrets first, then the environment."""
    try:
        import streamlit as st

        if name in st.secrets:  # raises when no secrets file exists -> treated as "not set"
            return str(st.secrets[name])
    except Exception:
        pass
    return os.getenv(name, default)


def _int(name: str, default: int, lo: int, hi: int) -> int:
    raw = _secret(name, str(default))
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        raise ConfigError(f"{name} must be an integer")
    if not lo <= value <= hi:
        raise ConfigError(f"{name} must be between {lo} and {hi}")
    return value


def normalize_dsn(url: str) -> str:
    """Pin the psycopg2 driver for SQLAlchemy (Neon hands out ``postgres://`` / ``postgresql://`` URLs)."""
    url = url.strip()
    if url.startswith("postgres://"):
        url = "postgresql+psycopg2://" + url[len("postgres://"):]
    elif url.startswith("postgresql://"):
        url = "postgresql+psycopg2://" + url[len("postgresql://"):]
    if not url.startswith("postgresql+psycopg2://"):
        raise ConfigError("DATABASE_URL must be a PostgreSQL connection string")
    return url


class Settings:
    """Typed accessors. Values are cached per process; restart the app after changing secrets."""

    @staticmethod
    @lru_cache(maxsize=1)
    def database_url() -> str:
        """Pooled Neon DSN for the running app (tests override with ``DAFTAR_TEST_DATABASE_URL``)."""
        url = os.getenv("DAFTAR_TEST_DATABASE_URL") or _secret("DATABASE_URL")
        if not url:
            raise ConfigError("DATABASE_URL is not configured (see .streamlit/secrets.toml.example)")
        return normalize_dsn(url)

    @staticmethod
    def app_env() -> str:
        """``development`` | ``staging`` | ``production`` — guards demo seeding and other risky tools."""
        env = (_secret("APP_ENV", "production") or "production").strip().lower()
        return env if env in ("development", "staging", "production") else "production"

    @staticmethod
    def company_file_number() -> int:
        return _int("COMPANY_FILE_NUMBER", 1000, 1, 999_999)

    @staticmethod
    def log_level() -> str:
        return (_secret("LOG_LEVEL", "INFO") or "INFO").upper()

    # ---- authentication policy (contract §5; configurable starting points)
    @staticmethod
    def session_idle_minutes() -> int:
        return _int("SESSION_IDLE_MINUTES", 10, 5, 24 * 60)

    @staticmethod
    def session_absolute_hours() -> int:
        return _int("SESSION_ABSOLUTE_HOURS", 8, 1, 72)

    @staticmethod
    def temp_password_hours() -> int:
        return _int("TEMP_PASSWORD_HOURS", 24, 1, 24 * 14)

    @staticmethod
    def login_max_failures() -> int:
        """Failed attempts per account inside the window before the account is throttled."""
        return _int("LOGIN_MAX_FAILURES", 5, 3, 50)

    @staticmethod
    def login_window_minutes() -> int:
        return _int("LOGIN_WINDOW_MINUTES", 15, 1, 24 * 60)

    @staticmethod
    def login_global_max_failures() -> int:
        """Failures across ALL accounts per window before every login is briefly throttled."""
        return _int("LOGIN_GLOBAL_MAX_FAILURES", 100, 10, 100_000)

    @staticmethod
    def min_password_length() -> int:
        return _int("MIN_PASSWORD_LENGTH", 10, 8, 128)


def utc_now() -> datetime:
    """Timezone-aware UTC now — the only clock used for stored timestamps."""
    return datetime.now(timezone.utc)


def cairo_now() -> datetime:
    """Current time in Africa/Cairo (display only; storage is always UTC)."""
    return utc_now().astimezone(CAIRO)


def cairo_today() -> date:
    """Business 'today' for Egypt — the default business date on forms and as-of filters."""
    return cairo_now().date()
