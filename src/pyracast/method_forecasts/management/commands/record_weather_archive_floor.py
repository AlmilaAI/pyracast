from datetime import date
from typing import Any

from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError, CommandParser
from django.utils import timezone

from pyracast.accounts.authorization import Platform
from pyracast.errors import DomainError
from pyracast.hosted_weather.models import ArchiveFloorEvidence, WeatherArchiveFloor
from pyracast.hosted_weather.plan import KINDS
from pyracast.openmeteo.series import Model
from pyracast.operator_commands import operator

from ...weather_history_operations import record_weather_archive_floor


class Command(BaseCommand):
    help = "Record documented or audited contiguous UTC coverage for a weather product."

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--username", required=True)
        parser.add_argument("--mode", choices=["paid"], default="paid")
        parser.add_argument("--model", choices=list(Model), required=True)
        parser.add_argument("--kind", choices=list(KINDS), required=True)
        parser.add_argument("--floor-utc", type=date.fromisoformat, required=True)
        parser.add_argument("--evidence-kind", choices=ArchiveFloorEvidence.values, required=True)
        parser.add_argument("--evidence-reference", required=True)
        parser.add_argument("--expected-revision", type=int, required=True)

    def handle(self, *args: Any, **options: Any) -> None:
        try:
            record_weather_archive_floor(
                Platform(operator(options["username"])),
                options["mode"],
                options["model"],
                options["kind"],
                options["floor_utc"],
                options["evidence_kind"],
                options["evidence_reference"],
                expected_revision=options["expected_revision"],
                now=timezone.now(),
            )
        except (ValidationError, DomainError, WeatherArchiveFloor.DoesNotExist) as exc:
            raise CommandError("Invalid evidence or stale archive revision.", returncode=2) from exc
