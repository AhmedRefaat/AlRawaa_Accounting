# دفتر الشركة · Daftar — company ledger & client portal

Bilingual (Arabic RTL / English LTR) company ledger with a read-only client portal.
**Python 3.13 · Streamlit 1.69 · PostgreSQL (Neon) · SQLAlchemy Core · Alembic.**

Business rules come from `Docs/RA-system .txt`; the build contract is
`Docs/Download the architecture specification.md`; the look follows the HTML trial
`Docs/دفتر الشركة - نموذج تجريبي.html` (green navigation, cream workspace, summary cards, client cards,
service tabs, account panels, modal entry dialogs) — without its demo banner and quick-login buttons.

---

## What it does

| Area | Highlights |
|---|---|
| Dashboard | Summary cards, company result (estimated and realized bases), latest receipts/expenses |
| Clients | Directory + search by name / file number / plot (Arabic-normalized); immutable file numbers |
| Client file | One tab per service: independent account panel (cash balance, fee margin, outstanding fees, pass-through remaining), agreement versions (draft → approve, revisions need a reason), transactions, reversal-based corrections |
| Receipts | Split receipts across services/purposes (must balance — enforced by the database), void + replacement |
| Expenses | Per-service categories, funding (client money / our fees), own-expenses-only scope |
| Execution | Estimates from template (draft/accept/supersede), suppliers, obligations, payment links (a contractor payment is counted **once**), supervision fee on paid/approved basis |
| Company account | Overhead (reserved company file 1000) and company result |
| Admin | Employees & admins, per-module rights (view / create / edit / void(correct) / export), client scope (all current & future / named), section & field visibility, presets, live preview |
| Client portal | Client logs in with `c<file number>` and sees **only** his own published status / fees / receipts |
| Change log | Append-only, hash-chained audit log of every change; per-client history; integrity check |
| Review queue | Every change made by a non-admin account is flagged for the admin to review (informational — it does not block or undo the change) |
| Backups | Admin creates and downloads a backup ZIP from the app; verify a backup; CLI restore |
| Languages | Full Arabic & English, persisted per user, Arabic & Western digits accepted on input, numbers always shown with Western digits (1,234.50), EGP + Egyptian dates |
| Fun | Users whose name contains "fatma"/"fatama" (any case, Arabic فاطمة too) get balloons on sign-in 🎈 |

## Where are the account details (employees, admins, clients)?

* When an admin creates an employee/admin account, provisions a client, or resets a password, the app shows the
  **username and a random temporary password ONCE** in a dialog (copy it and hand it over securely).
* The database stores **only an Argon2id hash** — nobody (including admins and backups) can read a password later.
* The temporary password **expires after 24 hours** and **must be changed at first sign-in**.
* Lost password → admin opens *Users & permissions* → *Staff* or *Client logins* tab → pick the user (any employee,
  admin or client) → *Reset password* (asks for the admin's own password) → a new one-time temporary password is
  shown. All sessions of that user are revoked.
* Any signed-in user (admin, employee or client) can change their own password at any time under *My account*
  (current password + new password twice). This signs out their other browsers.
* The account list (username, name, role, active, last sign-in, scope) is on *Users & permissions*; a client's
  login username is also shown on *What clients see* and on the client file.

## Change log and review (cannot be removed)

* Every write goes through one path (`app/tx.py`) that records an audit event: who, when, what, before/after.
* Audit tables are **append-only** in PostgreSQL (triggers reject `UPDATE`/`DELETE`/`TRUNCATE`); events are
  **hash-chained**, so even a database owner who disables triggers is detected by *Activity log → Verify integrity*
  or `python -m scripts.verify_audit`.
* Ledger entries are never edited or deleted: corrections are reversal entries with a mandatory reason.
* Changes by employee/client accounts appear in *Review changes*; marking them reviewed is itself logged.

## Projects and team notes

* **Projects** – a client can have several projects. Each is *Single service* (exactly one service account) or
  *Complete project* (all or part of the client's services) and has a status: Planned, Started, On hold,
  Waiting for client, Waiting for authority, Done, Cancelled. Only admins create/rename projects, change the
  status or move services (client file → *Projects* → *Manage project*). The same service type may be opened twice
  for a client only in different projects; tabs and pickers then read "Design · Villa". Balances stay per service —
  moving a service between projects never changes a figure. Clients see their projects and statuses in the portal
  (with the *status* publication flag).
* **Team notes** – staff with `comments` rights add notes on the client or on one project (client file → *Team
  notes*). The newest note is shown at the top of the file and on the directory card so the team sees where things
  stand. Authors edit their own notes; the author or an admin hides one. Nothing is deleted: the old text stays in
  the activity log, and employee notes appear in *Review changes*. Notes are never shown to clients.
* Migration `0003` adds both; existing employees who can read a client get `comments` read + create on the same
  clients. Run `alembic upgrade head` on Neon before deploying this version.

## Company expenses (admin only)

* Sidebar **مصروفات الشركة / Company expenses** (reserved company file 1000) — visible to admins only. Employees can
  neither see nor post company expenses; the `overhead` module can no longer be granted (migration `0004` removes
  any old employee grants).
* Categories: Rent, Fuel, Transportation, Supplies, Salaries, Electricity, Internet, Maintenance, Others. The admin
  adds more with **+ New category** (names must be unique; categories are never deleted because expenses use them).
* Each expense has a comment thread (**💬 Expense comments**): the note typed when recording, then any later admin
  comments with author and time. Comments are append-only (the database rejects edits/deletes) and every comment is
  also in the activity log. A wrong expense is voided with a reason, as before.
* Company expenses are deducted once in the company result and never appear in client accounts or the portal.
* Migration `0004` applies the category list, removes employee overhead grants and adds `expense_comments`.
  Run `alembic upgrade head` on Neon before deploying this version.

## Search and project codes

* **Project code** – every project gets an automatic code `<file number>-<n>` (e.g. `1001-2`), shown on the project
  card. Admins may change it in *Manage project* (or type one when creating); codes are unique regardless of
  letter case, have no spaces (≤ 40 chars) and Arabic digits are stored as 0-9. A taken code shows
  "already used by another project".
* **Search** – sidebar **بحث / Search** plus a quick-search box at the top of every staff page. One box finds
  clients (name, file number, land/plot number), projects (name, code), service accounts (service name) and team
  notes (text). Hamza/alef forms, ة/ه, ى/ي, diacritics and Arabic vs Western digits are ignored; several words
  narrow the result (e.g. `محمد تصميم`). **Open** goes to the client file focused on the hit (service tab selected,
  project card or note scrolled to and highlighted).
* Results are filtered by the user's permissions inside the database query: only clients the user can read, notes
  only with `comments` read, never the company account; client logins cannot search.
* Migration `0005` adds `projects.code` (back-filled for existing projects), the `daftar_fold()` search function and
  trigram indexes (`pg_trgm`, available on Neon; skipped with a warning if the extension cannot be created).
  Run `alembic upgrade head` on Neon before deploying this version.

## Importing the company workbook (one-off, private)

The importer is mapped to the owner's real workbook (`حسابات الشركة - خاص بالإدارة.xlsx`). Migration `0006` adds the
workbook's expense items (excavation-permit fees, road occupancy, debris contract, gratuities, …). Rehearse on a
local DB or a Neon branch first; the workbook and the reports in `data/` are git-ignored and must never be committed.

```powershell
$f = (Get-ChildItem Docs\*.xlsx)[0].FullName           # Arabic file names are safest passed this way
$env:DATABASE_URL = "<direct Neon URL or local URL>"
.\.venv\Scripts\python -m scripts.import_workbook $f --inventory
.\.venv\Scripts\python -m scripts.import_workbook $f --dry-run --actor admin --report-dir data\import
# review data\import\batch_N_discrepancies.csv and batch_N_reconciliation.csv, fix the workbook, dry-run again
.\.venv\Scripts\python -m scripts.import_workbook $f --apply N --approved-by admin --allow-production
```

What is imported: clients, services, agreements (as **drafts** to approve in the app), client payments and daily
expenses. Pre-numbered empty rows are skipped; rows without a date, a file number or a chosen service
(`محتاج تحديد`) are rejected and listed so they can be fixed in the workbook or entered in the app. Execution
estimates/settlements (`مقايسات التنفيذ`, `تصفية التنفيذ`) are entered in the app; report sheets are only compared.

## App logo (admin only)

Hover the logo at the top of the sidebar → a 📌 appears (always visible on touch screens) → choose a PNG, JPG,
WEBP or GIF up to 5 MB → *Save logo*. The image is re-encoded and downscaled to 256 px with Pillow (SVG is
refused), stored in the `app_settings` table (so it survives Streamlit Cloud restarts and is part of backups),
shown on the sidebar and the login page, and audited as `branding.logo_changed`. *Restore default* brings back
the bundled default logo (`assets/logo/default.png`, a 256 px copy of `Designer-4.png`) (`branding.logo_reset`). Code: `app/branding.py`.

## Profile pictures

Every user sets their own picture under *My account → Profile picture*; an admin can set anyone's under
*Users & permissions → choose the user → Profile*. Same checks as the logo (re-encoded to a 160 px PNG), stored
in `app_settings['avatar:<user id>']` (so it is in backups) and audited as `user.avatar_changed` /
`user.avatar_removed`. Without a picture the sidebar shows the name's first letter. From a terminal (VPN off):
`powershell -ExecutionPolicy Bypass -File scripts\set_avatar.ps1 -Username batota -Image path\to\photo.png`.

## Project layout

```
streamlit_app.py            entry point: page registry, green sidebar, session checks
app/                        config, db, models (schema), tx (write path + audit), permissions, auth, accounts,
                            ledger, settlement, reports, search, projects, company, audit, backup, money, i18n,
                            catalog, branding, logging_config
app/ui/                     pages (dashboard, clients, search, projects, receipts, expenses, estimates,
                            settlement, overhead, admin, audit, client_portal, account, login, common)
app/locales/                ar*.json / en*.json   (key parity is tested)
app/styles/                 daftar.css, rtl.css, ltr.css
alembic/versions/           0001 schema, 0002 triggers/invariants/seed, 0003 projects/notes,
                            0004 company expenses, 0005 project codes + search, 0006 workbook expense items,
                            0007 DB-level timeouts (Neon pooled URLs get no startup options)
scripts/                    bootstrap_admin, seed_demo, import_workbook, backup_db, restore_db, verify_audit
tests/unit, integration, e2e
Docs/                       RUNBOOK, PERMISSIONS, ASSUMPTIONS, DEPLOY_CHECKLIST, reconciliation_template.csv,
                            evidence/ (screenshots vs. the HTML trial)
```

## Run locally

Requirements: Python 3.13 and PostgreSQL 15+ (local) or a Neon branch.
Configuration: environment variables or `.streamlit/secrets.toml` (copy `.streamlit/secrets.toml.example`).

### Windows PowerShell

```powershell
py -3.13 -m venv .venv
.\.venv\Scripts\python -m pip install -r requirements-dev.txt
$env:MIGRATION_DATABASE_URL = "postgresql://postgres@127.0.0.1:5432/daftar_dev"
.\.venv\Scripts\python -m alembic upgrade head
$env:DATABASE_URL = $env:MIGRATION_DATABASE_URL; $env:APP_ENV = "development"
.\.venv\Scripts\python -m scripts.bootstrap_admin --username owner --full-name "Owner Name"   # password prompt
.\.venv\Scripts\python -m scripts.seed_demo          # optional SYNTHETIC data (refused on production)
.\.venv\Scripts\python -m streamlit run streamlit_app.py
```

### POSIX (bash / zsh)

```bash
python3.13 -m venv .venv
.venv/bin/python -m pip install -r requirements-dev.txt
export MIGRATION_DATABASE_URL="postgresql://postgres@127.0.0.1:5432/daftar_dev"
.venv/bin/python -m alembic upgrade head
export DATABASE_URL="$MIGRATION_DATABASE_URL" APP_ENV=development
.venv/bin/python -m scripts.bootstrap_admin --username owner --full-name "Owner Name"
.venv/bin/python -m scripts.seed_demo
.venv/bin/python -m streamlit run streamlit_app.py
```

Note: a browser refresh keeps you signed in. The random session handle is also kept in a first-party cookie
(`daftar_session`, SameSite=Lax, Secure on HTTPS) that expires after `SESSION_IDLE_MINUTES` (default 10) without
activity; the server re-validates it on every request (idle, 8 h absolute limit, revocation, deactivation).

## Tests

Unit tests run anywhere; integration and browser tests need a **disposable** PostgreSQL server (the suite creates
and drops its own databases named after the URL).

```powershell
$env:DAFTAR_TEST_DATABASE_URL = "postgresql://postgres@127.0.0.1:55432/daftar_test"
.\.venv\Scripts\python -m pytest tests\unit tests\integration -q        # unit + real PostgreSQL
.\.venv\Scripts\python -m playwright install chromium                    # once
.\.venv\Scripts\python -m pytest tests\e2e -q                            # browser flows (AR/EN, roles, mobile)
```

```bash
export DAFTAR_TEST_DATABASE_URL=postgresql://postgres@127.0.0.1:55432/daftar_test
.venv/bin/python -m pytest tests/unit tests/integration -q
.venv/bin/python -m playwright install chromium && .venv/bin/python -m pytest tests/e2e -q
```

## Operations

Use the Neon **direct** URL in `MIGRATION_DATABASE_URL` for these:

| Command | Purpose |
|---|---|
| `python -m scripts.bootstrap_admin --username U --full-name "N"` | first admin (refuses if one exists) |
| `python -m scripts.bootstrap_admin --recover U` | reset a locked-out admin, revoke its sessions |
| `python -m scripts.set_avatar --username U --image F` | set a user's profile picture |
| `python -m scripts.backup_db --out backups/` | backup ZIP (no password hashes) |
| `python -m scripts.restore_db FILE.zip [--dry-run]` | restore into an empty, migrated database only |
| `python -m scripts.verify_audit` | verify the audit hash chain (exit 1 if broken) |
| `python -m scripts.seed_demo` | synthetic demo data (never on production) |
| `python -m scripts.import_workbook WB.xlsx --inventory / --dry-run / --apply ID --approved-by U` | one-off, admin-approved workbook migration |

Backups from the app: *Backups* page (admin only) → *Create backup* → download the ZIP; *Verify* checks a ZIP.
Restored accounts have no usable password; the admin recovers with `bootstrap_admin --recover` and re-issues
temporary passwords. Neon point-in-time restore remains the primary disaster-recovery tool — see `Docs/RUNBOOK.md`.

## Deploy: GitHub → Streamlit Community Cloud → Neon

1. **Neon**: create the project (region near Egypt, e.g. `eu-central-1`) and database `daftar`; note the **pooled**
   URL (app) and the **direct** URL (migrations), both with `sslmode=require`.
2. **Schema + first admin** (from your machine, VPN off; the connection string is asked for with hidden input
   and never saved): `powershell -ExecutionPolicy Bypass -File scripts\setup_production_db.ps1`
   (runs `alembic upgrade head`, `scripts.bootstrap_admin`, `scripts.verify_audit`).
   **Workbook data**: `powershell -ExecutionPolicy Bypass -File scripts\import_production_data.ps1`
   (dry run → review `data\import\*.csv` → type `APPLY` → totals + audit check; safe to re-run).
3. **GitHub**: push this folder to a **private** repository (the `.gitignore` excludes secrets, logs, backups,
   workbooks, evidence of real data).
4. **Streamlit Community Cloud**: New app → repo `AhmedRefaat/AlRawaa_Accounting`, branch `deploy_branch` → main file `streamlit_app.py` → Python 3.13 →
   *Settings → Secrets* (placeholders only shown here):

   ```toml
   DATABASE_URL = "postgresql://<app_user>:<password>@<endpoint>-pooler.<region>.aws.neon.tech/daftar?sslmode=require"
   APP_ENV = "production"
   LOG_LEVEL = "INFO"
   ```
5. Smoke-test and sign off using `Docs/DEPLOY_CHECKLIST.md`. For every release: backup → migrate staging →
   smoke → migrate production → redeploy → `verify_audit`.

**Do not load real records** until the owner signs off permissions (`Docs/PERMISSIONS.md`), the accounting
assumptions (`Docs/ASSUMPTIONS.md`), the workbook reconciliation (`Docs/reconciliation_template.csv`), site
privacy, and a restore rehearsal (`Docs/RUNBOOK.md`).
