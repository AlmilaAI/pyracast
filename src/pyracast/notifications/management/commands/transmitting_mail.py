import json
from typing import Any

from django.core.management.base import BaseCommand

from pyracast.notifications.transmitting import transmitting_mail


class Command(BaseCommand):
    help = (
        "Print how many mails a restart could cut and how long the oldest sender has been at work."
    )

    def handle(self, *args: Any, **options: Any) -> None:
        mail = transmitting_mail()
        self.stdout.write(
            json.dumps({"transmitting": mail.count, "oldest_seconds": mail.oldest_seconds})
        )
