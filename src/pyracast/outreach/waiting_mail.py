"""The list of what waits for us, mailed to ourselves on the morning after something new came."""

from datetime import datetime, time, timedelta

from django.conf import settings
from django.contrib.auth.models import User
from django.core.mail import EmailMultiAlternatives
from django.db import transaction
from django.db.models import QuerySet
from django.template.loader import render_to_string
from django.utils import translation
from django.utils.translation import ngettext

from pyracast.accounts.authorization import lock_platform_operator, platform_accounts
from pyracast.accounts.event_mail import recipient_language
from pyracast.accounts.mail_authority import platform_recipient_keys
from pyracast.accounts.mail_intents import enqueue_mail
from pyracast.accounts.models import (
    OutboundMail,
    OutboundMailError,
    OutboundMailKind,
    OutboundMailStatus,
)
from pyracast.notifications.recipients import recipient_key
from pyracast.outreach import departure
from pyracast.outreach.waiting import WaitingLine, waiting_lines

# Whoever types an acceptance in the afternoon needs no mail about it at once.
LAST_TOLD = time(12)
_KIND = OutboundMailKind.WAITING_TASKS


def last_told() -> QuerySet[OutboundMail]:
    """The newest list each address may have received. It is the only memory of what was told, so
    it outlives other finished mail."""
    return (
        OutboundMail.objects.filter(
            kind=_KIND, status__in=(OutboundMailStatus.SENT, OutboundMailStatus.UNCERTAIN)
        )
        .order_by("recipient", "-pk")
        .distinct("recipient")
    )


def _is_administrator(address: str) -> bool:
    return bool(platform_recipient_keys([recipient_key(address)]))


def _written_today(now: datetime) -> QuerySet[OutboundMail]:
    return OutboundMail.objects.filter(kind=_KIND, created_at__gte=departure.day_start(now))


def tell_what_waits(now: datetime) -> None:
    clock = departure.local(now)
    if not departure.is_workday(clock.date()):
        return
    if not departure.MORNING_END <= clock.time() < LAST_TOLD:
        return
    addressed = _written_today(now).values("recipient")
    untold = [
        user
        for user in platform_accounts().exclude(email__in=addressed).order_by("pk")
        if _is_administrator(user.email)
    ]
    if untold and (lines := waiting_lines(now)):
        for user in untold:
            _tell(user, lines, now)


@transaction.atomic
def _tell(user: User, lines: list[WaitingLine], now: datetime) -> None:
    if (
        lock_platform_operator(user.pk) is None
        or _written_today(now).filter(recipient=user.email).exists()
    ):
        return
    last = last_told().filter(recipient=user.email).first()
    told = set(last.context["told"].split()) if last else set()
    keys = [line.key for line in lines]
    if told.issuperset(keys):
        return
    enqueue_mail(
        _KIND,
        user.email,
        language=recipient_language(user),
        context={"told": " ".join(keys)},
        now=now,
        expires_at=departure.day_start(now) + timedelta(days=1),
    )


def compose_waiting_tasks(
    mail: OutboundMail, now: datetime
) -> EmailMultiAlternatives | OutboundMailError:
    if not _is_administrator(mail.recipient):
        return OutboundMailError.RECIPIENT_UNAVAILABLE
    with translation.override(mail.language):
        if not (lines := waiting_lines(now)):
            return OutboundMailError.SUBJECT_UNAVAILABLE
        title = ngettext(
            "%(count)d task waits for you", "%(count)d tasks wait for you", len(lines)
        ) % {"count": len(lines)}
        context = {
            "title": title,
            "lines": lines,
            "console_url": f"{settings.PYRACAST_PUBLIC_ORIGIN}/admin/",
        }
        email = EmailMultiAlternatives(
            title,
            render_to_string("mail/waiting_tasks.txt", context).strip(),
            settings.DEFAULT_FROM_EMAIL,
            [mail.recipient],
            headers={"X-Pyracast-Mail": mail.kind},
        )
        email.attach_alternative(render_to_string("mail/waiting_tasks.html", context), "text/html")
    return email
