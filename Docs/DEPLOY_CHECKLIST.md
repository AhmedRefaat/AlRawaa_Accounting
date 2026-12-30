# Daftar – Deployment checklist (GitHub → Streamlit Community Cloud → Neon)

Tick every box; keep a dated copy with the owner's sign-offs.

## A. Repository
- [ ] Repository is **private** (or public with no data whatsoever) – no workbook, backups, `.env*`,
      `.streamlit/secrets.toml`, logs or import reports (`git status` clean against `.gitignore`).
- [ ] `requirements.txt` pinned; entry point `streamlit_app.py`; Python version selected in Streamlit Cloud
      matches local (3.13).
- [ ] Tests green locally: `python -m pytest -q` with `DAFTAR_TEST_DATABASE_URL`.

## B. Neon
- [ ] Create project (region close to Egypt users, e.g. `eu-central-1`), database `daftar`.
- [ ] Branches: `main` (development), `deploy_branch` (what Streamlit Cloud deploys - merge `main` into it to release), optional `staging` branch.
- [ ] Roles: **owner** role (migrations/scripts only) and **app** role for the running app (least privilege, see
      migration grants). Strong generated passwords, stored in the password manager only.
- [ ] Note both endpoints: **pooled** (`…-pooler…`, for `DATABASE_URL`) and **direct** (for
      `MIGRATION_DATABASE_URL`). Both with `sslmode=require`.
- [ ] Enable/confirm PITR history window on the plan in use.

## C. Schema and first admin (from your machine, direct URL)
- [ ] `alembic upgrade head` (PowerShell: `$env:MIGRATION_DATABASE_URL="<direct>"; .\.venv\Scripts\alembic upgrade head`;
      POSIX: `MIGRATION_DATABASE_URL="<direct>" .venv/bin/alembic upgrade head`).
- [ ] `python -m scripts.bootstrap_admin --username <owner> --full-name "<name>"` (password typed, never stored).
- [ ] `python -m scripts.verify_audit` → `audit chain OK`.
- [ ] Do **not** run `scripts.seed_demo` on production (it refuses anyway).

## D. Streamlit Community Cloud
- [ ] New app from repo `AhmedRefaat/AlRawaa_Accounting`, branch `deploy_branch`, main file `streamlit_app.py`.
- [ ] *Settings → Secrets*: paste from `.streamlit/secrets.toml.example` with real values:
      `DATABASE_URL` (**pooled**, app role), `APP_ENV = "production"`, `LOG_LEVEL = "INFO"`, optional knobs.
      Never `MIGRATION_DATABASE_URL`.
- [ ] App sharing / visibility set as agreed with the owner (site privacy).

## E. Smoke tests (production URL)
- [ ] Admin sign-in, forced password change works; sign-out; idle timeout observed.
- [ ] Create a test employee with a preset → effective access preview matches; sign in as them.
- [ ] Create a test client → portal login `c<file>` shows only the published sections.
- [ ] Post + reverse a receipt and an expense on the test client; dashboard totals change accordingly.
- [ ] *Backups* page: create + verify a backup ZIP.
- [ ] Deactivate/clean up the test accounts (audit keeps the history).

## F. Owner sign-offs before real data
- [ ] **Permissions** – each employee's scope and grants reviewed with the owner (`Docs/PERMISSIONS.md`).
- [ ] **Assumptions** – `Docs/ASSUMPTIONS.md` items confirmed or changed.
- [ ] **Reconciliation** – workbook import dry-run reviewed; `Docs/reconciliation_template.csv` filled per client
      and service with zero (or explained) differences; signed.
- [ ] **Site privacy** – who can reach the app URL; client portal publication defaults.
- [ ] **Restore rehearsal** – backup ZIP restored into an empty database, control totals equal, audit chain OK,
      admin recovered (date: ________ , by: ________).

## G. Every release
- [ ] Backup (ZIP + `pg_dump`) → migrate staging branch → smoke → migrate production → redeploy app →
      `scripts.verify_audit`.
