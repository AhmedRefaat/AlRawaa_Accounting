"""Integration (real PostgreSQL): admin-changeable app logo stored in the DB, validated, re-encoded, audited."""

from __future__ import annotations

import base64
import io

import pytest
from PIL import Image
from sqlalchemy import text

from app import auth, branding
from app.errors import DomainError, Forbidden
from tests.conftest import make_user

pytestmark = pytest.mark.integration


def _image(fmt: str, size=(64, 64)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, (23, 63, 53)).save(buf, format=fmt)
    return buf.getvalue()


def _code(fn, *a) -> str:
    with pytest.raises(DomainError) as e:
        fn(*a)
    return e.value.code


def test_admin_sets_and_resets_logo_with_audit(pg, admin):
    assert branding.get_logo() is None
    branding.set_logo(admin, _image("JPEG", (2400, 1200)))      # a large design export
    logo = branding.get_logo()
    stored = base64.b64decode(logo["data"])
    assert logo["mime"] == "image/png" and stored.startswith(b"\x89PNG")
    assert Image.open(io.BytesIO(stored)).size == (256, 128)    # shrunk, aspect ratio kept
    assert branding.data_uri(logo).startswith("data:image/png;base64,")

    branding.reset_logo(admin)
    assert branding.get_logo() is None
    with pg.connect() as c:
        rows = c.execute(text("SELECT action, after::text FROM audit_events WHERE action LIKE 'branding.%' "
                              "ORDER BY id")).all()
    assert [r.action for r in rows] == ["branding.logo_changed", "branding.logo_reset"]
    assert logo["data"] not in rows[0].after                 # hash/size only, never the image itself


def test_logo_validation_and_admin_only(pg, admin):
    assert _code(branding.set_logo, admin, b"") == "err_logo_empty"
    assert _code(branding.set_logo, admin, b"<svg onload=alert(1)>") == "err_logo_type"
    assert _code(branding.set_logo, admin, b"\x89PNG\r\n\x1a\n not really a png") == "err_logo_type"
    assert _code(branding.set_logo, admin, _image("PNG") + b"\x00" * branding.MAX_UPLOAD_BYTES) == \
        "err_logo_too_large"
    uid = make_user(pg, "emp_logo", "employee")
    with pg.connect() as c:
        emp = auth.load_principal(c, uid)
    with pytest.raises(Forbidden):
        branding.set_logo(emp, _image("PNG"))
    with pytest.raises(Forbidden):
        branding.reset_logo(emp)
    assert branding.get_logo() is None
def test_bundled_default_logo_is_a_small_png():
    """The default logo (Designer-4) ships with the app and is used whenever no custom logo is stored."""
    logo = branding.default_logo()
    assert logo and logo["mime"] == "image/png"
    with Image.open(io.BytesIO(base64.b64decode(logo["data"]))) as img:
        assert max(img.size) <= branding.LOGO_PX
