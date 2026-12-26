from datetime import date
from typing import Literal

from django.conf import settings
from django.contrib.auth.models import User
from django.db import transaction
from django.utils import timezone

from pyracast.accounts.authorization import (
    Member,
    Support,
    WorkspaceAccess,
    authorize,
    authorize_under_lock,
)
from pyracast.accounts.models import Membership, TermsAcceptance, TermsAcceptanceWay, WorkspaceRole
from pyracast.accounts.processes import lock_account

# The date displayed on both public terms pages.
TERMS_VERSION = date(2026, 12, 26)


def legal_url(page: Literal["terms", "privacy"], language: str | None) -> str:
    prefix = "/tr" if language == "tr" else ""
    return f"{settings.PYRACAST_PUBLIC_ORIGIN}{prefix}/{page}/"


def record_signup_acceptance(account: User) -> None:
    TermsAcceptance.objects.create(
        account=account,
        version=TERMS_VERSION,
        accepted_at=timezone.now(),
        way=TermsAcceptanceWay.SIGNUP,
    )


def pending_terms(access: WorkspaceAccess, tenant_id: int) -> date | None:
    authority = authorize(access, tenant_id, role=WorkspaceRole.ADMIN)
    accepted = TermsAcceptance.objects.filter(version=TERMS_VERSION)
    if isinstance(access, Support):
        administrator = Membership.objects.filter(
            tenant_id=tenant_id, role=WorkspaceRole.ADMIN, user__is_active=True
        ).values("user_id")
        accepted = accepted.filter(account_id__in=administrator)
    else:
        accepted = accepted.filter(account=authority.user)
    if accepted.exists():
        return None
    return TERMS_VERSION


@transaction.atomic
def accept_notice(access: Member, tenant_id: int, version: date) -> None:
    lock_account(access.user.pk)
    authorize_under_lock(access, tenant_id, role=WorkspaceRole.ADMIN)
    TermsAcceptance.objects.get_or_create(
        account=access.user,
        version=version,
        defaults={"accepted_at": timezone.now(), "way": TermsAcceptanceWay.NOTICE},
    )
