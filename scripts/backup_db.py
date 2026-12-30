r"""
Write a secret-free, self-verifying logical backup ZIP of the Daftar database.

    # PowerShell
    $env:MIGRATION_DATABASE_URL = "postgresql://owner:***@ep-xxx.REGION.aws.neon.tech/daftar?sslmode=require"
    .\.venv\Scripts\python -m scripts.backup_db --out backups\
    # POSIX
    MIGRATION_DATABASE_URL=... python -m scripts.backup_db --out backups/

The DSN is read from ``MIGRATION_DATABASE_URL`` (preferred: Neon DIRECT endpoint) or ``DATABASE_URL``;
never pass it on the command line. Output: ``daftar-backup-<UTC>.zip`` + its SHA-256 on stdout. The CLI
backup is recorded in the audit trail as a *system* event.

What the logical backup does NOT contain (by design): password hashes, login sessions, login throttling
and idempotency keys. For a full physical copy (including hashes) use, from a trusted machine:

    pg_dump --format=custom --no-owner --no-privileges --file daftar.dump "$MIGRATION_DATABASE_URL"

against the DIRECT (non-pooled) endpoint, store it encrypted, and restore with ``pg_restore`` into a
NEW Neon branch/database. Neon point-in-time restore / branch restore is the first line of recovery; this
tool complements it with an app-level, hash-verified export.
"""

from __future__ import annotations

import argparse
import hashlib
import sys
from pathlib import Path


def run(out: str | Path, *, quiet: bool = False) -> Path:
    """Create the backup file and audit it; returns the written path."""
    from app import audit
    from app.backup import backup_filename, snapshot_zip, verify_backup

    data, manifest = snapshot_zip()
    check = verify_backup(data)
    if not check["ok"]:
        raise SystemExit("backup self-check failed: " + ", ".join(check["problems"]))
    as_dir = str(out).endswith(("/", "\\")) or Path(out).is_dir() or Path(out).suffix.lower() != ".zip"
    out = Path(out)
    path = out / backup_filename(manifest) if as_dir else out
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    digest = hashlib.sha256(data).hexdigest()
    counts = {n: meta["rows"] for n, meta in manifest["tables"].items()}
    audit.record(None, "backup.created", "backup", None,
                 after={"counts": counts, "sha256": digest, "via": "cli",
                        "audit_seq": manifest["control_totals"]["audit_seq"]})
    if not quiet:
        print(f"backup written: {path}")
        print(f"sha256: {digest}")
        print(f"tables: {len(counts)}  rows: {sum(counts.values())}  alembic: {manifest['alembic_revision']}")
    return path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--out", default="backups/", help="output directory or .zip path (default: backups/)")
    args = parser.parse_args(argv)
    from app.backup import use_cli_database

    host = use_cli_database()
    print(f"database host: {host}")
    run(args.out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
