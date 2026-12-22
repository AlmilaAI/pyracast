import logging
from collections.abc import Callable, Mapping, Sequence
from datetime import date, datetime
from types import MappingProxyType

from django.db import OperationalError
from django.utils import timezone

from pyracast.background.failures import log_failure
from pyracast.forecast_method import method
from pyracast.forecast_method.analog import MIN_HISTORY_HOURS
from pyracast.forecast_method.blend import MIN_MEMBERS
from pyracast.forecast_method.contract import DayForecast, MethodInput, MethodOutput, PlantFacts
from pyracast.forecast_method.levels import (
    METER_LAG_DAYS,
    MIN_DAY_HOURS,
    MIN_METER_DAYS,
    MIN_METER_HOURS,
)
from pyracast.irradiance import local_day_bounds
from pyracast.plants.capacity import Row, capacity_rows, covering
from pyracast.plants.forecast_archive import forecast_cutoff
from pyracast.plants.layout import plant_version
from pyracast.plants.models import (
    MethodIssue,
    MethodIssueOrigin,
    MethodIssueStatus,
    PlantConfiguration,
)
from pyracast.shared_correction.version import OPEN_BLEND_V5, open_blend_v5
from pyracast.solar import daylight_window

from .assemble import HistoryCoverageRefusal, HistoryThresholds, horizons, slot_day
from .inputs import Prepared, WeatherSite
from .payloads import day_diagnostics, figures

logger = logging.getLogger(__name__)


VERSIONS = MappingProxyType({**method.VERSIONS, OPEN_BLEND_V5: open_blend_v5})
choose_version = method.choose_version
HISTORY_THRESHOLDS = HistoryThresholds(
    METER_LAG_DAYS,
    MIN_DAY_HOURS,
    MIN_METER_DAYS,
    MIN_METER_HOURS,
    MIN_HISTORY_HOURS,
    MIN_MEMBERS,
)


def forecast(version: str, inputs: MethodInput) -> MethodOutput:
    return method.forecast(version, inputs)


def compute_version(version: str, inputs: MethodInput, prepared: Prepared) -> MethodOutput:
    """`inputs` are those of `prepared`, or a part or a variant of them."""
    output = (
        open_blend_v5(inputs, prepared.inverter_ac)
        if version == OPEN_BLEND_V5
        else forecast(version, inputs)
    )
    return checked_output(output, version, inputs.target_days)


def site_cutoff(day: date, plant: PlantFacts) -> datetime:
    daylight = daylight_window(day, plant.timezone, plant.site.latitude, plant.site.longitude)
    return daylight.windows[0][0] if daylight.windows else local_day_bounds(day, plant.timezone)[0]


def day_cutoff(day: date, site: WeatherSite, configuration: PlantConfiguration | None) -> datetime:
    if configuration is not None:
        return forecast_cutoff(day, configuration)
    return site_cutoff(day, site.plant)


def _row(
    site: WeatherSite,
    configuration: PlantConfiguration | None,
    version: str,
    day: date,
    issued_at: datetime,
    status: str,
    inputs: dict[str, object],
    diagnostics: dict[str, object],
    label: datetime,
    *,
    origin: MethodIssueOrigin = MethodIssueOrigin.LIVE,
    **values: object,
) -> MethodIssue:
    return MethodIssue(
        plant_id=site.facts.plant_id,
        configuration=configuration,
        facts=site.facts,
        capacity=site.capacity,
        version=version,
        slot_at=label,
        reference_at=site.slot,
        target_date=day,
        cutoff_at=day_cutoff(day, site, configuration),
        issued_at=issued_at,
        mode=site.mode.value,
        origin=origin,
        status=status,
        inputs=inputs,
        diagnostics=diagnostics,
        **values,
    )


def failure_rows(
    site: WeatherSite,
    configuration: PlantConfiguration | None,
    status: MethodIssueStatus,
    errors: dict[str, str],
    *,
    versions: tuple[str, ...] | None = None,
    prepared: Prepared | None = None,
    days: tuple[date, ...] | None = None,
    label: datetime | None = None,
    origin: MethodIssueOrigin = MethodIssueOrigin.LIVE,
) -> list[MethodIssue]:
    label = site.slot if label is None else label
    now = max(timezone.now(), label)
    if days is None:
        zone = site.plant.timezone
        days = (
            (slot_day(site.slot, zone), *horizons(site.slot, zone))
            if prepared is None
            else prepared.inputs.target_days
        )
    return [
        _row(
            site,
            configuration,
            version,
            day,
            now,
            status,
            {"provider_outcomes": errors} if prepared is None else _inputs(prepared, day),
            {} if prepared is None else _diagnostics(site, prepared, day),
            label,
            origin=origin,
        )
        for version in (
            (plant_version(capacity_rows(site.capacity)),) if versions is None else versions
        )
        for day in days
    ]


def history_refusal_rows(
    site: WeatherSite,
    configuration: PlantConfiguration | None,
    refusals: Mapping[date, HistoryCoverageRefusal],
    errors: dict[str, str],
    *,
    label: datetime | None = None,
    origin: MethodIssueOrigin = MethodIssueOrigin.LIVE,
) -> list[MethodIssue]:
    label = site.slot if label is None else label
    now = max(timezone.now(), label)
    version = plant_version(capacity_rows(site.capacity))
    return [
        _row(
            site,
            configuration,
            version,
            day,
            now,
            MethodIssueStatus(refusal.status),
            {"provider_outcomes": errors},
            {
                "history_coverage": {
                    "stage": refusal.status,
                    "member_meter_counts": [list(pair) for pair in refusal.member_meter_counts],
                    "covered_daylight_hours": refusal.covered_daylight_hours,
                }
            },
            label,
            origin=origin,
        )
        for day, refusal in sorted(refusals.items())
    ]


def _inputs(prepared: Prepared, day: date) -> dict[str, object]:
    return {**prepared.manifest, "target_runs": prepared.target_runs[day.isoformat()]}


def _diagnostics(site: WeatherSite, prepared: Prepared, day: date) -> dict[str, object]:
    elevations = prepared.elevations[day.isoformat()]
    return {
        "dropped_meter_intervals": prepared.dropped_meter,
        "elevations_m": elevations,
        "elevation_mismatch": any(
            abs(value - site.plant.site.altitude_m) > 100 for value in elevations.values()
        ),
    }


def checked_output(
    output: MethodOutput, version: str, target_days: tuple[date, ...]
) -> MethodOutput:
    if output.version != version or tuple(day.day for day in output.days) != target_days:
        raise ValueError("The method returned a different version or target days")
    return output


def recorded_day_payloads(
    site: WeatherSite,
    configuration: PlantConfiguration,
    prepared: Prepared,
    capacity: Sequence[Row],
    day: DayForecast,
    version: str,
    issued_at: datetime,
    label: datetime,
) -> dict[str, object]:
    if day.stages_error is not None:
        log_failure(
            logger,
            "method_stages_unrecorded",
            day.stages_error,
            plant_id=site.facts.plant_id,
            day=day.day,
        )
    if day.status != "issued":
        return {}
    return figures(
        day,
        prepared.inputs.plant,
        covering(capacity, day.day),
        configuration,
        version,
        site.slot,
        issued_at,
        label=label,
    )


def _version_rows(
    site: WeatherSite,
    configuration: PlantConfiguration,
    prepared: Prepared,
    version: str,
    elapsed: Callable[[], float],
    label: datetime,
    *,
    origin: MethodIssueOrigin = MethodIssueOrigin.LIVE,
) -> list[MethodIssue]:
    output = compute_version(version, prepared.inputs, prepared)
    issued_at = max(timezone.now(), label)
    rows = []
    capacity = capacity_rows(site.capacity)
    for day in output.days:
        values = recorded_day_payloads(
            site, configuration, prepared, capacity, day, version, issued_at, label
        )
        rows.append(
            _row(
                site,
                configuration,
                version,
                day.day,
                issued_at,
                day.status,
                _inputs(prepared, day.day),
                _diagnostics(site, prepared, day.day) | day_diagnostics(day),
                label,
                origin=origin,
                **values,
            )
        )
    compute_seconds = elapsed()
    for row in rows:
        row.diagnostics["compute_seconds"] = compute_seconds
    return rows


def compute_rows(
    site: WeatherSite,
    configuration: PlantConfiguration,
    prepared: Prepared,
    elapsed: Callable[[], float],
    *,
    retry_database_errors: bool = False,
    label: datetime | None = None,
    origin: MethodIssueOrigin = MethodIssueOrigin.LIVE,
) -> list[MethodIssue]:
    label = site.slot if label is None else label
    version = choose_version(prepared.inputs.plant.layouts_by_date)
    try:
        return _version_rows(site, configuration, prepared, version, elapsed, label, origin=origin)
    except Exception as error:
        if retry_database_errors and isinstance(error, OperationalError):
            raise
        log_failure(
            logger,
            "method_version_failed",
            error,
            plant_id=site.facts.plant_id,
            version=version,
        )
        return failure_rows(
            site,
            configuration,
            MethodIssueStatus.METHOD_ERROR,
            {},
            versions=(version,),
            prepared=prepared,
            label=label,
            origin=origin,
        )
