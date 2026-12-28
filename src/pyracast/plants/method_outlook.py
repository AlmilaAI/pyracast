from collections.abc import Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, date, datetime
from itertools import pairwise
from typing import Any, Protocol, cast

from django.db.models import F, OuterRef, Subquery
from django.db.models.functions import Coalesce

from pyracast.plants.capacity import Row
from pyracast.plants.display_units import DisplayUnits, plant_display_units
from pyracast.plants.forecast_selection import ForecastSelection, day_total
from pyracast.plants.forecasting import (
    missing_forecast,
    require_resolution,
    stored_figure,
    stored_result,
    stored_scenario,
)
from pyracast.plants.incident_forecasts import (
    IncidentEvidence,
    KnownOutages,
    MethodDayPower,
    decode_scenario_incident,
    incident_scenario,
    issue_power_intervals,
    overlay_records,
)
from pyracast.plants.intervals import (
    DEFAULT_FORECAST_INTERVAL_MINUTES,
    plant_forecast_interval,
    select_interval_payload,
)
from pyracast.plants.issued_forecasts import (
    _eligible_issues,
    capacity_for_source,
    equipment_slices_for_source,
    issue_is_stale,
)
from pyracast.plants.models import (
    MethodIssue,
    MethodIssueVersion,
    Plant,
    PlantConfiguration,
)
from pyracast.plants.numerics import PowerInterval
from pyracast.regions.customer_order import told_a_forecast
from pyracast.shared_correction.centre_version import CENTRE_VERSIONS
from pyracast.solar import daylight_window
from pyracast.stored_data import DamagedStoredDataError, decoding, finite_numbers, log_fault

SETTLED_RECORD_DAYS = 14


@dataclass(frozen=True, slots=True)
class Issue:
    slot_at: datetime
    issued_at: datetime
    weather_arrived_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class IssueFigureSource:
    issue_id: int
    slot_at: datetime
    issued_at: datetime
    payloads: Any
    steps: Any
    outage_scenarios: Any
    capacity_row: Row | None = None
    version_id: int | None = None
    weather_arrived_at: datetime | None = None


class OutageReplay(Protocol):
    def __call__(
        self,
        plant: Plant,
        issue: MethodIssue,
        version: MethodIssueVersion | None,
        result: dict[str, Any],
        steps: tuple[PowerInterval, ...],
        known: KnownOutages,
        now: datetime,
    ) -> tuple[dict[str, Any], dict[str, Any] | None]: ...


class OtherFigureReader(Protocol):
    def __call__(
        self,
        issue: MethodIssue,
        version: MethodIssueVersion | None,
        shown: Mapping[str, Any],
        known: KnownOutages,
        now: datetime,
    ) -> dict[str, Any] | None:
        """The figure beside the forecast `shown`; None where there is none."""


class ReturnHoursReader(Protocol):
    def __call__(
        self,
        issue: MethodIssue,
        version: MethodIssueVersion | None,
        shown: Mapping[str, Any],
        known: KnownOutages,
        now: datetime,
        *,
        over_result: Mapping[str, Any] | None = None,
    ) -> dict[str, object] | None: ...


class ReturnHoursAvailableReader(Protocol):
    def __call__(
        self,
        issue: MethodIssue,
        version: MethodIssueVersion | None,
        shown: Mapping[str, Any],
        known: KnownOutages,
        other: Mapping[str, Any] | None,
        now: datetime,
    ) -> bool: ...


class DayOutagesReader(Protocol):
    def __call__(
        self,
        issue: MethodIssue,
        version: MethodIssueVersion | None,
        known: KnownOutages,
        day_start: datetime,
        day_end: datetime,
        *,
        scenario: Mapping[str, Any] | None,
    ) -> list[dict[str, object]]: ...


def issue_figure_source(
    issue: MethodIssue,
    version: MethodIssueVersion | None = None,
    *,
    include_steps: bool = True,
    include_outage_scenarios: bool = True,
) -> IssueFigureSource:
    issue_id = 0 if issue.pk is None else issue.pk
    issued_at = issue.slot_at if issue.issued_at is None else issue.issued_at
    inputs = vars(issue).get("inputs")
    raw = inputs.get("weather_arrived_at") if isinstance(inputs, dict) else None
    try:
        arrived = datetime.fromisoformat(raw) if raw else None
    except (TypeError, ValueError) as error:
        log_fault("plant", issue.plant_id, issue.target_date, "weather_arrival", error)
        arrived = None
    if version is None:
        return IssueFigureSource(
            issue_id=issue_id,
            slot_at=issue.slot_at,
            issued_at=issued_at,
            payloads=issue.payloads,
            steps=issue.steps if include_steps else None,
            outage_scenarios=issue.outage_scenarios if include_outage_scenarios else None,
            weather_arrived_at=arrived,
        )
    return IssueFigureSource(
        issue_id=issue_id,
        slot_at=issue.slot_at,
        issued_at=issued_at,
        payloads=version.payloads,
        steps=version.steps if include_steps else None,
        outage_scenarios=None,
        version_id=version.pk,
        weather_arrived_at=arrived,
    )


def provisional_record_days(
    issue: MethodIssue, version: MethodIssueVersion | None = None
) -> int | None:
    """Days of the plant's own production behind the shown figures, while they are too few for
    more than a provisional forecast."""
    kind, shown = ("method_issue", issue) if version is None else ("method_issue_version", version)
    try:
        with decoding(kind, shown.pk):
            method = shown.diagnostics["method"]
            if issue.version not in CENTRE_VERSIONS and "record_days" not in method:
                return None
            days = method["record_days"]
            if type(days) is not int or days < 0:
                raise ValueError("A stored forecast needs a count of record days.")
    except DamagedStoredDataError as damage:
        log_fault("plant", issue.plant_id, issue.target_date, "record_days", damage)
        return None
    return days if days < SETTLED_RECORD_DAYS else None


def has_settled_forecast(
    plant_id: int, known_by: datetime, *, reference_until: datetime | None = None
) -> bool:
    """Whether a live forecast, as last updated, rests on enough of the plant's own production,
    or one was already emailed: a past day's forecast can be renewed, its email cannot."""
    issues = _eligible_issues(plant_id, known_by, current_basis_only=False)
    if reference_until is not None:
        issues = issues.filter(reference_at__lte=reference_until)
    updated = (
        MethodIssueVersion.objects.filter(
            plant_id=plant_id, issue_id=OuterRef("pk"), committed_at__lte=known_by
        )
        .order_by("-version_number")
        .values("diagnostics")[:1]
    )
    return (
        issues.annotate(shown_diagnostics=Coalesce(Subquery(updated), F("diagnostics")))
        .exclude(
            shown_diagnostics__method__has_key="record_days",
            shown_diagnostics__method__record_days__lt=SETTLED_RECORD_DAYS,
        )
        .exists()
        or told_a_forecast(known_by).filter(plant=plant_id).exists()
    )


def display_changed(
    plant: Plant,
    version: MethodIssueVersion | None,
    issue: MethodIssue,
    *,
    resolution_minutes: int | None = None,
    today: date | None = None,
    units: DisplayUnits | None = None,
) -> bool:
    """Compare un-overlaid version against immutable issue at plant display precision."""
    if version is None:
        return False
    requested = plant_forecast_interval(plant, resolution_minutes)
    display = units if units is not None else plant_display_units(plant, today=today)
    try:
        served_v, ver_payload = select_interval_payload(version.payloads, requested)
        served_i, iss_payload = select_interval_payload(issue.payloads, requested)
        if served_v != served_i:
            return True
        ver_result = _validated_result(ver_payload, served_v)
        iss_result = _validated_result(iss_payload, served_i)
    except Exception:
        return True
    if display.round_summary(day_total(ver_result)) != display.round_summary(day_total(iss_result)):
        return True
    v_rows = ver_result.get("intervals") or []
    i_rows = iss_result.get("intervals") or []
    if len(v_rows) != len(i_rows):
        return True
    for v_row, i_row in zip(v_rows, i_rows, strict=True):
        if v_row.get("start") != i_row.get("start") or v_row.get("end") != i_row.get("end"):
            return True
        if display.round_hourly(stored_figure(v_row.get("energy_mwh"))) != display.round_hourly(
            stored_figure(i_row.get("energy_mwh"))
        ):
            return True
    return False


def past_method_issue(
    issue: MethodIssue,
    resolution_minutes: int = DEFAULT_FORECAST_INTERVAL_MINUTES,
    *,
    version: MethodIssueVersion | None = None,
    include_frozen_scenario: bool = True,
) -> tuple[dict[str, Any], Issue, dict[str, Any] | None]:
    require_resolution(resolution_minutes)
    decode_frozen = include_frozen_scenario and version is None
    source = issue_figure_source(
        issue, version, include_steps=False, include_outage_scenarios=decode_frozen
    )
    with decoding("method_issue", source.issue_id):
        served_minutes, result, public_issue = _issue_result(source, resolution_minutes)
        scenario = (
            _frozen_scenario(source.outage_scenarios, served_minutes) if decode_frozen else None
        )
        return result, public_issue, scenario


def issued_overlays(issue: MethodIssue) -> tuple[IncidentEvidence, ...]:
    """The stops and records of unknown effect that the forecast itself was issued with."""
    with decoding("method_issue", issue.pk):
        scenario = _frozen_scenario(issue.outage_scenarios, DEFAULT_FORECAST_INTERVAL_MINUTES)
        return tuple(map(decode_scenario_incident, scenario["incidents"])) if scenario else ()


def _issue_result(
    source: IssueFigureSource, resolution_minutes: int
) -> tuple[int, dict[str, Any], Issue]:
    served_minutes, result = _decode_issue_result(source, resolution_minutes)
    return (
        served_minutes,
        result,
        Issue(source.slot_at, source.issued_at, source.weather_arrived_at),
    )


def retrospective_value(
    issue: MethodIssue, resolution_minutes: int = DEFAULT_FORECAST_INTERVAL_MINUTES
) -> dict[str, Any]:
    require_resolution(resolution_minutes)
    source = issue_figure_source(issue, include_steps=False, include_outage_scenarios=False)
    with decoding("method_issue", source.issue_id):
        _, result = _decode_issue_result(source, resolution_minutes)
        return result


def _validated_result(raw: object, expected_minutes: int) -> dict[str, Any]:
    result = stored_result(raw)
    finite_numbers(result)
    if result["resolution_minutes"] != expected_minutes:
        raise ValueError("Stored issue resolution does not match its selected interval.")
    limit = stored_figure(result["limit_mw"])
    if limit is not None and limit <= 0:
        raise ValueError("Stored issue limit must be positive.")
    if "configuration" not in result:
        raise KeyError("configuration")
    return result


def _decode_issue_result(
    source: IssueFigureSource, resolution_minutes: int
) -> tuple[int, dict[str, Any]]:
    served_minutes, raw = select_interval_payload(source.payloads, resolution_minutes)
    result = _validated_result(raw, served_minutes)
    if served_minutes != DEFAULT_FORECAST_INTERVAL_MINUTES:
        _validated_result(
            cast(dict[str, object], source.payloads)["60"],
            DEFAULT_FORECAST_INTERVAL_MINUTES,
        )
    return served_minutes, result


def issued_day(
    issue: MethodIssue, version: MethodIssueVersion | None, resolution_minutes: int
) -> tuple[dict[str, Any], Issue, tuple[PowerInterval, ...]]:
    """The stored figures without any full stop, and their hourly steps."""
    require_resolution(resolution_minutes)
    source = issue_figure_source(issue, version, include_outage_scenarios=False)
    with decoding("method_issue", source.issue_id):
        _, result, public_issue = _issue_result(source, resolution_minutes)
        return result, public_issue, _issue_steps(source.steps)


def result_to_act_on(
    result: Mapping[str, Any], scenario: Mapping[str, Any] | None
) -> Mapping[str, Any]:
    """With the full stops of the day; an outage of unknown effect or an incomplete scenario
    over a complete forecast changes nothing."""
    if scenario is None or scenario["status"] == "unknown_impact":
        return result
    affected = cast(Mapping[str, Any], scenario["result"])
    if (
        result.get("daylight", {}).get("energy_mwh") is not None
        and affected.get("daylight", {}).get("energy_mwh") is None
    ):
        return result
    return affected


def _with_stop_slices(
    steps: tuple[PowerInterval, ...],
    rows: list[dict[str, Any]],
    minutes: int,
    equipment: object = None,
) -> tuple[PowerInterval, ...]:
    if equipment is not None and not isinstance(equipment, Mapping):
        raise TypeError("Stored equipment slices must be grouped by hour.")
    if not equipment and not any("grid_slices" in row for row in rows):
        return steps
    expanded: list[PowerInterval] = []
    count = 60 // minutes
    for index, row in enumerate(rows):
        ordinary = steps[index * count : (index + 1) * count]
        split = equipment.get(str(index)) if equipment else None
        if split is not None:
            pieces = _issue_steps(split[str(minutes)])
        elif "grid_slices" in row:
            pieces = _issue_steps(row["grid_slices"])
        else:
            expanded.extend(ordinary)
            continue
        if (
            pieces[0].start != ordinary[0].start
            or pieces[-1].end != ordinary[-1].end
            or any(a.end != b.start for a, b in pairwise(pieces))
        ):
            raise ValueError("Stored power slices must cover their hour.")
        expanded.extend(pieces)
    return tuple(expanded)


def stops_laid_on(
    issue: MethodIssue,
    version: MethodIssueVersion | None,
    result: Mapping[str, Any],
    hourly_steps: tuple[PowerInterval, ...],
    stops: tuple[IncidentEvidence, ...],
    now: datetime,
    *,
    steps_override: tuple[PowerInterval, ...] | None = None,
    recorded: bool = True,
) -> dict[str, Any] | None:
    configuration = cast(PlantConfiguration, issue.configuration)
    daylight = daylight_window(
        issue.target_date, configuration.timezone, configuration.latitude, configuration.longitude
    )
    minutes = result["resolution_minutes"]
    if steps_override is not None:
        steps = steps_override
    else:
        with decoding("method_issue", 0 if issue.pk is None else issue.pk):
            steps = issue_power_intervals(result, minutes, hourly_steps=hourly_steps)
            if recorded and stops:
                # issued_day has already validated the hourly steps on this source.
                source = version or issue
                rows = cast(list[dict[str, Any]], source.steps)
                equipment = equipment_slices_for_source(source)
                steps = _with_stop_slices(steps, rows, minutes, equipment)
                if minutes == 15:
                    hourly_steps = _with_stop_slices(hourly_steps, rows, 60, equipment)
    power = MethodDayPower(
        steps,
        daylight,
        capacity_for_source(issue, version),
        hourly_steps=hourly_steps if minutes == 15 else None,
    )
    return incident_scenario(result, configuration, power, stops, minutes, now)


def overlay_method_figure(
    plant: Plant,
    issue: MethodIssue,
    resolution_minutes: int,
    now: datetime,
    overlays: tuple[IncidentEvidence, ...] | None = None,
    *,
    version: MethodIssueVersion | None = None,
    extra_quality_flags: Sequence[str] = (),
    replay: OutageReplay | None = None,
    losses: tuple[IncidentEvidence, ...] | None = None,
) -> tuple[dict[str, Any], Issue, dict[str, Any] | None]:
    stored, public_issue, hourly_steps = issued_day(issue, version, resolution_minutes)
    if stored["resolution_minutes"] == 15:
        with decoding("method_issue", issue.pk):
            issue_power_intervals(stored, 15)
    result = deepcopy(stored)
    if extra_quality_flags:
        result["quality_flags"].extend(extra_quality_flags)
    incidents = (
        overlay_records(plant.pk, hourly_steps[0].start, hourly_steps[-1].end, now)
        if overlays is None
        else overlays
    )
    if replay is not None and losses is not None:
        result, scenario = replay(
            plant, issue, version, result, hourly_steps, KnownOutages(incidents, losses), now
        )
    else:
        scenario = (
            stops_laid_on(issue, version, result, hourly_steps, incidents, now)
            if incidents
            else None
        )
    return result, public_issue, scenario


def method_outlook(
    plant: Plant,
    issue: MethodIssue | None,
    target_date: date,
    now: datetime,
    *,
    resolution_minutes: int = DEFAULT_FORECAST_INTERVAL_MINUTES,
    past: bool,
    selection: ForecastSelection | None,
    version: MethodIssueVersion | None = None,
    replay: OutageReplay | None = None,
    losses: tuple[IncidentEvidence, ...] | None = None,
    overlays: tuple[IncidentEvidence, ...] | None = None,
) -> dict[str, Any]:
    require_resolution(resolution_minutes)
    if issue is None:
        missing = missing_forecast(plant, target_date, now)
        if selection is not None and selection.options:
            missing["selection"] = selection
        return missing
    extra_flags: list[str] = []
    if past:
        extra_flags.append("archived_forecast")
    if issue.configuration_id != plant.current_configuration_id:
        extra_flags.append("previous_configuration")
    result, public_issue, scenario = overlay_method_figure(
        plant,
        issue,
        resolution_minutes,
        now,
        overlays,
        version=version,
        extra_quality_flags=extra_flags,
        replay=replay,
        losses=losses,
    )
    configuration = cast(PlantConfiguration, issue.configuration)
    stale = not past and issue_is_stale(issue, now)
    return {
        "plant_id": plant.pk,
        "date": target_date.isoformat(),
        "timezone": configuration.timezone,
        "as_of": (min(now, issue.cutoff_at) if past else now).astimezone(UTC).isoformat(),
        "configuration_id": configuration.pk,
        "freshness": "archived" if past else "stale" if stale else "fresh",
        "stale_reason": "collection_overdue" if stale else None,
        "unavailable_reason": None,
        "result": result,
        "selection": selection,
        "issue": public_issue,
        "outage_scenario": scenario,
        "provisional_record_days": provisional_record_days(issue, version),
    }


def _frozen_scenario(scenarios: Any, served_minutes: int) -> dict[str, Any] | None:
    if not isinstance(scenarios, dict):
        raise TypeError("Stored outage scenarios are not an object.")
    scenario = scenarios[str(served_minutes)]
    if scenario is None:
        return None
    stored_scenario(scenario)
    finite_numbers(scenario)
    if scenario["result"]["resolution_minutes"] != served_minutes:
        raise ValueError("Stored outage scenario resolution does not match its selected interval.")
    return cast(dict[str, Any], scenario)


def _issue_steps(stored: object) -> tuple[PowerInterval, ...]:
    if not isinstance(stored, list) or not stored:
        raise TypeError("Stored issue steps are not a nonempty array.")
    steps: list[PowerInterval] = []
    for row in stored:
        start, end = _step_instant(row["start"]), _step_instant(row["end"])
        power = stored_figure(row["power_mw"])
        if power is None or power < 0:
            raise ValueError("Stored issue step power must be nonnegative.")
        if end <= start or (steps and start < steps[-1].end):
            raise ValueError("Stored issue steps must be ascending and non-overlapping.")
        steps.append(PowerInterval(start, end, power))
    return tuple(steps)


def _step_instant(value: str) -> datetime:
    moment = datetime.fromisoformat(value)
    if moment.utcoffset() is None:
        raise ValueError("Stored issue step has no UTC offset.")
    return moment.astimezone(UTC)
