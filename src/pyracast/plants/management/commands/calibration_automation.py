from typing import Any

from django.core.management.base import BaseCommand, CommandParser

from pyracast.accounts.authorization import Platform
from pyracast.plants.automation import set_calibration_automation
from pyracast.plants.management.operator import operator_scope, refusals


class Command(BaseCommand):
    help = "Turn automatic calibration on or off for a plant."

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--username", required=True)
        parser.add_argument("--plant-id", required=True, type=int)
        choice = parser.add_mutually_exclusive_group(required=True)
        choice.add_argument("--on", action="store_true")
        choice.add_argument("--off", action="store_true")

    def handle(self, *args: Any, **options: Any) -> None:
        username: str = options["username"]
        plant_id: int = options["plant_id"]
        enabled: bool = options["on"]
        actor, tenant_id, region_id, plant_id = operator_scope(username, plant_id)
        with refusals("Automatic calibration", username, plant_id):
            set_calibration_automation(
                Platform(actor), tenant_id, region_id, plant_id, enabled=enabled
            )
        state = "on" if enabled else "off"
        self.stdout.write(f"Automatic calibration {state} for plant {plant_id}.")
