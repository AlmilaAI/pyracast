from base64 import b64decode, b64encode
from collections.abc import Mapping
from datetime import datetime
from typing import cast

from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.utils import translation

from pyracast.mail.send import sending_domain
from pyracast.notifications.models import NotificationDelivery, PreparedMessageFormat
from pyracast.notifications.reminder_notice import (
    forecast_mail,
    reminder_headers,
    unavailable_text,
)
from pyracast.notifications.rendering import render_forecast

XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def message_id(delivery: NotificationDelivery) -> str:
    return f"<reminder.{delivery.message_token}@{sending_domain()}>"


def _headers(delivery: NotificationDelivery) -> dict[str, str]:
    return {"Message-ID": message_id(delivery), **reminder_headers(delivery.language)}


def build_message(delivery: NotificationDelivery) -> EmailMultiAlternatives:
    payload = cast(dict[str, str], delivery.prepared_message)
    if payload.get("format") == PreparedMessageFormat.PLAIN:
        return _plain_message(delivery, payload)
    return _restore_message(delivery, payload)


def render_message(
    delivery: NotificationDelivery,
    report_context: dict[str, object],
    *,
    prepared_at: datetime,
    stale: bool,
    loss_prompt: Mapping[str, object] | None = None,
    due_line: str = "",
) -> EmailMultiAlternatives:
    with translation.override(delivery.language):
        return _restore_message(
            delivery,
            render_forecast(
                prepared_at=prepared_at,
                report_context=report_context,
                stale=stale,
                mail=forecast_mail(delivery, due_line=due_line),
                loss_prompt=loss_prompt,
            ),
        )


def _plain_message(
    delivery: NotificationDelivery, payload: dict[str, str]
) -> EmailMultiAlternatives:
    return EmailMultiAlternatives(
        subject=payload["subject"],
        body=payload["body"],
        from_email=settings.DEFAULT_FROM_EMAIL,
        headers=_headers(delivery),
    )


def build_unavailable_message(
    delivery: NotificationDelivery,
) -> tuple[EmailMultiAlternatives, dict[str, object]]:
    existing = delivery.prepared_message
    if isinstance(existing, dict) and existing.get("format") == PreparedMessageFormat.PLAIN:
        payload = existing
    else:
        with translation.override(delivery.language):
            subject, body = unavailable_text(delivery)
        payload = {
            "format": PreparedMessageFormat.PLAIN,
            "subject": subject,
            "body": body,
            "stop_footer": True,
        }
    return _plain_message(delivery, cast(dict[str, str], payload)), payload


def _restore_message(
    delivery: NotificationDelivery, payload: dict[str, str]
) -> EmailMultiAlternatives:
    message = _plain_message(delivery, payload)
    message.attach_alternative(payload["html"], "text/html")
    if "attachment_base64" in payload:
        message.attach(
            payload["attachment_name"],
            b64decode(payload["attachment_base64"], validate=True),
            XLSX_MIME,
        )
    return message


def message_payload(message: EmailMultiAlternatives) -> dict[str, str]:
    payload = {
        "subject": str(message.subject),
        "body": str(message.body),
        "html": cast(str, message.alternatives[0][0]),
        "format": PreparedMessageFormat.XLSX,
    }
    for name, content, _mimetype in message.attachments:
        payload["attachment_name"] = cast(str, name)
        payload["attachment_base64"] = b64encode(cast(bytes, content)).decode("ascii")
    return payload
