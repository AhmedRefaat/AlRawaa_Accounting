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
from app.errors import DomainError, Forbidden
from app.logging_config import actor_ref, get_logger
from app.permissions import Principal
from app.tx import write

log = get_logger("branding")

SETTING_KEY = "brand_logo"
MAX_UPLOAD_BYTES = 5 * 1024 * 1024        # raw upload limit (before re-encoding)
MAX_PIXELS = 40_000_000                   # decompression-bomb guard
LOGO_PX = 256                             # stored logo: longest side in pixels (shown at ~43px, sharp on HiDPI)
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


def normalize_image(data: bytes) -> bytes:
    """Decode, shrink to ``LOGO_PX`` and re-encode as PNG (transparency kept). Raises ``err_logo_type``."""
    try:
        with Image.open(io.BytesIO(data)) as img:
            if img.width * img.height > MAX_PIXELS:
                raise DomainError("err_logo_type")
            img.seek(0)                                   # first frame of an animated GIF/WEBP
            img = img.convert("RGBA")
            img.thumbnail((LOGO_PX, LOGO_PX), Image.Resampling.LANCZOS)
            out = io.BytesIO()
            img.save(out, format="PNG", optimize=True)
            return out.getvalue()
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError):
        raise DomainError("err_logo_type") from None


def set_logo(admin: Principal, data: bytes) -> dict:
    """Validate, re-encode and store a new logo. Raises ``err_logo_empty`` / ``err_logo_too_large`` /
    ``err_logo_type``."""
    _require_admin(admin)
    if not data:
        raise DomainError("err_logo_empty")
    if len(data) > MAX_UPLOAD_BYTES:
        raise DomainError("err_logo_too_large")
    if detect_mime(data) is None:
        raise DomainError("err_logo_type")
    png = normalize_image(data)
    mime = "image/png"
    digest = hashlib.sha256(png).hexdigest()
    value = {"mime": mime, "data": base64.b64encode(png).decode("ascii"), "sha256": digest}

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


__all__ = ["ACCEPTED_EXTENSIONS", "MAX_UPLOAD_BYTES", "data_uri", "default_logo", "detect_mime", "get_logo",
           "normalize_image",
           "reset_logo", "set_logo"]
