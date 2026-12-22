import hashlib
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from django.contrib.sessions.exceptions import SessionInterrupted
from django.core.exceptions import ImproperlyConfigured
from django.db import OperationalError, connections, transaction

_LOCK_TIMEOUT = "5s"
_release: ContextVar[Callable[[], None]] = ContextVar(
    "pyracast_session_release", default=lambda: None
)


class SessionBusyError(Exception):
    pass


def release_session() -> None:
    # Ends the serialization of the current request early: the request must not save its session
    # after this call.
    _release.get()()


@contextmanager
def serialize_session(session_key: str) -> Iterator[None]:
    connection = connections["default"]
    if connection.settings_dict["OPTIONS"].get("pool") not in (None, False):
        raise ImproperlyConfigured("Session serialization requires a direct PostgreSQL connection.")
    digest = hashlib.sha256(b"pyracast.session-request.v1\0" + session_key.encode("ascii")).digest()
    lock_id = int.from_bytes(digest[:8], signed=True)
    try:
        # The wait applies to this transaction only; the advisory lock outlives it.
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute("SELECT set_config('lock_timeout', %s, true)", [_LOCK_TIMEOUT])
            cursor.execute("SELECT pg_advisory_lock(%s)", [lock_id])
            locked_connection = connection.connection
    except OperationalError as error:
        if getattr(error.__cause__, "sqlstate", None) != "55P03":
            connection.close()
            raise
        raise SessionBusyError from None
    except BaseException:
        connection.close()
        raise

    held = True

    def require_locked_connection(
        execute: Callable[..., Any], sql: str, params: Any, many: bool, context: Any
    ) -> Any:
        if held and connection.connection is not locked_connection:
            raise SessionInterrupted("The session serialization connection changed.")
        return execute(sql, params, many, context)

    def release() -> None:
        nonlocal held
        if not held:
            return
        held = False
        if connection.connection is not locked_connection or not connection.is_usable():
            connection.close()
            raise SessionInterrupted("The session serialization connection was lost.")
        try:
            with connection.cursor() as release_cursor:
                release_cursor.execute("SELECT pg_advisory_unlock(%s)", [lock_id])
                released = release_cursor.fetchone()[0]
            if not released:
                connection.close()
                raise SessionInterrupted("The session serialization lock was lost.")
        except BaseException:
            connection.close()
            raise

    token = _release.set(release)
    try:
        with connection.execute_wrapper(require_locked_connection):
            yield
    finally:
        _release.reset(token)
        release()
