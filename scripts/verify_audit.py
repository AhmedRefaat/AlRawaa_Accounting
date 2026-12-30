r"""
Verify the tamper-evident audit hash chain (exit code 0 = intact, 1 = broken).

    .\.venv\Scripts\python -m scripts.verify_audit        # PowerShell
    python -m scripts.verify_audit                         # POSIX

Recomputes ``sha256(prev_hash + event)`` for every audit event from genesis and compares the result with
the stored hashes and the chain head in ``data_version``. A database owner can drop the append-only
triggers, but cannot rewrite history without this check failing. Run after restores, before releases and
on a schedule (see docs/RUNBOOK.md).
"""

from __future__ import annotations

import sys


def main(argv: list[str] | None = None) -> int:
    from app.audit import verify_chain
    from app.backup import use_cli_database

    host = use_cli_database()
    report = verify_chain()
    print(f"database host: {host}")
    print(f"events checked: {report.checked}")
    if report.ok:
        print("audit chain OK")
        return 0
    print(f"AUDIT CHAIN BROKEN at seq {report.first_bad_seq} ({report.problem})", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
