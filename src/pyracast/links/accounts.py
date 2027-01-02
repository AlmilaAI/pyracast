import re

import httpx
from django.conf import settings
from django.db import transaction
from django.db.models import QuerySet
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables

from pyracast.accounts.authorization import active_membership, lock_live_workspace
from pyracast.accounts.models import WorkspaceRole, active_workspace
from pyracast.encryption import secret_cipher
from pyracast.links.contract import reader
from pyracast.links.discovery import clear_stations
from pyracast.links.models import SourceAccount, SourceGrant, State
from pyracast.plants.models import Plant, active_plant
from pyracast.regions.models import approved_at_current_revision


def active_grants() -> QuerySet[SourceGrant]:
    return SourceGrant.objects.filter(
        active_workspace("plant__region__tenant__"),
        active_plant("plant__"),
        approved_at_current_revision("plant__region__"),
        revoked_at=None,
    )


@sensitive_variables()
@transaction.atomic
def connect(
    maker: str, host: str, username: str, secret: str, grants: list[tuple[str, int, int]]
) -> SourceAccount:
    username = username.strip()
    host = host.strip().lower()
    if not secret or not username or len(username) > 128 or not grants:
        raise ValueError
    with httpx.Client(trust_env=False) as client:
        host = reader(
            maker, host, "", client, lambda: None, allow_loopback=settings.DEBUG
        ).account_host
    encrypted = secret_cipher(b"link-secret").encrypt(secret.encode())
    account, _ = SourceAccount.objects.select_for_update().get_or_create(
        maker=maker, host=host, username=username, defaults={"secret": encrypted}
    )
    if account.status == State.RUNNING or account.phase != "active":
        raise ValueError
    if account.candidate:
        raise ValueError
    candidate = (
        bool(account.secret)
        and secret_cipher(b"link-secret").decrypt(bytes(account.secret)) != secret.encode()
    )
    _grant(account, grants, candidate)
    if (
        account.workspace_id
        and SourceGrant.objects.filter(account=account, revoked_at=None)
        .exclude(plant__region__tenant_id=account.workspace_id)
        .exists()
    ):
        account.workspace = None
        clear_stations(account)
    if candidate:
        account.candidate = encrypted
        account.pace.setdefault("login", {})["blocked"] = account.status == State.BLOCKED
    else:
        account.secret = encrypted
        account.refusal = ""
        account.renewing = False
    account.revision += 1
    account.status = State.READY
    account.due_at = timezone.now()
    account.dispatched_at = None
    account.save()
    return account


def resume_login(account: SourceAccount) -> None:
    if account.phase == "active":
        account.phase = "reconnect"
    account.session = b""
    account.renewing = False
    account.refusal = ""


@transaction.atomic
def retry_interrupted_login(pk: int) -> SourceAccount:
    account = SourceAccount.objects.select_for_update().get(
        pk=pk, status=State.BLOCKED, failure="login_abandoned"
    )
    resume_login(account)
    account.revision += 1
    account.status = State.READY
    account.due_at = timezone.now()
    account.dispatched_at = None
    account.save()
    return account


def _grant(account: SourceAccount, grants: list[tuple[str, int, int]], candidate: bool) -> None:
    owners = dict(
        Plant.objects.active()
        .filter(pk__in=[pk for _, pk, _ in grants])
        .values_list("pk", "region__tenant_id")
    )
    for tenant in sorted(set(owners.values())):
        lock_live_workspace(tenant)
    for code, pk, user in grants:
        if not re.fullmatch(r"[-a-zA-Z0-9_=.:]{1,128}", code):
            raise ValueError
        membership = active_membership(user, owners[pk])
        if membership is None or membership.role != WorkspaceRole.ADMIN:
            raise ValueError
        grant, created = SourceGrant.objects.get_or_create(
            account=account,
            external_id=code,
            plant_id=pk,
            revoked_at=None,
            defaults={"granted_by": membership, "granted_at": timezone.now()},
        )
        if created or grant.refusal:
            grant.refusal = "pending" if candidate else ""
            grant.save(update_fields=["refusal"])


@transaction.atomic
def revoke_grants(grants: QuerySet[SourceGrant], *, user_id: int | None = None) -> None:
    active = grants.filter(revoked_at=None)
    accounts = list(
        SourceAccount.objects.select_for_update()
        .only("pk", "revision")
        .filter(pk__in=active.values("account_id"))
        .order_by("pk")
    )
    active.update(revoked_at=timezone.now(), revoked_user_id=user_id)
    for account in accounts:
        remaining = SourceGrant.objects.filter(account=account, revoked_at=None)
        account.revision += 1
        if remaining.exists():
            account.save(update_fields=["revision"])
        else:
            forget_account(account)


def forget_account(account: SourceAccount) -> None:
    account.workspace = None
    clear_stations(account)
    account.phase = "active"
    account.failure = ""
    account.next_attempt = None
    account.secret = b""
    account.session = b""
    account.candidate = b""
    account.expires_at = None
    account.due_at = None
    account.status = State.READY
    account.lease_token = None
    account.lease_expires_at = None
    account.save()


def revoke(grant_id: int) -> None:
    revoke_grants(SourceGrant.objects.filter(pk=grant_id))
