import sys
from argparse import ArgumentParser
from typing import Any

from django.core.management.base import BaseCommand, CommandError
from django.db import IntegrityError
from django.views.decorators.debug import sensitive_variables

from pyracast.links.accounts import connect, retry_interrupted_login
from pyracast.links.models import SourceAccount


class Command(BaseCommand):
    help = "Bind selected plants using an API code from stdin or retry an interrupted login."

    def add_arguments(self, parser: ArgumentParser) -> None:
        parser.add_argument("maker", nargs="?")
        parser.add_argument("host", nargs="?")
        parser.add_argument("username", nargs="?")
        parser.add_argument("--retry", type=int, metavar="ACCOUNT_ID")
        parser.add_argument(
            "--grant",
            action="append",
            nargs=3,
            metavar=("CODE", "PLANT_ID", "ADMIN_ID"),
        )

    @sensitive_variables()
    def handle(self, *args: Any, **options: Any) -> None:
        provision = (options["maker"], options["host"], options["username"], options["grant"])
        if options["retry"] is not None:
            if any(provision):
                raise CommandError("Use --retry ACCOUNT_ID alone.")
            try:
                account = retry_interrupted_login(options["retry"])
            except SourceAccount.DoesNotExist, OverflowError:
                raise CommandError("No interrupted login to retry.") from None
            self.stdout.write(str(account.pk))
            return
        if not all(provision):
            raise CommandError("Supply maker, host, username and at least one grant.")
        try:
            account = connect(
                options["maker"],
                options["host"],
                options["username"],
                sys.stdin.readline().rstrip("\r\n"),
                [(code, int(pk), int(admin)) for code, pk, admin in options["grant"]],
            )
        except KeyError, ValueError, IntegrityError, ModuleNotFoundError:
            raise CommandError("Check the reader account, host, plant and administrator.") from None
        self.stdout.write(str(account.pk))
