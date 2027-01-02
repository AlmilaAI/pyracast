from collections import defaultdict
from datetime import datetime, timedelta

from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.db import transaction
from django.db.models import Q, QuerySet
from django.template.loader import render_to_string
from django.utils import translation
from django.utils.formats import date_format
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
        field = "login_notice_at" if lost else "permission_notice_at"
        new = [g for g in group if (lost or g.denied_at) and not getattr(g, field)]
        if not new:
            continue
        event = lost or min(g.denied_at for g in new if g.denied_at)
        previous = max((mark for g in group if (mark := getattr(g, field))), default=None)
        if not lost and previous and event - previous >= DAY:
            previous = None
        SourceGrant.objects.filter(pk__in=[g.pk for g in new]).update(**{field: previous or now})
        if previous:
            continue
        # Permission probes split a refusal into smaller batches before identifying each plant.
        ready = event if lost else event + timedelta(minutes=30)
        cause = "lost" if lost else "denied"
        for member in reachable_administrators(tenant):
            enqueue_mail(
                OutboundMailKind.ACCOUNT_DISCONNECTED,
                member.user.email,
                language=recipient_language(member.user),
                now=now,
                available_at=max(next_window(event), next_window(max(ready, now))),
                expires_at=now + timedelta(days=2),
                context={
                    "provider": str(tenant),
                    "subject_id": str(account),
                    "told": f"{cause}:{member.pk}",
                },
            )


def _login_text(failure: str) -> str:
    if failure == "blocked":
        return _(
            "The FusionSolar read-only account has been locked since %(time)s. "
            "Reconnect once it is unlocked."
        )
    if failure == "expired_account":
        return _(
            "FusionSolar access expired at %(time)s. Ask your installer to extend it, "
            "then reconnect."
        )
    return _(
        "FusionSolar has refused the read-only account since %(time)s. "
        "Check with your installer, then reconnect."
    )


def compose_notice(mail: OutboundMail, now: datetime) -> EmailMultiAlternatives | OutboundMailError:
    unavailable = OutboundMailError.SUBJECT_UNAVAILABLE
    tenant = int(mail.context["provider"])
    account = int(mail.context["subject_id"])
    cause, member = mail.context["told"].split(":")
    lost = cause == "lost"
    field = "login_notice_at" if lost else "permission_notice_at"
    marked = active_grants().filter(
        plant__region__tenant_id=tenant, account_id=account, **{field: mail.created_at}
    )
    affected = marked.filter(account__lost_at__isnull=not lost)
    if not lost:
        affected = affected.filter(denied_at__isnull=False)
    rows = list(
        affected.order_by("plant_id").values_list(
            "plant_id",
            "plant__name",
            "account__failure",
            "account__lost_at" if lost else "denied_at",
        )
    )
    if not rows:
        marked.update(**{field: None})
        return unavailable
    if not reachable_administrators(tenant).filter(pk=member, user__email=mail.recipient).exists():
        return unavailable
    plants = {pk: name for pk, name, _, _ in rows}
    with translation.override(mail.language):
        count = len(plants)
        number = _("1 plant") if count == 1 else _("%(count)s plants") % {"count": count}
        if lost:
            subject = _("FusionSolar connection lost: %(plants)s") % {"plants": number}
            text = _login_text(rows[0][2])
        else:
            subject = _("FusionSolar permission removed: %(plants)s") % {"plants": number}
            text = _(
                "The first loss of FusionSolar read access was at %(time)s. "
                "Ask your installer to restore access to these plants, then reconnect."
            )
        since = min(row[3] for row in rows).astimezone(ZONE)
        today = since.date() == now.astimezone(ZONE).date()
        text %= {"time": date_format(since, "H:i" if today else "j F Y H:i")}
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
