"""
Database schema (SQLAlchemy Core) — the single source of truth for Alembic migrations.

Design rules (contract §3–§4)
-----------------------------
* Money: EGP integer **piastres** in ``BIGINT`` columns suffixed ``_pt`` (1 EGP = 100 pt).
  Quantities use ``NUMERIC``; supervision rates are integer **basis points** (7% = 700 bp).
* Business dates are ``DATE``; audit/system timestamps are UTC ``TIMESTAMPTZ``; display uses Africa/Cairo.
* Posted ledger rows (receipts, expenses, supplier obligations, payment allocations) are **immutable**:
  a correction inserts a *reversal* row (negative amount, ``reverses_id`` → original) and optionally a
  replacement row, in one transaction. Database triggers (see the initial migration) reject UPDATE/DELETE.
* Ownership is enforced with composite foreign keys, e.g. an expense's ``(service_id, client_id,
  service_type_code)`` must match the service, and its ``(category_id, service_type_code)`` must match
  a category of that service type — so a category mismatch or cross-client posting is impossible.
* ``audit_events`` is append-only and hash-chained; ``audit_reviews`` records admin acknowledgements
  without touching the audit rows.
"""

from __future__ import annotations

from sqlalchemy import (BigInteger, Boolean, CheckConstraint, Column, Date, ForeignKey, ForeignKeyConstraint, Index,
                        Integer, MetaData, Numeric, SmallInteger, String, Table, Text, UniqueConstraint, func, text)
from sqlalchemy.dialects.postgresql import JSONB, TIMESTAMP

NAMING = {
    "ix": "ix_%(table_name)s_%(column_0_N_name)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_N_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}
metadata = MetaData(naming_convention=NAMING)

TSZ = TIMESTAMP(timezone=True)
NOW = text("now()")

# ---- enumerations (stored as short codes; labels come from the locale catalogues)
ROLES = ("admin", "employee", "client")
METHODS = ("cash", "bank_transfer", "card", "ewallet")          # + "opening" for opening balances
RECEIPT_PURPOSES = ("fees", "pass_through", "execution")
FUNDING = ("client", "fees", "company")
ENTRY_TYPES = ("original", "reversal")
SERVICE_STATUSES = ("active", "completed", "archived")
PUBLIC_STATUSES = ("not_started", "in_progress", "waiting_client", "waiting_authority", "on_hold", "completed")
AGREEMENT_STATUSES = ("draft", "approved", "discarded")
FEE_KINDS = ("fixed", "supervision")
SUPERVISION_BASES = ("paid", "approved")
ESTIMATE_STATUSES = ("draft", "accepted", "superseded", "discarded")
SUPPLIER_KINDS = ("supplier", "contractor")
PROJECT_KINDS = ("single", "full")
PROJECT_STATUSES = ("planned", "started", "on_hold", "waiting_client", "waiting_authority", "done", "cancelled")


def _in(col: str, values: tuple[str, ...]) -> str:
    return f"{col} IN ({', '.join(repr(v) for v in values)})"


def _created(fk_users: bool = True) -> list[Column]:
    """``created_by`` / ``created_at`` columns shared by most tables."""
    cols = [Column("created_at", TSZ, nullable=False, server_default=NOW)]
    if fk_users:
        cols.insert(0, Column("created_by", Integer, ForeignKey("users.id"), nullable=True))
    return cols


# =====================================================================================  system
app_settings = Table(
    "app_settings", metadata,
    Column("key", String(60), primary_key=True),
    Column("value", JSONB, nullable=False),
    Column("updated_by", Integer, nullable=True),
    Column("updated_at", TSZ, nullable=False, server_default=NOW),
)

# Single row (id=1). ``version`` is bumped by every write so sessions know their cache is stale;
# ``audit_seq``/``audit_head_hash`` hold the tip of the audit hash chain (locked by every write tx).
data_version = Table(
    "data_version", metadata,
    Column("id", SmallInteger, primary_key=True),
    Column("version", BigInteger, nullable=False, server_default="1"),
    Column("audit_seq", BigInteger, nullable=False, server_default="0"),
    Column("audit_head_hash", String(64), nullable=False, server_default="0" * 64),
    CheckConstraint("id = 1", name="single_row"),
)

idempotency_keys = Table(
    "idempotency_keys", metadata,
    Column("key", String(64), primary_key=True),
    Column("user_id", Integer, nullable=True),
    Column("action", String(60), nullable=False),
    Column("result", JSONB, nullable=True),
    Column("created_at", TSZ, nullable=False, server_default=NOW),
)

# =====================================================================================  catalogue
service_types = Table(
    "service_types", metadata,
    Column("code", String(30), primary_key=True),
    Column("name_ar", String(80), nullable=False),
    Column("name_en", String(80), nullable=False),
    Column("sort_order", SmallInteger, nullable=False),
    Column("is_company", Boolean, nullable=False, server_default="false"),
    Column("fee_basis", String(12), nullable=False),
    Column("is_active", Boolean, nullable=False, server_default="true"),
    CheckConstraint(_in("fee_basis", ("fixed", "supervision", "none")), name="fee_basis"),
)

expense_categories = Table(
    "expense_categories", metadata,
    Column("id", Integer, primary_key=True),
    Column("service_type_code", String(30), ForeignKey("service_types.code"), nullable=False),
    Column("code", String(60), nullable=False),
    Column("name_ar", String(120), nullable=False),
    Column("name_en", String(120), nullable=False),
    Column("sort_order", SmallInteger, nullable=False, server_default="0"),
    Column("needs_review", Boolean, nullable=False, server_default="false"),   # ambiguous label awaiting admin
    Column("is_active", Boolean, nullable=False, server_default="true"),
    UniqueConstraint("service_type_code", "code"),
    UniqueConstraint("id", "service_type_code"),
)

# =====================================================================================  parties
clients = Table(
    "clients", metadata,
    Column("id", Integer, primary_key=True),
    Column("file_number", Integer, nullable=False, unique=True),     # immutable (trigger)
    Column("kind", String(10), nullable=False, server_default="client"),
    Column("name", String(160), nullable=False),
    Column("mobile", String(40), nullable=False, server_default=""),     # text: keeps leading zeros/+20
    Column("plot_number", String(60), nullable=False, server_default=""),
    Column("location", String(200), nullable=False, server_default=""),
    Column("notes", Text, nullable=False, server_default=""),            # staff-only, never published
    Column("is_active", Boolean, nullable=False, server_default="true"),
    Column("created_by", Integer, ForeignKey("users.id", use_alter=True), nullable=True),
    Column("created_at", TSZ, nullable=False, server_default=NOW),
    Column("updated_at", TSZ, nullable=True),
    CheckConstraint(_in("kind", ("client", "company")), name="kind"),
    CheckConstraint("file_number > 0", name="file_number_positive"),
)
Index("uq_clients_one_company", clients.c.kind, unique=True, postgresql_where=text("kind = 'company'"))
Index("ix_clients_plot_number", clients.c.plot_number)

users = Table(
    "users", metadata,
    Column("id", Integer, primary_key=True),
    Column("username", String(60), nullable=False, unique=True),          # normalized lower-case
    Column("password_hash", Text, nullable=False),
    Column("role", String(10), nullable=False),
    Column("full_name", String(160), nullable=False),
    Column("client_id", Integer, ForeignKey("clients.id"), nullable=True),
    Column("is_active", Boolean, nullable=False, server_default="true"),
    Column("must_change_password", Boolean, nullable=False, server_default="true"),
    Column("temp_password_expires_at", TSZ, nullable=True),
    Column("password_changed_at", TSZ, nullable=True),
    Column("lang", String(2), nullable=False, server_default="ar"),
    Column("client_scope", String(10), nullable=False, server_default="named"),  # employees: all | named
    Column("last_login_at", TSZ, nullable=True),
    Column("deactivated_at", TSZ, nullable=True),
    Column("created_by", Integer, ForeignKey("users.id"), nullable=True),
    Column("created_at", TSZ, nullable=False, server_default=NOW),
    Column("updated_at", TSZ, nullable=True),
    CheckConstraint(_in("role", ROLES), name="role"),
    CheckConstraint(_in("lang", ("ar", "en")), name="lang"),
    CheckConstraint(_in("client_scope", ("all", "named")), name="client_scope"),
    CheckConstraint("(role = 'client') = (client_id IS NOT NULL)", name="client_link"),
    CheckConstraint("username = lower(username)", name="username_lower"),
)
# v1: exactly one portal account per client.
Index("uq_users_one_portal_per_client", users.c.client_id, unique=True, postgresql_where=text("role = 'client'"))

employee_client_scope = Table(
    "employee_client_scope", metadata,
    Column("user_id", Integer, ForeignKey("users.id"), primary_key=True),
    Column("client_id", Integer, ForeignKey("clients.id"), primary_key=True),
    Column("created_at", TSZ, nullable=False, server_default=NOW),
)
Index("ix_employee_client_scope_client", employee_client_scope.c.client_id)

# Module grants. ``client_id IS NULL`` = default for every client in the employee's scope; a row with a
# client_id is a per-client override that REPLACES the default for that module (missing actions = deny).
employee_grants = Table(
    "employee_grants", metadata,
    Column("id", Integer, primary_key=True),
    Column("user_id", Integer, ForeignKey("users.id"), nullable=False),
    Column("client_id", Integer, ForeignKey("clients.id"), nullable=True),
    Column("module", String(30), nullable=False),
    Column("can_read", Boolean, nullable=False, server_default="false"),
    Column("can_create", Boolean, nullable=False, server_default="false"),
    Column("can_edit", Boolean, nullable=False, server_default="false"),
    Column("can_correct", Boolean, nullable=False, server_default="false"),
    Column("can_export", Boolean, nullable=False, server_default="false"),
    Column("record_scope", String(5), nullable=False, server_default="all"),
    CheckConstraint(_in("record_scope", ("own", "all")), name="record_scope"),
)
Index("uq_employee_grants_default", employee_grants.c.user_id, employee_grants.c.module, unique=True,
      postgresql_where=text("client_id IS NULL"))
Index("uq_employee_grants_override", employee_grants.c.user_id, employee_grants.c.client_id,
      employee_grants.c.module, unique=True, postgresql_where=text("client_id IS NOT NULL"))

# Per-client portal publication flags (falls back to app_settings['portal_defaults']).
client_visibility = Table(
    "client_visibility", metadata,
    Column("client_id", Integer, ForeignKey("clients.id"), primary_key=True),
    Column("flags", JSONB, nullable=False),
    Column("updated_by", Integer, ForeignKey("users.id"), nullable=True),
    Column("updated_at", TSZ, nullable=False, server_default=NOW),
)

auth_sessions = Table(
    "auth_sessions", metadata,
    Column("id", BigInteger, primary_key=True),
    Column("token_hash", String(64), nullable=False, unique=True),       # sha256 of the opaque handle
    Column("user_id", Integer, ForeignKey("users.id"), nullable=False),
    Column("created_at", TSZ, nullable=False, server_default=NOW),
    Column("last_seen_at", TSZ, nullable=False, server_default=NOW),
    Column("expires_at", TSZ, nullable=False),                           # absolute timeout
    Column("revoked_at", TSZ, nullable=True),
    Column("revoke_reason", String(30), nullable=True),
)
Index("ix_auth_sessions_user", auth_sessions.c.user_id)

# Persistent login throttling: key = "user:<username>" or "global".
login_limits = Table(
    "login_limits", metadata,
    Column("key", String(120), primary_key=True),
    Column("window_start", TSZ, nullable=False),
    Column("failures", Integer, nullable=False, server_default="0"),
    Column("locked_until", TSZ, nullable=True),
)

# =====================================================================================  projects
# A project groups some of a client's service accounts (e.g. one plot). ``kind='single'`` holds at most one
# non-archived service, ``kind='full'`` any subset of the service types. Balances stay per service: a project
# is presentation/progress only and never changes a figure. Its ``status`` is published to the client portal
# together with the service status.
projects = Table(
    "projects", metadata,
    Column("id", Integer, primary_key=True),
    Column("client_id", Integer, ForeignKey("clients.id"), nullable=False),
    Column("name", String(160), nullable=False),
    Column("code", String(40), nullable=False),          # auto "<file>-<n>", admin may change; unique (any case)
    Column("kind", String(10), nullable=False, server_default="full"),
    Column("status", String(20), nullable=False, server_default="planned"),
    Column("status_updated_at", TSZ, nullable=True),
    Column("updated_at", TSZ, nullable=True),
    *_created(),
    CheckConstraint(_in("kind", PROJECT_KINDS), name="kind"),
    CheckConstraint(_in("status", PROJECT_STATUSES), name="status"),
    CheckConstraint("length(btrim(name)) > 0", name="name_not_blank"),
    CheckConstraint("code ~ '^[^[:space:]]{1,40}$'", name="code_format"),
    UniqueConstraint("id", "client_id"),
)
Index("ix_projects_client", projects.c.client_id)
Index("uq_projects_code", func.lower(projects.c.code), unique=True)

# Staff comments / reminders on a client, optionally about one project. Never published to the client portal.
# Editable by the author (hidden instead of deleted); every version is kept in ``audit_events`` (before/after).
client_comments = Table(
    "client_comments", metadata,
    Column("id", Integer, primary_key=True),
    Column("client_id", Integer, ForeignKey("clients.id"), nullable=False),
    Column("project_id", Integer, nullable=True),
    Column("body", Text, nullable=False),
    Column("author_id", Integer, ForeignKey("users.id"), nullable=False),
    Column("created_at", TSZ, nullable=False, server_default=NOW),
    Column("edited_at", TSZ, nullable=True),
    Column("is_hidden", Boolean, nullable=False, server_default="false"),
    Column("hidden_by", Integer, ForeignKey("users.id"), nullable=True),
    Column("hidden_at", TSZ, nullable=True),
    CheckConstraint("length(btrim(body)) > 0", name="body_not_blank"),
    ForeignKeyConstraint(["project_id", "client_id"], ["projects.id", "projects.client_id"],
                         name="fk_client_comments_project_client"),
)
Index("ix_client_comments_client", client_comments.c.client_id, client_comments.c.created_at)

# Admin-only comment thread on one company expense (append-only: DB trigger forbids UPDATE/DELETE).
expense_comments = Table(
    "expense_comments", metadata,
    Column("id", BigInteger, primary_key=True),
    Column("expense_id", BigInteger, ForeignKey("expenses.id"), nullable=False),
    Column("body", Text, nullable=False),
    Column("author_id", Integer, ForeignKey("users.id"), nullable=False),
    Column("created_at", TSZ, nullable=False, server_default=NOW),
    CheckConstraint("length(btrim(body)) > 0", name="body_not_blank"),
)
Index("ix_expense_comments_expense", expense_comments.c.expense_id, expense_comments.c.id)

# =====================================================================================  services
services = Table(
    "services", metadata,
    Column("id", Integer, primary_key=True),
    Column("client_id", Integer, ForeignKey("clients.id"), nullable=False),
    Column("service_type_code", String(30), ForeignKey("service_types.code"), nullable=False),
    Column("status", String(12), nullable=False, server_default="active"),
    Column("opened_on", Date, nullable=False),
    Column("public_status", String(20), nullable=False, server_default="in_progress"),
    Column("public_note", String(300), nullable=False, server_default=""),     # client-visible
    Column("public_updated_at", TSZ, nullable=True),
    Column("notes", Text, nullable=False, server_default=""),                   # staff-only
    Column("project_id", Integer, nullable=True),                               # NULL = not in a project
    *_created(),
    CheckConstraint(_in("status", SERVICE_STATUSES), name="status"),
    CheckConstraint(_in("public_status", PUBLIC_STATUSES), name="public_status"),
    UniqueConstraint("id", "client_id"),
    UniqueConstraint("id", "client_id", "service_type_code"),
    # The project must belong to the same client (composite FK; NULL project skips the check).
    ForeignKeyConstraint(["project_id", "client_id"], ["projects.id", "projects.client_id"],
                         name="fk_services_project_client"),
)
# One open service per type per client AND project (services outside a project count as project 0), so a
# client with two projects (e.g. two plots) may have a design account in each.
Index("uq_services_one_open_per_type", services.c.client_id, text("COALESCE(project_id, 0)"),
      services.c.service_type_code, unique=True, postgresql_where=text("status <> 'archived'"))
Index("ix_services_project", services.c.project_id)

agreement_versions = Table(
    "agreement_versions", metadata,
    Column("id", Integer, primary_key=True),
    Column("service_id", Integer, ForeignKey("services.id"), nullable=False),
    Column("version", Integer, nullable=False),
    Column("agreement_date", Date, nullable=False),
    Column("effective_from", Date, nullable=False),
    Column("fee_kind", String(12), nullable=False),
    Column("fixed_fee_pt", BigInteger, nullable=True),
    Column("rate_bp", Integer, nullable=True),
    Column("supervision_basis", String(10), nullable=True),
    Column("eligible_basis_note", Text, nullable=False, server_default=""),
    Column("excluded_basis_note", Text, nullable=False, server_default=""),
    Column("status", String(10), nullable=False, server_default="draft"),
    Column("revision_reason", Text, nullable=False, server_default=""),
    Column("approved_by", Integer, ForeignKey("users.id"), nullable=True),
    Column("approved_at", TSZ, nullable=True),
    Column("row_version", Integer, nullable=False, server_default="1"),        # optimistic locking (drafts)
    *_created(),
    CheckConstraint(_in("fee_kind", FEE_KINDS), name="fee_kind"),
    CheckConstraint(_in("status", AGREEMENT_STATUSES), name="status"),
    CheckConstraint(
        "(fee_kind = 'fixed' AND fixed_fee_pt IS NOT NULL AND fixed_fee_pt >= 0 AND fixed_fee_pt <= 100000000000"
        " AND rate_bp IS NULL AND supervision_basis IS NULL) OR "
        "(fee_kind = 'supervision' AND fixed_fee_pt IS NULL AND rate_bp IS NOT NULL AND rate_bp > 0 "
        "AND rate_bp <= 10000 AND supervision_basis IN ('paid', 'approved'))", name="pricing"),
    CheckConstraint("status <> 'approved' OR (approved_by IS NOT NULL AND approved_at IS NOT NULL)",
                    name="approval"),
    UniqueConstraint("service_id", "version"),
)
Index("uq_agreement_versions_effective", agreement_versions.c.service_id, agreement_versions.c.effective_from,
      unique=True, postgresql_where=text("status = 'approved'"))

# =====================================================================================  receipts
receipt_headers = Table(
    "receipt_headers", metadata,
    Column("id", BigInteger, primary_key=True),
    Column("client_id", Integer, ForeignKey("clients.id"), nullable=False),
    Column("received_on", Date, nullable=False),
    Column("total_pt", BigInteger, nullable=False),
    Column("method", String(15), nullable=False),
    Column("reference", String(120), nullable=False, server_default=""),
    Column("notes", Text, nullable=False, server_default=""),
    Column("is_opening", Boolean, nullable=False, server_default="false"),
    Column("entry_type", String(10), nullable=False, server_default="original"),
    Column("reverses_id", BigInteger, ForeignKey("receipt_headers.id"), nullable=True, unique=True),
    Column("reason", Text, nullable=False, server_default=""),
    Column("idempotency_key", String(64), nullable=True, unique=True),
    *_created(),
    CheckConstraint(_in("method", METHODS + ("opening",)), name="method"),
    CheckConstraint(_in("entry_type", ENTRY_TYPES), name="entry_type"),
    CheckConstraint("(entry_type = 'original' AND total_pt > 0 AND reverses_id IS NULL) OR "
                    "(entry_type = 'reversal' AND total_pt < 0 AND reverses_id IS NOT NULL)", name="sign"),
    CheckConstraint("abs(total_pt) <= 100000000000", name="bounds"),
    CheckConstraint("(method = 'opening') = is_opening", name="opening_method"),
    UniqueConstraint("id", "client_id"),
)
Index("ix_receipt_headers_client_date", receipt_headers.c.client_id, receipt_headers.c.received_on)

receipt_allocations = Table(
    "receipt_allocations", metadata,
    Column("id", BigInteger, primary_key=True),
    Column("header_id", BigInteger, nullable=False),
    Column("client_id", Integer, nullable=False),
    Column("service_id", Integer, nullable=False),
    Column("purpose", String(15), nullable=False),
    Column("amount_pt", BigInteger, nullable=False),
    Column("reverses_id", BigInteger, ForeignKey("receipt_allocations.id"), nullable=True, unique=True),
    Column("created_at", TSZ, nullable=False, server_default=NOW),
    ForeignKeyConstraint(["header_id", "client_id"], ["receipt_headers.id", "receipt_headers.client_id"]),
    ForeignKeyConstraint(["service_id", "client_id"], ["services.id", "services.client_id"]),
    CheckConstraint(_in("purpose", RECEIPT_PURPOSES), name="purpose"),
    CheckConstraint("amount_pt <> 0", name="nonzero"),
)
Index("ix_receipt_allocations_service", receipt_allocations.c.service_id)
Index("ix_receipt_allocations_header", receipt_allocations.c.header_id)

# =====================================================================================  expenses
expenses = Table(
    "expenses", metadata,
    Column("id", BigInteger, primary_key=True),
    Column("client_id", Integer, nullable=False),
    Column("service_id", Integer, nullable=False),
    Column("service_type_code", String(30), nullable=False),
    Column("category_id", Integer, nullable=False),
    Column("business_date", Date, nullable=False),
    Column("amount_pt", BigInteger, nullable=False),
    Column("funding", String(10), nullable=False),
    Column("supervision_eligible", Boolean, nullable=False, server_default="false"),
    Column("method", String(15), nullable=False),
    Column("payee", String(160), nullable=False, server_default=""),
    Column("notes", Text, nullable=False, server_default=""),
    Column("is_opening", Boolean, nullable=False, server_default="false"),
    Column("entry_type", String(10), nullable=False, server_default="original"),
    Column("reverses_id", BigInteger, ForeignKey("expenses.id"), nullable=True, unique=True),
    Column("reason", Text, nullable=False, server_default=""),
    Column("idempotency_key", String(64), nullable=True, unique=True),
    Column("created_by", Integer, ForeignKey("users.id"), nullable=False),
    Column("created_at", TSZ, nullable=False, server_default=NOW),
    ForeignKeyConstraint(["service_id", "client_id", "service_type_code"],
                         ["services.id", "services.client_id", "services.service_type_code"]),
    ForeignKeyConstraint(["category_id", "service_type_code"],
                         ["expense_categories.id", "expense_categories.service_type_code"]),
    CheckConstraint(_in("funding", FUNDING), name="funding"),
    CheckConstraint(_in("method", METHODS + ("opening",)), name="method"),
    CheckConstraint(_in("entry_type", ENTRY_TYPES), name="entry_type"),
    CheckConstraint("(funding = 'company') = (service_type_code = 'company')", name="company_funding"),
    CheckConstraint("NOT supervision_eligible OR (service_type_code = 'execution' AND funding = 'client')",
                    name="eligibility"),
    CheckConstraint("(entry_type = 'original' AND amount_pt > 0 AND reverses_id IS NULL) OR "
                    "(entry_type = 'reversal' AND amount_pt < 0 AND reverses_id IS NOT NULL)", name="sign"),
    CheckConstraint("abs(amount_pt) <= 100000000000", name="bounds"),
    CheckConstraint("(method = 'opening') = is_opening", name="opening_method"),
    UniqueConstraint("id", "service_id"),
)
Index("ix_expenses_service_date", expenses.c.service_id, expenses.c.business_date)
Index("ix_expenses_created_by", expenses.c.created_by)
Index("ix_expenses_client", expenses.c.client_id)

# =====================================================================================  estimates
estimate_templates = Table(
    "estimate_templates", metadata,
    Column("id", Integer, primary_key=True),
    Column("code", String(40), nullable=False),
    Column("version", Integer, nullable=False),
    Column("name_ar", String(120), nullable=False),
    Column("name_en", String(120), nullable=False),
    Column("is_active", Boolean, nullable=False, server_default="true"),
    Column("created_at", TSZ, nullable=False, server_default=NOW),
    UniqueConstraint("code", "version"),
)

estimate_template_lines = Table(
    "estimate_template_lines", metadata,
    Column("id", Integer, primary_key=True),
    Column("template_id", Integer, ForeignKey("estimate_templates.id"), nullable=False),
    Column("line_no", SmallInteger, nullable=False),
    Column("category_id", Integer, ForeignKey("expense_categories.id"), nullable=True),
    Column("description_ar", String(200), nullable=False),
    Column("description_en", String(200), nullable=False),
    Column("unit", String(20), nullable=False, server_default=""),
    Column("default_unit_rate_pt", BigInteger, nullable=True),
    Column("supervision_eligible", Boolean, nullable=False, server_default="true"),
    UniqueConstraint("template_id", "line_no"),
)

estimates = Table(
    "estimates", metadata,
    Column("id", Integer, primary_key=True),
    Column("client_id", Integer, nullable=False),
    Column("service_id", Integer, nullable=False),
    Column("service_type_code", String(30), nullable=False, server_default="execution"),
    Column("template_id", Integer, ForeignKey("estimate_templates.id"), nullable=True),
    Column("version", Integer, nullable=False),
    Column("status", String(12), nullable=False, server_default="draft"),
    Column("title", String(160), nullable=False, server_default=""),
    Column("notes", Text, nullable=False, server_default=""),
    Column("accepted_by", Integer, ForeignKey("users.id"), nullable=True),
    Column("accepted_at", TSZ, nullable=True),
    Column("row_version", Integer, nullable=False, server_default="1"),
    *_created(),
    ForeignKeyConstraint(["service_id", "client_id", "service_type_code"],
                         ["services.id", "services.client_id", "services.service_type_code"]),
    CheckConstraint("service_type_code = 'execution'", name="execution_only"),
    CheckConstraint(_in("status", ESTIMATE_STATUSES), name="status"),
    UniqueConstraint("service_id", "version"),
)
Index("uq_estimates_one_accepted", estimates.c.service_id, unique=True, postgresql_where=text("status = 'accepted'"))

estimate_lines = Table(
    "estimate_lines", metadata,
    Column("id", Integer, primary_key=True),
    Column("estimate_id", Integer, ForeignKey("estimates.id"), nullable=False),
    Column("line_no", SmallInteger, nullable=False),
    Column("category_id", Integer, ForeignKey("expense_categories.id"), nullable=True),
    Column("description", String(200), nullable=False),
    Column("unit", String(20), nullable=False, server_default=""),
    Column("quantity", Numeric(14, 3), nullable=True),
    Column("unit_rate_pt", BigInteger, nullable=True),
    Column("lump_sum_pt", BigInteger, nullable=True),
    Column("supervision_eligible", Boolean, nullable=False, server_default="true"),
    Column("notes", String(300), nullable=False, server_default=""),
    CheckConstraint("(quantity IS NOT NULL AND unit_rate_pt IS NOT NULL AND lump_sum_pt IS NULL "
                    "AND quantity >= 0 AND unit_rate_pt >= 0) OR "
                    "(lump_sum_pt IS NOT NULL AND quantity IS NULL AND unit_rate_pt IS NULL AND lump_sum_pt >= 0) OR "
                    "(lump_sum_pt IS NULL AND quantity IS NULL AND unit_rate_pt IS NULL)", name="qty_xor_lump"),
    UniqueConstraint("estimate_id", "line_no"),
)

# =====================================================================================  settlement
suppliers = Table(
    "suppliers", metadata,
    Column("id", Integer, primary_key=True),
    Column("name", String(160), nullable=False),
    Column("kind", String(12), nullable=False, server_default="supplier"),
    Column("phone", String(40), nullable=False, server_default=""),
    Column("notes", Text, nullable=False, server_default=""),
    Column("is_active", Boolean, nullable=False, server_default="true"),
    *_created(),
    CheckConstraint(_in("kind", SUPPLIER_KINDS), name="kind"),
)

supplier_obligations = Table(
    "supplier_obligations", metadata,
    Column("id", BigInteger, primary_key=True),
    Column("client_id", Integer, nullable=False),
    Column("service_id", Integer, nullable=False),
    Column("service_type_code", String(30), nullable=False, server_default="execution"),
    Column("supplier_id", Integer, ForeignKey("suppliers.id"), nullable=False),
    Column("category_id", Integer, nullable=True),
    Column("description", String(200), nullable=False, server_default=""),
    Column("amount_pt", BigInteger, nullable=False),
    Column("approved_on", Date, nullable=False),
    Column("supervision_eligible", Boolean, nullable=False, server_default="true"),
    Column("client_borne", Boolean, nullable=False, server_default="true"),
    Column("entry_type", String(10), nullable=False, server_default="original"),
    Column("reverses_id", BigInteger, ForeignKey("supplier_obligations.id"), nullable=True, unique=True),
    Column("reason", Text, nullable=False, server_default=""),
    Column("idempotency_key", String(64), nullable=True, unique=True),
    Column("created_by", Integer, ForeignKey("users.id"), nullable=False),
    Column("created_at", TSZ, nullable=False, server_default=NOW),
    ForeignKeyConstraint(["service_id", "client_id", "service_type_code"],
                         ["services.id", "services.client_id", "services.service_type_code"]),
    ForeignKeyConstraint(["category_id", "service_type_code"],
                         ["expense_categories.id", "expense_categories.service_type_code"]),
    CheckConstraint("service_type_code = 'execution'", name="execution_only"),
    CheckConstraint(_in("entry_type", ENTRY_TYPES), name="entry_type"),
    CheckConstraint("(entry_type = 'original' AND amount_pt > 0 AND reverses_id IS NULL) OR "
                    "(entry_type = 'reversal' AND amount_pt < 0 AND reverses_id IS NOT NULL)", name="sign"),
    CheckConstraint("abs(amount_pt) <= 100000000000", name="bounds"),
    UniqueConstraint("id", "service_id"),
)
Index("ix_supplier_obligations_service", supplier_obligations.c.service_id)
Index("ix_supplier_obligations_supplier", supplier_obligations.c.supplier_id)

# Links a posted daily expense (the ONLY cash outflow) to an approved obligation.
supplier_payment_allocations = Table(
    "supplier_payment_allocations", metadata,
    Column("id", BigInteger, primary_key=True),
    Column("obligation_id", BigInteger, nullable=False),
    Column("expense_id", BigInteger, nullable=False),
    Column("service_id", Integer, nullable=False),
    Column("amount_pt", BigInteger, nullable=False),
    Column("entry_type", String(10), nullable=False, server_default="original"),
    Column("reverses_id", BigInteger, ForeignKey("supplier_payment_allocations.id"), nullable=True, unique=True),
    Column("reason", Text, nullable=False, server_default=""),
    Column("created_by", Integer, ForeignKey("users.id"), nullable=False),
    Column("created_at", TSZ, nullable=False, server_default=NOW),
    ForeignKeyConstraint(["obligation_id", "service_id"], ["supplier_obligations.id", "supplier_obligations.service_id"]),
    ForeignKeyConstraint(["expense_id", "service_id"], ["expenses.id", "expenses.service_id"]),
    CheckConstraint(_in("entry_type", ENTRY_TYPES), name="entry_type"),
    CheckConstraint("(entry_type = 'original' AND amount_pt > 0 AND reverses_id IS NULL) OR "
                    "(entry_type = 'reversal' AND amount_pt < 0 AND reverses_id IS NOT NULL)", name="sign"),
)
Index("ix_supplier_payment_allocations_obligation", supplier_payment_allocations.c.obligation_id)
Index("ix_supplier_payment_allocations_expense", supplier_payment_allocations.c.expense_id)

# =====================================================================================  audit
audit_events = Table(
    "audit_events", metadata,
    Column("id", BigInteger, primary_key=True),
    Column("seq", BigInteger, nullable=False, unique=True),
    Column("occurred_at", TSZ, nullable=False),
    Column("actor_id", Integer, nullable=True),          # NULL = system / CLI
    Column("actor_role", String(10), nullable=False),     # admin | employee | client | system
    Column("action", String(60), nullable=False),
    Column("entity_type", String(40), nullable=False),
    Column("entity_id", String(40), nullable=True),
    Column("client_id", Integer, nullable=True),          # for per-client change history
    Column("reason", Text, nullable=False, server_default=""),
    Column("correlation_id", String(40), nullable=False, server_default=""),
    Column("before", JSONB, nullable=True),
    Column("after", JSONB, nullable=True),
    Column("needs_review", Boolean, nullable=False, server_default="false"),
    Column("prev_hash", String(64), nullable=False),
    Column("hash", String(64), nullable=False),
)
Index("ix_audit_events_client", audit_events.c.client_id, audit_events.c.seq)
Index("ix_audit_events_review", audit_events.c.seq, postgresql_where=text("needs_review"))
Index("ix_audit_events_actor", audit_events.c.actor_id)

audit_reviews = Table(
    "audit_reviews", metadata,
    Column("event_id", BigInteger, ForeignKey("audit_events.id"), primary_key=True),
    Column("reviewed_by", Integer, ForeignKey("users.id"), nullable=False),
    Column("reviewed_at", TSZ, nullable=False, server_default=NOW),
    Column("note", String(300), nullable=False, server_default=""),
)

# =====================================================================================  import
import_batches = Table(
    "import_batches", metadata,
    Column("id", Integer, primary_key=True),
    Column("source_name", String(200), nullable=False),
    Column("source_sha256", String(64), nullable=False),
    Column("status", String(12), nullable=False, server_default="dry_run"),
    Column("summary", JSONB, nullable=False, server_default=text("'{}'::jsonb")),
    Column("approved_by", Integer, ForeignKey("users.id"), nullable=True),
    Column("applied_at", TSZ, nullable=True),
    *_created(),
    CheckConstraint(_in("status", ("dry_run", "approved", "applied", "rolled_back", "failed")), name="status"),
)

import_rows = Table(
    "import_rows", metadata,
    Column("id", BigInteger, primary_key=True),
    Column("batch_id", Integer, ForeignKey("import_batches.id"), nullable=False),
    Column("sheet", String(60), nullable=False),
    Column("row_number", Integer, nullable=False),
    Column("fingerprint", String(64), nullable=False),
    Column("target_table", String(40), nullable=True),
    Column("target_id", BigInteger, nullable=True),
    Column("status", String(12), nullable=False),
    Column("message", String(300), nullable=False, server_default=""),
    CheckConstraint(_in("status", ("ok", "rejected", "duplicate", "skipped", "applied")), name="status"),
    UniqueConstraint("batch_id", "fingerprint"),
)
Index("uq_import_rows_applied_fingerprint", import_rows.c.fingerprint, unique=True,
      postgresql_where=text("status = 'applied'"))

# Tables whose posted rows may never be updated or deleted (enforced by triggers in the migration).
IMMUTABLE_TABLES = ("receipt_headers", "receipt_allocations", "expenses", "supplier_obligations",
                    "supplier_payment_allocations", "audit_events", "audit_reviews")
