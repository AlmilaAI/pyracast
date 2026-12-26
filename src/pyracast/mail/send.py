from collections.abc import Callable
from contextlib import suppress
from email.utils import make_msgid, parseaddr

from django.conf import settings
from django.core import mail
from django.core.exceptions import ImproperlyConfigured
from django.core.mail import EmailMessage
from django.core.mail.backends.base import BaseEmailBackend

from pyracast.mail.errors import MailFailure, NotSentError, SendCancelledError


def sending_domain(sender: str | None = None) -> str:
    return parseaddr(sender or settings.DEFAULT_FROM_EMAIL)[1].rpartition("@")[2]


def configured_mailer(mailer: str = "default") -> BaseEmailBackend:
    try:
        return mail.mailers[mailer]
    except ImproperlyConfigured, ValueError, TypeError:
        raise NotSentError(
            "The mail backend configuration is invalid.", code=MailFailure.CONFIGURATION_INVALID
        ) from None


def probe() -> None:
    backend = configured_mailer()
    try:
        backend.fail_silently = False
        backend.open()
    finally:
        with suppress(OSError):
            backend.close()


def send(
    message: EmailMessage,
    *,
    mailer: str = "default",
    before_send: Callable[[], bool] | None = None,
) -> None:
    """``before_send`` runs after the connection opens and before the mail transaction; returning
    False raises ``SendCancelledError`` and nothing is transmitted."""
    if before_send is None and not message.recipients():
        raise NotSentError("The message has no recipient.")
    backend = configured_mailer(mailer)
    try:
        backend.fail_silently = False
        backend.open()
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
        if not message.recipients():
            raise NotSentError("The mail has no recipient.")
        message.extra_headers.setdefault(
            "Message-ID", make_msgid(domain=sending_domain(message.from_email))
        )
        if backend.send_messages([message]) != 1:
            raise NotSentError("The mail backend did not send the message.")
    finally:
        # QUIT cannot revoke an already acknowledged DATA response.
        with suppress(OSError):
            backend.close()
