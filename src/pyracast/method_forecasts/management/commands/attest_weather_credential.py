from typing import Any

from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError, CommandParser

from pyracast.accounts.authorization import Platform
from pyracast.hosted_weather.capacity import weather_credential_condition
from pyracast.hosted_weather.models import ACTIVE_CLAIMS, WeatherReceipt, WeatherService
from pyracast.operator_commands import operator

from ...weather_accounts import change_weather_credential


class Command(BaseCommand):
    help = "Pause or resume paid requests, inspect the drain or attest a changed deployment."

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--username", required=True)
        parser.add_argument("--deployment-ref", default="")
        group = parser.add_mutually_exclusive_group(required=True)
        for action in ("pause", "resume", "attest", "status"):
            group.add_argument("--" + action, action="store_const", const=action, dest="action")

    def handle(self, *args: Any, **options: Any) -> None:
        actor = Platform(operator(options["username"]))
        action = options["action"]
        if action != "status":
            try:
                change_weather_credential(actor, action, options["deployment_ref"])
            except ValidationError as error:
                raise CommandError(error.messages[0]) from error
        service = WeatherService.objects.get(mode="paid")
        pending = WeatherReceipt.objects.filter(service=service, status__in=ACTIVE_CLAIMS).count()
        self.stdout.write(
            f"generation={service.credential_generation} "
            f"deployment={service.credential_deployment_ref} "
            f"pending={pending} condition={weather_credential_condition(service) or 'ready'}"
        )
