"""
Audit trail: per-client change history, admin review queue and hash-chain verification.

* Events are written only by :func:`app.tx.write` (business changes) or :func:`record` (security / ops events
  such as logins, exports and backups). ``audit_events`` and ``audit_reviews`` are append-only in the
  database (UPDATE/DELETE/TRUNCATE triggers), so history cannot be removed through the application.
* Every event is chained: ``hash = sha256(prev_hash + canonical(event))``. :func:`verify_chain` recomputes
  the chain and reports the first broken link — this exposes even tampering by a database owner who
  dropped the triggers.
* Changes by employee / client accounts carry ``needs_review``. The admin's *review* only records that the
  change was seen (``audit_reviews``); it never approves, blocks or undoes the change.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sqlalchemy import and_, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app import db
from app import models as m
from app.errors import Forbidden, require
from app.logging_config import get_logger
from app.tx import GENESIS_HASH, event_hash, hashable_event, write

log = get_logger("audit")

EVENT_COLUMNS = (m.audit_events.c.id, m.audit_events.c.seq, m.audit_events.c.occurred_at,
                 m.audit_events.c.actor_id, m.audit_events.c.actor_role, m.audit_events.c.action,
                 m.audit_events.c.entity_type, m.audit_events.c.entity_id, m.audit_events.c.client_id,
                 m.audit_events.c.reason, m.audit_events.c.before, m.audit_events.c.after,
                 m.audit_events.c.needs_review)


def record(actor, action: str, entity_type: str, entity_id: Any = None, *, client_id: int | None = None,
           after: Any = None, reason: str = "") -> None:
    """Append a stand-alone audit event (login, export, backup, permission preview …)."""

    def work(tx):
        tx.audit(action, entity_type, entity_id, client_id=client_id, after=after, reason=reason)

    write(actor, f"audit.{action}", work)


def _require_admin(principal) -> None:
    if getattr(principal, "role", None) != "admin":
        raise Forbidden("err_admin_only")


def _query(*, client_id: int | None = None, actor_id: int | None = None, action_prefix: str | None = None,
           only_unreviewed: bool = False, date_from=None, date_to=None, limit: int = 200, before_seq: int | None = None):
    """Build the event list query (newest first, keyset-paginated by ``seq``)."""
    ev, rv, u = m.audit_events, m.audit_reviews, m.users
    stmt = (select(*EVENT_COLUMNS, u.c.username.label("actor_username"), u.c.full_name.label("actor_name"),
                   rv.c.reviewed_by, rv.c.reviewed_at, rv.c.note.label("review_note"),
                   m.clients.c.name.label("client_name"), m.clients.c.file_number)
            .select_from(ev.outerjoin(u, u.c.id == ev.c.actor_id).outerjoin(rv, rv.c.event_id == ev.c.id)
                         .outerjoin(m.clients, m.clients.c.id == ev.c.client_id))
            .order_by(ev.c.seq.desc()).limit(max(1, min(limit, 1000))))
    if client_id is not None:
        stmt = stmt.where(ev.c.client_id == client_id)
    if actor_id is not None:
        stmt = stmt.where(ev.c.actor_id == actor_id)
    if action_prefix:
        stmt = stmt.where(ev.c.action.startswith(action_prefix, autoescape=True))
    if only_unreviewed:
        stmt = stmt.where(and_(ev.c.needs_review.is_(True), rv.c.event_id.is_(None)))
    if date_from is not None:
        stmt = stmt.where(ev.c.occurred_at >= date_from)
    if date_to is not None:
        stmt = stmt.where(ev.c.occurred_at < date_to)
    if before_seq is not None:
        stmt = stmt.where(ev.c.seq < before_seq)
    return stmt


def client_history(principal, client_id: int, limit: int = 200, before_seq: int | None = None) -> list[dict]:
    """Every change ever made to one client's account (admin only — events contain staff-only data)."""
    _require_admin(principal)
    return db.read(lambda c: db.rows(c, _query(client_id=client_id, limit=limit, before_seq=before_seq)),
                   label="audit.client_history")


def events(principal, **filters) -> list[dict]:
    """Filtered event log for the admin audit screen."""
    _require_admin(principal)
    return db.read(lambda c: db.rows(c, _query(**filters)), label="audit.events")


def review_queue(principal, limit: int = 200, actor_id: int | None = None, client_id: int | None = None) -> list[dict]:
    """Unreviewed changes made by employee/client accounts (oldest-first is not needed: newest first)."""
    _require_admin(principal)
    return db.read(lambda c: db.rows(c, _query(only_unreviewed=True, limit=limit, actor_id=actor_id,
                                               client_id=client_id)), label="audit.review_queue")


def pending_review_count(principal) -> int:
    if getattr(principal, "role", None) != "admin":
        return 0
    ev, rv = m.audit_events, m.audit_reviews
    stmt = (select(func.count()).select_from(ev.outerjoin(rv, rv.c.event_id == ev.c.id))
            .where(ev.c.needs_review.is_(True), rv.c.event_id.is_(None)))
    return int(db.read(lambda c: c.execute(stmt).scalar_one(), label="audit.pending_count"))


def mark_reviewed(admin, event_ids: list[int], note: str = "") -> int:
    """Admin acknowledges that they have seen the given changes. Itself audited; never alters the events."""
    _require_admin(admin)
    ids = sorted({int(i) for i in event_ids})
    require(bool(ids), "err_nothing_selected")
    note = (note or "").strip()[:300]

    def work(tx):
        valid = [r.id for r in tx.conn.execute(select(m.audit_events.c.id).where(
            m.audit_events.c.id.in_(ids), m.audit_events.c.needs_review.is_(True)))]
        done = 0
        for eid in valid:
            got = tx.conn.execute(pg_insert(m.audit_reviews).values(event_id=eid, reviewed_by=admin.id, note=note)
                                  .on_conflict_do_nothing().returning(m.audit_reviews.c.event_id)).first()
            done += 1 if got else 0
        tx.audit("audit.reviewed", "audit_event", None, after={"event_ids": valid, "count": done}, reason=note)
        return done

    count = write(admin, "audit.review", work)
    log.info("audit.reviewed", count=count)
    return count


@dataclass
class ChainReport:
    ok: bool
    checked: int
    head_matches: bool
    first_bad_seq: int | None = None
    problem: str = ""


def verify_chain(batch: int = 2000) -> ChainReport:
    """Recompute the hash chain from genesis and compare with stored hashes and the recorded head."""
    ev = m.audit_events

    def work(conn) -> ChainReport:
        prev, expected_seq, checked = GENESIS_HASH, 1, 0
        last = 0
        while True:
            chunk = db.rows(conn, select(ev).where(ev.c.seq > last).order_by(ev.c.seq).limit(batch))
            if not chunk:
                break
            for row in chunk:
                if row["seq"] != expected_seq:
                    return ChainReport(False, checked, False, expected_seq, "gap")
                if row["prev_hash"] != prev:
                    return ChainReport(False, checked, False, row["seq"], "prev_hash")
                digest = event_hash(prev, hashable_event(row))
                if digest != row["hash"]:
                    return ChainReport(False, checked, False, row["seq"], "hash")
                prev, expected_seq, checked = digest, expected_seq + 1, checked + 1
            last = chunk[-1]["seq"]
        head = conn.execute(select(m.data_version.c.audit_seq, m.data_version.c.audit_head_hash)
                            .where(m.data_version.c.id == 1)).one()
        head_ok = head.audit_head_hash == prev and int(head.audit_seq) == checked
        return ChainReport(head_ok, checked, head_ok, None if head_ok else checked + 1,
                           "" if head_ok else "head")

    report = db.read(work, label="audit.verify")
    log.info("audit.verified", ok=report.ok, checked=report.checked, problem=report.problem or "-")
    return report
