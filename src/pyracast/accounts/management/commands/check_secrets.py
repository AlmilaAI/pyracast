from collections import Counter
from collections.abc import Mapping
from typing import Any

from allauth.mfa.models import Authenticator
from django.core.management.base import BaseCommand, CommandError, CommandParser
from django.db import connection
from django.db.migrations import CreateModel, Migration
from django.db.migrations.loader import MigrationLoader
from django.db.migrations.recorder import MigrationRecorder

from pyracast.accounts.stored_secrets import (
    AUTHENTICATORS,
    readability,
    secret_table_exists,
    stored_secrets,
)
from pyracast.links.rotation import link_secrets


def creating_migrations(
    migrations: Mapping[tuple[str, str], Migration],
) -> set[tuple[str, str]]:
    meta = Authenticator._meta
    return {
        key
        for key, migration in migrations.items()
        if key[0] == meta.app_label
        and any(
            isinstance(operation, CreateModel) and operation.name_lower == meta.model_name
            for operation in migration.operations
        )
    }


def not_created_yet() -> bool:
    # An atomic migration commits with its ledger row, so an unrecorded creator never ran.
    applied = MigrationRecorder(connection).applied_migrations()
    loader = MigrationLoader(None, load=False)
    loader.load_disk()
    creators = creating_migrations(loader.disk_migrations)
    return bool(creators) and creators.isdisjoint(applied)


class Command(BaseCommand):
    help = (
        "Prove that every stored MFA and plant link secret decrypts with the configured keys. "
        "A secret table "
        "none of whose creating migrations is applied yet holds no secret. Exit 1: a secret is "
        "unreadable or malformed, or the secret table its applied migration created is missing; "
        "exit 2: --require-primary and a secret still needs a fallback key."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument(
            "--require-primary",
            action="store_true",
            help="Also require every secret to decrypt with the primary key alone.",
        )

    def handle(self, *args: Any, **options: Any) -> None:
        if not secret_table_exists():
            if not not_created_yet():
                raise CommandError(
                    f"{AUTHENTICATORS} does not exist; the schema is incomplete.", returncode=1
                )
            self.stdout.write("No stored secrets: the table does not exist yet.")
            return
        counted = Counter[str]()
        unreadable = []
        for secret in stored_secrets():
            state = readability(secret)
            counted[state] += 1
            if state == "unreadable":
                unreadable.append(f"Unreadable: {secret.row}")
        self.stdout.write(
            f"{AUTHENTICATORS}: {counted['primary']} primary, {counted['fallback']} fallback, "
            f"{counted['unreadable']} unreadable"
        )
        links = Counter[str]()
        for result, label in link_secrets():
            links[result] += 1
            if result == "unreadable":
                unreadable.append(f"Unreadable: {label}")
        if links:
            self.stdout.write(
                f"links: {links['primary']} primary, {links['fallback']} fallback, "
                f"{links['unreadable']} unreadable"
            )
            counted.update(links)
        if unreadable:
            raise CommandError(
                "\n".join([*unreadable, "These secrets do not decrypt with the configured keys."]),
                returncode=1,
            )
        if options["require_primary"] and counted["fallback"]:
            raise CommandError(
                "Some secrets decrypt only with a fallback key; re-encrypt them with "
                "reencrypt_secrets --verify before removing that key.",
                returncode=2,
            )
