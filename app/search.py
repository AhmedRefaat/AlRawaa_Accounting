"""
Global staff search — clients, projects, service accounts and comments in one fast, permission-filtered query set.

What is searched (all Arabic-folded with ``daftar_fold``: أ/إ/آ → ا, ة → ه, ى → ي, Arabic digits → 0-9, no harakat)
------------------------------------------------------------------------------------------------------------------
* **clients**  — name, plot (land) number, file number (digits: prefix match).
* **projects** — project name and project code (e.g. ``1001-2``).
* **services** — the service type name (Arabic and English, e.g. "تصميم" / "design").
* **comments** — staff comment text (hidden comments are never searched).

The query is split into words; every word must match the result (its own field or its client's name / file /
plot), and at least one word must match the result's own field — so "محمد تصميم" finds Mohamed's design account
while "محمد" alone does not list every service of every Mohamed.

Privilege
---------
Filtering happens **inside the SQL** (:func:`app.reports.access_clause`), never after fetching: every group needs
``clients.read`` on the client, comments additionally need ``comments.read``. The company account and client
logins are excluded (clients get :class:`Forbidden`). Admins see everything.

Speed
-----
One short read transaction with four ``LIMIT``-ed selects; the folded columns have trigram GIN indexes
(migration 0005) so ``LIKE '%term%'`` is index-assisted on Neon. Prefix matches rank first.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import String, and_, case, cast, or_, select

from app import db
from app import models as m
from app.errors import Forbidden
from app.logging_config import get_logger, timed
from app.permissions import Principal
from app.reports import _like_escape, _norm_sql, access_clause, normalize_search

log = get_logger("search")

C, S, ST, PJ, CM = m.clients, m.services, m.service_types, m.projects, m.client_comments
KINDS = ("clients", "projects", "services", "comments")
MIN_LEN = 2                 # shorter non-digit queries return nothing (too broad to be useful)
MAX_WORDS = 6
SNIPPET = 70                # characters of comment context around the match


def _like(col, word: str):
    return _norm_sql(col).like(f"%{_like_escape(word)}%", escape="\\")


def _prefix(col, word: str):
    return _norm_sql(col).like(f"{_like_escape(word)}%", escape="\\")


def _client_match(word: str):
    """A word matches the client by name, plot number or (digits) file-number prefix."""
    conds = [_like(C.c.name, word), _like(C.c.plot_number, word)]
    if word.isdigit():
        conds.append(cast(C.c.file_number, String).like(f"{word}%"))
    return or_(*conds)


def _words_where(words: list[str], own) -> Any:
    """Every word matches ``own(word)`` or the client; at least one word matches ``own``."""
    return and_(*[or_(own(w), _client_match(w)) for w in words], or_(*[own(w) for w in words]))


def snippet(body: str, term: str, width: int = SNIPPET) -> str:
    """Excerpt of ``body`` around the first folded match of ``term`` (falls back to the beginning)."""
    body = " ".join((body or "").split())
    folded, index = [], []                    # folded chars and their positions in ``body``
    for i, ch in enumerate(body):
        for f in (" " if ch == " " else normalize_search(ch)):   # harakat/tatweel fold to "" (dropped)
            folded.append(f)
            index.append(i)
    pos = "".join(folded).find(term) if term else -1
    start = index[pos] if pos >= 0 else 0
    lo = max(0, start - width // 3)
    hi = min(len(body), lo + width)
    return ("…" if lo > 0 else "") + body[lo:hi] + ("…" if hi < len(body) else "")


def search(p: Principal, q: str, limit_per_kind: int = 15) -> dict[str, Any]:
    """Grouped search results visible to ``p``.

    Returns ``{"q": folded query, "too_short": bool, "clients": [...], "projects": [...], "services": [...],
    "comments": [...], "more": {kind: bool}}``. Each row carries ``client_id`` / ``file_number`` /
    ``client_name`` / ``is_active`` so the UI can open the client file focused on the hit.
    """
    if not p.is_staff:
        raise Forbidden()
    term = normalize_search(q)
    out: dict[str, Any] = {"q": term, "too_short": False, **{k: [] for k in KINDS}, "more": {k: False for k in KINDS}}
    if not term or (len(term) < MIN_LEN and not term.isdigit()):
        out["too_short"] = bool(term)
        return out
    words = list(dict.fromkeys(term.split(" ")))[:MAX_WORDS]
    first = words[0]
    lim = max(1, min(int(limit_per_kind), 100))
    can_clients = access_clause(p, "clients", C.c.id)
    base_cols = (C.c.id.label("client_id"), C.c.file_number, C.c.name.label("client_name"), C.c.is_active)
    real = C.c.kind == "client"

    clients_q = (select(*base_cols, C.c.plot_number)
                 .where(real, can_clients, and_(*[_client_match(w) for w in words]))
                 .order_by(case((_prefix(C.c.name, first), 0), (_prefix(C.c.plot_number, first), 1), else_=2),
                           C.c.is_active.desc(), C.c.file_number)
                 .limit(lim + 1))

    def own_project(w):
        return or_(_like(PJ.c.name, w), _like(PJ.c.code, w))

    projects_q = (select(*base_cols, PJ.c.id.label("project_id"), PJ.c.name.label("project_name"),
                         PJ.c.code.label("project_code"), PJ.c.status.label("project_status"))
                  .select_from(PJ.join(C, C.c.id == PJ.c.client_id))
                  .where(real, can_clients, _words_where(words, own_project))
                  .order_by(case((_prefix(PJ.c.code, first), 0), (_prefix(PJ.c.name, first), 1), else_=2),
                            C.c.file_number, PJ.c.id)
                  .limit(lim + 1))

    def own_service(w):
        return or_(_like(ST.c.name_ar, w), _like(ST.c.name_en, w), _like(ST.c.code, w))

    services_q = (select(*base_cols, S.c.id.label("service_id"), S.c.service_type_code, S.c.status,
                         ST.c.name_ar, ST.c.name_en, PJ.c.id.label("project_id"), PJ.c.name.label("project_name"),
                         PJ.c.code.label("project_code"))
                  .select_from(S.join(C, C.c.id == S.c.client_id).join(ST, ST.c.code == S.c.service_type_code)
                               .outerjoin(PJ, PJ.c.id == S.c.project_id))
                  .where(real, can_clients, _words_where(words, own_service))
                  .order_by(case((S.c.status == "active", 0), else_=1), C.c.file_number, ST.c.sort_order, S.c.id)
                  .limit(lim + 1))

    can_comments = access_clause(p, "comments", C.c.id)
    comments_q = (select(*base_cols, CM.c.id.label("comment_id"), CM.c.body, CM.c.created_at,
                         CM.c.project_id, PJ.c.name.label("project_name"), PJ.c.code.label("project_code"))
                  .select_from(CM.join(C, C.c.id == CM.c.client_id).outerjoin(PJ, PJ.c.id == CM.c.project_id))
                  .where(real, can_clients, can_comments, CM.c.is_hidden.is_(False),
                         _words_where(words, lambda w: _like(CM.c.body, w)))
                  .order_by(CM.c.created_at.desc(), CM.c.id.desc())
                  .limit(lim + 1)) if p.allows("comments", "read") else None

    def work(conn):
        res = {"clients": db.rows(conn, clients_q), "projects": db.rows(conn, projects_q),
               "services": db.rows(conn, services_q)}
        res["comments"] = db.rows(conn, comments_q) if comments_q is not None else []
        return res

    with timed(log, "search.run", words=len(words)):
        found = db.read(work, label="search")
    for kind in KINDS:
        rows = found[kind]
        out["more"][kind] = len(rows) > lim
        out[kind] = rows[:lim]
    body_term = max(words, key=len)
    for r in out["comments"]:
        r["snippet"] = snippet(r.pop("body"), body_term)
    log.info("search.done", words=len(words), **{k: len(out[k]) for k in KINDS})
    return out


__all__ = ["search", "snippet", "KINDS", "MIN_LEN"]
