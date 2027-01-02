from collections import defaultdict
from datetime import datetime, timedelta

from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.db import transaction
from django.db.models import Q, QuerySet
from django.template.loader import render_to_string
from django.utils import translation
from django.utils.translation import gettext as _

from pyracast.accounts.event_mail import reachable_administrators, recipient_language
from pyracast.accounts.mail_intents import enqueue_mail
from pyracast.accounts.models import OutboundMail, OutboundMailError, OutboundMailKind
from pyracast.links.accounts import active_grants
from pyracast.links.models import SourceAccount, SourceGrant, State
from pyracast.links.schedule import DAY, ZONE


def next_window(now: datetime) -> datetime:
    local = now.astimezone(ZONE)
    if 8 <= local.hour < 18:
        return now
    morning = local.replace(hour=8, minute=30, second=0, microsecond=0)
    return morning + DAY if local.hour >= 18 else morning


def pending_notices() -> QuerySet[SourceGrant]:
    return (
        active_grants()
        .filter(
            Q(account__lost_at__isnull=False, login_notice_at=None)
            | Q(account__lost_at=None, denied_at__isnull=False, permission_notice_at=None),
            account__maker="fusionsolar",
        )
        .exclude(account__status=State.RUNNING)
    )


@transaction.atomic
def queue_notices(ids: list[int], now: datetime) -> None:
    locked = list(
        SourceAccount.objects.select_for_update(skip_locked=True)
        .filter(pk__in=ids)
        .exclude(status=State.RUNNING)
        .order_by("pk")
        .values_list("pk", flat=True)
    )
    grants = (
        active_grants()
        .filter(account_id__in=locked)
        .select_related("account", "plant__region")
        .only(
            "account__lost_at",
            "plant__region__tenant_id",
            "denied_at",
            "login_notice_at",
            "permission_notice_at",
        )
    )
    groups: dict[tuple[int, int], list[SourceGrant]] = defaultdict(list)
    for grant in grants:
        groups[grant.account_id, grant.plant.region.tenant_id].append(grant)
    for (account, tenant), group in groups.items():
        lost = group[0].account.lost_at
        affected = [g for g in group if lost or g.denied_at]
        if not affected:
            continue
        field = "login_notice_at" if lost else "permission_notice_at"
        marks = [g.login_notice_at if lost else g.permission_notice_at for g in group]
        previous = next(filter(None, marks), None)
        SourceGrant.objects.filter(pk__in=[g.pk for g in affected]).update(
            **{field: previous or now}
        )
        if previous:
            continue
        event = lost or min(g.denied_at for g in affected if g.denied_at)
        cause = "lost" if lost else "denied"
        for member in reachable_administrators(tenant):
            enqueue_mail(
                OutboundMailKind.ACCOUNT_DISCONNECTED,
                member.user.email,
                language=recipient_language(member.user),
                now=now,
                available_at=max(next_window(event), next_window(now)),
                expires_at=now + timedelta(days=2),
                context={
                    "provider": str(tenant),
                    "subject_id": str(account),
                    "told": f"{cause}:{member.pk}",
                },
            )


def compose_notice(mail: OutboundMail) -> EmailMultiAlternatives | OutboundMailError:
    unavailable = OutboundMailError.SUBJECT_UNAVAILABLE
    tenant = int(mail.context["provider"])
    account = int(mail.context["subject_id"])
    cause, member = mail.context["told"].split(":")
    if not reachable_administrators(tenant).filter(pk=member, user__email=mail.recipient).exists():
        return unavailable
    # Serialize the last check with collector commits, up to the outbox transmit marker.
    SourceAccount.objects.select_for_update().filter(pk=account).exists()
    affected = active_grants().filter(plant__region__tenant_id=tenant, account_id=account)
    if cause == "lost":
        affected = affected.filter(account__lost_at__isnull=False, login_notice_at=mail.created_at)
    else:
        affected = affected.filter(
            account__lost_at=None, denied_at__isnull=False, permission_notice_at=mail.created_at
        )
    plants = dict(affected.order_by("plant_id").values_list("plant_id", "plant__name"))
    if not plants:
        return unavailable
    with translation.override(mail.language):
        count = len(plants)
        number = _("1 plant") if count == 1 else _("%(count)s plants") % {"count": count}
        if cause == "lost":
            subject = _("FusionSolar connection lost: %(plants)s") % {"plants": number}
            text = _("Check the read-only account with your installer, then reconnect.")
        else:
            subject = _("FusionSolar permission removed: %(plants)s") % {"plants": number}
            text = _(
                "Ask your installer to restore read access to these plants, "
                "then check the connection."
            )
        url = settings.PYRACAST_PUBLIC_ORIGIN + f"/app/w/{tenant}/settings/?account={account}"
        return connection_message(
            mail, subject, text, url, _("Check connection"), plants=list(plants.values())
        )


def connection_message(
    mail: OutboundMail,
    subject: str,
    text: str,
    url: str,
    label: str,
    *,
    expires: str = "",
    plants: list[str] | None = None,
) -> EmailMultiAlternatives:
    context = {
        "subject": subject,
        "text": text,
        "action_url": url,
        "action_label": label,
        "expires": expires,
        "plants": plants,
    }
    message = EmailMultiAlternatives(
        subject,
        render_to_string("mail/connection.txt", context).strip(),
        settings.DEFAULT_FROM_EMAIL,
        [mail.recipient],
    )
    message.attach_alternative(render_to_string("mail/connection.html", context), "text/html")
    return message
