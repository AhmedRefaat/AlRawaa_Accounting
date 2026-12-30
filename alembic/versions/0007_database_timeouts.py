"""Database-level timeouts, so they also apply through Neon's pooled (PgBouncer) endpoint.

The app sets ``statement_timeout`` / ``idle_in_transaction_session_timeout`` as connection startup options,
but Neon's pooler rejects startup options. These database defaults apply to every new server session
(pooled or direct). Long operations override them per transaction (backup/restore use ``SET LOCAL``).

Revision ID: 0007
Revises: 0006
"""
from __future__ import annotations

from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        DO $$
        BEGIN
            EXECUTE format('ALTER DATABASE %I SET statement_timeout = %L', current_database(), '20s');
            EXECUTE format('ALTER DATABASE %I SET idle_in_transaction_session_timeout = %L',
                           current_database(), '30s');
        END $$;
    """)


def downgrade() -> None:
    op.execute("""
        DO $$
        BEGIN
            EXECUTE format('ALTER DATABASE %I RESET statement_timeout', current_database());
            EXECUTE format('ALTER DATABASE %I RESET idle_in_transaction_session_timeout', current_database());
        END $$;
    """)
