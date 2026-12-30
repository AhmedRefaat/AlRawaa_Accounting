"""
Bilingual strings (Arabic RTL default, English LTR).

* Catalogues live in ``app/locales/ar.json`` and ``en.json``. Additional ``ar.<module>.json`` /
  ``en.<module>.json`` fragments are merged at load (lets modules own their strings without conflicts).
  A unit test asserts both languages have identical key sets.
* ``t(key, **kw)`` formats with ``str.format``; a missing key falls back to the key and is logged once.
* The active language is ``st.session_state["lang"]`` (persisted per user in ``users.lang``).
  Outside Streamlit (scripts/tests) ``lang()`` returns the explicit override or ``ar``.
"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

from app.logging_config import get_logger

log = get_logger("i18n")
LANGS = ("ar", "en")
_DIR = Path(__file__).resolve().parent / "locales"
_missing: set[tuple[str, str]] = set()
_override: str | None = None


@lru_cache(maxsize=None)
def catalog(language: str) -> dict[str, str]:
    """Merged catalogue for one language (base file first, fragments in name order)."""
    merged: dict[str, str] = {}
    base = _DIR / f"{language}.json"
    files = [base] + sorted(p for p in _DIR.glob(f"{language}.*.json"))
    for path in files:
        data = json.loads(path.read_text(encoding="utf-8"))
        dupes = set(data) & set(merged)
        if dupes:
            log.warning("i18n.duplicate_keys", file=path.name, keys=",".join(sorted(dupes)[:10]))
        merged.update(data)
    return merged


def set_lang_override(language: str | None) -> None:
    """For scripts/tests: force a language without Streamlit."""
    global _override
    _override = language


def lang() -> str:
    if _override:
        return _override
    try:
        import streamlit as st

        value = st.session_state.get("lang", "ar")
    except Exception:  # noqa: BLE001 - no Streamlit runtime
        value = "ar"
    return value if value in LANGS else "ar"


def is_rtl(language: str | None = None) -> bool:
    return (language or lang()) == "ar"


def t(key: str, language: str | None = None, **kw) -> str:
    language = language or lang()
    text = catalog(language).get(key)
    if text is None:
        if (language, key) not in _missing:
            _missing.add((language, key))
            log.warning("i18n.missing", key=key, lang=language)
        text = key
    if kw:
        try:
            return text.format(**kw)
        except (KeyError, IndexError, ValueError):
            log.warning("i18n.format_error", key=key, lang=language)
    return text


def label(row, prefix: str = "name", language: str | None = None) -> str:
    """Pick ``name_ar`` / ``name_en`` from a catalogue row (mapping or attribute access)."""
    language = language or lang()
    get = row.get if hasattr(row, "get") else (lambda k: getattr(row, k, None))
    return get(f"{prefix}_{language}") or get(f"{prefix}_ar") or ""
