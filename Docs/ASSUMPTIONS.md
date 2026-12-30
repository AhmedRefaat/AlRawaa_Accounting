# Daftar – Assumptions and defaults (to be confirmed by the owner)

Each item is a deliberate default chosen where the specification left room. Changing one later is a
configuration or small code change unless marked *schema*.

## Accounting

1. **Supervision basis default = `paid`** – a supervision-fee agreement computes the fee on *paid* eligible
   execution costs unless that agreement version says `approved` (approved supplier obligations). Chosen per
   agreement version, never globally.
2. **Immediate posting, no drafts for receipts and expenses** – they post when saved; mistakes are corrected by a
   reversal (+ optional replacement) with a reason. Agreements and estimates do have drafts.
3. **Advances** – money received for a service beyond what is currently due shows as *unallocated / advance* on
   the service; it is never silently applied to another service or client.
4. **Opening balances** are explicit entries (`is_opening`), admin-only, flagged in every list and report.
5. **Rounding** – amounts are stored as integer piastres; computed values are rounded **half-up** to the
   piastre at estimate-line and supervision-fee level.
6. **Split receipts** – one header per physical receipt; allocations by service and purpose must sum exactly to
   the header total (enforced in the database).
7. **Company account** – file number 1000 (`COMPANY_FILE_NUMBER`) holds overhead; it is never part of an
   employee's client scope.

## Client portal

8. **Default publication** = status, agreed fees, fees received, fees outstanding, receipts list. Pass-through,
   expenses and execution details are off until the admin publishes them (globally or per client).
9. **Client usernames** are `c<file_number>` (no names/phones in usernames).

## Security

10. **Temporary passwords** are random, shown once, valid **24 h** (`TEMP_PASSWORD_HOURS`), must be changed at
    first sign-in.
11. **Sessions**: **10 min idle** (a browser refresh keeps the session via a short-lived cookie), **8 h absolute** (`SESSION_IDLE_MINUTES`, `SESSION_ABSOLUTE_HOURS`); password
    change/reset revokes all sessions. Login throttling: 5 failures / 15 min per account, 100 globally.
12. **No admin credentials in configuration** – the first admin is created with `scripts.bootstrap_admin`
    (interactive `getpass`); lost admin → `--recover`.
13. **Backups exclude secrets** – app backup ZIPs omit password hashes (marker instead), sessions, login limits
    and idempotency keys. After a restore every account needs a password reset. (`pg_dump` backups *do*
    contain hashes – store them encrypted.)
14. **Tamper evidence, not tamper proofing** – append-only triggers stop the application role from editing or
    deleting financial and audit rows. The database *owner* could still disable triggers; the SHA-256 audit
    hash chain (verified by `scripts.verify_audit`) detects such edits. Off-site backups are the recovery path.
15. Logs never contain amounts, names, phone numbers, passwords or tokens.

## Migration from the workbook

16. `scripts/import_workbook.py` is mapped to the owner's real workbook (inventoried 2026-12-30) through its
    documented CONFIG section. Every unknown header, category, service or label is **flagged, never guessed**.
    Mappings that need owner confirmation:
    * `إنستاباي` (InstaPay) is recorded as **bank transfer**.
    * `مصروف عام` rows without a file number are **company overhead** (reserved account 1000).
    * Agreements come from `خدمات العملاء`; the hidden `اتفاقات الشغل` only confirms them (any difference is
      rejected). Execution supervision basis defaults to **paid** (warning `basis_defaulted_paid`).
    * `مصروفات أخرى` → "Other"; new items (excavation fees, road occupancy, debris contract, QNB/army receipts,
      gratuities) were added by migration 0006; some are marked for review.
    * Mobile numbers and names/notes are kept exactly as written; the plot number is read from "قطعة N".
    * Two identical payments with different workbook keys stay two payments (warning `possible_duplicate_entry`).
17. Imported agreements arrive as **drafts** for the admin to approve; estimate/settlement sheets are entered
    manually; report/summary sheets are used only for reconciliation, never imported as transactions.
18. Reconciliation sign-off per client/service (`Docs/reconciliation_template.csv`) is required before go-live.

## Operations

19. Hosting: GitHub (private repo, no data) → Streamlit Community Cloud → Neon PostgreSQL; app uses the pooled
    endpoint, migrations/scripts the direct endpoint.
20. `APP_ENV` defaults to `production` when missing (safest: demo seeding and imports are refused there).
