from typing import Any

from allauth.mfa.models import Authenticator
from django.core.management.base import BaseCommand, CommandError, CommandParser
from django.db import transaction
from django.views.decorators.debug import sensitive_variables

from pyracast.accounts.mfa import MFAAdapter
from pyracast.accounts.stored_secrets import (
    ENCRYPTED_AUTHENTICATORS,
    outbox_codes,
    readability,
    stored_secrets,
)
from pyracast.links.rotation import link_secrets


class SecretRotationError(Exception):
    def __init__(self, reason: str, rows: list[str], returncode: int) -> None:
        super().__init__(f"{reason}: {', '.join(rows)}.")
        self.returncode = returncode


class Command(BaseCommand):
    help = (
        "Re-encrypt MFA, plant link and outbox secrets with the primary key in one "
        "transaction. Exit 1: a secret is unreadable or malformed; exit 2: --verify found a "
        "secret the primary key alone cannot read. Either way nothing is committed."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument(
            "--verify",
            action="store_true",
            help="Before committing, prove that every secret decrypts with the primary key alone.",
        )

    @sensitive_variables()
    def handle(self, *args: Any, **options: Any) -> None:
        try:
            authenticators = reencrypt_secrets(verify=options["verify"])
        except SecretRotationError as error:
            raise CommandError(
                f"{error} No changes were committed; retain the fallback keys.",
                returncode=error.returncode,
            ) from None
        self.stdout.write(f"Re-encrypted {authenticators} MFA authenticators.")
        if options["verify"]:
            self.stdout.write("Verified: every stored secret decrypts with the primary key alone.")


@sensitive_variables()
@transaction.atomic
def reencrypt_secrets(*, verify: bool = False) -> int:
    authenticators = list(
        Authenticator.objects.select_for_update().filter(type__in=ENCRYPTED_AUTHENTICATORS)
    )
    unreadable = [secret.row for secret in stored_secrets() if readability(secret) == "unreadable"]
    unreadable.extend(label for state, label in link_secrets(rotate=True) if state == "unreadable")
    unreadable.extend(label for state, label in outbox_codes(rotate=True) if state == "unreadable")
    if unreadable:
        raise SecretRotationError("Unreadable or malformed secrets", unreadable, 1)
    adapter = MFAAdapter()
    for authenticator in authenticators:
        data = authenticator.data.copy()
        if authenticator.type == Authenticator.Type.TOTP:
            data["secret"] = adapter.encrypt(adapter.decrypt(data["secret"]))
        elif "migrated_codes" in data:
            data["migrated_codes"] = [
                adapter.encrypt(adapter.decrypt(code)) for code in data["migrated_codes"]
            ]
        else:
            data["seed"] = adapter.encrypt(adapter.decrypt(data["seed"]))
        authenticator.data = data
        authenticator.save(update_fields=["data"])
    if verify:
        failed = [secret.row for secret in stored_secrets() if readability(secret) != "primary"]
        failed.extend(label for state, label in link_secrets() if state != "primary")
        failed.extend(label for state, label in outbox_codes() if state != "primary")
        if failed:
            raise SecretRotationError("Not readable with the primary key alone", failed, 2)
    return len(authenticators)
