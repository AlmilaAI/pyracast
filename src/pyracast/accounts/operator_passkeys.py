from contextlib import AbstractContextManager
from enum import Enum, auto
from typing import Any, cast

from allauth.account.adapter import get_adapter
from allauth.core.exceptions import ReauthenticationRequired
from allauth.mfa import signals
from allauth.mfa.base.internal.flows import delete_and_cleanup
from allauth.mfa.models import Authenticator
from allauth.mfa.webauthn.internal import auth, flows
from django.contrib.auth.models import User
from django.core.exceptions import PermissionDenied
from django.db.models import QuerySet
from django.http import HttpRequest
from django.utils.translation import gettext as _
from fido2.webauthn import AttestedCredentialData, UserVerificationRequirement

from pyracast.accounts.adapters import acting_on_judged_confirmation
from pyracast.accounts.audit import SecurityEvent, record_security_event
from pyracast.accounts.authorization import is_platform_admin
from pyracast.accounts.models import OutboundMailKind
from pyracast.accounts.passkey_ceremony import bind_ceremony, invalid_passkey
from pyracast.accounts.processes import credential_write_with_user, end_confirmations
from pyracast.accounts.security import CONFIRMATION, has_mfa_evidence, latest_passkey_proof
from pyracast.accounts.sessions import revoke_other_sessions


class Removal(Enum):
    LAST_KEY = auto()
    NEEDS_KEPT_KEY = auto()
    REMOVED = auto()


def operator_passkeys(user: User) -> QuerySet[Authenticator]:
    return Authenticator.objects.filter(user=user, type=Authenticator.Type.WEBAUTHN)


def begin_registration(request: HttpRequest, user: User) -> dict[str, Any]:
    with acting_on_judged_confirmation():
        options = flows.begin_registration(request, user, passwordless=True)
    bind_ceremony(request.path, request.session[auth.STATE_SESSION_KEY])
    return options


def _credential_data(registration: dict[str, Any]) -> AttestedCredentialData:
    response = auth.parse_registration_response(registration)
    return cast(
        AttestedCredentialData, response.response.attestation_object.auth_data.credential_data
    )


def stage_passkey(path: str, *, name: str, registration: dict[str, Any]) -> dict[str, Any]:
    options, state = auth.get_server().authenticate_begin(
        [_credential_data(registration)], user_verification=UserVerificationRequirement.REQUIRED
    )
    bind_ceremony(path, {**state, "registration": registration, "name": name})
    return dict(options)


def _retire_bridge(request: HttpRequest, user: User) -> None:
    bridge = Authenticator.objects.filter(
        user=user, type__in=(Authenticator.Type.TOTP, Authenticator.Type.RECOVERY_CODES)
    )
    for factor in bridge:
        factor.delete()
        record_security_event(
            SecurityEvent.MFA_REMOVED,
            request=request,
            user_id=user.pk,
            authenticator_type=factor.type,
        )


def _require_platform_admin(user: User) -> None:
    if not is_platform_admin(user):
        raise PermissionDenied


def operator_credential_write(request: HttpRequest) -> AbstractContextManager[User]:
    return credential_write_with_user(request, require_locked_user=_require_platform_admin)


def activate_passkey(
    request: HttpRequest, state: dict[str, Any], assertion: dict[str, Any]
) -> None:
    registration = state["registration"]
    credential = _credential_data(registration)
    try:
        auth.get_server().authenticate_complete(state, [credential], assertion)
    except ValueError:
        raise invalid_passkey() from None

    with operator_credential_write(request) as user:
        if not has_mfa_evidence(request, within=CONFIRMATION):
            raise ReauthenticationRequired
        if auth.get_authenticator_by_credential_id(user, credential.credential_id) is not None:
            raise invalid_passkey()
        count = operator_passkeys(user).count()
        name = state["name"] or _("Passkey %(number)s") % {"number": count + 1}
        key = auth.WebAuthn.add(user, name, registration).instance
        signals.authenticator_added.send(
            sender=Authenticator, request=request, user=user, authenticator=key
        )
        if count == 0:
            _retire_bridge(request, user)
        revoke_other_sessions(request, user, "mfa_added")
        get_adapter().send_notification_mail(OutboundMailKind.WEBAUTHN_ADDED, user)
        end_confirmations(request, user)
        flows.reauthenticate(request, key)


def remove_passkey(request: HttpRequest, key_id: int) -> Removal:
    with operator_credential_write(request) as user:
        keys = operator_passkeys(user)
        key = keys.get(pk=key_id)
        if keys.count() == 1:
            return Removal.LAST_KEY
        proof = latest_passkey_proof(request, within=CONFIRMATION)
        if proof is None or proof.authenticator_id == key_id:
            return Removal.NEEDS_KEPT_KEY
        delete_and_cleanup(request, key)
        get_adapter().send_notification_mail(OutboundMailKind.WEBAUTHN_REMOVED, user)
        end_confirmations(request, user)
        return Removal.REMOVED
