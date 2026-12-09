import json
from typing import Any

from django.core.management.base import BaseCommand
from django.utils import timezone

from pyracast.notifications.transmitting import transmitting_mail


class Command(BaseCommand):
    help = "Print how many mails a restart could cut and how long the oldest has been in flight."

    def handle(self, *args: Any, **options: Any) -> None:
        now = timezone.now()
        mail = transmitting_mail(now)
        oldest = 0 if mail.since is None else max(0, int((now - mail.since).total_seconds()))
        self.stdout.write(json.dumps({"transmitting": mail.count, "oldest_seconds": oldest}))
