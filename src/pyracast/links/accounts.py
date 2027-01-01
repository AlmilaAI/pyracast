import re

import httpx
from django.db import transaction
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables

from pyracast.accounts.authorization import active_membership, lock_live_workspace
from pyracast.accounts.models import WorkspaceRole
from pyracast.encryption import secret_cipher
from pyracast.links.contract import reader
from pyracast.links.models import SourceAccount, SourceGrant, State
from pyracast.plants.models import Plant


@sensitive_variables()
@transaction.atomic
def connect(
    maker: str, host: str, username: str, secret: str, grants: list[tuple[str, int, int]]
) -> SourceAccount:
    if not secret or not username.strip() or len(username) > 128 or not grants:
        raise ValueError
    with httpx.Client(trust_env=False) as client:
        reader(maker, host, "", client, lambda: None)
    encrypted = secret_cipher(b"link-secret").encrypt(secret.encode())
    account, _ = SourceAccount.objects.select_for_update().get_or_create(
        maker=maker, host=host, username=username, defaults={"secret": encrypted}
    )
    if account.status == State.RUNNING:
        raise ValueError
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
        SourceGrant.objects.get_or_create(
            account=account,
            external_id=code,
            plant_id=pk,
            revoked_at=None,
            defaults={"granted_by": membership},
        )
    account.secret = encrypted
    account.session = b""
    account.status = State.READY
    account.renewing = False
    account.refusal = ""
    account.due_at = timezone.now()
    account.dispatched_at = None
    account.save()
    return account


def revoke(grant_id: int) -> None:
    SourceGrant.objects.filter(pk=grant_id, revoked_at=None).update(revoked_at=timezone.now())
