from urllib.parse import urlencode
from uuid import UUID

from django.conf import settings
from django.core import signing
from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext
from django.views.decorators.debug import sensitive_variables

from pyracast.accounts.authorization import Member, authorize_under_lock
from pyracast.accounts.event_mail import EVENT_MAIL_LIFETIME
from pyracast.accounts.mail_intents import enqueue_mail
from pyracast.accounts.models import OutboundMailKind, Tenant, WorkspaceRole
from pyracast.errors import DomainError, ErrorCode
from pyracast.notifications.models import NotificationDelivery, ReminderSchedule
from pyracast.notifications.operations import recipient_limit
from pyracast.notifications.recipients import (
    effective_recipients,
    recipient_key,
    withdraw_open_candidates,
)
from pyracast.regions.models import Region

_SALT = "pyracast.forecast-mail.stop"


def _token(delivery: NotificationDelivery) -> str:
    return signing.Signer(salt=_SALT).sign(str(delivery.message_token))


def forecast_stop_url(delivery: NotificationDelivery) -> str:
    token = "preview" if delivery.pk is None else _token(delivery)
    return f"{settings.PYRACAST_PUBLIC_ORIGIN}/app/stop-forecast-emails/#token={token}"


def one_click_url(delivery: NotificationDelivery) -> str:
    query = urlencode({"token": _token(delivery)})
    return f"{settings.PYRACAST_PUBLIC_ORIGIN}/api/forecast-email/one-click/?{query}"


@sensitive_variables("token")
def _sent_mail(token: str, *, lock: bool = False) -> NotificationDelivery:
    try:
        key = UUID(signing.Signer(salt=_SALT).unsign(token))
    except (signing.BadSignature, ValueError) as error:
        raise DomainError(ErrorCode.NOT_FOUND, status=404) from error
    deliveries = NotificationDelivery.objects.filter(
        message_token=key, transmit_started_at__isnull=False
    ).select_related("schedule__region")
    if lock:
        deliveries = deliveries.select_for_update(of=("self",))
    delivery = deliveries.first()
    if delivery is None:
        raise DomainError(ErrorCode.NOT_FOUND, status=404)
    return delivery


def _sent_addresses(delivery: NotificationDelivery) -> dict[str, str]:
    addresses = dict(delivery.recipient_rows.values_list("key", "address"))
    if not addresses:
        raise DomainError(ErrorCode.NOT_FOUND, status=404)
    return addresses


@sensitive_variables("token")
def stop_preview(token: str) -> bool:
    delivery = _sent_mail(token)
    if not delivery.recipient_rows.exists():
        raise DomainError(ErrorCode.NOT_FOUND, status=404)
    return delivery.recipient_count != 1


def _lock_schedule(tenant_id: int, region_id: int) -> ReminderSchedule:
    region = (
        Region.objects.active()
        .select_for_update(no_key=True)
        .filter(tenant_id=tenant_id, pk=region_id)
        .first()
    )
    if region is None:
        raise DomainError(ErrorCode.NOT_FOUND, status=404)
    schedule = ReminderSchedule.objects.select_for_update().filter(region=region).first()
    if schedule is None:
        raise DomainError(ErrorCode.NOT_FOUND, status=404)
    return schedule


@sensitive_variables("token", "address")
@transaction.atomic
def stop_forecast_mail(token: str, address: str = "") -> None:
    delivery = _sent_mail(token)
    tenant_id = delivery.schedule.region.tenant_id
    tenant = Tenant.objects.select_for_update().filter(pk=tenant_id).first()
    if tenant is None:
        raise DomainError(ErrorCode.NOT_FOUND, status=404)
    schedule = _lock_schedule(tenant_id, delivery.schedule.region_id)
    # Retention and transport completion take the same delivery lock.
    delivery = _sent_mail(token, lock=True)
    if delivery.schedule_id != schedule.pk:
        raise DomainError(ErrorCode.NOT_FOUND, status=404)
    addresses = _sent_addresses(delivery)
    if not address and (delivery.recipient_count != 1 or len(addresses) != 1):
        raise DomainError(ErrorCode.INVALID_REQUEST, field="address")
    key = recipient_key(address) if address else next(iter(addresses))
    if key not in addresses or key in schedule.stopped_recipients:
        return
    schedule.stopped_recipients = [*schedule.stopped_recipients, key]
    schedule.revision += 1
    schedule.save(update_fields=("stopped_recipients", "revision"))
    withdraw_open_candidates({schedule.pk: {key}}, mode="revoke")
    now = timezone.now()
    context = {"subject_id": str(schedule.pk)}
    enqueue_mail(
        OutboundMailKind.FORECAST_STOP_CONFIRMATION,
        addresses[key],
        language=delivery.language,
        expires_at=now + EVENT_MAIL_LIFETIME,
        now=now,
        context=context,
    )
    enqueue_mail(
        OutboundMailKind.FORECAST_RECIPIENT_STOPPED,
        "",
        language=schedule.language,
        expires_at=now + EVENT_MAIL_LIFETIME,
        now=now,
        context=context,
    )


@transaction.atomic
def resume_forecast_mail(access: Member, tenant_id: int, region_id: int, address: str) -> None:
    authorize_under_lock(access, tenant_id, role=WorkspaceRole.ADMIN)
    limit = recipient_limit(lock=True)
    schedule = _lock_schedule(tenant_id, region_id)
    key = recipient_key(address)
    if key not in schedule.stopped_recipients:
        return
    schedule.stopped_recipients = [item for item in schedule.stopped_recipients if item != key]
    # Adding an address back changes the visible envelope the administrator previously reviewed.
    schedule.hide_recipients = True
    recipients = effective_recipients(schedule)
    if len(recipients) > limit and any(recipient_key(item) == key for item in recipients):
        raise DomainError(
            ErrorCode.RECIPIENT_LIMIT_EXCEEDED,
            gettext("This plant allows at most %(limit)s distinct recipient addresses in total.")
            % {"limit": limit},
            field="address",
        )
    schedule.revision += 1
    schedule.save(update_fields=("stopped_recipients", "hide_recipients", "revision"))
