"""Unit tests (no database): password hashing, temporary passwords, policy, username normalization."""

from __future__ import annotations

import math
import re

import pytest
from argon2 import extract_parameters, Type

from app import auth
from app.errors import DomainError


def test_hash_is_argon2id_with_owasp_parameters():
    h = auth.hash_password("correct horse battery")
    params = extract_parameters(h)
    assert h.startswith("$argon2id$")
    assert params.type is Type.ID
    assert (params.time_cost, params.memory_cost, params.parallelism) == (2, 19456, 1)
    assert auth.verify_password(h, "correct horse battery")
    assert not auth.verify_password(h, "correct horse batterY")
    assert not auth.verify_password("x", "anything")          # malformed hash never raises
    assert auth.hash_password("same") != auth.hash_password("same")  # salted


def test_temp_password_format_and_entropy():
    seen = set()
    for _ in range(200):
        pw = auth.generate_temp_password()
        assert re.fullmatch(r"([A-Z2-9]{4}-){6}[A-Z2-9]{2}", pw), pw
        assert not set(pw) & set("01OIL")
        seen.add(pw)
    assert len(seen) == 200
    assert auth.TEMP_LENGTH * math.log2(len(auth.TEMP_ALPHABET)) >= 128
    assert len(set(auth.TEMP_ALPHABET)) == len(auth.TEMP_ALPHABET)


@pytest.mark.parametrize("pw, code", [
    ("short1", "err_password_short"),
    ("aaaaaaaaaaaa", "err_password_repeated"),
    ("xx-khalid99-yy", "err_password_username"),
    ("Mahmoud-2026!", "err_password_username"),   # contains a part of the full name
    ("Password123", "err_password_common"),
    ("qwerty123!!", "err_password_common"),
])
def test_password_policy_rejects(pw, code):
    with pytest.raises(DomainError) as e:
        auth.check_password_policy(pw, "khalid99", "Ahmed Mahmoud")
    assert e.value.code == code


def test_password_policy_accepts_strong_and_reports_min_length():
    auth.check_password_policy("Nile-river-2026", "khalid99", "Ahmed Mahmoud")
    with pytest.raises(DomainError) as e:
        auth.check_password_policy("abc", "u", "")
    assert e.value.params["n"] >= 8


def test_normalize_username():
    assert auth.normalize_username("  C١٠٢٦ ") == "c1026"
    assert auth.normalize_username("Admin") == "admin"
    assert auth.normalize_username("c۱۰۲۶") == "c1026"
    assert auth.normalize_username(None) == ""


@pytest.mark.parametrize("username, full_name, expected", [
    ("fatma", "", True), ("admin", "FATAMA Ali", True), ("x", "Fatima", True),
    ("u1", "فاطمة محمد", True), ("u2", "فاطمه", True), ("FaTmA.admin", "", True),
    ("khalid", "Khalid Ali", False), ("c1026", "عميل", False), ("", None, False),
])
def test_celebration_matcher(username, full_name, expected):
    assert auth.is_celebration_user(username, full_name) is expected
