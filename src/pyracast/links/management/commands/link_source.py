import sys
from argparse import ArgumentParser
from typing import Any

from django.core.management.base import BaseCommand, CommandError
from django.db import IntegrityError
from django.views.decorators.debug import sensitive_variables

from pyracast.links.accounts import connect


class Command(BaseCommand):
    help = "Read one API secret from stdin and bind each selected plant with its administrator."

    def add_arguments(self, parser: ArgumentParser) -> None:
        parser.add_argument("maker")
        parser.add_argument("host")
        parser.add_argument("username")
        parser.add_argument(
            "--grant",
            action="append",
            required=True,
            nargs=3,
            metavar=("CODE", "PLANT_ID", "ADMIN_ID"),
        )

    @sensitive_variables()
    def handle(self, *args: Any, **options: Any) -> None:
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
