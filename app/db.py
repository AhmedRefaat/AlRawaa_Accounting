"""
Engine creation and resilient execution against Neon PostgreSQL.

* SQLAlchemy Core only (no ORM): fewer objects per Streamlit rerun and explicit SQL.
* One process-wide engine (the pool) — the only thing cached globally (contract §5).
* :func:`run_with_retry` retries *transient* network failures with exponential backoff. Writes are
  one small transaction each; a failure during COMMIT is ambiguous, so a write is only re-run when it
  carries an idempotency key (the replay then finds the stored result instead of posting twice).
"""

from __future__ import annotations

import threading
import time
from typing import Callable, TypeVar

from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import DBAPIError, DisconnectionError, InterfaceError, OperationalError

from app import models as m
from app.config import Settings
from app.logging_config import get_logger, timed

log = get_logger("db")
T = TypeVar("T")

_engine: Engine | None = None
_engine_url: str | None = None
_lock = threading.Lock()

TRANSIENT_ERRORS = (OperationalError, DisconnectionError, InterfaceError)


SERVER_TIMEOUTS = "-c statement_timeout=20000 -c idle_in_transaction_session_timeout=30000"


def is_pooled_url(url: str) -> bool:
    """Neon's pooled (PgBouncer) endpoint has ``-pooler`` in the host name."""
    host = url.split("@", 1)[-1].split("/", 1)[0]
    return "-pooler" in host


def connect_args_for(url: str) -> dict:
    """psycopg2 connection arguments for ``url``."""
    is_local = any(h in url for h in ("@localhost", "@127.0.0.1", "@[::1]"))
    args: dict = {
        "connect_timeout": 15,
        "application_name": "daftar",
        "keepalives": 1, "keepalives_idle": 30, "keepalives_interval": 10, "keepalives_count": 5,
    }
    # Server-side guard rails as startup options - but Neon's pooler (PgBouncer) rejects startup options
    # ("unsupported startup parameter in options"); there the same limits come from the database defaults
    # set by migration 0007 (ALTER DATABASE ... SET statement_timeout / idle_in_transaction_session_timeout).
    if not is_pooled_url(url):
        args["options"] = SERVER_TIMEOUTS
    if not is_local:
        args["sslmode"] = "require"
    return args


def create_db_engine(url: str) -> Engine:
    """Engine tuned for Neon's pooled endpoint: TLS, keepalives, pre-ping, bounded pool and timeouts."""
    is_local = any(h in url for h in ("@localhost", "@127.0.0.1", "@[::1]"))
    connect_args = connect_args_for(url)
    eng = create_engine(
        url,
        hide_parameters=True,      # bound values (hashes, names, amounts) never appear in errors/logs
        pool_size=5, max_overflow=5, pool_timeout=20,
        pool_pre_ping=True,        # Neon closes idle connections; detect before use
        pool_recycle=280,
        connect_args=connect_args,
    )
    log.info("db.engine_created", host_kind="local" if is_local else "remote")
    return eng


def engine() -> Engine:
    """Process-wide engine (created lazily; re-created if the configured URL changes, e.g. in tests)."""
    global _engine, _engine_url
    url = Settings.database_url()
    if _engine is None or _engine_url != url:
        with _lock:
            if _engine is None or _engine_url != url:
                if _engine is not None:
                    _engine.dispose()
                _engine = create_db_engine(url)
                _engine_url = url
    return _engine


def reset_engine() -> None:
    """Dispose the pool (tests switch databases; CLI tools exit cleanly)."""
    global _engine, _engine_url
    with _lock:
        if _engine is not None:
            _engine.dispose()
        _engine, _engine_url = None, None


class AmbiguousCommitError(RuntimeError):
    """The connection dropped during COMMIT: the write may or may not have been applied."""


def run_with_retry(work: Callable[[Connection], T], *, write: bool = False, idempotent: bool = False,
                   attempts: int = 4, label: str = "db", eng: Engine | None = None) -> T:
    """
    Execute ``work(conn)`` (inside one transaction when ``write``), retrying transient failures
    with exponential backoff (0.4s, 0.8s, 1.6s).

    ``idempotent=True`` declares that re-running ``work`` after an ambiguous COMMIT is safe (it checks
    an idempotency key first). Without it, a COMMIT failure raises :class:`AmbiguousCommitError`.
    """
    eng = eng or engine()
    delay = 0.4
    for attempt in range(1, attempts + 1):
        committing = False
        try:
            with eng.connect() as conn:
                if not write:
                    return work(conn)
                trans = conn.begin()
                try:
                    result = work(conn)
                except BaseException:
                    trans.rollback()
                    raise
                committing = True
                trans.commit()
                return result
        except TRANSIENT_ERRORS as exc:
            if committing and not idempotent:
                log.error("db.commit_ambiguous", label=label, result="unknown", exc_info=(type(exc), exc, None))
                raise AmbiguousCommitError(label) from exc
            if attempt == attempts:
                log.error("db.gave_up", label=label, attempts=attempts, exc_info=(type(exc), exc, None))
                raise
            log.warning("db.retry", label=label, attempt=attempt, delay_s=delay, exc_info=(type(exc), exc, None))
            time.sleep(delay)
            delay *= 2
        except DBAPIError as exc:
            # Constraint violations etc. are not transient; callers translate them into DomainErrors.
            log.debug("db.error", label=label, error=type(exc.orig).__name__ if exc.orig else type(exc).__name__)
            raise
    raise RuntimeError("unreachable")


def read(work: Callable[[Connection], T], label: str = "read") -> T:
    """Shorthand for a retried read."""
    return run_with_retry(work, label=label)


def current_version() -> int:
    """Global data version (1 indexed lookup) — sessions use it to decide whether their cache is stale."""
    return read(lambda c: c.execute(select(m.data_version.c.version).where(m.data_version.c.id == 1)).scalar_one(),
                label="version")


def ping() -> bool:
    try:
        with timed(log, "db.ping", warn_ms=2000):
            read(lambda c: c.execute(text("select 1")).scalar_one(), label="ping")
        return True
    except Exception:  # noqa: BLE001
        return False


def rows(conn: Connection, stmt) -> list[dict]:
    """Execute and return plain dicts (safe to cache per session, easy to project)."""
    return [dict(r._mapping) for r in conn.execute(stmt)]
