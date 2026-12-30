from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any, cast

from django.contrib.postgres.expressions import ArraySubquery
from django.db.models.functions import Coalesce, JSONObject

from pyracast.epias import TIMEZONE
from pyracast.incidents.evidence import decode_instant
from pyracast.local_time import local_day_bounds
from pyracast.metering.official_schedules import official_schedule_rows
from pyracast.method_forecasts.kgup_reads import kgup_forecast_days
from pyracast.plants.capacity import in_force, plant_capacity
from pyracast.plants.compared_hours import aggregate_decimal_intervals, decimal_interval_values
from pyracast.plants.filed_plan import active_filed_plan_confirmations
from pyracast.plants.models import LicenceKind, Plant
from pyracast.plants.plan_source import MarketGate, gate_window, plan_submission_deadline
from pyracast.plants.regime import plant_regime
from pyracast.stored_data import CalculationOutOfRangeError, DamagedStoredDataError, log_fault

INTRADAY_OPEN_CLOCK = time(18)
REVISION_MINUTES = 30
INTRADAY_MINUTES = 60


@dataclass(frozen=True)
class Reference:
    kind: str
    at: datetime
    hours: Mapping[datetime, Decimal | None]

    def against(
        self, current: Mapping[datetime, Decimal | None], daylight: set[datetime]
    ) -> dict[str, object] | None:
        # Matching zeros at night say nothing about a day with no comparable daylight hour.
        comparable = False
        rows = []
        for start in sorted(self.hours.keys() | current.keys() | daylight):
            prior = self.hours.get(start)
            latest = current.get(start)
            delta = latest - prior if latest is not None and prior is not None else None
            if delta is not None and (start in daylight or latest or prior):
                comparable = True
            rows.append(
                {
                    "start": start,
                    "energy_mwh": prior,
                    "delta_mwh": delta,
                }
            )
        if not comparable:
            return None
        return {"kind": self.kind, "at": self.at, "hours": rows}

    def raw_hours(self) -> dict[str, object]:
        return {
            "kind": self.kind,
            "at": self.at,
            "hours": [
                {"start": start, "energy_mwh": self.hours[start], "delta_mwh": None}
                for start in sorted(self.hours)
            ],
        }


def _kgup_eligible(plant: Plant, day: date) -> bool:
    """Licensed or unrecorded-regime plants in Europe/Istanbul; unlicensed plants are always
    excluded on the Forecast screen, even when connected at transmission or behind an aggregator."""
    if plant.region.timezone != TIMEZONE.key:
        return False
    regime = plant_regime(plant)
    if not regime:
        return True
    row = in_force(regime[1], day)
    return row is not None and row.licence_kind == LicenceKind.LICENSED


def _inverter_capacity_mw(plant: Plant, day: date) -> float | None:
    capacities = plant_capacity(plant)[1]
    row = in_force(capacities, day)
    return row.inverter_capacity_mw if row is not None else None


def _daylight_hours(start: datetime, end: datetime, figure: Mapping[str, Any]) -> set[datetime]:
    hour = timedelta(hours=1)
    windows = [
        (decode_instant(row["start"]), decode_instant(row["end"]))
        for row in figure.get("daylight", {}).get("windows", ())
    ]
    hours = set()
    while start < end:
        if any(start < stop and start + hour > begin for begin, stop in windows):
            hours.add(start)
        start += hour
    return hours


def _hours(figure: Mapping[str, Any], day_start: datetime) -> dict[datetime, Decimal | None]:
    minutes = figure["resolution_minutes"]
    intervals = decimal_interval_values(figure["intervals"], resolution_minutes=minutes) or {}
    hourly = aggregate_decimal_intervals(intervals, minutes, 60, day_start=day_start)
    return {start: energy for (start, _), energy in hourly.items()}


def _plan_pins(
    plant: Plant, day: date, now: datetime, basis: str, *, include_published: bool
) -> dict[str, Any]:
    start, end = local_day_bounds(day, plant.region.timezone)
    confirmed = (
        active_filed_plan_confirmations(plant, day, day, known_by=now)
        .filter(measurement_basis=basis, hours__starts_at__isnull=False)
        .order_by("hours__starts_at")
    )
    fields: dict[str, Any] = {
        "confirmed": ArraySubquery(
            confirmed.values(
                row=JSONObject(
                    start="hours__starts_at",
                    energy_mwh="hours__energy_mwh",
                    at=Coalesce("declared_filed_at", "recorded_at"),
                )
            )
        )
    }
    if include_published:
        published = official_schedule_rows(plant, start, end, known_by=now).filter(
            active_basis=basis, matches_meter=True
        )
        fields["published"] = ArraySubquery(
            published.values(
                row=JSONObject(
                    start="interval_start",
                    energy_mwh="planned_mwh",
                    at="snapshot__retrieved_at",
                    snapshot="snapshot_id",
                )
            )
        )
    return cast(dict[str, Any], Plant.objects.filter(pk=plant.pk).values(**fields).get())


def _reference_from_rows(kind: str, rows: Any) -> Reference | None:
    if not rows:
        return None
    if len({row.get("snapshot") for row in rows}) != 1:
        return None
    return Reference(
        kind,
        decode_instant(rows[0]["at"]),
        {decode_instant(row["start"]): Decimal(str(row["energy_mwh"])) for row in rows},
    )


def _select_live_source(plant: Plant, day: date, now: datetime, basis: str) -> Reference | None:
    pins = _plan_pins(plant, day, now, basis, include_published=True)
    for kind in ("confirmed", "published"):
        selected = _reference_from_rows(kind, pins.get(kind))
        if selected is not None:
            return selected
    kgup = kgup_forecast_days(plant, day, day, now, allow_partial=True)[day]
    if (
        kgup.status == "live_on_time"
        and kgup.selected is not None
        and kgup.selected.intervals
        and kgup.available_at is not None
    ):
        return Reference(
            "kgup_forecast",
            kgup.available_at,
            {start: value for (start, _), value in kgup.selected.intervals.items()},
        )
    return None


def _reference(
    plant: Plant,
    day: date,
    today: date,
    now: datetime,
    figure: Mapping[str, Any] | None,
) -> dict[str, object] | None:
    config = plant.current_configuration
    if config is None:
        return None
    basis = config.measurement_basis
    if day < today:
        pins = _plan_pins(plant, day, now, basis, include_published=False)
        confirmed = _reference_from_rows("confirmed", pins.get("confirmed"))
        return confirmed.raw_hours() if confirmed is not None else None
    if (day - today).days > 1 or figure is None or now < plan_submission_deadline(day):
        return None
    # Select one source before comparing so gaps never admit another source.
    selected = _select_live_source(plant, day, now, basis)
    if selected is None:
        return None
    start, end = local_day_bounds(day, plant.region.timezone)
    return selected.against(_hours(figure, start), _daylight_hours(start, end, figure))


def forecast_comparison(
    plant: Plant,
    day: date,
    today: date,
    now: datetime,
    figure: Mapping[str, Any] | None,
) -> dict[str, object]:
    eligible = _kgup_eligible(plant, day)
    reference: dict[str, object] | None = None
    if eligible:
        try:
            reference = _reference(plant, day, today, now, figure)
        except (DamagedStoredDataError, CalculationOutOfRangeError) as error:
            # The reference is an extra: a damaged record of it leaves the forecast as it is.
            log_fault("plant", plant.pk, day, "forecast_reference", error)
    deadlines = (
        {
            "sale": gate_window(MarketGate.SALE, day).deadline,
            "plan": plan_submission_deadline(day),
            "intraday_open": datetime.combine(
                day - timedelta(days=1), INTRADAY_OPEN_CLOCK, TIMEZONE
            ).astimezone(UTC),
            "day_start": local_day_bounds(day, TIMEZONE.key)[0],
            "revision_minutes": REVISION_MINUTES,
            "intraday_minutes": INTRADAY_MINUTES,
        }
        if eligible and (day - today).days in (0, 1)
        else None
    )
    return {
        "kgup_eligible": eligible,
        "inverter_capacity_mw": _inverter_capacity_mw(plant, day),
        "plan_deadlines": deadlines,
        "reference": reference,
    }
