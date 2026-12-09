import json
from typing import Any

from django.core.management.base import BaseCommand
from django.utils import timezone

from pyracast.notifications.transmitting import transmitting_mail


class Command(BaseCommand):
    help = "Print how many mails may still be in transmission; the host waits for none."

    def handle(self, *args: Any, **options: Any) -> None:
        self.stdout.write(json.dumps({"transmitting": transmitting_mail(timezone.now())}))
