import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum, auto
from ipaddress import IPv6Address, ip_address
from typing import Any

from allauth.account import app_settings as account_settings
from allauth.account.internal.flows.login import get_authentication_records
from allauth.mfa.models import Authenticator
from django.conf import settings
from django.contrib.auth.base_user import AbstractBaseUser
from django.contrib.auth.models import AnonymousUser, User
from django.http import HttpRequest


class Factor(StrEnum):
    # The values are allauth's names of the methods in the session's authentication records.
    MFA = auto()
    PASSWORD = auto()
    CODE = auto()


def normalize_client_ip(value: str) -> str:
    address = ip_address(value)
    if isinstance(address, IPv6Address) and address.ipv4_mapped:
        address = address.ipv4_mapped
    return str(address)


def strongest_factor(user: AbstractBaseUser) -> Factor:
    if Authenticator.objects.filter(user_id=user.pk).exists():
        return Factor.MFA
    return Factor.PASSWORD if user.has_usable_password() else Factor.CODE


@dataclass(frozen=True, slots=True)
class ProofWindow:
    seconds: Callable[[], int]
    sign_in_counts: bool


@dataclass(frozen=True, slots=True)
class PasskeyProof:
    authenticator_id: int
    milliseconds_left: int


# A change to the sign-in itself needs a reauthentication inside allauth's window; a sign-in is not
# one. The console and support visits accept either.
CONFIRMATION = ProofWindow(lambda: account_settings.REAUTHENTICATION_TIMEOUT, sign_in_counts=False)
CONSOLE_PROOF = ProofWindow(lambda: settings.PYRACAST_CONSOLE_PROOF_SECONDS, sign_in_counts=True)


def _inside(record: dict[str, Any], window: ProofWindow, now: float) -> bool:
    at = record.get("at")
    return (
        (window.sign_in_counts or bool(record.get("reauthenticated")))
        and isinstance(at, int | float)
        and 0 <= now - at < window.seconds()
    )


def holds_passkey(user: User | AnonymousUser) -> bool:
    return (
        user.is_authenticated
        and Authenticator.objects.filter(user=user, type=Authenticator.Type.WEBAUTHN).exists()
    )


def holds_operator_factor(user: AbstractBaseUser) -> bool:
    return Authenticator.objects.filter(
        user=user, type__in=(Authenticator.Type.TOTP, Authenticator.Type.WEBAUTHN)
    ).exists()


def _mfa_records(
    request: HttpRequest, allowed: list[str], within: ProofWindow | None, now: float
) -> list[dict[str, Any]]:
    user = request.user
    if not user.is_authenticated or not user.is_active:
        return []
    return [
        record
        for record in get_authentication_records(request, user)
        if record.get("method") == Factor.MFA
        and record.get("type") in allowed
        and isinstance(record.get("id"), int)
        and (within is None or _inside(record, within, now))
    ]


def _has_evidence(request: HttpRequest, allowed: list[str], within: ProofWindow | None) -> bool:
    records = _mfa_records(request, allowed, within, time.time())
    if not records:
        return False
    live = set(
        Authenticator.objects.filter(
            user=request.user, type__in=allowed, pk__in=[record["id"] for record in records]
        ).values_list("pk", "type")
    )
    return any((record["id"], record["type"]) in live for record in records)


def has_mfa_evidence(request: HttpRequest, *, within: ProofWindow | None = None) -> bool:
    return _has_evidence(request, settings.MFA_SUPPORTED_TYPES, within)


def has_strongest_confirmation(request: HttpRequest) -> bool:
    user = request.user
    if not user.is_authenticated or not user.is_active:
        return False
    factor = strongest_factor(user)
    if factor is Factor.MFA:
        return has_mfa_evidence(request, within=CONFIRMATION)
    now = time.time()
    return any(
        record.get("method") == factor.value and _inside(record, CONFIRMATION, now)
        for record in get_authentication_records(request, user)
    )


def has_passkey_evidence(request: HttpRequest, *, within: ProofWindow) -> bool:
    return _has_evidence(request, [Authenticator.Type.WEBAUTHN], within)


def latest_passkey_proof(request: HttpRequest, *, within: ProofWindow) -> PasskeyProof | None:
    now = time.time()
    records = _mfa_records(request, [Authenticator.Type.WEBAUTHN], within, now)
    if not records:
        return None
    record = max(records, key=lambda proof: proof["at"])
    key_id: int = record["id"]
    if Authenticator.objects.filter(
        user=request.user, pk=key_id, type=Authenticator.Type.WEBAUTHN
    ).exists():
        remaining = within.seconds() - (now - record["at"])
        return PasskeyProof(key_id, int(remaining * 1000))
    return None
