# Daftar Al-Sharika | Architecture and build contract

**Target:** A single-company management ledger and read-only client portal, Arabic and English, with Streamlit Community Cloud as the application host and Neon PostgreSQL as durable storage. This is a proposed design, not a deployed system. It is an operational subledger, not a substitute for a statutory accounting system or payroll platform.

## 1. Boundaries and deployment shape

`Browser (HTTPS) → Streamlit pages → Python authorization + domain services → SQLAlchemy / psycopg → Neon PostgreSQL (TLS)`

Use a modular Streamlit monolith first. No separate API or front-end build system is required for the pilot. Use `st.navigation`, forms and dialogs; keep widget state separate from business state. Use the prototype's green/cream design, card hierarchy and Arabic layout as a visual reference; do not embed the HTML app or its localStorage, sessionStorage, mock credentials or permission logic. Show a genuine bilingual client portal and admin settings. Validate keyboard focus, form errors, contrast, RTL mixed-direction text and layouts at 390 px and 1440 px. Only scroll inside wide tables, not the whole mobile screen.

Suggested repository:

```text
streamlit_app.py
app/ui/{login,dashboard,clients,client_portal,expenses,receipts,overhead,estimates,settlement,admin,audit}.py
app/{auth,permissions,db,models,ledger,settlement,reports,i18n,logging_config}.py
app/locales/{ar,en}.json
app/styles/daftar.css
alembic/versions/
scripts/{bootstrap_admin,seed_demo,import_workbook}.py
tests/{unit,integration,e2e}/
.streamlit/{config.toml,secrets.toml.example}
requirements.txt
alembic.ini
README.md
```

## 2. Business behavior

| Workflow | Contract |
|---|---|
| Client file | Keep a unique, immutable file number; store name, mobile (as text), plot number and location. One file may gain services over time; add only agreed services. The RA example uses client file `1026`, plot `46`, and a soil report posted only to that client's building permits service. |
| Service catalogue | Stable bilingual codes for Building permits (تراخيص البناء), Excavation permit (تصريح حفر), Design (تصميم), Execution (تنفيذ), Water connection estimate (مقايسة مياه), Roof rooms (غرف السطح), Other requests (طلبات أخرى), and Company only (خاص بالشركة). Extract the trial's exact per-service category seed from `window.PREVIEW_CATALOG`; preserve Arabic names and add reviewed English translations. Preserve ambiguous labels for admin review instead of silently relabelling or publishing them. Company only is never a client service. |
| Agreement | Store agreement date and agreed fixed fee or execution supervision percentage with eligible and excluded bases, effective dates, approval and revision history. Agreement is independent of installments collected. Default one active service per client/type, retaining archived history; confirm with owner if repeated engagements are needed. |
| Receipt | Capture file, service, received date, amount, method and purpose: fees, client fees/expenses funds, or execution funds. Group split allocations under one receipt header; allocations add to header total and statements aggregate allocations, not header plus allocations. Support cash, bank transfer, bank card, e-wallet. The first transfer is the earliest valid receipt **date** for the service regardless of method; show blank if none. Corrections use the effective posted date and exclude reversed transactions. |
| Daily expense | Select client/company → file → service → category → amount and payment details. Record date, method, optional payee, notes, actor, funding allocation: client cost or expense borne from company fees. Mark supervision eligibility only under the active agreement on eligible client-borne execution items. Never transfer expenses across service accounts implicitly. |
| Company overhead | Reserve configurable code `1000` by default, labelled Company (الشركة), with Company only service. Capture rent, wages, electricity, internet, supplies, maintenance and other approved lines. Payroll outflows are overhead entries, not a payroll calculation module. Exclude overhead from individual client accounts and portal; deduct once in the period company result. |
| Estimates | Copy versioned template rows into an estimate attached to the client's execution service. Store per-client quantities, units, unit rates or lump-sum amounts. Require quantity × rate **or** lump sum, not both. Freeze accepted revisions and keep editable drafts. Estimates are not paid expenses or supplier liabilities by themselves. |
| Execution settlement | Record approved supplier/contractor charges and link actual payments to posted daily expenses. Support split/partial payments and residual amounts. Show estimated vs approved costs vs paid costs, outstanding suppliers, supervision base and fee, client receipts, amount due to/from client and exclusions. Use one source of cash outflow: the daily expense. |

## 3. Ledger and consistency

Use EGP integer piastres (`BIGINT` with validated bounds) for posted amounts, `Decimal`/`NUMERIC` for quantities and intermediate calculations, and integer basis points for supervision rates. Calculate and display the agreed rounding rule explicitly; proposed policy is round-half-up at estimate line and supervision fee level, subject to owner sign-off. Use business dates (`DATE`), UTC audit timestamps (`TIMESTAMPTZ`), and Africa/Cairo for local display. Do not accept binary floating-point monetary inputs; normalize Arabic digits and separators and reject ambiguous formats.

For a service and a clearly displayed as-of date, use net posted receipts and expenses after reversals:

- **Service cash balance** = all received allocations − all actual paid expenses. This is not fee margin or client settlement.
- **Fee entitlement** = agreed fixed fee or approved supervision basis × rate. **Outstanding fees** = fee entitlement − fee receipts (negative is fee credit). **Estimated fee margin** = entitlement − fee-borne expenses. If showing realized fee cash contribution, label it separately as fee receipts − fee-borne cash expenses, not accounting profit. Client pass-through funds are never fee revenue.
- **Supervision basis:** require an explicit per-agreement policy of eligible approved charges **or** eligible actual paid execution costs. Proposed default is paid basis for demo parity. Audit the basis source per item; never include an estimate or count an approved charge and its payment together. If legacy basis is unclear, leave fee draft pending approval.
- **Supplier outstanding** = approved obligation − linked posted payments (net of corrections). Enforce linkage to the same service and prevent allocations exceeding the payment or outstanding obligation; approve explicit advances/credits separately, not as accidental negatives. Unmatched payments and obligations remain visible for reconciliation and do not silently create another cash entry.
- **Execution client position** (proposed accrual-style settlement, not cash): approved client-borne execution obligations + approved standalone billable charges not already included − execution funds received, plus supervision fee due as a separate line. Combine only after confirmation and label positive = client owes, negative = client credit. Retain pass-through cash and supplier outstanding separately. Do not add a payment to the same cost already recognized in obligations.
- **Company operating result** = total fee margin on the same approved reporting basis − overhead once. Label estimated versus realized basis and require accountant approval of timing/period attribution for a true period report. Do not sum snapshots of contract entitlements across periods. Reconcile cash separately and label opening balances and date filters.

Use immutable posted ledger values: edits create auditable reversing/replacement entries in one transaction with a reason; allow draft edits and forbid hard deletion of posted rows. A reversal of a linked payment must also reverse its allocation atomically. Use unique idempotency keys for writes and row locks or version checks on concurrent edits, split receipt posting and settlement allocation. Never automatically replay an ambiguous committed write unless the same idempotency key is checked. Use integer or decimal constraints and foreign keys to reject invalid states at the database boundary.

**Synthetic acceptance fixture:** Client receipt 30,000 EGP splits into 25,000 fees and 5,000 pass-through. Fixed fee 50,000; company-paid-from-fee expense 1,000; client expense 4,500. Expect cash 24,500, fee margin 49,000, fees due 25,000, and remaining pass-through cash 500. Separate execution test: 7% on eligible paid 100,000 plus excluded paid 6,000 yields a 7,000 fee and 106,000 in paid costs. If the eligible supplier obligation is 140,000 and the eligible payment is linked once, supplier outstanding is 40,000, not a second expense. On approved-cost basis for that same eligible obligation the fee would be 9,800, so switching basis requires approval and an audit entry.

## 4. Data model

| Entities | Keys and invariants |
|---|---|
| `clients`, `service_types`, `expense_categories`, `services`, `agreement_versions` | Internal IDs separate from file numbers; unique file numbers across client/company namespace. Services belong to a client; keep company as a separate typed account or structurally separate overhead table sharing reserved code. Categories belong to eligible service type. Only one effective agreement per service/date. |
| `receipt_headers`, `receipt_allocations`, `expenses`, `company_expenses` | Store actor and business date; constrain payment type, positive amount and matched client/service ownership. Corrections reference original. Check allocation sum on posting. Index `(service_id, business_date)`; index creator for own-expense queries. |
| `estimate_templates`, `estimate_template_lines`, `estimates`, `estimate_lines` | Template used to seed a client-specific snapshot; revisions do not propagate back to template or other clients. |
| `suppliers`, `supplier_obligations`, `supplier_payment_allocations` | Composite ownership constraints or transactional guard ensuring obligation and expense share service; aggregate allocation caps under row locks; index both links. |
| `users`, `employee_client_scope`, `employee_grants`, `client_visibility`, `auth_sessions`, `login_limits` | Unique normalized username; role constraint; client account bound to exactly one client, one active portal account per client in v1. Enumerated permission groups plus scope and field grants, not free-form SQL. Index scope by user/client. |
| `audit_events`, `import_batches`, `import_rows` | Append-only events with UTC time, actor ID, action, target ID, reason code and correlation ID. Import deduplication by source key/row fingerprint. Restrict access to audit and import artifacts. |

## 5. Access and authentication

**Default deny.** Authenticate and authorize every action and every object on the server. Build safe projections using explicit field allowlists before anything reaches the browser. SQL queries must be scoped by allowed clients, plus record ownership where needed. Apply the same policy to detail pages, selectors, search, totals, exports and deep links; suppress derived totals when they reveal hidden inputs. Never load an unrestricted dataframe into a hidden widget. Do not cache user-specific data globally; cache only engine or non-sensitive static catalogues. Database credentials never enter browser components.

| Actor | Scope | Rights |
|---|---|---|
| Admin (e.g., Fatma) | All clients plus company | Full ledger, fees, margin, overhead, client publication, accounts, resets, grants and audit; require reauthentication for resets and permission changes; do not disable the last active admin. |
| Employee template: expense recorder (e.g., Khalid) | Assigned clients, or explicitly all | See minimum file/service identifiers; view/create own expenses only; no other employee expenses, payments, agreement fees, margin, overhead or exports. Editing a draft or correcting a posted entry requires a separate grant; server binds `created_by` to the authenticated user. |
| Custom employee | Explicit all-client or selected-client grants; allow per-client override | Independent module/action/field permissions. Named presets `view`, `edit` are conveniences only. Explicit per-client override replaces the default grant for that module with deny on missing fields/actions. `all` includes future clients; company scope is always separate. No privilege escalation or user administration. |
| Client | Own client ID linked at provisioning | Read-only allowlist: file label, published service status, last update, and optionally approved client-facing statement fields (own receipts, approved charges and balance due). Publish deliberately; no private notes, profit, company costs, staff audit, other clients, supplier details or internal estimates by default. |

Admin permission editor: pick employee → choose all or named client(s) → switch modules and field groups (contact/location, status, agreements, received fees, pass-through, expenses, cash, fee margin, estimates, settlement; overhead separately) → scope records (own/all where relevant) → separate read/create/edit/correct/export switches → preview exact effective access → save and audit. Deny edits to hidden fields. Recheck current grants on each operation so revocation affects existing sessions immediately on the next request/rerun; already seen data cannot be recalled.

Use local username/password as explicitly required. Streamlit `st.login` is OIDC, not a local-password verifier; do not misuse it. If administrator MFA cannot be implemented and operationally supported for this pilot, restrict real-data access until approved, or use a managed OIDC admin login with MFA while retaining the requested client credential flow. First admin created from a private CLI using a concealed prompt and protected Neon connection, not a public setup page or known password. Give admin a secure documented recovery procedure.

Provision client record + user + audit in one DB transaction. Generate non-PII unique username and at least 128 bits of random temporary password entropy with `secrets`; store only Argon2id hash, use OWASP parameters, display once to the authorized admin immediately after commit, clear it on leaving the screen, and never send automatically. Hand over credentials over a verified channel, preferably separately. Suggested temp expiry 24 h; forced change before access, throttle login per account and globally using a persistent store, and invalidate all sessions on reset/deactivation. Use generic login failure responses and a constant-work missing-user path. Do not store secrets in exports, URL, audit or logs. Permit resupply only by issuing a fresh temporary password.

Pilot session design: opaque random session handle in server-side `st.session_state`, hash in Neon with expiry, user reference, revocation and per-session last activity; verify on rerun and before privileged reads/writes. Use a 30-minute idle and 8-hour absolute timeout as configurable starting points, but a reload/reconnect can prompt re-login. Rotate on password change and revoke on logout; no custom JavaScript cookies or localStorage tokens. If persistent browser login or hosted SSO is needed, use a vetted identity gateway or OIDC, not an ad hoc password-cookie bridge.

## 6. Bilingual UI and migration

Store canonical codes and translate via keyed `ar`/`en` catalogues; use ar-EG and an English Egypt locale convention for numbers/dates (e.g., `en` with EGP and unambiguous date labels). Render dates and currency predictably in mixed-direction tables. Customer-entered labels remain in their original script. All controls, errors, status labels, landing pages, and allowed exports must work in both languages. Validate localization coverage in tests; do not expose raw errors.

Workbook mapping, structure only:

- `العملاء` → client identity; `خدمات العملاء` and hidden `اتفاقات الشغل` → services and agreements, verify precedence per key before import.
- `المصاريف اليومية` and `دفعات العملاء` → authoritative posted transactions only after reconciliation. `مقايسات التنفيذ` and hidden `قوالب المقايسات` → estimates and templates; `تصفية التنفيذ` → approved obligations/payment links only where uniquely traceable to daily entries. `تسعير الشغل` → reference catalogue if approved, not historical ledger.
- `حساب العميل`, `حساب التنفيذ`, `ملخص المصاريف` → calculated comparison reports, not transaction imports. `Sheet1` → skip unless owner identifies a business use.

Read the workbook privately; inventory actual headings and relationships (not formatted blank rows), normalize dates/digits, preserve file codes, identify duplicate and missing keys, classify 1000 only by approved mapping and review historic overhead and opening balances. Design dry run with rejected rows and discrepancies by client/service/date and aggregate receipts, outflows and net balances. No arbitrary balancing entries. Make approved import atomic or explicitly batch-resumable and idempotent; retain an encrypted staging/reconciliation export and rollback plan. Do not publish spreadsheet notes or raw workbook to clients.

## 7. Operations and release

1. Pin Python version and dependencies. Create separate Neon staging and production databases/projects or isolated branches with appropriate access; no production clone in ordinary development. Use leased runtime DB permissions with no DDL, no privileged admin access or credentials in client payloads. Use Neon pooled DSN with TLS for the app, direct DSN for migrations/backups; do not rely on session-level database state through transaction pooling. Keep the direct/migration secret outside Streamlit runtime. Use parameterized SQL and bounded connections/timeouts.
2. Run `alembic upgrade head` privately against staging; run `python -m scripts.bootstrap_admin`; start via `streamlit run streamlit_app.py`. Use synthetic data. Run `pytest` and the documented browser suite before creating client credentials. Provision production schema deliberately, not on reruns.
3. Push code and fake examples to a private GitHub repo. In Community Cloud select repo/branch and `streamlit_app.py`; put the pooled DSN and runtime configuration in Streamlit Secrets. Keep local `.streamlit/secrets.toml` out of Git. Determine app visibility using staging: a private Streamlit app adds a platform-level viewer gate; if customers must reach the sign-in page without being platform collaborators, the URL may need to be public while **all business data remains behind the app login**. Verify anonymously and use synthetic data until the owner approves external hosting, data region, privacy/retention and access controls. If Community Cloud policies or protection cannot meet requirements, keep it as staging and deploy the same Streamlit app on an approved host for live data.
4. Use redacted structured logs with event, severity, result, correlation ID and non-PII opaque actor/entity IDs. Never log passwords, hashes, DSNs, tokens, raw request payloads, client PII, full SQL values or workbook rows. Keep financial correction reasons in access-controlled audit, not general logs. Show generic localized errors with correlation IDs. Monitor rejected logins, permission changes, failed posts and reconnects. Plan for cold starts and re-login; don't claim always-on/SLA. Configure backup/restore retention according to the actual Neon plan; rehearse restoration to a separate target and compare ledger totals before cutover.

## 8. Acceptance gates

- Admin creates a customer exactly once, sees temp secret once, and can reset/deactivate. Wrong/expired/reused temp credentials fail; password change and revoked sessions behave correctly. Anonymous view exposes no financial data. Two browser sessions do not share identity or cached data.
- Assigned-client reader cannot edit. Assigned-client editor cannot read/write any unassigned client via an ID, service selector, direct page, aggregate, export or callback. All-client grants include a newly added client. Field denial is enforced on output **and** update payloads; own-expense scope excludes others. New client sees only the intended published data. Test protected totals that could reveal restricted fields.
- Financial fixture above passes in real Postgres. Cover no receipts, backdated receipts, splits, concurrent duplicate submissions, category mismatches, change of supervision basis, estimate version isolation, void/replacement, supplier partial payment and release of linked allocation on reversal. Period overhead appears once and only in authorized company reporting.
- AR and EN test sign-in, dashboard, service account, validation errors and portal on mobile and desktop; verify Arabic numerals round-trip and EGP matches both views. Show parity screenshots against the trial. A durable record remains after Streamlit restarts. Reconcile import and complete a restore drill before live data.

## References

- Provided requirements: `RA-system .txt`; visual demo: `دفتر الشركة - نموذج تجريبي.html`; workbook structure: `حسابات الشركة - خاص بالإدارة.xlsx`.
- [Streamlit Community Cloud deployment](https://docs.streamlit.io/deploy/streamlit-community-cloud/deploy-your-app/deploy) and [secrets management](https://docs.streamlit.io/deploy/streamlit-community-cloud/deploy-your-app/secrets-management).
- [Streamlit OIDC login](https://docs.streamlit.io/develop/api-reference/user/st.login).
- [Neon pooled and direct connections](https://neon.com/docs/connect/connection-pooling).
- [OWASP password storage](https://cheatsheetseries.owasp.org/cheatsheets/Password_Storage_Cheat_Sheet.html), [authentication](https://cheatsheetseries.owasp.org/cheatsheets/Authentication_Cheat_Sheet.html), and [session management](https://cheatsheetseries.owasp.org/cheatsheets/Session_Management_Cheat_Sheet.html).

## Appendix: expense category seed from the HTML trial

- **تراخيص البناء:** طلب بيان صلاحية, طلب ترخيص, رسوم إصدار رخصة, الرسومات, وثيقة التأمين, رسوم المجمعة العشرية, عقد إزالة المخلفات, تقرير التربة, أوراق المصعد, تصوير وطباعة, إكراميات, حماية مدنية, إدارة المرور, تجديد رخصة, تعديل معماري وإنشائي, إيصالات QNB, أخرى
- **تصريح حفر:** طلب تصريح حفر, رسوم تصريح حفر, إكراميات, أخرى
- **تصميم:** رسومات معمارية, رسومات إنشائية, تعديلات, تصوير وطباعة, أخرى
- **تنفيذ:** أعمال مساحية, حفر, قواعد عادية, خرسانات مسلحة, حديد, مصنعيات, أرضية العرب, نثريات, أخرى
- **مقايسة مياه:** طلب توصيل مياه, إكراميات, رسوم مقايسة المياه, العداد, أخرى
- **غرف السطح:** طلب موافقة على غرف السطح, طلب إصدار عقد, رسوم العقد, رسوم غرف السطح, رسوم المجمعة العشرية, إكراميات, طلب ترخيص غرف السطح, رسوم إصدار رخصة غرف السطح, أخرى
- **طلبات أخرى:** طلبات أخرى, تصوير وطباعة, إيصالات QNB, أخرى
