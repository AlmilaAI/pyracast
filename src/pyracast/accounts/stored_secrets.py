from collections.abc import Iterator
from dataclasses import dataclass
from typing import Literal

from allauth.mfa.models import Authenticator
from django.core.exceptions import PermissionDenied
from django.db import connection
from django.views.decorators.debug import sensitive_variables

from pyracast.accounts.mfa import decrypt_payload

AUTHENTICATORS = Authenticator._meta.db_table
ENCRYPTED_AUTHENTICATORS = (Authenticator.Type.TOTP, Authenticator.Type.RECOVERY_CODES)
type Readability = Literal["primary", "fallback", "unreadable"]


@dataclass(frozen=True)
class StoredSecret:
    pk: int
    # None marks a shape that holds no readable ciphertext.
    tokens: tuple[str, ...] | None

    @property
    def row(self) -> str:
        return f"{AUTHENTICATORS} {self.pk}"


def authenticator_tokens(kind: str, data: object) -> tuple[str, ...] | None:
    if not isinstance(data, dict):
        return None
    if kind == Authenticator.Type.TOTP:
        values: object = [data.get("secret")]
    elif "migrated_codes" in data:
        values = data["migrated_codes"]
    else:
        values = [data.get("seed")]
    if not isinstance(values, list) or not all(isinstance(value, str) for value in values):
        return None
    return tuple(values)


def stored_secrets() -> Iterator[StoredSecret]:
    authenticators = Authenticator.objects.filter(type__in=ENCRYPTED_AUTHENTICATORS)
    for pk, kind, data in authenticators.order_by("pk").values_list("pk", "type", "data"):
        yield StoredSecret(pk, authenticator_tokens(kind, data))


@sensitive_variables()
def decrypts(secret: StoredSecret, *, primary_only: bool) -> bool:
    try:
        for token in secret.tokens or ():
            decrypt_payload(token, primary_only=primary_only)
    except PermissionDenied:
        return False
    return True


def readability(secret: StoredSecret) -> Readability:
    if secret.tokens is None or not decrypts(secret, primary_only=False):
        return "unreadable"
    return "primary" if decrypts(secret, primary_only=True) else "fallback"


def secret_table_exists() -> bool:
    return AUTHENTICATORS in connection.introspection.table_names()
