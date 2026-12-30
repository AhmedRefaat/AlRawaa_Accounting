"""
Authorization model (contract §5) — default deny, evaluated on the server for every read and write.

Vocabulary
----------
* **Module** — a business area that is also a *field group* (what you may see) and an *action set*
  (what you may do). See :data:`MODULES` for the actions that apply to each module.
* **Action** — ``read`` | ``create`` | ``edit`` (drafts / master data) | ``correct`` (void, replace,
  approve revisions) | ``export``. Every action is a separate switch; none implies another, except that
  any write needs ``read`` on the same module (enforced when grants are saved).
* **Client scope** — ``all`` (every current *and future* client) or ``named`` (explicit list).
  The company account (overhead) is never part of client scope; only the ``overhead`` module reaches it.
* **Default grant vs override** — a grant with ``client_id = NULL`` applies to every client in scope; a
  per-client override *replaces* the default for that module on that client (missing actions = deny).
* **Record scope** — ``own`` | ``all`` for ``expenses``/``overhead`` (own = rows the user created).

Admins hold every right. Client (portal) accounts hold none of these: they only receive the
read-only, publication-filtered statement built in ``app.reports.portal_statement``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterable, Mapping

ACTIONS = ("read", "create", "edit", "correct", "export")

# module -> actions that make sense for it (UI only shows these switches; saving others is rejected)
MODULES: dict[str, tuple[str, ...]] = {
    "clients": ("read", "create", "edit", "export"),        # file no., name, plot, service list
    "contact": ("read", "edit"),                            # mobile + location
    "status": ("read", "edit"),                             # published service status / client note
    "agreements": ("read", "create", "edit", "correct"),    # fees / supervision terms; correct = approve
    "fees_received": ("read", "create", "correct", "export"),
    "pass_through": ("read", "create", "correct", "export"),  # client funds for fees/expenses + execution funds
    "expenses": ("read", "create", "correct", "export"),
    "cash": ("read",),                                       # service cash balance
    "fee_margin": ("read", "export"),                        # entitlement, outstanding fees, margin
    "estimates": ("read", "create", "edit", "correct", "export"),  # correct = accept a revision
    "settlement": ("read", "create", "correct", "export"),   # suppliers, obligations, payment links
    "comments": ("read", "create"),                         # staff comments/reminders (own ones editable)
    "overhead": ("read", "create", "correct", "export"),     # company account (separate scope)
}
RECORD_SCOPED = ("expenses", "overhead")
CLIENT_MODULES = tuple(k for k in MODULES if k != "overhead")

# Which receipt-purpose belongs to which module.
PURPOSE_MODULE = {"fees": "fees_received", "pass_through": "pass_through", "execution": "pass_through"}


@dataclass(frozen=True)
class Grant:
    read: bool = False
    create: bool = False
    edit: bool = False
    correct: bool = False
    export: bool = False
    record_scope: str = "all"

    def has(self, action: str) -> bool:
        return bool(getattr(self, action, False))

    @classmethod
    def of(cls, actions: Iterable[str], record_scope: str = "all") -> "Grant":
        acts = set(actions)
        return cls(**{a: a in acts for a in ACTIONS}, record_scope=record_scope)

    def actions(self) -> tuple[str, ...]:
        return tuple(a for a in ACTIONS if self.has(a))


NO_GRANT = Grant()
FULL_GRANT = Grant(True, True, True, True, True, "all")

# Named conveniences only (contract: presets are not special permissions).
PRESETS: dict[str, dict[str, Grant]] = {
    "viewer": {mod: Grant.of(["read"]) for mod in
               ("clients", "contact", "status", "agreements", "fees_received", "pass_through", "expenses", "cash",
                "estimates", "settlement", "comments")},
    "editor": {
        "clients": Grant.of(["read", "edit"]), "contact": Grant.of(["read", "edit"]),
        "status": Grant.of(["read", "edit"]), "agreements": Grant.of(["read", "create", "edit"]),
        "fees_received": Grant.of(["read", "create"]), "pass_through": Grant.of(["read", "create"]),
        "expenses": Grant.of(["read", "create"]), "cash": Grant.of(["read"]),
        "estimates": Grant.of(["read", "create", "edit"]), "settlement": Grant.of(["read", "create"]),
        "comments": Grant.of(["read", "create"]),
    },
    # RA-system example "Khalid": sees minimum identifiers and records/sees his own expenses only.
    "expense_recorder": {
        "clients": Grant.of(["read"]),
        "expenses": Grant.of(["read", "create"], record_scope="own"),
    },
}


def validate_grant(module: str, grant: Grant) -> None:
    """Reject actions that do not apply to the module, writes without read, and bad record scopes."""
    if module not in MODULES:
        raise ValueError(f"unknown module {module}")
    allowed = set(MODULES[module])
    extra = set(grant.actions()) - allowed
    if extra:
        raise ValueError(f"actions {sorted(extra)} not valid for {module}")
    if any(grant.has(a) for a in ("create", "edit", "correct", "export")) and not grant.read:
        raise ValueError(f"{module}: write/export requires read")
    if grant.record_scope not in ("own", "all"):
        raise ValueError("record_scope")
    if grant.record_scope == "own" and module not in RECORD_SCOPED:
        raise ValueError(f"{module}: record scope 'own' not supported")


@dataclass(frozen=True)
class Principal:
    """The authenticated user plus everything needed to answer "may they …?" without more queries."""

    id: int
    username: str
    full_name: str
    role: str                                  # admin | employee | client
    lang: str = "ar"
    client_id: int | None = None               # portal accounts only
    client_scope: str = "named"                # employees: all | named
    scoped_clients: frozenset[int] = frozenset()
    defaults: Mapping[str, Grant] = field(default_factory=dict)              # module -> grant
    overrides: Mapping[tuple[int, str], Grant] = field(default_factory=dict)  # (client_id, module) -> grant
    company_client_id: int | None = None
    must_change_password: bool = False

    # ---------------------------------------------------------------- role helpers
    @property
    def is_admin(self) -> bool:
        return self.role == "admin"

    @property
    def is_employee(self) -> bool:
        return self.role == "employee"

    @property
    def is_client(self) -> bool:
        return self.role == "client"

    @property
    def is_staff(self) -> bool:
        return self.role in ("admin", "employee")

    # ---------------------------------------------------------------- scope
    def in_scope(self, client_id: int | None) -> bool:
        """Is the client inside this staff member's client scope? (company is never 'in scope')."""
        if client_id is None:
            return False
        if self.is_admin:
            return True
        if not self.is_employee or client_id == self.company_client_id:
            return False
        return self.client_scope == "all" or client_id in self.scoped_clients

    def scope_filter(self) -> frozenset[int] | None:
        """``None`` = all clients (admin / all-scope); otherwise the explicit allowed set for SQL ``IN``."""
        if self.is_admin or (self.is_employee and self.client_scope == "all"):
            return None
        if self.is_employee:
            return self.scoped_clients
        return frozenset()

    # ---------------------------------------------------------------- grants
    def grant(self, module: str, client_id: int | None = None) -> Grant:
        """Effective grant for ``module`` on ``client_id`` (None = the default grant)."""
        if self.is_admin:
            return FULL_GRANT
        if not self.is_employee or module not in MODULES:
            return NO_GRANT
        if module == "overhead":
            # Company scope is separate from client scope: only the default overhead grant counts.
            return self.defaults.get("overhead", NO_GRANT)
        if client_id is not None:
            if not self.in_scope(client_id):
                return NO_GRANT
            override = self.overrides.get((client_id, module))
            if override is not None:
                return override
        return self.defaults.get(module, NO_GRANT)

    def allows(self, module: str, action: str, client_id: int | None = None) -> bool:
        """
        May the user perform ``action`` in ``module`` on ``client_id``?

        With ``client_id=None`` the question is "on at least one client in scope" — used to decide
        whether to show a menu entry or button at all; every operation re-checks with the real id.
        """
        if self.is_admin:
            return True
        if not self.is_employee or action not in MODULES.get(module, ()):
            return False
        if module == "overhead":
            return self.grant("overhead").has(action)
        if client_id is not None:
            return self.grant(module, client_id).has(action)
        if self.defaults.get(module, NO_GRANT).has(action) and (self.client_scope == "all" or self.scoped_clients):
            return True
        return any(g.has(action) for (cid, mod), g in self.overrides.items() if mod == module and self.in_scope(cid))

    def record_scope(self, module: str, client_id: int | None = None) -> str:
        """``own`` or ``all`` for record-scoped modules (expenses / overhead)."""
        if self.is_admin:
            return "all"
        return self.grant(module, client_id).record_scope

    def clients_where(self, module: str, action: str, candidate_ids: Iterable[int]) -> list[int]:
        """Filter ``candidate_ids`` down to clients where the action is allowed (keeps order)."""
        return [cid for cid in candidate_ids if self.allows(module, action, cid)]

    def can_create_clients(self) -> bool:
        # A new client is only reachable afterwards by all-scope staff (named scope would hide it).
        return self.is_admin or (self.is_employee and self.client_scope == "all"
                                 and self.defaults.get("clients", NO_GRANT).create)

    def can_see_company_result(self) -> bool:
        """Company result = fee margin of ALL services − overhead, so it needs both, across all clients."""
        return self.is_admin or (self.allows("overhead", "read") and self.client_scope == "all"
                                 and self.defaults.get("fee_margin", NO_GRANT).read
                                 and not any(m == "fee_margin" for (_, m) in self.overrides))


def describe_access(p: Principal, client_ids: Iterable[int]) -> dict[str, object]:
    """
    Effective-access preview for the admin permission editor: for each module, the default actions and
    any per-client differences. Pure function so the preview always matches enforcement.
    """
    out: dict[str, object] = {"scope": p.client_scope, "clients": sorted(p.scoped_clients), "modules": {}}
    for module in MODULES:
        default = p.grant(module)
        diffs = {}
        if module != "overhead":
            for cid in client_ids:
                g = p.grant(module, cid)
                if g != default and p.in_scope(cid):
                    diffs[cid] = g.actions()
        out["modules"][module] = {"default": default.actions(), "record_scope": default.record_scope,
                                  "per_client": diffs}
    return out
