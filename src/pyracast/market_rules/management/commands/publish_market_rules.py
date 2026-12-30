from typing import Any

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from pyracast.market_rules.months import reconcile_months
from pyracast.market_rules.publication import destination, write_snapshot


class Command(BaseCommand):
    help = "Rebuild the public market register before opening the site."

    def handle(self, *args: Any, **options: Any) -> None:
        file = destination()
        if file is None:
            raise CommandError("Set PYRACAST_MARKET_RULES_DIR")
        write_snapshot(file)
        reconcile_months(timezone.now(), force=True)
