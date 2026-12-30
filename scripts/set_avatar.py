r"""
Set a user's profile picture (avatar) from an image file — private operator CLI.

    # PowerShell (or use scripts\set_avatar.ps1, which asks for the Neon URL at a hidden prompt)
    $env:MIGRATION_DATABASE_URL = "<Neon DIRECT DSN>"
    .\.venv\Scripts\python -m scripts.set_avatar --username batota --image assets\usersLogo\Designer-3.png
    # POSIX
    MIGRATION_DATABASE_URL=... python -m scripts.set_avatar --username batota --image path/to/photo.png

The image goes through the same checks as an upload in the app (magic bytes, size limit, re-encoded to a
small PNG) and the change is written to the audit trail as the *system* actor. Inside the app, every user can
change their own picture under "My account", and an admin can change anyone's under "Users & permissions".
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Set a user's profile picture")
    parser.add_argument("--username", required=True, help="the user's sign-in name")
    parser.add_argument("--image", required=True, type=Path, help="PNG / JPG / WEBP / GIF file")
    args = parser.parse_args(argv)

    from app import branding
    from app.backup import use_cli_database
    from app.errors import DomainError

    try:
        data = args.image.read_bytes()
    except OSError as exc:
        print(f"REFUSED: cannot read {args.image}: {exc.strerror}", file=sys.stderr)
        return 2
    print(f"database host: {use_cli_database()}")
    try:
        uid = branding.set_avatar_cli(args.username, data)
    except DomainError as exc:
        print(f"REFUSED: {exc.code} (unknown username or not an accepted image)", file=sys.stderr)
        return 2
    print(f"profile picture set for '{args.username.lower()}' (user id {uid})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
