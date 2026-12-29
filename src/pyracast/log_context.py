import contextvars
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from typing import Any

import structlog


def bind_context(**values: object) -> None:
    """Bind non-None structured fields onto the current execution context."""
    present = {key: value for key, value in values.items() if value is not None}
    if present:
        structlog.contextvars.bind_contextvars(**present)


def unbind_context(*keys: str) -> None:
    """Remove keys from the current execution context when present."""
    if keys:
        structlog.contextvars.unbind_contextvars(*keys)


def clear_context() -> None:
    """Clear all contextvars bound by Pyracast logging."""
    structlog.contextvars.clear_contextvars()


def get_context() -> Mapping[str, Any]:
    """Return a shallow snapshot of the currently bound logging context."""
    return dict(structlog.contextvars.get_contextvars())


def get_request_id() -> str | None:
    """Return the active request_id if one is bound as a non-empty string."""
    value = structlog.contextvars.get_contextvars().get("request_id")
    return value if isinstance(value, str) and value else None


@contextmanager
def scoped_context(**values: object) -> Iterator[None]:
    """Bind non-None fields for the duration of a block and restore prior values on exit."""
    present = {key: value for key, value in values.items() if value is not None}
    if not present:
        yield
        return
    with structlog.contextvars.bound_contextvars(**present):
        yield


def copy_context_run[**P, R](fn: Callable[P, R]) -> Callable[P, R]:
    """Wrap `fn` so a worker thread runs it with a copy of the caller's contextvars."""
    context = contextvars.copy_context()

    def runner(*args: P.args, **kwargs: P.kwargs) -> R:
        return context.copy().run(fn, *args, **kwargs)

    return runner
