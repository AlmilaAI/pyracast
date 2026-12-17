import json
from argparse import ArgumentParser
from dataclasses import asdict
from datetime import date
from typing import Any

from django.core.management.base import BaseCommand, CommandError
from django.core.serializers.json import DjangoJSONEncoder

from pyracast.method_forecasts.grid_cells import inspect_weather_grid_archive


class Command(BaseCommand):
    help = "Inspect retained weather grid changes by UTC initialisation date."

    def add_arguments(self, parser: ArgumentParser) -> None:
        parser.add_argument("--model")
        parser.add_argument("--from-date", type=date.fromisoformat)
        parser.add_argument("--to-date", type=date.fromisoformat)
        parser.add_argument("--json", action="store_true")

    def handle(self, *args: Any, **options: Any) -> str:
        start, end = options["from_date"], options["to_date"]
        if start and end and start > end:
            raise CommandError("The start date must be on or before the end date.")
        report = inspect_weather_grid_archive(
            model=options["model"], window_start=start, window_end=end
        )
        return json.dumps(
            asdict(report), cls=DjangoJSONEncoder, indent=None if options["json"] else 2
        )
