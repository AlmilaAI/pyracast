from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from time import monotonic

from django.core import mail
from django.core.exceptions import ImproperlyConfigured
from django.core.mail import EmailMessage
from django.core.mail.backends.base import BaseEmailBackend

from pyracast.background.deadlines import MAIL_TRANSPORT_EXCHANGE
from pyracast.mail.errors import MailFailure, NotSentError, SendCancelledError

_exchange_deadline: ContextVar[float | None] = ContextVar("mail_exchange_deadline", default=None)


def configured_mailer() -> BaseEmailBackend:
    try:
        return mail.mailers["default"]
    except ImproperlyConfigured, ValueError, TypeError:
        raise NotSentError(
            "The mail backend configuration is invalid.", code=MailFailure.CONFIGURATION_INVALID
        ) from None


def exchange_deadline() -> float:
    """The monotonic moment by which a transport ends the exchange under way; a transport used
    outside ``send`` starts its exchange when it asks."""
    deadline = _exchange_deadline.get()
    return _deadline_from_now() if deadline is None else deadline


def _deadline_from_now() -> float:
    return monotonic() + MAIL_TRANSPORT_EXCHANGE.total_seconds()


@contextmanager
def _bounded_exchange() -> Iterator[None]:
    token = _exchange_deadline.set(_deadline_from_now())
    try:
        yield
    finally:
        _exchange_deadline.reset(token)


def probe() -> None:
    backend = configured_mailer()
    try:
        backend.fail_silently = False
        backend.open()
    finally:
        with suppress(OSError):
            backend.close()


def send(message: EmailMessage, *, before_send: Callable[[], bool] | None = None) -> None:
    """``before_send`` runs after the connection opens and before the mail transaction; returning
    False raises ``SendCancelledError`` and nothing is transmitted."""
    if not message.recipients():
        raise NotSentError("The message has no recipient.")
    backend = configured_mailer()
    try:
        backend.fail_silently = False
        backend.open()
        # The exchange starts before the transmit marker, so it ends within MAIL_EXCHANGE of it.
        with _bounded_exchange():
            if before_send is not None:
                try:
                    permitted = before_send()
                except Exception:
                    raise NotSentError(
                        "Transmission authority could not be confirmed.",
                        code=MailFailure.PREPARATION_FAILED,
                    ) from None
                if not permitted:
                    raise SendCancelledError
            if backend.send_messages([message]) != 1:
                raise NotSentError("The mail backend did not send the message.")
    finally:
        # QUIT cannot revoke an already acknowledged DATA response.
        with suppress(OSError):
            backend.close()
