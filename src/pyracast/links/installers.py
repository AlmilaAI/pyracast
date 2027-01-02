import hashlib
from datetime import date, datetime, timedelta

from django.conf import settings
from django.core.exceptions import ObjectDoesNotExist
from django.core.mail import EmailMultiAlternatives
from django.db import connection, transaction
from django.utils import timezone, translation
from django.utils.crypto import salted_hmac
from django.utils.translation import gettext as _
from django.views.decorators.debug import sensitive_variables

from pyracast.accounts.authorization import Member, authorize_change, own_membership
from pyracast.accounts.invitations import RECIPIENT_WORKSPACE_DAILY, RESEND, WORKSPACE_HOURLY
from pyracast.accounts.mail_intents import enqueue_mail
from pyracast.accounts.models import (
    Membership,
    OutboundMail,
    OutboundMailError,
    OutboundMailKind,
    WorkspaceRole,
    active_workspace,
)
from pyracast.errors import DomainError, ErrorCode
from pyracast.links.connections import change, credentials, hosts
from pyracast.links.contract import Row
from pyracast.links.models import InstallerLink, SourceAccount, SourceGrant, State
from pyracast.links.overview import summaries

LIFETIME = timedelta(days=14)


def expire_installer_links(now: datetime, limit: int) -> int:
    expired = InstallerLink.objects.filter(expires_at__lte=now)
    ids = expired.order_by("expires_at").values("pk")[:limit]
    return expired.filter(pk__in=ids).delete()[0]


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


@sensitive_variables()
def _token(link: InstallerLink) -> str:
    # Reproduce the same capability for the mail worker without storing it in the queue.
    subject = f"{link.account_id}:{link.issued_revision}:{link.expires_at.isoformat()}"
    return salted_hmac("links.installer", subject, algorithm="sha256").hexdigest()


@sensitive_variables()
def installer_url(link: InstallerLink) -> str:
    token = _token(link)
    if _digest(token) != link.digest:
        raise InstallerLink.DoesNotExist
    return f"{settings.PYRACAST_PUBLIC_ORIGIN}/installer/#{token}"


def issuer(link: InstallerLink, account: SourceAccount) -> Membership:
    if account.workspace_id is None:
        raise InstallerLink.DoesNotExist
    return Membership.objects.select_related("tenant", "user").get(
        active_workspace("tenant__"),
        role=WorkspaceRole.ADMIN,
        user__is_active=True,
        tenant_id=account.workspace_id,
        pk=link.membership_id,
    )


def _denied(account: SourceAccount) -> bool:
    return SourceGrant.objects.filter(
        account=account, revoked_at=None, denied_at__isnull=False
    ).exists()


def _silent(account: SourceAccount, site: int, now: datetime) -> str:
    if account.workspace_id is None:
        return ""
    grants = list(
        SourceGrant.objects.filter(
            account=account,
            plant__region__tenant_id=account.workspace_id,
            revoked_at=None,
            plant__region__deleted_at=None,
        ).select_related("account", "plant__region")
    )
    states = summaries(grants, now)
    return next(
        (
            g.plant.name
            for g in grants
            if g.plant.region_id == site and states[g.pk]["state"] == "silent"
        ),
        "",
    )


def repair_needed(row: SourceAccount) -> bool:
    return row.status == State.BLOCKED or (row.failure == "unavailable" and not row.accepted_at)


@sensitive_variables()
@transaction.atomic
def share(
    access: Member,
    tenant: int,
    account: int,
    revision: int,
    *,
    withdraw: bool = False,
    email: str = "",
    site: int | None = None,
    language: str,
) -> Row:
    row = SourceAccount.objects.select_for_update().get(
        pk=account, workspace_id=tenant, maker="fusionsolar"
    )
    member = own_membership(authorize_change(access, tenant, role=WorkspaceRole.ADMIN))
    if revision != row.revision or (withdraw and email):
        raise DomainError(ErrorCode.INVALID_REQUEST)
    now = timezone.now()
    links = InstallerLink.objects.filter(account_id=account)
    if withdraw:
        links.delete()
        row.revision += 1
        row.save(update_fields=["revision"])
        return {}
    link = links.filter(revision=revision, expires_at__gt=now, membership_id=member.pk).first()
    if link and link.site_id and (link.submitted_at or not _silent(row, link.site_id, now)):
        link = None
    if not link:
        if site:
            if not _silent(row, site, now):
                raise SourceGrant.DoesNotExist
        elif row.phase != "guide" and not repair_needed(row) and not _denied(row):
            raise DomainError(ErrorCode.INVALID_REQUEST)
        links.delete()
        row.revision += 1
        row.save(update_fields=["revision"])
        link = InstallerLink(
            account_id=account,
            membership_id=member.pk,
            issued_revision=row.revision,
            revision=row.revision,
            expires_at=now + LIFETIME,
            site_id=site,
        )
        link.digest = _digest(_token(link))
        link.save()
    elif site and link.site_id != site:
        raise DomainError(ErrorCode.INVALID_REQUEST)
    if email:
        queue_installer_mail(link, member, email, language, now)
    return {"url": installer_url(link), "expires": link.expires_at}


def _state(row: SourceAccount, link: InstallerLink, now: datetime) -> Row:
    if row.revision != link.revision:
        if (
            link.submitted_at
            and row.revision == link.revision + 1
            and row.phase in {"choose", "active"}
        ):
            return {"phase": "done"}
        raise InstallerLink.DoesNotExist
    if link.site_id:
        name = _silent(row, link.site_id, now)
        if link.submitted_at or not name:
            return {"phase": "done"}
        return {"phase": "silent", "site": name}
    if row.phase == "guide":
        return {"phase": "guide"}
    if repair_needed(row):
        return {"phase": "repair", "failure": row.failure}
    if row.phase == "active":
        if not _denied(row):
            return {"phase": "done"}
        if SourceGrant.objects.filter(
            account=row, revoked_at=None, refusal="owner_disabled"
        ).exists():
            return {"phase": "repair", "failure": "owner_disabled"}
    return {"phase": "checking", "failure": row.failure if row.next_attempt else ""}


@sensitive_variables()
@transaction.atomic
def visit(
    token: str,
    *,
    revision: int | None = None,
    host: str | None = None,
    deadline: date | None = None,
) -> Row:
    digest = _digest(token)
    pk = InstallerLink.objects.values_list("account_id", flat=True).get(digest=digest)
    row = SourceAccount.objects.select_for_update().get(pk=pk, workspace__isnull=False)
    link = InstallerLink.objects.get(account_id=pk, digest=digest)
    member = issuer(link, row)
    now = timezone.now()
    if link.expires_at <= now:
        raise InstallerLink.DoesNotExist
    state = _state(row, link, now)
    if revision == row.revision and state["phase"] in {"guide", "repair", "silent"}:
        if state["phase"] != "guide":
            if deadline and state.get("failure") != "expired_account":
                raise DomainError(ErrorCode.INVALID_REQUEST)
            if host and (
                row.accepted_at
                or state.get("failure") not in {"login_refused", "unknown_account", "unavailable"}
            ):
                raise DomainError(ErrorCode.INVALID_REQUEST)
        if state["phase"] != "silent":
            action = "check" if state["phase"] == "guide" else "retry"
            if (
                row.failure in {"unknown_account", "login_refused"}
                and row.accepted_at
                and not row.candidate
            ):
                action = "replace"
            change(
                Member(member.user),
                member.tenant_id,
                action,
                account=pk,
                revision=revision,
                host=host,
                deadline=deadline,
            )
            row.refresh_from_db()
        link.revision = row.revision
        link.submitted_at = now
        link.save(update_fields=["revision", "submitted_at"])
        state = _state(row, link, now)
    if state["phase"] == "guide" or (
        state["phase"] == "repair"
        and state.get("failure") in {"login_refused", "unknown_account", "unavailable"}
    ):
        state.update(credentials(row))
        if not row.accepted_at:
            state.update(host=row.host, hosts=hosts())
    return {
        **state,
        "revision": row.revision,
        "firm": member.tenant.name,
        "expires": link.expires_at,
    }


def queue_installer_mail(
    link: InstallerLink, member: Membership, email: str, language: str, now: datetime
) -> None:
    if member.tenant.is_internal:
        raise DomainError(ErrorCode.INVALID_REQUEST)
    address = email.lower()
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(%s, hashtext(%s))", [0x5059494C, address])
    # Connection mail with a subject names an installer link. Social account notices have none.
    recent = OutboundMail.objects.filter(
        kind=OutboundMailKind.ACCOUNT_CONNECTED,
        context__has_key="subject_id",
        created_at__gt=now - RECIPIENT_WORKSPACE_DAILY.window,
    )
    to_address = recent.filter(recipient=address)
    if (
        to_address.filter(created_at__gt=now - RESEND.window).exists()
        or to_address.count() >= RECIPIENT_WORKSPACE_DAILY.limit
        or recent.filter(
            context__provider=str(member.tenant_id), created_at__gt=now - WORKSPACE_HOURLY.window
        ).count()
        >= WORKSPACE_HOURLY.limit
    ):
        raise DomainError(ErrorCode.INVITATION_RATE_LIMITED)
    enqueue_mail(
        OutboundMailKind.ACCOUNT_CONNECTED,
        address,
        language=language,
        expires_at=min(link.expires_at, now + timedelta(hours=1)),
        now=now,
        context={"provider": str(member.tenant_id), "subject_id": str(link.pk)},
    )


@sensitive_variables()
def compose_installer_mail(
    mail: OutboundMail, now: datetime
) -> EmailMultiAlternatives | OutboundMailError:
    if not settings.PYRACAST_PLANT_LINKS:
        return OutboundMailError.INVITATION_UNAVAILABLE
    try:
        link = InstallerLink.objects.select_for_update().get(
            pk=mail.context["subject_id"], expires_at__gt=now
        )
        row = SourceAccount.objects.get(
            pk=link.account_id, revision=link.revision, workspace_id=mail.context["provider"]
        )
        if issuer(link, row).tenant.is_internal or _state(row, link, now)["phase"] in {
            "done",
            "checking",
        }:
            return OutboundMailError.INVITATION_UNAVAILABLE
        url = installer_url(link)
    except ObjectDoesNotExist:
        return OutboundMailError.INVITATION_UNAVAILABLE
    with translation.override(mail.language):
        subject = _("FusionSolar connection request")
        text = _("Open the link to review the request.")
        return EmailMultiAlternatives(
            subject, f"{text}\n\n{url}", settings.DEFAULT_FROM_EMAIL, [mail.recipient]
        )
