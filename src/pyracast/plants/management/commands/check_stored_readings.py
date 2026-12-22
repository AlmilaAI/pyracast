from django.core.management.base import BaseCommand, CommandError, CommandParser

from pyracast.accounts.authorization import Platform
from pyracast.operator_commands import active_plant, operator
from pyracast.plants.stored_reading_checks import (
    fault_days,
    faulty_uploads,
    mark_faulty_uploads,
)


class Command(BaseCommand):
    help = (
        "Count one plant's uploaded production values that the import would mark invalid today; "
        "--apply marks them."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--username", required=True)
        parser.add_argument("--plant-id", type=int, required=True)
        parser.add_argument("--apply", action="store_true")

    def handle(
        self, *args: object, username: str, plant_id: int, apply: bool, **options: object
    ) -> None:
        actor = operator(username)
        configuration = active_plant(plant_id).current_configuration
        if configuration is None:
            raise CommandError(f"Plant {plant_id} has no approved configuration.")
        faulty = (
            mark_faulty_uploads(Platform(actor), configuration)
            if apply
            else faulty_uploads(configuration)
        )
        for fault, days in fault_days(faulty).items():
            self.stdout.write(f"{fault}: {days.total()} values on {len(days)} days")
            for day, count in days.items():
                self.stdout.write(f"  {day}: {count}")
        outcome = "marked invalid" if apply else "to mark invalid; nothing was changed"
        self.stdout.write(f"Plant {plant_id}: {len(faulty)} values {outcome}.")
