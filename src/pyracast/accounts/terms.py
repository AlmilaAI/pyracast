from datetime import date
from typing import Literal

from django.conf import settings
from django.contrib.auth.models import User
from django.db import transaction
from django.utils import timezone

from pyracast.accounts.authorization import Member, authorize, authorize_under_lock
from pyracast.accounts.models import TermsAcceptance, TermsAcceptanceWay, WorkspaceRole
from pyracast.accounts.processes import lock_account

# The date displayed on both public terms pages.
TERMS_VERSION = date(2026, 12, 23)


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


def pending_terms(access: Member, tenant_id: int) -> date | None:
    authorize(access, tenant_id, role=WorkspaceRole.ADMIN)
    if TermsAcceptance.objects.filter(account=access.user, version=TERMS_VERSION).exists():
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
