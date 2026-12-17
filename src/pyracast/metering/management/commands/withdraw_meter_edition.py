from datetime import datetime
from typing import Any

from django.core.management.base import BaseCommand, CommandError, CommandParser

from pyracast.metering.periods import withdraw_meter_edition
from pyracast.operator_commands import operator


class Command(BaseCommand):
    help = "Record a confirmed withdrawal of whole hours from a meter edition."

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--username", required=True)
        parser.add_argument("--edition-id", type=int, required=True)
        parser.add_argument("--expected-content-sha256", required=True)
        parser.add_argument("--starts-at", type=datetime.fromisoformat, required=True)
        parser.add_argument("--ends-at", type=datetime.fromisoformat, required=True)
        parser.add_argument("--notice-reference", required=True)
        parser.add_argument("--notice-sha256", required=True)
        parser.add_argument("--reason", required=True)

    def handle(self, *args: Any, **options: Any) -> None:
        actor = operator(options["username"])
        try:
            notice = withdraw_meter_edition(
                actor.pk,
                edition_id=options["edition_id"],
                expected_content_sha256=options["expected_content_sha256"],
                starts_at=options["starts_at"],
                ends_at=options["ends_at"],
                notice_reference=options["notice_reference"],
                notice_sha256=options["notice_sha256"],
                reason=options["reason"],
            )
        except (PermissionError, ValueError) as error:
            raise CommandError(str(error), returncode=2) from None
        self.stdout.write(f"Withdrawal {notice.pk} effective {notice.effective_at.isoformat()}")
