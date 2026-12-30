"""
The single write path: every mutation in the app runs through :func:`write`.

What one call guarantees (all inside ONE database transaction)
---------------------------------------------------------------
1. **Idempotency** — when an ``idempotency_key`` is given, a replay (double-click, or a retry after an
   ambiguous COMMIT) returns the stored result instead of posting twice.
2. **Business work** — the callback receives a :class:`Tx` (connection + actor) and performs its SQL.
3. **Append-only, hash-chained audit** — every change records who/what/when/before/after/reason in
   ``audit_events``. Each event's ``hash = sha256(prev_hash + canonical_json(event))``; the chain tip is kept
   in ``data_version`` whose row lock also serializes writers, so the chain is gap-free and tamper-evident.
   (:func:`app.audit.verify_chain` recomputes it.)
4. **Review queue** — changes made by non-admin accounts are flagged ``needs_review`` so the admin can
   see who did what. Reviewing never blocks or undoes the change.
5. **Cache invalidation** — ``data_version.version`` is bumped so every session refreshes its view.

Secrets (passwords, hashes, tokens) are stripped from audit payloads and never stored as idempotent results.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any, Callable, Protocol, TypeVar

from sqlalchemy import insert, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import Connection
from sqlalchemy.exc import IntegrityError

from app import db
from app import models as m
from app.config import utc_now
from app.errors import Conflict, DomainError
from app.logging_config import actor_ref, correlation_id, get_logger

log = get_logger("tx")
T = TypeVar("T")

SECRET_KEYS = frozenset({"password", "password_hash", "temp_password", "token", "token_hash", "new_password"})
GENESIS_HASH = "0" * 64


class Actor(Protocol):
    id: int
    role: str


def _json_default(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (set, frozenset, tuple)):
        return sorted(value) if isinstance(value, (set, frozenset)) else list(value)
    return str(value)


def scrub(payload: Any) -> Any:
    """JSON-normalize a before/after payload and drop secret keys (recursively)."""
    if payload is None:
        return None
    if isinstance(payload, dict):
        return {str(k): scrub(v) for k, v in payload.items() if str(k) not in SECRET_KEYS}
    if isinstance(payload, (list, tuple)):
        return [scrub(v) for v in payload]
    return json.loads(json.dumps(payload, default=_json_default, ensure_ascii=False))


def canonical(event: dict) -> str:
    return json.dumps(event, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=_json_default)


def event_hash(prev_hash: str, event: dict) -> str:
    """Hash of one audit event given the previous hash (used for writing and verification)."""
    return hashlib.sha256((prev_hash + canonical(event)).encode("utf-8")).hexdigest()


def hashable_event(row: dict) -> dict:
    """The exact fields covered by the hash (shared by writer and verifier)."""
    occurred = row["occurred_at"]
    return {
        "seq": int(row["seq"]),
        "occurred_at": occurred.astimezone(timezone.utc).isoformat() if isinstance(occurred, datetime) else occurred,
        "actor_id": row["actor_id"], "actor_role": row["actor_role"], "action": row["action"],
        "entity_type": row["entity_type"], "entity_id": row["entity_id"], "client_id": row["client_id"],
        "reason": row["reason"] or "", "before": row["before"], "after": row["after"],
        "needs_review": bool(row["needs_review"]),
    }


@dataclass
class PendingEvent:
    action: str
    entity_type: str
    entity_id: str | None
    client_id: int | None
    before: Any
    after: Any
    reason: str


@dataclass
class Tx:
    """Handle passed to write callbacks: the open connection, the actor and the audit recorder."""

    conn: Connection
    actor: Actor | None
    events: list[PendingEvent] = field(default_factory=list)

    @property
    def actor_id(self) -> int | None:
        return self.actor.id if self.actor else None

    def audit(self, action: str, entity_type: str, entity_id: Any = None, *, client_id: int | None = None,
              before: Any = None, after: Any = None, reason: str = "") -> None:
        """Queue an audit event; it is written (hash-chained) just before COMMIT."""
        self.events.append(PendingEvent(action, entity_type, None if entity_id is None else str(entity_id),
                                        client_id, scrub(before), scrub(after), (reason or "")[:2000]))

    def execute(self, stmt):
        return self.conn.execute(stmt)


def _append_events(conn: Connection, actor: Actor | None, events: list[PendingEvent]) -> None:
    """Write queued events to the hash chain. Locks the single ``data_version`` row (serializes writers)."""
    head = conn.execute(
        update(m.data_version).where(m.data_version.c.id == 1)
        .values(version=m.data_version.c.version + 1)
        .returning(m.data_version.c.audit_seq, m.data_version.c.audit_head_hash)).one()
    seq, prev = int(head.audit_seq), head.audit_head_hash
    role = actor.role if actor else "system"
    needs_review = role in ("employee", "client")
    cid = correlation_id()
    for ev in events:
        seq += 1
        row = {"seq": seq, "occurred_at": utc_now(), "actor_id": actor.id if actor else None, "actor_role": role,
               "action": ev.action, "entity_type": ev.entity_type, "entity_id": ev.entity_id,
               "client_id": ev.client_id, "reason": ev.reason, "before": ev.before, "after": ev.after,
               "needs_review": needs_review}
        digest = event_hash(prev, hashable_event(row))
        conn.execute(insert(m.audit_events).values(**row, correlation_id=cid if cid != "-" else "",
                                                   prev_hash=prev, hash=digest))
        prev = digest
    conn.execute(update(m.data_version).where(m.data_version.c.id == 1).values(audit_seq=seq, audit_head_hash=prev))


class _Replay(Exception):
    def __init__(self, result: Any):
        self.result = result


def write(actor: Actor | None, label: str, work: Callable[[Tx], T], *, idempotency_key: str | None = None,
          secret_result: bool = False) -> T:
    """
    Run ``work`` in one retried transaction with audit, review flag, version bump and idempotency.

    * ``label`` — short operation name for logs (e.g. ``"receipt.post"``).
    * ``idempotency_key`` — opaque per-submission key from the form; replays return the first result.
    * ``secret_result`` — the result contains a one-time secret (temp password): it is never stored, and a
      replay raises :class:`Conflict` ("already submitted") instead of revealing anything.
    Every ``work`` must record at least one audit event.
    """
    key = (idempotency_key or "").strip()[:64] or None

    def body(conn: Connection) -> T:
        if key:
            got = conn.execute(pg_insert(m.idempotency_keys)
                               .values(key=key, user_id=actor.id if actor else None, action=label)
                               .on_conflict_do_nothing().returning(m.idempotency_keys.c.key)).first()
            if got is None:
                prev = conn.execute(select(m.idempotency_keys.c.user_id, m.idempotency_keys.c.action,
                                           m.idempotency_keys.c.result)
                                    .where(m.idempotency_keys.c.key == key)).one()
                if prev.user_id != (actor.id if actor else None) or prev.action != label or secret_result:
                    raise Conflict("err_duplicate_submit")
                raise _Replay(prev.result)
        tx = Tx(conn, actor)
        result = work(tx)
        if not tx.events:
            raise RuntimeError(f"write '{label}' recorded no audit event")
        _append_events(conn, actor, tx.events)
        if key and not secret_result:
            conn.execute(update(m.idempotency_keys).where(m.idempotency_keys.c.key == key)
                         .values(result=scrub(result)))
        return result

    try:
        out = db.run_with_retry(body, write=True, idempotent=key is not None, label=label)
    except _Replay as replay:
        log.info("write.replayed", op=label, actor=actor_ref(actor.id if actor else None))
        return replay.result  # type: ignore[return-value]
    except IntegrityError as exc:
        # Constraint violations reach here only if validation missed a race (e.g. duplicate file number).
        log.warning("write.integrity", op=label, actor=actor_ref(actor.id if actor else None),
                    constraint=getattr(getattr(exc.orig, "diag", None), "constraint_name", None) or "?")
        raise
    except DomainError as exc:
        log.info("write.rejected", op=label, actor=actor_ref(actor.id if actor else None), code=exc.code,
                 result="rejected")
        raise
    log.info("write.ok", op=label, actor=actor_ref(actor.id if actor else None))
    return out


def constraint_name(exc: IntegrityError) -> str:
    """Name of the violated constraint (for mapping to a friendly error code)."""
    return getattr(getattr(exc.orig, "diag", None), "constraint_name", None) or ""


def lock_row(conn: Connection, table, row_id) -> dict | None:
    """``SELECT … FOR UPDATE`` one row (used before reversals / allocations to serialize concurrent edits)."""
    r = conn.execute(select(table).where(table.c.id == row_id).with_for_update()).first()
    return dict(r._mapping) if r else None
