"""
Company expenses (مصروفات الشركة) — admin-only extras on top of the company account ledger.

Why this module looks the way it does
-------------------------------------
* The money itself still goes through :func:`app.ledger.post_overhead` / :func:`app.ledger.void_expense` on the
  reserved company account (file 1000, service type ``company``). Those paths are already admin only because
  the ``overhead`` module cannot be granted to employees (:data:`app.permissions.ADMIN_ONLY_MODULES`).
* **Categories.** The owner's list (rent, fuel, transportation, supplies, salaries, electricity, internet,
  maintenance, others) is seeded by migration 0004; :func:`create_category` lets the admin add more. A category is
  never deleted (posted expenses reference it), so names must be unique among the company categories.
* **Comment thread per expense.** The note typed when posting is the first entry; later admin comments are added
  with :func:`add_expense_comment`. The ``expense_comments`` table is append-only in the database (trigger), and
  every add is also written to the hash-chained audit log, so the history can never be rewritten.
* Same patterns as the rest of the domain: authorize first, one write path (:func:`app.tx.write`) with an audit
  event per change, structured logs without free text (no comment bodies in logs).
"""

from __future__ import annotations

import secrets
from typing import Any, Iterable

from sqlalchemy import func, insert, select
from sqlalchemy.engine import Connection

from app import db
from app import models as m
from app.errors import NotFound, allow, require
from app.logging_config import actor_ref, get_logger
from app.permissions import Principal
from app.tx import Tx, write

log = get_logger("company")

CAT, E, EC, U = m.expense_categories, m.expenses, m.expense_comments, m.users
COMPANY = "company"
CATEGORY_NAME_MAX = 120
COMMENT_MAX = 4000


# =====================================================================================  helpers
def _text(value: Any, limit: int, code: str) -> str:
    """Trimmed user text (inner spacing / mixed scripts kept as typed), 1..limit chars, else DomainError(code)."""
    require(isinstance(value, str), code)
    value = value.strip()
    require(0 < len(value) <= limit, code)
    return value


def _company_expense(conn: Connection, expense_id: Any) -> dict:
    """A company-account expense row, else :class:`NotFound` (client expenses are never reachable here)."""
    if isinstance(expense_id, bool) or not isinstance(expense_id, int) or expense_id <= 0:
        raise NotFound()
    row = (db.rows(conn, select(E.c.id, E.c.client_id, E.c.service_type_code, E.c.entry_type)
                   .where(E.c.id == expense_id)) or [None])[0]
    if row is None or row["service_type_code"] != COMPANY:
        raise NotFound()
    return row


# =====================================================================================  categories
def create_category(p: Principal, name_ar: str, name_en: str = "", *, idempotency_key: str | None = None) -> dict:
    """Add a company expense category (admin only). ``name_en`` defaults to the Arabic name.

    Returns ``{"category_id", "code"}``. Raises ``err_category_name`` / ``err_category_exists``.
    """
    allow(p.is_admin)
    name_ar = _text(name_ar, CATEGORY_NAME_MAX, "err_category_name")
    name_en = _text(name_en, CATEGORY_NAME_MAX, "err_category_name") if (name_en or "").strip() else name_ar

    def work(tx: Tx) -> dict:
        c = tx.conn
        # Serialize concurrent adds so the duplicate-name check below is reliable.
        c.execute(select(func.pg_advisory_xact_lock(func.hashtext("daftar.company_categories"))))
        names = {n.casefold() for row in c.execute(select(CAT.c.name_ar, CAT.c.name_en)
                                                    .where(CAT.c.service_type_code == COMPANY)) for n in row}
        require(name_ar.casefold() not in names and name_en.casefold() not in names, "err_category_exists")
        order = c.execute(select(func.coalesce(func.max(CAT.c.sort_order), 0))
                          .where(CAT.c.service_type_code == COMPANY)).scalar_one()
        code = f"custom_{secrets.token_hex(4)}"
        cid = c.execute(insert(CAT).values(service_type_code=COMPANY, code=code, name_ar=name_ar, name_en=name_en,
                                           sort_order=min(int(order) + 1, 32000))
                        .returning(CAT.c.id)).scalar_one()
        tx.audit("category.created", "expense_category", cid, client_id=p.company_client_id,
                 after={"code": code, "name_ar": name_ar, "name_en": name_en})
        log.info("category.created", category=cid, actor=actor_ref(p.id))
        return {"category_id": cid, "code": code}

    return write(p, "category.create", work, idempotency_key=idempotency_key)


# =====================================================================================  comments
def add_expense_comment(p: Principal, expense_id: int, body: str, *, idempotency_key: str | None = None) -> dict:
    """Append an admin comment to a company expense's thread. Returns ``{"comment_id"}``."""
    allow(p.is_admin)
    body = _text(body, COMMENT_MAX, "err_comment_body")

    def work(tx: Tx) -> dict:
        exp = _company_expense(tx.conn, expense_id)
        cid = tx.conn.execute(insert(EC).values(expense_id=exp["id"], body=body, author_id=p.id)
                              .returning(EC.c.id)).scalar_one()
        tx.audit("expense_comment.added", "expense", exp["id"], client_id=exp["client_id"],
                 after={"comment_id": cid, "body": body})
        log.info("expense_comment.added", expense=exp["id"], comment=cid, chars=len(body), actor=actor_ref(p.id))
        return {"comment_id": cid}

    return write(p, "expense_comment.add", work, idempotency_key=idempotency_key)


def expense_comments(p: Principal, expense_ids: Iterable[int]) -> dict[int, list[dict]]:
    """Comments (oldest first) of the given company expenses, keyed by expense id (admin only).

    Each row: ``id, expense_id, body, author_name, created_at``. Unknown / client expense ids are ignored.
    """
    allow(p.is_admin)
    ids = sorted({int(i) for i in expense_ids if isinstance(i, int) and not isinstance(i, bool) and i > 0})
    if not ids:
        return {}

    def work(conn: Connection) -> dict[int, list[dict]]:
        rows = db.rows(conn, select(EC.c.id, EC.c.expense_id, EC.c.body, EC.c.created_at,
                                    U.c.full_name.label("author_name"))
                       .select_from(EC.join(U, U.c.id == EC.c.author_id).join(E, E.c.id == EC.c.expense_id))
                       .where(EC.c.expense_id.in_(ids), E.c.service_type_code == COMPANY)
                       .order_by(EC.c.expense_id, EC.c.id))
        out: dict[int, list[dict]] = {}
        for r in rows:
            out.setdefault(r["expense_id"], []).append(r)
        return out

    return db.read(work, label="company.expense_comments")


__all__ = ["add_expense_comment", "create_category", "expense_comments"]
