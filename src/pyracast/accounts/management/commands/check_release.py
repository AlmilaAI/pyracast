from typing import Any

from django.core.management import call_command
from django.core.management.base import BaseCommand

MIGRATION_DUE = 3


class Command(BaseCommand):
    help = (
        "Check a release with its staged secrets before production changes: deployment settings, "
        "migration plan and stored secrets. Exit 3: all passed and a migration is due; any other "
        "failure refuses the release."
    )
    requires_system_checks = ()

    def handle(self, *args: Any, **options: Any) -> None:
        streams = {"stdout": self.stdout, "stderr": self.stderr}
        call_command("check", deploy=True, fail_level="WARNING", **streams)
        call_command("migrate", plan=True, skip_checks=False, **streams)
        call_command("check_secrets", **streams)
        try:
            call_command("migrate", check_unapplied=True, **streams)
        except SystemExit:
            raise SystemExit(MIGRATION_DUE) from None
