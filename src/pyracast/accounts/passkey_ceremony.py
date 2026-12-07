import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from allauth.mfa.adapter import get_adapter
from allauth.mfa.webauthn.internal import auth
from django.core.exceptions import ValidationError


def invalid_passkey() -> ValidationError:
    return get_adapter().validation_error("incorrect_code")


def bind_ceremony(path: str, state: dict[str, Any]) -> None:
    auth.set_state({**state, "path": path, "expires": time.time() + 300})


@contextmanager
def consume_ceremony(path: str) -> Iterator[dict[str, Any] | None]:
    # allauth holds one challenge per session. Every submitted answer spends that challenge.
    state = auth.get_state() or {}
    try:
        fresh = state.get("path") == path and time.time() < state.get("expires", 0)
        yield state if fresh else None
    finally:
        auth.clear_state()
