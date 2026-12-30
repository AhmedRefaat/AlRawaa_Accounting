"""Projects (groups of service accounts with a published progress status) and staff comments.

* ``projects``: per client, ``kind`` single | full, ``status`` planned … cancelled. Balances stay per service.
* ``services.project_id`` (nullable) with a composite FK so a service can only join a project of its own client.
* "One open service per type" becomes per client AND project, so two projects (e.g. two plots) may each have
  their own design / licensing / execution account. Existing services keep ``project_id`` NULL (unchanged).
* ``client_comments``: staff-only notes on a client, optionally about one project (hidden, never deleted).
* Permission module ``comments`` (read / create): every existing grant row that can read ``clients`` gets
  ``comments`` read + create for the same scope, so "staff who can see the client" keep that ability; the
  admin can narrow it per employee afterwards.

Revision ID: 0003
Revises: 0002
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import TIMESTAMP

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None

TSZ = TIMESTAMP(timezone=True)
KINDS = "kind IN ('single', 'full')"
STATUSES = ("status IN ('planned', 'started', 'on_hold', 'waiting_client', 'waiting_authority', 'done', "
            "'cancelled')")


def upgrade() -> None:
    op.create_table(
        "projects",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("client_id", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(length=160), nullable=False),
        sa.Column("kind", sa.String(length=10), server_default="full", nullable=False),
        sa.Column("status", sa.String(length=20), server_default="planned", nullable=False),
        sa.Column("status_updated_at", TSZ, nullable=True),
        sa.Column("updated_at", TSZ, nullable=True),
        sa.Column("created_by", sa.Integer(), nullable=True),
        sa.Column("created_at", TSZ, server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint(KINDS, name=op.f("ck_projects_kind")),
        sa.CheckConstraint(STATUSES, name=op.f("ck_projects_status")),
        sa.CheckConstraint("length(btrim(name)) > 0", name=op.f("ck_projects_name_not_blank")),
        sa.ForeignKeyConstraint(["client_id"], ["clients.id"], name=op.f("fk_projects_client_id_clients")),
        sa.ForeignKeyConstraint(["created_by"], ["users.id"], name=op.f("fk_projects_created_by_users")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_projects")),
        sa.UniqueConstraint("id", "client_id", name=op.f("uq_projects_id_client_id")),
    )
    op.create_index("ix_projects_client", "projects", ["client_id"])

    op.add_column("services", sa.Column("project_id", sa.Integer(), nullable=True))
    op.create_foreign_key("fk_services_project_client", "services", "projects",
                          ["project_id", "client_id"], ["id", "client_id"])
    op.create_index("ix_services_project", "services", ["project_id"])
    op.drop_index("uq_services_one_open_per_type", table_name="services")
    op.execute("CREATE UNIQUE INDEX uq_services_one_open_per_type ON services "
               "(client_id, COALESCE(project_id, 0), service_type_code) WHERE status <> 'archived'")

    op.create_table(
        "client_comments",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("client_id", sa.Integer(), nullable=False),
        sa.Column("project_id", sa.Integer(), nullable=True),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("author_id", sa.Integer(), nullable=False),
        sa.Column("created_at", TSZ, server_default=sa.text("now()"), nullable=False),
        sa.Column("edited_at", TSZ, nullable=True),
        sa.Column("is_hidden", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("hidden_by", sa.Integer(), nullable=True),
        sa.Column("hidden_at", TSZ, nullable=True),
        sa.CheckConstraint("length(btrim(body)) > 0", name=op.f("ck_client_comments_body_not_blank")),
        sa.ForeignKeyConstraint(["client_id"], ["clients.id"], name=op.f("fk_client_comments_client_id_clients")),
        sa.ForeignKeyConstraint(["author_id"], ["users.id"], name=op.f("fk_client_comments_author_id_users")),
        sa.ForeignKeyConstraint(["hidden_by"], ["users.id"], name=op.f("fk_client_comments_hidden_by_users")),
        sa.ForeignKeyConstraint(["project_id", "client_id"], ["projects.id", "projects.client_id"],
                                name="fk_client_comments_project_client"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_client_comments")),
    )
    op.create_index("ix_client_comments_client", "client_comments", ["client_id", "created_at"])

    # Keep "staff who can see the client may comment" for existing employees (same default/override scope).
    op.execute("""
        INSERT INTO employee_grants (user_id, client_id, module, can_read, can_create, record_scope)
        SELECT g.user_id, g.client_id, 'comments', true, true, 'all'
          FROM employee_grants g
         WHERE g.module = 'clients' AND g.can_read
           AND NOT EXISTS (SELECT 1 FROM employee_grants x
                            WHERE x.user_id = g.user_id AND x.module = 'comments'
                              AND x.client_id IS NOT DISTINCT FROM g.client_id)""")


def downgrade() -> None:
    op.execute("DELETE FROM employee_grants WHERE module = 'comments'")
    op.drop_index("ix_client_comments_client", table_name="client_comments")
    op.drop_table("client_comments")
    op.drop_index("uq_services_one_open_per_type", table_name="services")
    # Fails (on purpose) if a client now has two open services of one type in different projects.
    op.create_index("uq_services_one_open_per_type", "services", ["client_id", "service_type_code"], unique=True,
                    postgresql_where=sa.text("status <> 'archived'"))
    op.drop_index("ix_services_project", table_name="services")
    op.drop_constraint("fk_services_project_client", "services", type_="foreignkey")
    op.drop_column("services", "project_id")
    op.drop_index("ix_projects_client", table_name="projects")
    op.drop_table("projects")
