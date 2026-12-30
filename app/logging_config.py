"""
Structured, redacted logging.

Every record is emitted as one line of ``key=value`` pairs::

    ts=2026-12-30T18:00:00.123Z level=INFO logger=daftar.ledger cid=4f1c0a9b2e11 event=receipt.posted result=ok actor=u12

Rules (contract §7.4):
* Log events, severity, result, correlation id and opaque ids (``u12``, ``c7``) — never names, phones,
  passwords, hashes, tokens, DSNs, SQL parameter values or workbook rows.
* A redaction filter masks DSNs, ``password=…``-style pairs and long token-like strings as a safety net
  for anything that slips through (e.g. exception messages from drivers).
* Tracebacks are reduced to the exception type + first line (driver messages may embed SQL values).
* Financial correction reasons belong in the access-controlled audit trail, not in logs.
"""

from __future__ import annotations

import contextvars
import logging
import re
import sys
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler

from app.config import LOGS_DIR, Settings

_ROOT = "daftar"
_configured = False

# Correlation id of the current Streamlit rerun / CLI command (shown to users in generic errors).
_correlation: contextvars.ContextVar[str] = contextvars.ContextVar("correlation_id", default="-")


def new_correlation_id() -> str:
    cid = uuid.uuid4().hex[:12]
    _correlation.set(cid)
    return cid


def set_correlation_id(cid: str) -> None:
    _correlation.set(cid)


def correlation_id() -> str:
    return _correlation.get()


_REDACTIONS = [
    (re.compile(r"postgres(?:ql)?(?:\+\w+)?://[^\s'\"]+", re.I), "postgresql://***"),
    (re.compile(r"(?i)(password|passwd|pwd|secret|token|api[_-]?key|authorization)(\s*[=:]\s*)([^\s,;&'\"]+)"),
     r"\1\2***"),
    (re.compile(r"\$argon2(?:id|i|d)?\$[^\s'\"]+"), "$argon2$***"),
    (re.compile(r"\b[A-Za-z0-9_\-]{40,}\b"), "***"),  # long opaque tokens / hashes
]


def redact(text: str) -> str:
    for pattern, repl in _REDACTIONS:
        text = pattern.sub(repl, text)
    return text


class _KeyValueFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        ts = datetime.fromtimestamp(record.created, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
        parts = [f"ts={ts}", f"level={record.levelname}", f"logger={record.name}", f"cid={correlation_id()}"]
        msg = record.getMessage()
        if msg:
            parts.append(f'msg="{msg}"')
        for key, value in (getattr(record, "fields", None) or {}).items():
            text = str(value)
            parts.append(f'{key}="{text}"' if (" " in text or not text) else f"{key}={text}")
        if record.exc_info:
            etype, evalue = record.exc_info[0], record.exc_info[1]
            first = str(evalue).splitlines()[0] if evalue is not None and str(evalue) else ""
            parts.append(f'exc="{etype.__name__ if etype else "?"}: {first[:300]}"')
        return redact(" ".join(parts))

    def formatException(self, ei) -> str:  # noqa: N802 - never render full tracebacks
        return ""


def _configure() -> None:
    global _configured
    if _configured:
        return
    root = logging.getLogger(_ROOT)
    root.setLevel(getattr(logging, Settings.log_level(), logging.INFO))
    root.propagate = False
    if not root.handlers:
        fmt = _KeyValueFormatter()
        console = logging.StreamHandler(sys.stderr)
        console.setFormatter(fmt)
        root.addHandler(console)
        try:
            LOGS_DIR.mkdir(parents=True, exist_ok=True)
            fh = RotatingFileHandler(LOGS_DIR / "app.log", maxBytes=5 * 1024 * 1024, backupCount=5, encoding="utf-8")
            fh.setFormatter(fmt)
            root.addHandler(fh)
        except OSError:
            root.warning("file logging unavailable; console only")
    for noisy in ("sqlalchemy", "alembic", "urllib3", "watchdog"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    _configured = True


class EventLogger:
    """Wrapper so call sites read like ``log.info("receipt.posted", actor=actor_ref(uid), entity="r12")``."""

    def __init__(self, name: str):
        _configure()
        self._log = logging.getLogger(f"{_ROOT}.{name}")

    def event(self, event: str, *, level: int = logging.INFO, result: str = "ok", exc_info=None, **fields) -> None:
        self._log.log(level, "", exc_info=exc_info, extra={"fields": {"event": event, "result": result, **fields}})

    def info(self, event: str, **fields) -> None:
        self.event(event, **fields)

    def warning(self, event: str, exc_info=None, **fields) -> None:
        self.event(event, level=logging.WARNING, result=fields.pop("result", "warn"), exc_info=exc_info, **fields)

    def error(self, event: str, exc_info=None, **fields) -> None:
        self.event(event, level=logging.ERROR, result=fields.pop("result", "error"), exc_info=exc_info, **fields)

    def debug(self, event: str, **fields) -> None:
        self.event(event, level=logging.DEBUG, **fields)


def get_logger(name: str) -> EventLogger:
    return EventLogger(name)


def actor_ref(user_id: int | None) -> str:
    """Opaque actor reference for logs (never a username or a person's name)."""
    return f"u{user_id}" if user_id else "anon"


@contextmanager
def timed(log: EventLogger, event: str, warn_ms: float = 800, **fields):
    """Log the duration of a block; slow blocks become warnings so performance regressions show up."""
    start = time.perf_counter()
    try:
        yield
    finally:
        ms = round((time.perf_counter() - start) * 1000, 1)
        if ms > warn_ms:
            log.warning(event, ms=ms, result="slow", **fields)
        else:
            log.debug(event, ms=ms, **fields)
