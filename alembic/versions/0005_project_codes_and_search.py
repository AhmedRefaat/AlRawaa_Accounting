"""Project codes and fast search.

* ``projects.code`` — auto ``<file number>-<n>`` (n = 1, 2, … per client in creation order), changeable by the
  admin, unique regardless of letter case (``uq_projects_code`` on ``lower(code)``), no spaces, ≤ 40 chars.
* ``daftar_fold(text)`` — IMMUTABLE Arabic-aware folding used by every search (alef variants → ا, ة → ه,
  ى → ي, Arabic-Indic digits → 0-9, tatweel and harakat removed, lower case). Same rules as
  :func:`app.reports.normalize_search` on the Python side.
* Trigram GIN indexes (``pg_trgm``) on the folded searchable columns so ``LIKE '%term%'`` stays fast as data grows.
  Neon supports ``pg_trgm``; if the extension cannot be created (no privilege) the indexes are skipped and search
  still works (sequential scan), so the migration never blocks a deployment.

Revision ID: 0005
Revises: 0004
"""
from __future__ import annotations

import logging

import sqlalchemy as sa
from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None

log = logging.getLogger("alembic.0005")

_HARAKAT = "\u064b\u064c\u064d\u064e\u064f\u0650\u0651\u0652\u0670"
_AR_DIGITS = "٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹"
FOLD_FROM = "أإآٱةى" + _AR_DIGITS + "ـ" + _HARAKAT      # chars beyond TO's length are deleted by translate()
FOLD_TO = "ااااهي" + "01234567890123456789"

TRGM_INDEXES = (
    ("ix_clients_name_trgm", "clients", "daftar_fold(name)"),
    ("ix_clients_plot_trgm", "clients", "daftar_fold(plot_number)"),
    ("ix_projects_name_trgm", "projects", "daftar_fold(name)"),
    ("ix_projects_code_trgm", "projects", "daftar_fold(code)"),
    ("ix_client_comments_body_trgm", "client_comments", "daftar_fold(body)"),
)


def upgrade() -> None:
    conn = op.get_bind()
    op.execute(f"""
        CREATE OR REPLACE FUNCTION daftar_fold(t text) RETURNS text
        LANGUAGE sql IMMUTABLE PARALLEL SAFE AS
        $$ SELECT lower(translate(coalesce(t, ''), '{FOLD_FROM}', '{FOLD_TO}')) $$""")

    op.add_column("projects", sa.Column("code", sa.String(length=40), nullable=True))
    op.execute("""
        UPDATE projects p SET code = c.file_number::text || '-' || x.n::text
          FROM (SELECT id, row_number() OVER (PARTITION BY client_id ORDER BY created_at, id) AS n
                  FROM projects) x, clients c
         WHERE x.id = p.id AND c.id = p.client_id""")
    op.alter_column("projects", "code", nullable=False)
    op.create_check_constraint(op.f("ck_projects_code_format"), "projects", "code ~ '^[^[:space:]]{1,40}$'")
    op.create_index("uq_projects_code", "projects", [sa.text("lower(code)")], unique=True)

    try:
        with conn.begin_nested():
            conn.exec_driver_sql("CREATE EXTENSION IF NOT EXISTS pg_trgm")
        has_trgm = True
    except Exception:  # noqa: BLE001 - privilege / availability; search works without the indexes
        has_trgm = False
        log.warning("pg_trgm unavailable: search indexes skipped (search still works, unindexed)")
    if has_trgm:
        for name, table, expr in TRGM_INDEXES:
            op.execute(f"CREATE INDEX IF NOT EXISTS {name} ON {table} USING gin ({expr} gin_trgm_ops)")


def downgrade() -> None:
    for name, _table, _expr in TRGM_INDEXES:
        op.execute(f"DROP INDEX IF EXISTS {name}")
    op.drop_index("uq_projects_code", table_name="projects")
    op.drop_constraint(op.f("ck_projects_code_format"), "projects", type_="check")
    op.drop_column("projects", "code")
    op.execute("DROP FUNCTION IF EXISTS daftar_fold(text)")
