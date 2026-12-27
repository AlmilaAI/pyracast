from collections.abc import Iterator
from io import StringIO

import pytest
from allauth.mfa.models import Authenticator
from django.core.management import CommandError, call_command
from django.core.management.base import SystemCheckError
from django.db.migrations.recorder import MigrationRecorder
from django.test import override_settings

from pyracast.accounts.management.commands import check_mail
from pyracast.accounts.management.commands.check_release import MIGRATION_DUE
from pyracast.mail.errors import NotSentError
from tests.support.domain import make_system

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture(autouse=True)
def deployable(monkeypatch: pytest.MonkeyPatch) -> None:
    """The settings of a test run are not those of a deployment."""
    monkeypatch.setattr("django.core.checks.registry.registry.deployment_checks", set())


@pytest.fixture
def due_migration() -> Iterator[None]:
    ledger = MigrationRecorder.Migration.objects
    last = ledger.latest("pk")
    ledger.filter(pk=last.pk).delete()
    yield
    ledger.bulk_create([last])


def check() -> str:
    output = StringIO()
    call_command("check_release", stdout=output, stderr=output)
    return output.getvalue()


def test_a_release_with_nothing_to_migrate_passes() -> None:
    printed = check()

    assert "System check identified no issues" in printed
    assert "No planned migration operations." in printed
    assert "mfa_authenticator: 0 primary, 0 fallback, 0 unreadable" in printed
    assert "The mail service accepted the connection." in printed


def test_mail_that_does_not_open_warns_and_holds_no_release_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def refused() -> None:
        raise NotSentError("The mail service refused the sign-in.")

    monkeypatch.setattr(check_mail, "probe", refused)

    printed = check()

    assert "WARNING: Mail check failed" in printed
    assert "fix mail before customers need it" in printed


@pytest.mark.usefixtures("due_migration")
def test_a_due_migration_has_its_own_status() -> None:
    with pytest.raises(SystemExit) as due:
        check()

    assert due.value.code == MIGRATION_DUE


@pytest.mark.usefixtures("due_migration")
def test_an_unreadable_stored_secret_refuses_the_release_before_a_due_migration_counts() -> None:
    system = make_system()
    Authenticator.objects.create(user=system.admin, type="totp", data={"secret": "mfa:v1:x"})

    with pytest.raises(CommandError) as refused:
        check()

    assert "Unreadable: mfa_authenticator" in str(refused.value)
    assert refused.value.returncode != MIGRATION_DUE


def test_a_deployment_warning_refuses_the_release(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.undo()

    with override_settings(DEBUG=True), pytest.raises(SystemCheckError, match=r"security\.W018"):
        check()
