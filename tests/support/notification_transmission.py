from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from typing import ClassVar

from django.core.mail import EmailMessage
from django.core.mail.backends.base import BaseEmailBackend
from django.db import connection
from django.test import override_settings

from pyracast.notifications.jobs import process_notification
from pyracast.notifications.models import NotificationDelivery
from pyracast.notifications.recipients import Headers, carries_exactly

BACKEND = "tests.support.notification_transmission.OpeningBackend"


class OpeningBackend(BaseEmailBackend):
    """Records what it is asked to send; `action` runs as the connection opens and `reply`
    answers each message in place of the mail server, raising to refuse it."""

    action: ClassVar[Callable[[], object] | None] = None
    reply: ClassVar[Callable[[EmailMessage], None] | None] = None
    sent: ClassVar[list[EmailMessage]] = []

    def open(self) -> bool:
        assert not connection.in_atomic_block
        action = type(self).action
        if action is not None:
            action()
        return True

    def send_messages(self, email_messages: Sequence[EmailMessage] | None) -> int:
        assert not connection.in_atomic_block
        assert email_messages is not None
        reply = type(self).reply
        for message in email_messages:
            if reply is not None:
                reply(message)
            self.sent.append(message)
        return len(email_messages)


@contextmanager
def replying(reply: Callable[[EmailMessage], None]) -> Iterator[list[EmailMessage]]:
    OpeningBackend.action, OpeningBackend.reply, OpeningBackend.sent = None, reply, []
    try:
        with override_settings(MAILERS={"default": {"BACKEND": BACKEND}}):
            yield OpeningBackend.sent
    finally:
        OpeningBackend.reply = None


def assert_wire(message: EmailMessage, expected: Headers) -> None:
    assert (message.to, message.cc, message.bcc) == expected
    assert carries_exactly(message, expected)


def transmit_forecast(delivery: NotificationDelivery, expected: Headers) -> None:
    delivery.refresh_from_db()
    with replying(lambda _: None) as sent:
        assert process_notification(delivery.pk, delivery.available_at)
    (message,) = sent
    assert_wire(message, expected)
