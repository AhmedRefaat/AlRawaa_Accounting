# Daftar – Permissions

Source of truth: `app/permissions.py` (pure functions; UI and services call the same checks). Enforcement is
server-side on every read and write; the UI only hides what the server would refuse anyway.

## Roles

| Role | Description |
|---|---|
| `admin` | Every right on every client, company expenses (company account, admin only), users, permissions, publication, backups, review queue, audit verification. |
| `employee` | **Default deny.** Only the module actions granted, only for clients in scope. |
| `client` | Portal login `c<file_number>`: read-only, publication-filtered statement of **their own** file. No module rights. |

## Actions per module (employees)

`R` read · `C` create · `E` edit (drafts / master data) · `X` correct (void, reverse, replace, approve/accept a
revision) · `D` export (CSV). Each action is a separate switch; any write or export **requires read** on the same
module. `–` = action does not exist for that module.

| Module | R | C | E | X | D | Covers |
|---|---|---|---|---|---|---|
| clients | ✓ | ✓ | ✓ | – | ✓ | file no., name, plot, service list; **C = create client files** |
| contact | ✓ | – | ✓ | – | – | mobile, location |
| status | ✓ | – | ✓ | – | – | published service status / note for the client |
| agreements | ✓ | ✓ | ✓ | ✓ | – | fees / supervision terms; **C also = open a service**; X = approve a version |
| fees_received | ✓ | ✓ | – | ✓ | ✓ | receipt allocations with purpose *fees* |
| pass_through | ✓ | ✓ | – | ✓ | ✓ | receipt allocations *pass_through* and *execution* funds |
| expenses | ✓ | ✓ | – | ✓ | ✓ | client expenses (record scope own/all) |
| cash | ✓ | – | – | – | – | service cash balance |
| fee_margin | ✓ | – | – | – | ✓ | entitlement, outstanding fees, margin |
| estimates | ✓ | ✓ | ✓ | ✓ | ✓ | estimate drafts; X = accept a revision |
| settlement | ✓ | ✓ | – | ✓ | ✓ | suppliers, obligations, payment links |
| comments | ✓ | ✓ | – | – | – | staff notes on the client / a project (never shown to clients). Only the author edits their own note; the author or an admin hides it (no delete; old text stays in the audit log) |

Projects (grouping a client's services + project status) are visible to everyone who can read the client file,
but creating/renaming projects, changing their status and moving services between projects is **admin only**.
Employees with `agreements.C` may choose an existing project when opening a service.

A split receipt needs `C` on **every** module its allocation purposes map to (`fees` → fees_received,
`pass_through`/`execution` → pass_through). Corrections are reversals/replacements with a reason; nothing posted
is edited in place or deleted.

## Scopes

* **Client scope** – `all` (every current **and future** client) or `named` (explicit list). The company account
  (company expenses) is never in client scope and is **admin only** — it cannot be granted to employees.
* **Default grant vs per-client override** – a default applies to every client in scope; an override for
  (client, module) **replaces** the default for that client (missing actions = deny).
* **Record scope** – `own` | `all`, only for `expenses`. `own` = the user sees/corrects only rows
  they created (e.g. Khalid records expenses and sees only his own).
* Changes to scope/grants are atomic, audited (before/after) and take effect on the user's next page run. The
  admin editor has an *effective access preview* computed by the same function used for enforcement.
* **Search** uses the same rules inside its SQL: a hit (client, project, service account, note) appears only for
  clients where the user has `clients.R`; note hits additionally need `comments.R`; hidden notes and the company
  account never appear; client logins cannot search. Project codes are changed by admins only.

## Presets (conveniences only – they just fill the grant form)

| Preset | Grants |
|---|---|
| viewer | R on clients, contact, status, agreements, fees_received, pass_through, expenses, cash, estimates, settlement, comments |
| editor | clients R/E, contact R/E, status R/E, agreements R/C/E, fees_received R/C, pass_through R/C, expenses R/C, cash R, estimates R/C/E, settlement R/C, comments R/C |
| expense_recorder | clients R, expenses R/C with record scope **own** |

No preset includes `correct`, `export`, or `fee_margin`; grant those explicitly. Company expenses
(categories, posting, voiding, comments, company result) are admin only and cannot be granted.

## Who can create what

| Thing | Who |
|---|---|
| Client file (+ its portal login, atomically) | admin; employee with scope **all** and `clients.C` (named-scope staff could not see the new client afterwards, so it is refused) |
| Service on a client | admin; employee with `agreements.C` on that client |
| Approve agreement version / accept estimate revision | admin; employee with `agreements.X` / `estimates.X` on that client |
| Suppliers (shared master data) | admin; employee with `settlement.C` on at least one client |
| Users, grants, scope, portal publication, password resets, backups, opening balances | admin only (sensitive actions re-ask the admin password) |

## Client portal publication flags

Per client override, falling back to the global default (`app_settings.portal_defaults`).

| Flag | Default | Shows |
|---|---|---|
| status | on | service status + public note, and the client's projects with their status |
| agreed_fees | on | agreed fee / supervision rate |
| fees_received | on | fees received |
| fees_outstanding | on | outstanding fees |
| receipts_list | on | list of their receipts |
| pass_through | off | pass-through funds and their use |
| expenses | off | expense lines |
| execution | off | execution funds / settlement summary |

Staff-only notes, suppliers' internal data, margins, other clients and overhead are never published.

## Review queue

Every change made by an **employee or client** account is written to the audit trail with `needs_review`. The
admin's *Review changes* page lists them per client; marking an item reviewed only records *who saw it when*
(`audit_reviews`). It never approves, blocks or undoes the change – corrections are separate, audited reversals.
