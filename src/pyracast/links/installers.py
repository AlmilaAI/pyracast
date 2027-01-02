import hashlib
from datetime import date, datetime, timedelta

from django.conf import settings
from django.core.exceptions import ObjectDoesNotExist
from django.core.mail import EmailMultiAlternatives
from django.db import transaction
from django.db.models import Exists, OuterRef
from django.template.loader import render_to_string
from django.utils import timezone, translation
from django.utils.crypto import salted_hmac
from django.utils.translation import gettext as _
from django.views.decorators.debug import sensitive_variables

from pyracast.accounts.account_mail import account_moment
from pyracast.accounts.authorization import Member, authorize_change, own_membership
from pyracast.accounts.event_mail import reachable_administrators, recipient_language
from pyracast.accounts.invitations import check_invitation_budgets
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
from pyracast.links.connections import change, credentials, expire_code, hosts, rotate_pending_code
from pyracast.links.contract import Row
from pyracast.links.discovery import stations
from pyracast.links.models import InstallerLink, SourceAccount, SourceGrant, State
from pyracast.links.overview import summaries

LIFETIME = timedelta(days=14)


def expire_installer_links(now: datetime, limit: int) -> int:
    expired = InstallerLink.objects.filter(expires_at__lte=now)
    rows = list(expired.order_by("expires_at").values_list("pk", "account_id")[:limit])
    for _pk, account_id in rows:
        try:
            expire_code(account_id, now)
        except SourceAccount.DoesNotExist:
            continue
    return expired.filter(pk__in=[pk for pk, _ in rows]).delete()[0]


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
    return f"{settings.PYRACAST_PUBLIC_ORIGIN}/installer/#token={token}"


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


def _target(account: SourceAccount, site: int | None, now: datetime) -> SourceGrant | None:
    if account.workspace_id is None:
        raise SourceGrant.DoesNotExist
    grants = list(
        SourceGrant.objects.filter(
            account=account,
            plant__region__tenant_id=account.workspace_id,
            revoked_at=None,
            plant__region__deleted_at=None,
        )
        .select_related("account", "plant__region")
        .order_by("pk")
    )
    states = summaries(grants, now)
    for grant in grants:
        if site and site != grant.plant.region_id:
            continue
        if states[grant.pk]["state"] == "denied" or (
            site and states[grant.pk]["state"] == "silent"
        ):
            return grant
    if site:
        raise SourceGrant.DoesNotExist
    return None


def _bind_code(row: SourceAccount, expires: datetime) -> None:
    # The collector can fence a late login without reading the invitation table.
    if not row.accepted_at or row.candidate:
        row.pace.setdefault("login", {})["installer_until"] = expires.timestamp()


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
    link = links.select_for_update().first()
    if withdraw:
        if not link:
            raise DomainError(ErrorCode.INVALID_REQUEST)
        if row.pace.get("login", {}).get("installer_until"):
            rotate_pending_code(row)
        links.delete()
        row.revision += 1
        row.save()
        return {}
    target = None if repair_needed(row) else _target(row, site, now)
    site = target.plant.region_id if target else None
    inspection = target.missed_since if target and not target.denied_at else None
    if not link or (
        link.membership_id != member.pk
        or link.site_id != site
        or link.revision != revision
        or link.expires_at <= now
        or link.inspection_since != inspection
        or (inspection and link.submitted_at)
        or _digest(_token(link)) != link.digest
    ):
        if link and row.pace.get("login", {}).get("installer_until"):
            rotate_pending_code(row)
        empty = row.phase == "choose" and not stations(row, now)
        if not (target or empty or row.phase == "guide" or repair_needed(row)):
            raise DomainError(ErrorCode.INVALID_REQUEST)
        links.delete()
        row.revision += 1
        link = InstallerLink(
            account_id=account,
            membership_id=member.pk,
            issued_revision=row.revision,
            revision=row.revision,
            expires_at=now + LIFETIME,
            site_id=site,
            inspection_since=inspection,
        )
        _bind_code(row, link.expires_at)
        row.save()
        link.digest = _digest(_token(link))
        link.save()
    if email:
        queue_installer_mail(link, member, email, language, now)
    return {"url": installer_url(link), "expires": link.expires_at}


def _state(row: SourceAccount, link: InstallerLink, now: datetime) -> Row:
    if row.revision != link.revision:
        if link.submitted_at and (
            row.phase == "active" or (row.phase == "choose" and row.revision == link.revision + 1)
        ):
            return {"phase": "done"}
        raise InstallerLink.DoesNotExist
    if link.site_id:
        try:
            grant = _target(row, link.site_id, now)
        except SourceGrant.DoesNotExist:
            return {"phase": "done"}
        if grant is None:
            raise InstallerLink.DoesNotExist
        if link.inspection_since:
            if link.submitted_at:
                return {"phase": "inspected"}
            if grant.missed_since != link.inspection_since or grant.denied_at:
                return {"phase": "done"}
            return {"phase": "silent", "site": grant.plant.name}
        if not grant.denied_at:
            return {"phase": "done"}
        if grant.refusal == "owner_disabled":
            return {"phase": "repair", "failure": "owner_disabled", "site": grant.plant.name}
        return {"phase": "checking"}
    if row.phase == "choose":
        return {"phase": "repair", "failure": "no_plants"}
    if row.phase == "guide":
        return {"phase": "guide"}
    if repair_needed(row):
        return {"phase": "repair", "failure": row.failure}
    if row.phase == "active":
        return {"phase": "done"}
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
    if link.expires_at <= now or _digest(_token(link)) != link.digest:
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
            action = "check" if row.phase in {"guide", "choose"} else "retry"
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
                repair_site=link.site_id,
                revision=revision,
                host=host,
                deadline=deadline,
            )
            row.refresh_from_db()
            if action == "replace":
                _bind_code(row, link.expires_at)
                row.save(update_fields=["pace"])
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
    check_invitation_budgets(Member(member.user), member.user, member.tenant_id, address, now)
    _queue(link, member, address, language, now, str(member.user_id))


def _queue(
    link: InstallerLink, member: Membership, address: str, language: str, now: datetime, told: str
) -> None:
    enqueue_mail(
        OutboundMailKind.ACCOUNT_CONNECTED,
        address,
        language=language,
        expires_at=link.expires_at,
        now=now,
        context={"provider": str(member.tenant_id), "subject_id": str(link.pk), "told": told},
    )


@transaction.atomic
def notify_ready(now: datetime, limit: int) -> None:
    # Only the dispatcher has access to both setup events and the mail queue.
    ready = SourceAccount.objects.filter(
        pk=OuterRef("account_id"),
        revision=OuterRef("revision") + 1,
        phase="choose",
        discard_at__gt=now,
        workspace__isnull=False,
    )
    pending = InstallerLink.objects.filter(
        Exists(ready),
        expires_at__gt=now,
        submitted_at__isnull=False,
        notified_at=None,
        site_id=None,
    )
    for link in pending.select_for_update(skip_locked=True).order_by("pk")[:limit]:
        row = SourceAccount.objects.filter(
            pk=link.account_id, phase="choose", revision=link.revision + 1
        ).first()
        if not row or not row.workspace_id or not stations(row, now):
            continue
        member = (
            reachable_administrators(row.workspace_id)
            .select_related("tenant")
            .filter(pk=link.membership_id)
            .first()
        )
        if member and not member.tenant.is_internal:
            _queue(link, member, member.user.email, recipient_language(member.user), now, "ready")
        link.notified_at = now
        link.save(update_fields=["notified_at"])


@sensitive_variables()
def compose_installer_mail(
    mail: OutboundMail, now: datetime
) -> EmailMultiAlternatives | OutboundMailError:
    unavailable = OutboundMailError.INVITATION_UNAVAILABLE
    if not settings.PYRACAST_PLANT_LINKS:
        return unavailable
    ready = mail.context["told"] == "ready"
    try:
        link = InstallerLink.objects.select_for_update().get(
            pk=mail.context["subject_id"], expires_at__gt=now
        )
        row = SourceAccount.objects.get(pk=link.account_id, workspace_id=mail.context["provider"])
        member = issuer(link, row)
        if member.tenant.is_internal:
            return unavailable
        if ready:
            if (
                row.phase != "choose"
                or row.revision != link.revision + 1
                or not row.discard_at
                or row.discard_at <= now
                or not reachable_administrators(member.tenant_id)
                .filter(pk=member.pk, user__email=mail.recipient)
                .exists()
            ):
                return unavailable
            path = f"/app/w/{member.tenant_id}/settings/?account={row.pk}"
            url = settings.PYRACAST_PUBLIC_ORIGIN + path
        else:
            if _state(row, link, now)["phase"] in {"done", "inspected", "checking"}:
                return unavailable
            url = installer_url(link)
    except ObjectDoesNotExist:
        return unavailable
    with translation.override(mail.language):
        subject = (
            _("FusionSolar plants are ready to match")
            if ready
            else _("FusionSolar connection request")
        )
        text = (
            _("Choose which plants to connect for %(firm)s.")
            if ready
            else _("%(firm)s asks you to set up or check read-only access in FusionSolar.")
        ) % {"firm": member.tenant.name}
        label = _("Choose plants") if ready else _("Open request")
        expires = row.discard_at if ready else link.expires_at
        if not expires:
            return unavailable
        context = {
            "subject": subject,
            "text": text,
            "action_url": url,
            "action_label": label,
            "expires": account_moment(expires),
        }
        message = EmailMultiAlternatives(
            subject,
            render_to_string("mail/connection.txt", context).strip(),
            settings.DEFAULT_FROM_EMAIL,
            [mail.recipient],
        )
        message.attach_alternative(render_to_string("mail/connection.html", context), "text/html")
        return message
