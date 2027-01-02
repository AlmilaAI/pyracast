from allauth.account.internal.flows.email_verification_by_code import (
    EMAIL_VERIFICATION_CODE_SESSION_KEY,
    EmailVerificationProcess,
)
from allauth.account.internal.stagekit import LOGIN_SESSION_KEY
from allauth.account.models import EmailAddress
from django.db.models import F
from django.http import HttpRequest
from django.utils import timezone

from pyracast.accounts.addresses import is_plain
from pyracast.accounts.processes import (
    authorize_credential_write,
    renew_authority,
    require_authority,
)
from pyracast.notifications.email_replacement import (
    lock_email_replacement_scope,
    replace_confirmed_email,
)
from pyracast.notifications.recipients import recipient_key
from pyracast.notifications.unreachable import administrator_moved


def _authorize_own_email_change(request: HttpRequest, account_id: int | None) -> bool:
    if account_id != request.user.pk:
        return False
    authorize_credential_write(request)
    return True


def complete_email_verification(
    request: HttpRequest, process: EmailVerificationProcess, *, signing_in: bool
) -> EmailAddress | None:
    require_authority(request, EMAIL_VERIFICATION_CODE_SESSION_KEY)
    account_id = process.email_address.user_id
    if signing_in:
        require_authority(request, LOGIN_SESSION_KEY)
        own_change = False
    else:
        own_change = _authorize_own_email_change(request, account_id)
    confirmed = _finish_email_verification(process, account_id)
    if own_change:
        renew_authority(request, request.user.pk)
    return confirmed


def _finish_email_verification(
    process: EmailVerificationProcess, account_id: int
) -> EmailAddress | None:
    addresses = EmailAddress.objects.filter(user_id=account_id)
    previous = (
        addresses.filter(primary=True, verified=True)
        .values_list("email", "user__email", "user__is_active")
        .first()
    )
    if previous is None:
        return process.finish()
    old_email, old_login, was_active = previous
    old_key = recipient_key(old_email)
    if not old_email.strip() or old_key == recipient_key(process.email):
        return process.finish()

    # The adapter's stronger lock blocks other transactions from referencing the account.
    region_ids = lock_email_replacement_scope(account_id)
    confirmed = process.finish()
    if confirmed is None or not region_ids:
        return confirmed

    primary = (
        addresses.filter(pk=confirmed.pk, primary=True, verified=True, user__email=F("email"))
        .select_related("user")
        .first()
    )
    if (
        primary is not None
        and is_plain(primary.email)
        and all(
            recipient_key(email) != old_key for email in addresses.values_list("email", flat=True)
        )
    ):
        replace_confirmed_email(
            primary.user,
            old_email,
            primary.email,
            region_ids,
            included_old_primary=was_active and recipient_key(old_login) == old_key,
        )
        administrator_moved(primary.user, old_key, timezone.now())
    return confirmed
