"""User-facing domain errors. ``code`` is a locale key (``err_*``) so messages are bilingual."""

from __future__ import annotations


class DomainError(Exception):
    """Validation / permission / state error that is safe to show to the user (translated via its code)."""

    def __init__(self, code: str, **params):
        super().__init__(code)
        self.code = code
        self.params = params


class Forbidden(DomainError):
    """The actor is not allowed to perform the action or see the object. Message is deliberately generic."""

    def __init__(self, code: str = "err_forbidden"):
        super().__init__(code)


class NotFound(DomainError):
    """Unknown OR out-of-scope object (we never reveal which, to avoid existence probing)."""

    def __init__(self, code: str = "err_not_found"):
        super().__init__(code)


class Conflict(DomainError):
    """Concurrent modification / duplicate / state no longer valid."""


def require(condition: bool, code: str, **params) -> None:
    if not condition:
        raise DomainError(code, **params)


def allow(condition: bool) -> None:
    """Permission gate: raise :class:`Forbidden` unless ``condition``."""
    if not condition:
        raise Forbidden()
