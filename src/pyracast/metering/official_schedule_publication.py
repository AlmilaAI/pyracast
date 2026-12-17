import json
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from hashlib import sha256

from pyracast.epias import (
    EpiasCall,
    EpiasError,
    OfficialKgupDay,
    kgup_day_bounds,
    kgup_items,
)
from pyracast.metering.models import OfficialEdition, OfficialScheduleMapping
from pyracast.metering.plausibility import refuse_implausible_energy
from pyracast.plants.models import PlantConfiguration

HOUR = timedelta(hours=1)


@dataclass(frozen=True, order=True)
class OfficialScheduleUnitInput:
    organization_id: int
    uevcb_id: int
    uevcb_eic: str


@dataclass(frozen=True, slots=True)
class ScheduleRead:
    mapping: OfficialScheduleMapping
    target_date: date
    units: tuple[OfficialScheduleUnitInput, ...]
    dated_units: tuple[OfficialScheduleUnitInput, ...]
    days: tuple[OfficialKgupDay, ...]
    pms_id: int | None
    error: EpiasError | None
    editions: tuple[OfficialEdition, ...] = ()


@dataclass(frozen=True, slots=True)
class UnpublishedPlan:
    pass


@dataclass(frozen=True, slots=True)
class WithheldPlan:
    pass


@dataclass(frozen=True, slots=True)
class CoherentPlan:
    hours: dict[datetime, Decimal]
    edition: str


type PlanPublication = UnpublishedPlan | WithheldPlan | CoherentPlan


def _check_day(unit: OfficialScheduleUnitInput, day: OfficialKgupDay, target: date) -> None:
    if (day.organization_id, day.uevcb_id, day.target_date) != (
        unit.organization_id,
        unit.uevcb_id,
        target,
    ):
        raise EpiasError("epias_schedule_identity_mismatch")
    if (
        day.retrieved_at.utcoffset() is None
        or day.page_count != len(day.page_digests)
        or any(len(digest) != 64 for digest in day.page_digests)
    ):
        raise EpiasError("invalid_epias_pagination", call=EpiasCall.PLAN, received=True)
    if not day.hours:
        if day.page_count > 1:
            raise EpiasError("epias_official_schedule_partial")
        return
    if day.page_count < 1:
        raise EpiasError("invalid_epias_pagination", call=EpiasCall.PLAN, received=True)
    start, stop = (bound.astimezone(UTC) for bound in kgup_day_bounds(target))
    stamps = tuple(start + index * HOUR for index in range((stop - start) // HOUR))
    if tuple(hour.interval_start for hour in day.hours) != stamps:
        raise EpiasError("epias_official_schedule_partial")
    for hour in day.hours:
        value = hour.planned_mwh
        if (
            not value.is_finite()
            or not 0 <= value < Decimal("1e9")
            or value != value.quantize(Decimal("0.000001"))
        ):
            raise EpiasError("invalid_epias_energy", call=EpiasCall.PLAN, received=True)


def _edition(read: ScheduleRead) -> str | None:
    days = read.days
    if len(days) == 1 and days[0].page_count == 1:
        return ""
    tokens = {day.provider_revision_token for day in days}
    if len(tokens) != 1:
        return None
    token = tokens.pop()
    if token is None or not token.strip() or len(token) > 128:
        return None
    return token


def validate_unit(read: ScheduleRead, index: int, configuration: PlantConfiguration | None) -> None:
    day = read.days[index]
    _check_day(read.dated_units[index], day, read.target_date)
    if configuration is not None and day.hours:
        refuse_implausible_energy(
            configuration, ((h.interval_start, h.planned_mwh) for h in day.hours), EpiasCall.PLAN
        )


def validated_plan_publication(
    read: ScheduleRead, configuration: PlantConfiguration | None
) -> PlanPublication:
    units, days = read.dated_units, read.days
    if (
        not units
        or len(units) != len(read.units)
        or len({unit.uevcb_id for unit in units}) != len(units)
        or len({unit.uevcb_eic for unit in units}) != len(units)
    ):
        raise EpiasError("invalid_epias_schedule_mapping", retryable=False)
    if read.error:
        raise read.error
    if len(days) != len(units):
        raise EpiasError("epias_official_schedule_partial")
    for index in range(len(days)):
        _check_day(units[index], days[index], read.target_date)
    if not any(day.hours for day in days):
        return UnpublishedPlan()
    if any(not day.hours for day in days):
        raise EpiasError("epias_official_schedule_partial")
    edition = _edition(read)
    if edition is None:
        if configuration is not None:
            for day in days:
                refuse_implausible_energy(
                    configuration,
                    ((h.interval_start, h.planned_mwh) for h in day.hours),
                    EpiasCall.PLAN,
                )
        return WithheldPlan()
    hours = {
        group[0].interval_start: sum((hour.planned_mwh for hour in group), Decimal(0))
        for group in zip(*(day.hours for day in days), strict=True)
    }
    if any(total >= Decimal("1e9") for total in hours.values()):
        raise EpiasError("invalid_epias_energy", call=EpiasCall.PLAN, received=True)
    # A valid non-negative total bounds every component on the same interval.
    if configuration is not None:
        refuse_implausible_energy(configuration, hours.items(), EpiasCall.PLAN)
    return CoherentPlan(hours, edition)


def unit_series(read: ScheduleRead) -> list[dict[str, object]]:
    return [
        asdict(unit)
        | {"items": kgup_items(day.hours)}
        | (
            {"plant_eic": read.mapping.plant_eic, "pms_plant_id": read.pms_id}
            if read.pms_id is not None
            else {}
        )
        for unit, day in zip(read.dated_units, read.days, strict=True)
    ]


def series_digest(read: ScheduleRead, series: list[dict[str, object]]) -> str:
    # Keep the digest of single-response data stable across the migration.
    if any(day.page_count > 1 for day in read.days):
        series = [
            item | {"pages": list(day.page_digests)}
            for item, day in zip(series, read.days, strict=True)
        ]
    return sha256(json.dumps(series, separators=(",", ":")).encode()).hexdigest()


def evidence(read: ScheduleRead, index: int) -> dict[str, object]:
    unit = read.dated_units[index]
    day = read.days[index]
    return (
        asdict(unit)
        | {
            "status": "validated",
            "page_count": day.page_count,
            "page_digests": list(day.page_digests),
        }
        | ({"pms_plant_id": read.pms_id} if read.pms_id is not None else {})
    )
