"""
Admin-created logical backups (owner extra #3) and the matching verified restore.

Why a logical (JSONL-in-ZIP) backup in addition to Neon PITR / ``pg_dump``
------------------------------------------------------------------------
* The admin can take a copy from inside the app without database credentials.
* The copy is **secret-free**: password hashes are replaced by a marker, and ``auth_sessions``,
  ``login_limits`` and ``idempotency_keys`` are omitted, so a leaked backup cannot be used to log in or to
  brute-force passwords offline.
* It is self-verifying: ``manifest.json`` stores a SHA-256 per file plus ledger *control totals* (net
  receipts, net expenses, obligations, payment links, audit head) that :func:`verify_backup` recomputes from
  the data files, and that :func:`restore_backup` re-checks inside the restore transaction.

Consistency: all tables are read inside ONE ``REPEATABLE READ, READ ONLY`` transaction, i.e. one MVCC
snapshot — the files, counts and totals describe the same instant even while users keep posting.

Restore (CLI only, ``scripts/restore_db.py``) targets an EMPTY, freshly migrated database of the same
Alembic revision. Seeded reference rows are upserted by primary key (and fail loudly when an immutable
identity such as the company file number differs); every other table must be empty. Triggers stay
enabled: append-only rows are only inserted, estimates are replayed through their allowed status
transitions, and the receipt-balance constraint trigger checks every split receipt at COMMIT.
Restored accounts get an unusable password and ``must_change_password``; the admin regains access via
``python -m scripts.bootstrap_admin --recover <username>``.

Never log row data: log events carry counts and hashes only.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import zipfile
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any, Callable

from sqlalchemy import BigInteger, Date, Integer, Numeric, SmallInteger, func, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import Connection
from sqlalchemy.sql.sqltypes import DateTime

import app as app_pkg
from app import db
from app import models as m
from app.config import Settings, normalize_dsn, utc_now
from app.errors import DomainError, Forbidden
from app.logging_config import get_logger

log = get_logger("backup")

FORMAT = "daftar-backup/1"
MANIFEST = "manifest.json"
EXCLUDED_TABLES = ("auth_sessions", "login_limits", "idempotency_keys")
REDACTED_COLUMNS = {"users": ("password_hash",)}
# Marker stored instead of the Argon2 hash: never a valid hash, so no password can match it.
NO_PASSWORD = "!restored-no-password"

# Reference rows created by the migrations (0002 seed). In a fresh target they already exist, so restore
# upserts these tables by primary key instead of requiring them to be empty.
SEEDED_TABLES = ("app_settings", "data_version", "service_types", "expense_categories", "estimate_templates",
                 "estimate_template_lines", "clients", "services")


# ============================================================================================ helpers
def backup_tables() -> list:
    """Tables included in a backup, in foreign-key dependency order (parents first)."""
    return [t for t in m.metadata.sorted_tables if t.name not in EXCLUDED_TABLES]


def _json_default(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    raise TypeError(f"unserializable {type(value).__name__}")


def _dumps(row: dict) -> str:
    return json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=_json_default)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _alembic_revision(conn: Connection) -> str:
    try:
        return conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
    except Exception:  # noqa: BLE001 - a DB created without Alembic (should never happen in practice)
        return "unknown"


def _require_admin(principal) -> None:
    if getattr(principal, "role", None) != "admin":
        raise Forbidden("err_admin_only")


def control_totals_sql(conn: Connection) -> dict:
    """Ledger control totals straight from the database (net of reversals — reversal rows are negative)."""
    def total(col, *where) -> int:
        stmt = select(func.coalesce(func.sum(col), 0))
        for cond in where:
            stmt = stmt.where(cond)
        return int(conn.execute(stmt).scalar_one())

    dv = conn.execute(select(m.data_version.c.audit_seq, m.data_version.c.audit_head_hash)
                      .where(m.data_version.c.id == 1)).one()
    return {
        "net_receipts_pt": total(m.receipt_headers.c.total_pt),
        "net_receipt_allocations_pt": total(m.receipt_allocations.c.amount_pt),
        "net_expenses_pt": total(m.expenses.c.amount_pt, m.expenses.c.service_type_code != "company"),
        "net_overhead_pt": total(m.expenses.c.amount_pt, m.expenses.c.service_type_code == "company"),
        "net_obligations_pt": total(m.supplier_obligations.c.amount_pt),
        "net_payment_links_pt": total(m.supplier_payment_allocations.c.amount_pt),
        "audit_seq": int(dv.audit_seq),
        "audit_head_hash": dv.audit_head_hash,
    }


def control_totals_rows(tables: dict[str, list[dict]]) -> dict:
    """The same control totals recomputed from backup rows (used by :func:`verify_backup`)."""
    def total(name: str, col: str, keep: Callable[[dict], bool] = lambda r: True) -> int:
        return sum(int(r[col]) for r in tables.get(name, []) if keep(r))

    dv = (tables.get("data_version") or [{}])[0]
    return {
        "net_receipts_pt": total("receipt_headers", "total_pt"),
        "net_receipt_allocations_pt": total("receipt_allocations", "amount_pt"),
        "net_expenses_pt": total("expenses", "amount_pt", lambda r: r["service_type_code"] != "company"),
        "net_overhead_pt": total("expenses", "amount_pt", lambda r: r["service_type_code"] == "company"),
        "net_obligations_pt": total("supplier_obligations", "amount_pt"),
        "net_payment_links_pt": total("supplier_payment_allocations", "amount_pt"),
        "audit_seq": int(dv.get("audit_seq", 0)),
        "audit_head_hash": dv.get("audit_head_hash", ""),
    }


# ============================================================================================ backup
def _snapshot(conn: Connection) -> tuple[dict[str, bytes], dict]:
    """Read every table inside the caller's snapshot transaction → (files, manifest)."""
    conn.execute(text("SET LOCAL statement_timeout = '300s'"))
    files: dict[str, bytes] = {}
    tables_meta: dict[str, dict] = {}
    for table in backup_tables():
        pk = list(table.primary_key.columns)
        redact = REDACTED_COLUMNS.get(table.name, ())
        buf = io.StringIO()
        count = 0
        for r in conn.execute(select(table).order_by(*pk)):
            row = dict(r._mapping)
            for col in redact:
                row[col] = None
            buf.write(_dumps(row))
            buf.write("\n")
            count += 1
        data = buf.getvalue().encode("utf-8")
        name = f"tables/{table.name}.jsonl"
        files[name] = data
        tables_meta[table.name] = {"file": name, "rows": count, "sha256": _sha256(data)}
    manifest = {
        "format": FORMAT,
        "app_version": app_pkg.__version__,
        "alembic_revision": _alembic_revision(conn),
        "created_at": utc_now().isoformat(),
        "table_order": [t.name for t in backup_tables()],
        "tables": tables_meta,
        "excluded_tables": list(EXCLUDED_TABLES),
        "redacted_columns": {k: list(v) for k, v in REDACTED_COLUMNS.items()},
        "control_totals": control_totals_sql(conn),
    }
    return files, manifest


def _zip(files: dict[str, bytes], manifest: dict) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(MANIFEST, json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True))
        for name, data in files.items():
            zf.writestr(name, data)
    return out.getvalue()


def snapshot_zip(eng=None) -> tuple[bytes, dict]:
    """Take a consistent snapshot ZIP without auditing (used by the CLI and by :func:`create_backup`)."""
    eng = eng or db.engine()
    with eng.connect() as raw:
        conn = raw.execution_options(isolation_level="REPEATABLE READ", postgresql_readonly=True)
        with conn.begin():
            files, manifest = _snapshot(conn)
    return _zip(files, manifest), manifest


def backup_filename(manifest: dict) -> str:
    stamp = manifest["created_at"][:19].replace("-", "").replace(":", "")
    return f"daftar-backup-{stamp}Z.zip"


def create_backup(admin) -> tuple[str, bytes]:
    """
    Admin-only: build a secret-free backup ZIP and audit it.

    Returns ``(filename, zip_bytes)``. The audit event stores row counts and the ZIP's SHA-256 so a file
    handed over later can be matched to the event that produced it.
    """
    _require_admin(admin)
    from app import audit

    data, manifest = snapshot_zip()
    digest = _sha256(data)
    counts = {name: meta["rows"] for name, meta in manifest["tables"].items()}
    audit.record(admin, "backup.created", "backup", None,
                 after={"counts": counts, "sha256": digest, "alembic_revision": manifest["alembic_revision"],
                        "audit_seq": manifest["control_totals"]["audit_seq"]})
    log.info("backup.created", actor=f"u{admin.id}", tables=len(counts), rows=sum(counts.values()),
             size=len(data), sha256=digest[:12])
    return backup_filename(manifest), data


# ============================================================================================ verify
def _read_zip(zip_bytes: bytes) -> tuple[dict, dict[str, bytes]]:
    try:
        zf = zipfile.ZipFile(io.BytesIO(zip_bytes))
    except zipfile.BadZipFile:
        raise DomainError("err_backup_invalid")
    with zf:
        names = set(zf.namelist())
        if MANIFEST not in names:
            raise DomainError("err_backup_invalid")
        manifest = json.loads(zf.read(MANIFEST).decode("utf-8"))
        files = {n: zf.read(n) for n in names if n != MANIFEST}
    return manifest, files


def _parse_rows(data: bytes) -> list[dict]:
    return [json.loads(line) for line in data.decode("utf-8").splitlines() if line.strip()]


def verify_backup(zip_bytes: bytes) -> dict:
    """
    Check a backup ZIP: format, every file's SHA-256 and row count, no excluded table/secret present, and
    the control totals recomputed from the rows. Returns
    ``{"ok": bool, "problems": [str], "manifest": dict, "counts": {table: rows}, "control_totals": dict}``.
    """
    problems: list[str] = []
    manifest, files = _read_zip(zip_bytes)
    if manifest.get("format") != FORMAT:
        problems.append("format")
    tables: dict[str, list[dict]] = {}
    counts: dict[str, int] = {}
    listed = manifest.get("tables", {})
    for name, meta in listed.items():
        data = files.get(meta.get("file", ""))
        if data is None:
            problems.append(f"missing:{name}")
            continue
        if _sha256(data) != meta.get("sha256"):
            problems.append(f"sha256:{name}")
        rows = _parse_rows(data)
        if len(rows) != meta.get("rows"):
            problems.append(f"rows:{name}")
        tables[name], counts[name] = rows, len(rows)
    unexpected = set(files) - {meta.get("file") for meta in listed.values()}
    if unexpected:
        problems.append("unexpected_files")
    if set(listed) & set(EXCLUDED_TABLES):
        problems.append("secret_table_present")
    if any(r.get("password_hash") not in (None, "") for r in tables.get("users", [])):
        problems.append("password_hash_present")
    totals = control_totals_rows(tables)
    if totals != manifest.get("control_totals"):
        problems.append("control_totals")
    return {"ok": not problems, "problems": problems, "manifest": manifest, "counts": counts,
            "control_totals": totals}


# ============================================================================================ restore
_SEED_EMPTY_CHECKS = {
    "clients": "kind <> 'company'",
    "services": "service_type_code <> 'company'",
}


def target_is_empty(conn: Connection) -> list[str]:
    """Names of tables in the target that hold rows beyond the migration seed (empty list = restorable)."""
    busy = []
    for table in m.metadata.sorted_tables:
        if table.name in ("app_settings", "service_types", "expense_categories", "estimate_templates",
                          "estimate_template_lines"):
            continue
        if table.name == "data_version":
            seq = conn.execute(select(m.data_version.c.audit_seq)).scalar()
            if seq:
                busy.append(table.name)
            continue
        cond = _SEED_EMPTY_CHECKS.get(table.name, "true")
        if conn.execute(text(f"SELECT EXISTS (SELECT 1 FROM {table.name} WHERE {cond})")).scalar():
            busy.append(table.name)
    return busy


def _coerce(table, row: dict) -> dict:
    """JSON values → Python values matching the column types."""
    out = {}
    for col in table.columns:
        if col.name not in row:
            continue
        v = row[col.name]
        if v is not None:
            if isinstance(col.type, DateTime):
                v = datetime.fromisoformat(v)
            elif isinstance(col.type, Date):
                v = date.fromisoformat(v)
            elif isinstance(col.type, Numeric) and not isinstance(col.type, (Integer, BigInteger, SmallInteger)):
                v = Decimal(v)
        out[col.name] = v
    return out


def _deferred_columns(order: list[str]) -> dict[str, list[str]]:
    """FK columns pointing to a table restored LATER (cycles such as clients.created_by → users)."""
    pos = {name: i for i, name in enumerate(order)}
    deferred: dict[str, list[str]] = {}
    for table in m.metadata.sorted_tables:
        for fk in table.foreign_keys:
            target = fk.column.table.name
            if target != table.name and pos.get(target, -1) > pos.get(table.name, -1):
                deferred.setdefault(table.name, []).append(fk.parent.name)
    return deferred


def _insert_estimates(conn: Connection, rows: list[dict]) -> None:
    """Insert estimates as drafts; final statuses are applied after their lines (see trigger rules)."""
    for r in rows:
        conn.execute(m.estimates.insert().values(**{**r, "status": "draft"}))


def _finish_estimates(conn: Connection, rows: list[dict]) -> None:
    est = m.estimates
    # superseded first (draft → accepted → superseded), so the "one accepted per service" index never trips.
    for r in sorted(rows, key=lambda r: (r["status"] != "superseded", r["id"])):
        if r["status"] == "draft":
            continue
        if r["status"] in ("accepted", "superseded"):
            conn.execute(update(est).where(est.c.id == r["id"]).values(status="accepted"))
        if r["status"] in ("superseded", "discarded"):
            conn.execute(update(est).where(est.c.id == r["id"]).values(status=r["status"]))


def _upsert(conn: Connection, table, rows: list[dict]) -> None:
    pk = [c.name for c in table.primary_key.columns]
    for r in rows:
        stmt = pg_insert(table).values(**r)
        others = {k: stmt.excluded[k] for k in r if k not in pk}
        conn.execute(stmt.on_conflict_do_update(index_elements=pk, set_=others) if others
                     else stmt.on_conflict_do_nothing())


def _reset_sequences(conn: Connection) -> None:
    for table in m.metadata.sorted_tables:
        pk = list(table.primary_key.columns)
        if len(pk) != 1 or not isinstance(pk[0].type, (Integer, BigInteger)):
            continue
        seq = conn.execute(text("SELECT pg_get_serial_sequence(:t, :c)"),
                           {"t": table.name, "c": pk[0].name}).scalar()
        if seq:
            conn.execute(text(f"SELECT setval(:s, COALESCE((SELECT max({pk[0].name}) FROM {table.name}), 0) + 1, "
                              "false)"), {"s": seq})


class RestoreError(RuntimeError):
    """Restore refused or failed verification (message is safe to print: no row data)."""


def restore_backup(zip_bytes: bytes, *, dry_run: bool = False) -> dict:
    """
    Restore a verified backup into the configured (EMPTY, freshly migrated) database.

    ``dry_run`` performs every step inside the transaction and then rolls back. Returns
    ``{"dry_run", "counts", "control_totals", "chain_ok"}``; raises :class:`RestoreError` when refused.
    """
    from app.audit import verify_chain
    from app.tx import write

    report = verify_backup(zip_bytes)
    if not report["ok"]:
        raise RestoreError("backup verification failed: " + ", ".join(report["problems"]))
    manifest = report["manifest"]
    _, files = _read_zip(zip_bytes)
    order = [n for n in manifest["table_order"] if n in manifest["tables"]]
    data = {n: _parse_rows(files[manifest["tables"][n]["file"]]) for n in order}
    deferred = _deferred_columns(order)
    restored_at = utc_now()

    class _Rollback(Exception):
        pass

    def work(tx) -> dict:
        conn = tx.conn
        conn.execute(text("SET LOCAL statement_timeout = 0"))
        if _alembic_revision(conn) != manifest["alembic_revision"]:
            raise RestoreError("schema revision differs: run 'alembic upgrade head' to the backup's revision first")
        busy = target_is_empty(conn)
        if busy:
            raise RestoreError("target database is not empty: " + ", ".join(busy))
        patches: list[tuple[Any, dict, dict]] = []
        estimates: list[dict] = []
        for name in order:
            table = m.metadata.tables[name]
            rows = [_coerce(table, r) for r in data[name]]
            if name == "users":
                for r in rows:
                    r.update(password_hash=NO_PASSWORD, must_change_password=True, temp_password_expires_at=None)
            later = deferred.get(name, [])
            if later:
                pk = [c.name for c in table.primary_key.columns]
                for r in rows:
                    vals = {c: r[c] for c in later if r.get(c) is not None}
                    if vals:
                        patches.append((table, {k: r[k] for k in pk}, vals))
                        for c in vals:
                            r[c] = None
            if name == "data_version":
                for r in rows:
                    conn.execute(update(table).where(table.c.id == r["id"]).values(
                        **{k: v for k, v in r.items() if k != "id"}))
            elif name in SEEDED_TABLES:
                _upsert(conn, table, rows)
            elif name == "estimates":
                _insert_estimates(conn, rows)
                estimates = rows
            elif rows:
                conn.execute(table.insert(), rows)
            if name == "estimate_lines":
                _finish_estimates(conn, estimates)
        if estimates and "estimate_lines" not in order:
            _finish_estimates(conn, estimates)
        for table, key, vals in patches:
            stmt = update(table)
            for k, v in key.items():
                stmt = stmt.where(table.c[k] == v)
            conn.execute(stmt.values(**vals))
        _reset_sequences(conn)
        totals = control_totals_sql(conn)
        if totals != manifest["control_totals"]:
            raise RestoreError("control totals differ after restore")
        counts = {n: len(data[n]) for n in order}
        tx.audit("backup.restored", "backup", None,
                 after={"counts": counts, "source_created_at": manifest["created_at"],
                        "source_audit_seq": totals["audit_seq"], "restored_at": restored_at})
        if dry_run:
            raise _Rollback()
        return {"counts": counts, "control_totals": totals}

    try:
        result = write(None, "backup.restore", work)
    except _Rollback:
        log.info("backup.restore_dry_run", tables=len(order))
        return {"dry_run": True, "counts": {n: len(data[n]) for n in order},
                "control_totals": manifest["control_totals"], "chain_ok": None}
    chain = verify_chain()
    log.info("backup.restored", tables=len(order), rows=sum(result["counts"].values()), chain_ok=chain.ok)
    if not chain.ok:
        raise RestoreError(f"audit chain verification failed after restore at seq {chain.first_bad_seq}")
    return {"dry_run": False, **result, "chain_ok": chain.ok}


# ============================================================================================ CLI support
def use_cli_database(env: dict | None = None) -> str:
    """
    Point this process at the database for a private CLI tool.

    Prefers ``MIGRATION_DATABASE_URL`` (Neon DIRECT endpoint, owner role) and falls back to the app's
    ``DATABASE_URL`` resolution. DSNs are read from the environment only — never from the command line,
    where they would leak into shell history and process listings. Returns a host label for messages.
    """
    env = os.environ if env is None else env
    raw = env.get("MIGRATION_DATABASE_URL")
    if raw:
        url = normalize_dsn(raw)
        Settings.database_url = staticmethod(lambda: url)  # type: ignore[method-assign]
    db.reset_engine()
    url = Settings.database_url()
    host = url.split("@", 1)[-1].split("/", 1)[0].split(":", 1)[0]
    return host
