"""Per-context data-space identity (ContextVar).

All request-scoped session/path/key helpers consult ``get_current_space_id()``.
The default is always ``"default"`` so existing code and tests keep working when
space selection is not used.
"""

from __future__ import annotations

import re
from contextlib import contextmanager
from contextvars import ContextVar, Token
from typing import Any, Callable, Generator, Mapping, TypeVar

DEFAULT_SPACE_ID = "default"
_SPACE_ID_RE = re.compile(r"^(?:default|sp_[0-9a-f]{16})$")
_current_space: ContextVar[str] = ContextVar("current_space_id", default=DEFAULT_SPACE_ID)

T = TypeVar("T")


class InvalidSpaceId(ValueError):
    """Raised when a caller supplies a malformed data-space identifier."""


def validate_space_id(space_id: str) -> str:
    if not isinstance(space_id, str) or not _SPACE_ID_RE.fullmatch(space_id):
        raise InvalidSpaceId("数据空间标识非法")
    return space_id


def token_space_id(payload: Mapping[str, Any] | None) -> str:
    """Read the data-space claim from a decoded token payload.

    Tokens issued before multi-space support have no claim and remain bound to
    the default space.  A present but malformed claim fails closed.
    """
    raw = (payload or {}).get("space_id", DEFAULT_SPACE_ID)
    if not isinstance(raw, str):
        raise InvalidSpaceId("数据空间标识非法")
    return validate_space_id(raw)


def get_current_space_id() -> str:
    value = _current_space.get()
    if not isinstance(value, str) or not _SPACE_ID_RE.fullmatch(value):
        return DEFAULT_SPACE_ID
    return value


def _set_space(space_id: str) -> Token:
    validate_space_id(space_id)
    return _current_space.set(space_id)


def reset_space_token(token: Token) -> None:
    _current_space.reset(token)


@contextmanager
def current_space(space_id: str) -> Generator[None, None, None]:
    token = _set_space(space_id)
    try:
        yield
    finally:
        reset_space_token(token)


def run_in_space(space_id: str, fn: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    """Run a synchronous callable with a temporary space context."""
    with current_space(space_id):
        return fn(*args, **kwargs)


def reset_space_context() -> None:
    """Set the context back to default (convenience for test setups)."""
    _current_space.set(DEFAULT_SPACE_ID)


__all__ = [
    "DEFAULT_SPACE_ID",
    "InvalidSpaceId",
    "validate_space_id",
    "token_space_id",
    "get_current_space_id",
    "current_space",
    "run_in_space",
    "reset_space_context",
]
