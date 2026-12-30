# Daftar – Operations runbook

Audience: the system operator (developer / IT helper of the owner). Commands are given for **Windows
PowerShell** and **POSIX shells** (bash/zsh). All scripts run from the repository root and never print
secrets. Every write they do is audited (system actor or the named admin).

| Variable | Where | Purpose |
|---|---|---|
| `DATABASE_URL` | Streamlit secrets / local env | Neon **pooled** endpoint (`…-pooler…`), app runtime role |
| `MIGRATION_DATABASE_URL` | your shell only | Neon **direct** endpoint, owner role – Alembic, bootstrap, backup/restore, import |
| `APP_ENV` | secrets / env | `production` (default when missing) · `staging` · `development` |
| `DAFTAR_TEST_DATABASE_URL` | your shell only | throw-away local PostgreSQL for the test suite |

> Never put `MIGRATION_DATABASE_URL` into the Streamlit Cloud secrets, never commit `.streamlit/secrets.toml`,
> `.env*`, workbooks, backups or import reports (see `.gitignore`).

## 1. Local development

PowerShell:

```powershell
py -3.13 -m venv .venv
.\.venv\Scripts\python -m pip install -r requirements-dev.txt
Copy-Item .streamlit\secrets.toml.example .streamlit\secrets.toml   # then edit: local DATABASE_URL, APP_ENV="development"
$env:MIGRATION_DATABASE_URL = "postgresql://postgres@127.0.0.1:5432/daftar_dev"
.\.venv\Scripts\alembic upgrade head
.\.venv\Scripts\python -m scripts.bootstrap_admin --username owner --full-name "Owner Name"
$env:APP_ENV = "development"; .\.venv\Scripts\python -m scripts.seed_demo   # optional synthetic data
.\.venv\Scripts\streamlit run streamlit_app.py
```

POSIX:

```bash
python3.13 -m venv .venv
.venv/bin/python -m pip install -r requirements-dev.txt
cp .streamlit/secrets.toml.example .streamlit/secrets.toml          # then edit
export MIGRATION_DATABASE_URL="postgresql://postgres@127.0.0.1:5432/daftar_dev"
.venv/bin/alembic upgrade head
.venv/bin/python -m scripts.bootstrap_admin --username owner --full-name "Owner Name"
APP_ENV=development .venv/bin/python -m scripts.seed_demo
.venv/bin/streamlit run streamlit_app.py
```

`seed_demo` refuses on `APP_ENV=production` and on databases that already hold clients (`--force-nonprod`
overrides the second check only). It prints one-time temporary passwords for the demo logins once – dev only.

### Tests (real PostgreSQL)

```powershell
$env:DAFTAR_TEST_DATABASE_URL = "postgresql://postgres@127.0.0.1:55432/daftar_test"
.\.venv\Scripts\python -m pytest -q
```

```bash
DAFTAR_TEST_DATABASE_URL=postgresql://postgres@127.0.0.1:55432/daftar_test .venv/bin/python -m pytest -q
```

The harness migrates `<db>_tmpl` once and clones it per test; restore tests create/drop `<db>_restore`.

## 2. Migrations

* Always run Alembic with the **direct** endpoint (`MIGRATION_DATABASE_URL`); the pooled endpoint
  (PgBouncer transaction mode) does not support the session features migrations need.
* Order for every release: **backup → migrate staging → smoke test → migrate production → deploy app**.
  Migrations are additive/backward compatible so the old app version keeps working until the redeploy.

```powershell
$env:MIGRATION_DATABASE_URL = "<direct URL>"; .\.venv\Scripts\alembic current; .\.venv\Scripts\alembic upgrade head
```

```bash
MIGRATION_DATABASE_URL="<direct URL>" .venv/bin/alembic upgrade head
```

* Never edit an applied migration; add a new one. Never `downgrade` production – restore instead (§4).

## 3. Staging on a Neon branch

1. Neon console → *Branches* → *Create branch* from `main` (name `staging-YYYYMMDD`). The branch is an
   instant copy-on-write clone (includes data – treat it as confidential as production).
2. Copy its **direct** URL into `MIGRATION_DATABASE_URL`, run `alembic upgrade head`, then
   `python -m scripts.verify_audit`.
3. Point a *separate* Streamlit app (or local run with `APP_ENV=staging`) at its **pooled** URL and smoke test.
4. Delete the branch when done (it holds real data).

## 4. Backup and restore

Three independent layers – use all of them:

| Layer | What | When |
|---|---|---|
| Neon PITR | point-in-time restore inside the Neon history window (plan dependent) | accidental changes in the last days |
| `pg_dump --format=custom` | full physical-logical dump incl. password hashes | weekly + before every migration, kept off-site encrypted |
| App backup ZIP (`scripts.backup_db` or *Backups* page) | JSONL per table + `manifest.json` with SHA-256 per file, row counts, control totals, audit head; **no password hashes, sessions, login limits or idempotency keys** | after each working day / before imports |

### 4.1 App backup ZIP

```powershell
$env:MIGRATION_DATABASE_URL = "<direct URL>"
.\.venv\Scripts\python -m scripts.backup_db --out backups\
```

```bash
MIGRATION_DATABASE_URL="<direct URL>" .venv/bin/python -m scripts.backup_db --out backups/
```

The snapshot is one `REPEATABLE READ, READ ONLY` transaction (consistent across tables). The script prints the
file name, row/table counts and the ZIP SHA-256 only. Store the ZIP encrypted (it contains client data).

### 4.2 pg_dump (direct endpoint)

```bash
pg_dump --format=custom --no-owner --no-privileges --file "daftar-$(date +%Y%m%d).dump" "$MIGRATION_DATABASE_URL"
pg_restore --list "daftar-YYYYMMDD.dump" | head          # sanity check
```

```powershell
pg_dump --format=custom --no-owner --no-privileges --file "daftar-$(Get-Date -Format yyyyMMdd).dump" $env:MIGRATION_DATABASE_URL
```

Use a `pg_dump` major version ≥ the server version. Restore with
`pg_restore --no-owner --dbname "<direct URL of an EMPTY database>" file.dump`.

### 4.3 Restoring an app backup ZIP (rehearse quarterly)

1. Create an empty target: Neon → new branch **from an empty/initial state** or a new database; or locally
   `createdb daftar_restore`.
2. `alembic upgrade head` on it (the backup records its Alembic revision; restore refuses on mismatch).
3. Dry run, then the real restore:

```powershell
$env:MIGRATION_DATABASE_URL = "<direct URL of the EMPTY target>"
.\.venv\Scripts\python -m scripts.restore_db backups\daftar-backup-....zip --dry-run
.\.venv\Scripts\python -m scripts.restore_db backups\daftar-backup-....zip
```

```bash
export MIGRATION_DATABASE_URL="<direct URL of the EMPTY target>"
.venv/bin/python -m scripts.restore_db backups/daftar-backup-....zip --dry-run
.venv/bin/python -m scripts.restore_db backups/daftar-backup-....zip
```

What it does: verifies file hashes; refuses unless the target holds only migration seeds; inserts every table
in dependency order in **one** transaction with all triggers active; resets sequences; re-checks the control
totals (net receipts, allocations, expenses, overhead, obligations, payment links, audit seq + head hash);
appends one `backup.restored` audit event; runs `verify_chain()`.

4. Restored users have **no usable password** and `must_change_password`. Recover the admin, then reset staff and
   client passwords from *Users*:

```powershell
.\.venv\Scripts\python -m scripts.bootstrap_admin --recover owner
```

5. Compare dashboards / reconciliation with the source, record the rehearsal date in `DEPLOY_CHECKLIST.md`.

### 4.4 Neon PITR / branch restore

Neon console → *Branches* → *Restore* (or *Create branch* at a timestamp). Prefer restoring into a **new
branch**, verify with `scripts.verify_audit` and spot checks, then switch `DATABASE_URL` (pooled) of the app to
the new branch and redeploy. Keep the old branch until the owner signs off.

## 5. Incidents

### Lost / locked-out admin

```powershell
$env:MIGRATION_DATABASE_URL = "<direct URL>"; .\.venv\Scripts\python -m scripts.bootstrap_admin --recover owner
```

Prompts twice for a new password (policy-checked, never echoed), reactivates the account, clears its login
throttle, revokes all its sessions and records `user.admin_recovered` (system actor). Tell the owner.

### Suspected credential leak / rotate secrets

1. Neon → *Roles* → reset the password of the app role (and the owner role if exposed).
2. Update `DATABASE_URL` in Streamlit Cloud → *Settings → Secrets*; the app restarts.
3. Revoke sessions: deactivate/reactivate affected users or reset their passwords in the app (revokes sessions).
4. Run `scripts.verify_audit` and review the audit log for the exposure window.

### Verify the audit chain (weekly and after any incident)

```powershell
.\.venv\Scripts\python -m scripts.verify_audit
```

Exit code 0 = intact; 1 = broken (prints the first bad sequence number). A database owner *can* technically
disable triggers and edit rows, but the SHA-256 hash chain (and the head stored in `data_version`) exposes
any such edit. On failure: stop writes (set the app to maintenance by removing the secrets), take a
`pg_dump`, compare with the last good backup ZIP / PITR and escalate to the owner.

### Workbook migration (one-off)

See `scripts/import_workbook.py` (header docstring and CONFIG). Flow: `--inventory` → adjust CONFIG/mapping
→ `--dry-run` (discrepancy CSV + reconciliation CSV under `data/import/`) → owner reviews →
`--apply BATCH_ID --approved-by <admin>` (atomic, idempotent; production needs `--allow-production`).
Never commit the workbook or the reports.
