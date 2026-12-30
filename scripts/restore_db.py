r"""
Restore a Daftar backup ZIP into an EMPTY, freshly migrated database (restore rehearsal / disaster recovery).

    # 1) create the target (new Neon branch or database) and migrate it to the backup's revision
    $env:MIGRATION_DATABASE_URL = "<DIRECT DSN of the NEW target>"
    .\.venv\Scripts\python -m alembic upgrade head
    # 2) rehearse, then restore
    .\.venv\Scripts\python -m scripts.restore_db backups\daftar-backup-20261230T180000Z.zip --dry-run
    .\.venv\Scripts\python -m scripts.restore_db backups\daftar-backup-20261230T180000Z.zip
    # 3) regain access (restored accounts have NO usable password)
    .\.venv\Scripts\python -m scripts.bootstrap_admin --recover <admin-username>

Refuses when the target holds anything beyond the migration seed, when the schema revision differs, or when
the ZIP fails its hash/control-total verification. After COMMIT it re-verifies the audit hash chain and
prints the control totals so they can be compared with the source (see docs/RUNBOOK.md).
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path


def run(path: str | Path, *, dry_run: bool = False) -> dict:
    from app.backup import restore_backup

    return restore_backup(Path(path).read_bytes(), dry_run=dry_run)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Restore a Daftar backup ZIP into an empty migrated database")
    parser.add_argument("zip_path")
    parser.add_argument("--dry-run", action="store_true", help="run every step, then roll back")
    args = parser.parse_args(argv)
    from app.backup import RestoreError, use_cli_database

    host = use_cli_database()
    print(f"target database host: {host}")
    try:
        result = run(args.zip_path, dry_run=args.dry_run)
    except RestoreError as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 2
    print("DRY RUN - nothing was committed" if result["dry_run"] else "restore committed")
    print(f"rows restored: {sum(result['counts'].values())} in {len(result['counts'])} tables")
    for key, value in result["control_totals"].items():
        print(f"  {key}: {value}")
    if not result["dry_run"]:
        print(f"audit chain verified: {result['chain_ok']}")
        print("next: python -m scripts.bootstrap_admin --recover <admin-username> (all passwords were reset)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
