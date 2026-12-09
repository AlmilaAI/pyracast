import json
from datetime import date, datetime
from hashlib import sha256
from pathlib import Path
from typing import TypedDict

from django.core.exceptions import ValidationError
from django.core.management import BaseCommand, CommandError, CommandParser
from django.utils import timezone

from pyracast.method_forecasts.assemble import canonical_json
from pyracast.method_forecasts.outage_reference_benchmark import ReferenceBenchmark, WeeklyErrors
from pyracast.method_forecasts.outage_runtime import record_outage_reference
from pyracast.plants.models import Plant


def _read_benchmark(path: Path) -> ReferenceBenchmark:
    with path.open(encoding="utf-8") as file:
        document = json.load(file)
    digest = document.pop("evidence_sha256")
    if sha256(canonical_json(document).encode("utf-8")).hexdigest() != digest:
        raise ValidationError("The outage benchmark evidence digest does not match the report.")
    return ReferenceBenchmark(
        identifier=document["benchmark_id"],
        evidence_sha256=digest,
        scope_sha256=document["scope_sha256"],
        fit_through=datetime.fromisoformat(document["fit_through"]),
        holdout_start=datetime.fromisoformat(document["holdout_start"]),
        holdout_end=datetime.fromisoformat(document["holdout_end"]),
        weeks=tuple(_week(row) for row in document["weekly"]),
        # A report built before series were named reaches the recorder's refusal, not a read error.
        reference_models=_reference_models(document.get("reference_models", {})),
    )


def _reference_models(value: object) -> dict[str, str]:
    if not isinstance(value, dict) or not all(
        isinstance(source, str) and isinstance(model, str) for source, model in value.items()
    ):
        raise TypeError("Reference models map each source to a model name.")
    return value


class WeeklyErrorInput(TypedDict):
    starts_on: str
    hours: int
    actual_mwh: float
    solcast_absolute: float
    solcast_signed: float
    satellite_absolute: float
    satellite_signed: float


def _week(row: WeeklyErrorInput) -> WeeklyErrors:
    return WeeklyErrors(
        date.fromisoformat(row["starts_on"]),
        row["hours"],
        row["actual_mwh"],
        row["solcast_absolute"],
        row["solcast_signed"],
        row["satellite_absolute"],
        row["satellite_signed"],
    )


class Command(BaseCommand):
    help = "Record a plant outage reference from paired production holdout statistics."

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--plant-id", type=int, required=True)
        parser.add_argument("--configuration-id", type=int, required=True)
        parser.add_argument("--meter-identity-id", type=int)
        parser.add_argument("--benchmark", type=Path, required=True)

    def handle(
        self,
        *args: object,
        plant_id: int,
        configuration_id: int,
        meter_identity_id: int | None,
        benchmark: Path,
        **options: object,
    ) -> None:
        try:
            reference = record_outage_reference(
                plant_id,
                configuration_id=configuration_id,
                meter_identity_id=meter_identity_id,
                benchmark=_read_benchmark(benchmark),
                now=timezone.now(),
            )
        except Plant.DoesNotExist as error:
            raise CommandError("No active approved plant matches that ID.") from error
        except ValidationError as error:
            raise CommandError(error.messages[0]) from error
        except (KeyError, OSError, OverflowError, TypeError, ValueError) as error:
            raise CommandError("The outage reference benchmark could not be read.") from error
        self.stdout.write(f"Outage reference {reference.source} recorded for plant {plant_id}.")
