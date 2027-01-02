from datetime import timedelta
from io import StringIO
from typing import Any, ClassVar, NoReturn

import pytest
from allauth.mfa.models import Authenticator
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.db.migrations import CreateModel, Migration
from django.db.migrations.loader import MigrationLoader
from django.db.migrations.operations.base import Operation
from django.db.migrations.recorder import MigrationRecorder
from django.test import override_settings
from django.utils import timezone

from pyracast.accounts.mail_intents import enqueue_mail
from pyracast.accounts.mfa import MFAAdapter
from pyracast.accounts.models import OutboundMail, OutboundMailKind
from pyracast.notifications.outbox import unseal_code
from tests.support.domain import System, make_system

pytestmark = pytest.mark.django_db
OLD_KEY = "test-only-" + "old-master-key"
NEW_KEY = "test-only-" + "new-master-key"
OTHER_KEY = "test-only-" + "unrelated-master-key"
ROTATING = {"SECRET_KEY": NEW_KEY, "SECRET_KEY_FALLBACKS": [OLD_KEY]}
MALFORMED = [
    ("totp", []),
    ("totp", {}),
    ("totp", {"secret": 5}),
    ("recovery_codes", {"migrated_codes": "mfa:v1:x"}),
    ("recovery_codes", {"migrated_codes": [7]}),
    ("recovery_codes", {"seed": None}),
    ("recovery_codes", "seed"),
]


def stored(key: str, plaintext: str = "totp-seed") -> tuple[System, Authenticator]:
    system = make_system()
    with override_settings(SECRET_KEY=key, SECRET_KEY_FALLBACKS=[]):
        totp = Authenticator.objects.create(
            user=system.admin, type="totp", data={"secret": MFAAdapter().encrypt(plaintext)}
        )
    return system, totp


def check(*arguments: str) -> tuple[int, str]:
    output = StringIO()
    try:
        call_command("check_secrets", *arguments, stdout=output)
    except CommandError as error:
        return error.returncode, f"{output.getvalue()}{error}"
    return 0, output.getvalue()


def rows() -> list[tuple[int, Any]]:
    return list(Authenticator.objects.values_list("pk", "data"))


def test_check_secrets_passes_when_every_secret_decrypts_with_the_primary_key() -> None:
    stored(NEW_KEY)

    with override_settings(**ROTATING):
        assert check() == (
            0,
            "mfa_authenticator: 1 primary, 0 fallback, 0 unreadable\n",
        )
        assert check("--require-primary")[0] == 0


def test_check_secrets_counts_fallback_secrets_and_refuses_them_when_primary_is_required() -> None:
    stored(OLD_KEY)

    with override_settings(**ROTATING):
        assert check()[0] == 0
        status, output = check("--require-primary")

    assert status == 2
    assert "mfa_authenticator: 0 primary, 1 fallback, 0 unreadable" in output
    assert "re-encrypt" in output


def test_check_secrets_names_unreadable_rows_without_their_values() -> None:
    _, totp = stored(OTHER_KEY, plaintext="authenticator-plaintext")

    with override_settings(**ROTATING):
        status, output = check()

    assert status == 1
    assert f"Unreadable: mfa_authenticator {totp.pk}" in output
    assert "authenticator-plaintext" not in output
    assert totp.data["secret"] not in output


@pytest.mark.parametrize(("kind", "data"), MALFORMED)
def test_check_secrets_reports_a_malformed_authenticator_as_unreadable(
    kind: str, data: Any
) -> None:
    system = make_system()
    authenticator = Authenticator.objects.create(user=system.admin, type=kind, data=data)

    status, output = check()

    assert status == 1
    assert f"Unreadable: mfa_authenticator {authenticator.pk}" in output


def test_check_secrets_reads_only_and_ignores_empty_and_other_authenticators() -> None:
    system = make_system()
    Authenticator.objects.create(user=system.admin, type="webauthn", data={"credential": "x"})
    before = rows()

    assert check()[0] == 0
    assert rows() == before


TABLE = "mfa_authenticator"
CREATOR = ("mfa", "0001_initial")


def dropped(*tables: str) -> None:
    with connection.cursor() as cursor:
        # Rows written in this test transaction leave deferred foreign key checks pending.
        cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
        for table in tables:
            cursor.execute(f"DROP TABLE {connection.ops.quote_name(table)} CASCADE")


def unrecorded() -> None:
    with connection.cursor() as cursor:
        cursor.execute("DELETE FROM django_migrations WHERE app = %s AND name = %s", CREATOR)


def test_check_secrets_on_a_database_without_the_table_has_nothing_to_check() -> None:
    dropped(TABLE)
    unrecorded()

    assert check() == (0, "No stored secrets: the table does not exist yet.\n")


def test_check_secrets_refuses_a_secret_table_its_recorded_migration_created() -> None:
    stored(NEW_KEY)
    dropped(TABLE)

    assert check() == (1, "mfa_authenticator does not exist; the schema is incomplete.")


def test_check_secrets_without_a_migration_ledger_counts_a_missing_table_as_not_created() -> None:
    stored(NEW_KEY)
    dropped(TABLE, "django_migrations")

    with override_settings(**ROTATING):
        assert check() == (0, "No stored secrets: the table does not exist yet.\n")


def test_check_secrets_refuses_a_missing_table_whose_creating_migration_it_cannot_find(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stored(NEW_KEY)
    dropped(TABLE)
    unrecorded()
    load_disk = MigrationLoader.load_disk

    def without_the_creator(loader: MigrationLoader) -> None:
        load_disk(loader)
        del loader.disk_migrations[CREATOR]

    monkeypatch.setattr(MigrationLoader, "load_disk", without_the_creator)

    assert check() == (1, "mfa_authenticator does not exist; the schema is incomplete.")


def test_check_secrets_refuses_a_missing_table_once_any_of_its_creating_migrations_is_recorded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stored(NEW_KEY)
    dropped(TABLE)
    load_disk = MigrationLoader.load_disk

    class Squash(Migration):
        operations: ClassVar[list[Operation]] = [CreateModel("Authenticator", fields=[])]

    def with_an_unapplied_squash_first(loader: MigrationLoader) -> None:
        load_disk(loader)
        squash = Squash("0001_squashed_0003", "mfa")
        loader.disk_migrations = {("mfa", squash.name): squash, **loader.disk_migrations}

    monkeypatch.setattr(MigrationLoader, "load_disk", with_an_unapplied_squash_first)

    assert check() == (1, "mfa_authenticator does not exist; the schema is incomplete.")


def test_discovery_is_optional_only_before_the_connection_migration() -> None:
    with connection.cursor() as cursor:
        cursor.execute("ALTER TABLE links_sourceaccount DROP COLUMN discovery")
    status, output = check()
    assert status == 1
    assert "links_sourceaccount discovery" in output
    MigrationRecorder(connection).record_unapplied("links", "0002_workspace_connections")
    assert check()[0] == 0


def test_check_secrets_reads_no_migration_history_while_the_table_exists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stored(NEW_KEY)

    def unread(*args: object) -> NoReturn:
        raise AssertionError("The migration history was read.")

    monkeypatch.setattr(MigrationLoader, "load_disk", unread)
    monkeypatch.setattr(MigrationRecorder, "applied_migrations", unread)

    with override_settings(**ROTATING):
        assert check() == (
            0,
            "mfa_authenticator: 1 primary, 0 fallback, 0 unreadable\n",
        )


@pytest.mark.parametrize(("kind", "data"), MALFORMED)
def test_reencryption_of_a_malformed_shape_leaves_every_row_unchanged(kind: str, data: Any) -> None:
    system, _ = stored(OLD_KEY)
    malformed = Authenticator.objects.create(user=system.member, type=kind, data=data)
    before = rows()

    with override_settings(**ROTATING), pytest.raises(CommandError) as error:
        call_command("reencrypt_secrets", stdout=StringIO())

    assert error.value.returncode == 1
    assert f"mfa_authenticator {malformed.pk}" in str(error.value)
    assert rows() == before


def test_verified_reencryption_leaves_every_secret_readable_with_the_primary_key_alone() -> None:
    stored(OLD_KEY)
    output = StringIO()

    with override_settings(**ROTATING):
        call_command("reencrypt_secrets", "--verify", stdout=output)
    with override_settings(SECRET_KEY=NEW_KEY, SECRET_KEY_FALLBACKS=[]):
        assert check("--require-primary")[0] == 0

    assert output.getvalue() == (
        "Re-encrypted 1 MFA authenticators.\n"
        "Verified: every stored secret decrypts with the primary key alone.\n"
    )


def test_verification_failure_rolls_back_the_reencryption(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, totp = stored(OLD_KEY)
    before = rows()
    monkeypatch.setattr(MFAAdapter, "encrypt", lambda _self, _raw: totp.data["secret"])

    with override_settings(**ROTATING), pytest.raises(CommandError) as error:
        call_command("reencrypt_secrets", "--verify", stdout=StringIO())

    assert error.value.returncode == 2
    assert f"mfa_authenticator {totp.pk}" in str(error.value)
    assert rows() == before


def test_waiting_code_survives_retirement_of_the_fallback() -> None:
    now = timezone.now()
    with override_settings(SECRET_KEY=OLD_KEY):
        enqueue_mail(
            OutboundMailKind.PASSWORD_RESET_CODE,
            "test@example.invalid",
            language="en",
            expires_at=now + timedelta(minutes=10),
            now=now,
            code="246801",
        )
    with override_settings(**ROTATING):
        status, output = check("--require-primary")
        assert status == 2
        assert "outbox: 0 primary, 1 fallback, 0 unreadable" in output
        assert "246801" not in output
        call_command("reencrypt_secrets", "--verify", stdout=StringIO())
    with override_settings(SECRET_KEY=NEW_KEY, SECRET_KEY_FALLBACKS=[]):
        assert check("--require-primary")[0] == 0
        assert unseal_code(OutboundMail.objects.get().sealed_code) == "246801"


def test_unreadable_code_blocks_rotation_and_preserves_old_ciphertexts() -> None:
    stored(OLD_KEY)
    before = rows()
    now = timezone.now()
    with override_settings(SECRET_KEY=OTHER_KEY):
        enqueue_mail(
            OutboundMailKind.LOGIN_CODE,
            "test@example.invalid",
            language="en",
            expires_at=now + timedelta(minutes=10),
            now=now,
            code="246801",
        )
    with override_settings(**ROTATING):
        status, output = check()
        assert status == 1
        assert "outbox: 0 primary, 0 fallback, 1 unreadable" in output
        with pytest.raises(CommandError, match=OutboundMail._meta.db_table):
            call_command("reencrypt_secrets", "--verify", stdout=StringIO())
    assert rows() == before


def test_missing_outbox_is_accepted_only_before_its_migration() -> None:
    dropped(OutboundMail._meta.db_table)
    assert check()[0] == 1
    MigrationRecorder(connection).record_unapplied("notifications", "0001_initial")
    assert check()[0] == 0
