from typing import Any

from django.core.management.base import BaseCommand
from django.utils import timezone

from pyracast.orchestration.standing_faults import acknowledge


class Command(BaseCommand):
    help = "Record that the host watchdog wrote a fault notice's line; it is not offered again."
    requires_system_checks = ()

    def add_arguments(self, parser: Any) -> None:
        parser.add_argument("number", type=int)
        parser.add_argument("--ended", action="store_true")

    def handle(self, *args: Any, **options: Any) -> None:
        acknowledge(options["number"], timezone.now(), ended=options["ended"])
