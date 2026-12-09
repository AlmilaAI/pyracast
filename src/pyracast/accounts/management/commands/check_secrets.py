from collections import Counter
from collections.abc import Mapping
from typing import Any

from allauth.mfa.models import Authenticator
from django.core.management.base import BaseCommand, CommandError, CommandParser
from django.db import connection, models
from django.db.migrations import CreateModel, Migration
from django.db.migrations.loader import MigrationLoader
from django.db.migrations.recorder import MigrationRecorder

from pyracast.accounts.stored_secrets import (
    AUTHENTICATORS,
    PROVIDERS,
    missing_tables,
    readability,
    stored_secrets,
)
from pyracast.connections.models import ProviderAccount

SECRET_MODELS: dict[str, type[models.Model]] = {
    PROVIDERS: ProviderAccount,
    AUTHENTICATORS: Authenticator,
}


def creating_migration(
    migrations: Mapping[tuple[str, str], Migration], model: type[models.Model]
) -> tuple[str, str] | None:
    meta = model._meta
    for key, migration in migrations.items():
        if key[0] == meta.app_label and any(
            isinstance(operation, CreateModel) and operation.name_lower == meta.model_name
            for operation in migration.operations
        ):
            return key
    return None


def not_created_yet(missing: set[str]) -> set[str]:
    # An atomic migration commits with its ledger row, so an unrecorded creator never ran.
    applied = MigrationRecorder(connection).applied_migrations()
    loader = MigrationLoader(None, load=False)
    loader.load_disk()
    migrations = loader.disk_migrations
    creators = {table: creating_migration(migrations, SECRET_MODELS[table]) for table in missing}
    return {
        table
        for table, creator in creators.items()
        if creator is not None and creator not in applied
    }


class Command(BaseCommand):
    help = (
        "Prove that every stored provider and MFA secret decrypts with the configured keys. "
        "A secret table whose creating migration is not applied yet holds no secret. Exit 1: a "
        "secret is unreadable or malformed, or a secret table its applied migration created is "
        "missing; exit 2: --require-primary and a secret still needs a fallback key."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument(
            "--require-primary",
            action="store_true",
            help="Also require every secret to decrypt with the primary key alone.",
        )

    def handle(self, *args: Any, **options: Any) -> None:
        missing = missing_tables()
        uncreated = not_created_yet(missing)
        if lost := missing - uncreated:
            raise CommandError(
                f"{', '.join(sorted(lost))} does not exist; the schema is incomplete.",
                returncode=1,
            )
        if uncreated == set(SECRET_MODELS):
            self.stdout.write("No stored secrets: the tables do not exist yet.")
            return
        counts = {table: Counter[str]() for table in SECRET_MODELS if table not in uncreated}
        unreadable = []
        for secret in stored_secrets():
            state = readability(secret)
            counts[secret.table][state] += 1
            if state == "unreadable":
                unreadable.append(f"Unreadable: {secret.row}")
        for table, counted in counts.items():
            self.stdout.write(
                f"{table}: {counted['primary']} primary, {counted['fallback']} fallback, "
                f"{counted['unreadable']} unreadable"
            )
        if unreadable:
            raise CommandError(
                "\n".join([*unreadable, "These secrets do not decrypt with the configured keys."]),
                returncode=1,
            )
        if options["require_primary"] and any(counted["fallback"] for counted in counts.values()):
            raise CommandError(
                "Some secrets decrypt only with a fallback key; re-encrypt them with "
                "reencrypt_secrets --verify before removing that key.",
                returncode=2,
            )
