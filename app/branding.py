"""
App branding: the company logo shown in the sidebar and on the sign-in page.

* Stored in the database (``app_settings['brand_logo']``) — Streamlit Community Cloud has an ephemeral file
  system, so a file on disk would vanish on the next restart. It is therefore also part of every backup.
* Only admins can change or reset it; both are audited (hash + size + type, never the image bytes).
* Accepted uploads are raster images identified by their **magic bytes** (PNG / JPEG / WEBP / GIF), never by
  the file name. SVG is refused on purpose: it can carry script and is embedded as a ``data:`` URI.
* Every upload is **re-encoded** with Pillow into a small PNG (longest side ``LOGO_PX``): large exports from
  design tools (several MB) become a few KB, and anything embedded in the original file (metadata, trailing
  data) is dropped. Only the re-encoded image is stored.
* Reading is public (the sign-in page shows the logo before anyone is authenticated).

User profile pictures (avatars) follow the same rules: stored in ``app_settings['avatar:<user id>']``
(re-encoded PNG, ``AVATAR_PX``), included in backups, audited without the image bytes. A user may change
their own picture; an admin may change anyone's. Without a picture the UI shows the name's first letter.
"""

from __future__ import annotations

import base64
import functools
import hashlib
import io
from pathlib import Path

from PIL import Image, UnidentifiedImageError
from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app import db
from app import models as m
from app.config import utc_now
from app.errors import DomainError, Forbidden, NotFound
from app.logging_config import actor_ref, get_logger
from app.permissions import Principal
from app.tx import write

log = get_logger("branding")

SETTING_KEY = "brand_logo"
MAX_UPLOAD_BYTES = 5 * 1024 * 1024        # raw upload limit (before re-encoding)
MAX_PIXELS = 40_000_000                   # decompression-bomb guard
LOGO_PX = 256                             # stored logo: longest side in pixels (shown at ~43px, sharp on HiDPI)
AVATAR_PX = 160                           # stored avatar: longest side in pixels (shown at ~39px)
AVATAR_PREFIX = "avatar:"
ACCEPTED_EXTENSIONS = ("png", "jpg", "jpeg", "webp", "gif")
DEFAULT_LOGO_PATH = Path(__file__).resolve().parent.parent / "assets" / "logo" / "default.png"


def detect_mime(data: bytes) -> str | None:
    """Image MIME type from the file signature, or ``None`` when it is not an accepted raster image."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    return None


def get_logo() -> dict | None:
    """``{"mime", "data" (base64), "sha256"}`` of the custom logo, or ``None`` when none is stored (the bundled default is used)."""
    def work(conn):
        return conn.execute(select(m.app_settings.c.value).where(m.app_settings.c.key == SETTING_KEY)).scalar()

    value = db.read(work, label="branding.get_logo")
    if not value or not value.get("data") or value.get("mime") not in {
            "image/png", "image/jpeg", "image/webp", "image/gif"}:
        return None
    return value


@functools.lru_cache(maxsize=1)
def default_logo() -> dict | None:
    """The bundled default logo (``assets/logo/default.png``, a 256px copy of ``Designer-4.png``), shown when
    no custom logo is stored. ``None`` if the file is missing, so the UI falls back to the ``د`` mark."""
    try:
        raw = DEFAULT_LOGO_PATH.read_bytes()
    except OSError:
        log.warning("branding.default_logo_missing", path=str(DEFAULT_LOGO_PATH))
        return None
    if detect_mime(raw) != "image/png":
        log.warning("branding.default_logo_invalid", path=str(DEFAULT_LOGO_PATH))
        return None
    return {"mime": "image/png", "data": base64.b64encode(raw).decode("ascii"),
            "sha256": hashlib.sha256(raw).hexdigest()}


def data_uri(logo: dict | None) -> str | None:
    return f"data:{logo['mime']};base64,{logo['data']}" if logo else None


def _require_admin(actor: Principal) -> None:
    if actor is None or not actor.is_admin:
        raise Forbidden()


def normalize_image(data: bytes, px: int = LOGO_PX) -> bytes:
    """Decode, shrink to ``px`` (longest side) and re-encode as PNG (transparency kept). Raises ``err_logo_type``."""
    try:
        with Image.open(io.BytesIO(data)) as img:
            if img.width * img.height > MAX_PIXELS:
                raise DomainError("err_logo_type")
            img.seek(0)                                   # first frame of an animated GIF/WEBP
            img = img.convert("RGBA")
            img.thumbnail((px, px), Image.Resampling.LANCZOS)
            out = io.BytesIO()
            img.save(out, format="PNG", optimize=True)
            return out.getvalue()
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError):
        raise DomainError("err_logo_type") from None


def _validated_png(data: bytes, px: int) -> dict:
    """Upload checks shared by logo and avatars → ``{"mime", "data", "sha256"}`` of the re-encoded PNG."""
    if not data:
        raise DomainError("err_logo_empty")
    if len(data) > MAX_UPLOAD_BYTES:
        raise DomainError("err_logo_too_large")
    if detect_mime(data) is None:
        raise DomainError("err_logo_type")
    png = normalize_image(data, px)
    return {"mime": "image/png", "data": base64.b64encode(png).decode("ascii"),
            "sha256": hashlib.sha256(png).hexdigest()}


def set_logo(admin: Principal, data: bytes) -> dict:
    """Validate, re-encode and store a new logo. Raises ``err_logo_empty`` / ``err_logo_too_large`` /
    ``err_logo_type``."""
    _require_admin(admin)
    value = _validated_png(data, LOGO_PX)
    mime, digest = value["mime"], value["sha256"]

    def work(tx):
        before = tx.conn.execute(select(m.app_settings.c.value).where(m.app_settings.c.key == SETTING_KEY)).scalar()
        tx.conn.execute(pg_insert(m.app_settings).values(key=SETTING_KEY, value=value, updated_by=admin.id)
                        .on_conflict_do_update(index_elements=[m.app_settings.c.key],
                                               set_={"value": value, "updated_by": admin.id, "updated_at": utc_now()}))
        tx.audit("branding.logo_changed", "app_settings", SETTING_KEY,
                 before={"sha256": (before or {}).get("sha256")},
                 after={"sha256": digest, "bytes": len(data), "mime": mime})

    write(admin, "branding.set_logo", work)
    log.info("branding.logo_changed", actor=actor_ref(admin.id), bytes=len(data), mime=mime)
    return value


def reset_logo(admin: Principal) -> None:
    """Go back to the bundled default logo (no-op when no custom logo is stored)."""
    _require_admin(admin)

    def work(tx):
        before = tx.conn.execute(delete(m.app_settings).where(m.app_settings.c.key == SETTING_KEY)
                                 .returning(m.app_settings.c.value)).scalar()
        if before is not None:
            tx.audit("branding.logo_reset", "app_settings", SETTING_KEY, before={"sha256": before.get("sha256")})

    write(admin, "branding.reset_logo", work)
    log.info("branding.logo_reset", actor=actor_ref(admin.id))


# ============================================================================ user avatars
def _avatar_key(user_id: int) -> str:
    return f"{AVATAR_PREFIX}{int(user_id)}"


def _require_self_or_admin(actor: Principal, user_id: int) -> None:
    if actor is None or not (actor.is_admin or actor.id == int(user_id)):
        raise Forbidden()


def get_avatar(user_id: int) -> dict | None:
    """``{"mime", "data", "sha256"}`` of the user's picture, or ``None`` (the UI shows the initial)."""
    def work(conn):
        return conn.execute(select(m.app_settings.c.value)
                            .where(m.app_settings.c.key == _avatar_key(user_id))).scalar()

    value = db.read(work, label="branding.get_avatar")
    return value if value and value.get("data") and value.get("mime") == "image/png" else None


def _store_avatar(actor: Principal | None, user_id: int, data: bytes) -> dict:
    value = _validated_png(data, AVATAR_PX)
    key = _avatar_key(user_id)

    def work(tx):
        exists = tx.conn.execute(select(m.users.c.id).where(m.users.c.id == int(user_id))).scalar()
        if exists is None:
            raise NotFound()
        before = tx.conn.execute(select(m.app_settings.c.value).where(m.app_settings.c.key == key)).scalar()
        by = actor.id if actor else None
        tx.conn.execute(pg_insert(m.app_settings).values(key=key, value=value, updated_by=by)
                        .on_conflict_do_update(index_elements=[m.app_settings.c.key],
                                               set_={"value": value, "updated_by": by, "updated_at": utc_now()}))
        tx.audit("user.avatar_changed", "user", int(user_id),
                 before={"sha256": (before or {}).get("sha256")},
                 after={"sha256": value["sha256"], "bytes": len(data)})

    write(actor, "branding.set_avatar", work)
    log.info("branding.avatar_changed", actor=actor_ref(actor.id if actor else None), user=actor_ref(int(user_id)))
    return value


def set_avatar(actor: Principal, user_id: int, data: bytes) -> dict:
    """Store a new picture for ``user_id`` (own picture, or any user's for an admin)."""
    _require_self_or_admin(actor, user_id)
    return _store_avatar(actor, user_id, data)


def set_avatar_cli(username: str, data: bytes) -> int:
    """Operator CLI (``scripts/set_avatar.py``): set a user's picture by username. Returns the user id."""
    from app.auth import normalize_username

    name = normalize_username(username)
    uid = db.read(lambda conn: conn.execute(select(m.users.c.id).where(m.users.c.username == name)).scalar(),
                  label="branding.avatar_lookup")
    if uid is None:
        raise NotFound()
    _store_avatar(None, uid, data)
    return uid


def reset_avatar(actor: Principal, user_id: int) -> None:
    """Remove the picture (back to the initial letter). No-op when none is stored."""
    _require_self_or_admin(actor, user_id)
    key = _avatar_key(user_id)

    def work(tx):
        before = tx.conn.execute(delete(m.app_settings).where(m.app_settings.c.key == key)
                                 .returning(m.app_settings.c.value)).scalar()
        tx.audit("user.avatar_removed", "user", int(user_id), before={"sha256": (before or {}).get("sha256")})

    write(actor, "branding.reset_avatar", work)
    log.info("branding.avatar_removed", actor=actor_ref(actor.id), user=actor_ref(int(user_id)))


__all__ = ["ACCEPTED_EXTENSIONS", "AVATAR_PX", "MAX_UPLOAD_BYTES", "data_uri", "default_logo", "detect_mime",
           "get_avatar", "get_logo", "normalize_image", "reset_avatar", "reset_logo", "set_avatar",
           "set_avatar_cli", "set_logo"]
