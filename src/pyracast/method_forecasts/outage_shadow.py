from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from math import isclose
from typing import TYPE_CHECKING, Any, TypedDict, cast
from zoneinfo import ZoneInfo

from django.db.models import (
    Case,
    CharField,
    Exists,
    F,
    Func,
    JSONField,
    OuterRef,
    QuerySet,
    Subquery,
    Value,
    When,
)
from django.db.models.functions import Cast, Coalesce

from pyracast.forecast_method.contract import DayForecast, MeterHour, MethodInput
from pyracast.forecasts.faults import log_fault
from pyracast.incidents.candidates import Interval, pending_intervals_as_of
from pyracast.incidents.detection_state import OutageReferenceDecision
from pyracast.irradiance import local_day_bounds
from pyracast.metering.meter_periods import meter_period_first_revision
from pyracast.metering.models import EpiasConnectionRevision
from pyracast.plants.capacity import covering, history_start
from pyracast.plants.compared_hours import compared_hours, finite_mean
from pyracast.plants.method_outlook import retrospective_value
from pyracast.plants.models import (
    MeasurementBasis,
    MethodIssue,
    MethodIssueOrigin,
    MethodIssueStatus,
    Plant,
    PlantConfiguration,
    PlantEvent,
    PlantEventAction,
)
from pyracast.plants.numerics import PowerInterval, forecast
from pyracast.plants.production import native_production_days

from . import issue
from .assemble import slot_day
from .gate import HOUR
from .inputs import prepare_recorded_issue, recorded_inputs_match

if TYPE_CHECKING:
    from django_stubs_ext import WithAnnotations


class OutageIssueScope(TypedDict):
    outage_meter_identity_id: int | None
    outage_reference_source: str | None


type ScopedMethodIssue = WithAnnotations[MethodIssue, OutageIssueScope]


MAX_SHADOW_DAYS = 7
_DAY = timedelta(days=1)


@dataclass(frozen=True, slots=True)
class Trial:
    date: date
    status: str
    issue_id: int | None = None
    reference_at: datetime | None = None
    detail: str | None = None
    excluded_training_hours: int = 0
    daylight_hours: int = 0
    provisional_paired_hours: int = 0
    errors: tuple[tuple[float, float], ...] = ()

    def report(self) -> dict[str, object]:
        return {
            "date": self.date.isoformat(),
            "status": self.status,
            "issue_id": self.issue_id,
            "reference_at": self.reference_at.isoformat() if self.reference_at else None,
            "detail": self.detail,
            "excluded_training_hours": self.excluded_training_hours,
            "daylight_hours": self.daylight_hours,
            "missing_paired_hours": self.daylight_hours - len(self.errors),
            "provisional_paired_hours": self.provisional_paired_hours,
            **_error_report(self.errors),
        }


def _error_report(errors: tuple[tuple[float, float], ...]) -> dict[str, object]:
    return {
        "paired_hours": len(errors),
        "baseline_hourly_mae_mwh": finite_mean([base for base, _ in errors]),
        "shadow_hourly_mae_mwh": finite_mean([shadow for _, shadow in errors]),
        "delta_hourly_mae_mwh": finite_mean([shadow - base for base, shadow in errors]),
    }


def _without_supported_hours(
    meter: tuple[MeterHour, ...], support: tuple[Interval, ...]
) -> tuple[MeterHour, ...]:
    spans = iter(support)
    active = next(spans, None)
    kept = []
    for hour in meter:
        while active is not None and active[1] <= hour.start:
            active = next(spans, None)
        if active is None or active[0] >= hour.start + HOUR:
            kept.append(hour)
    return tuple(kept)


def _prediction(row: MethodIssue, inputs: MethodInput) -> DayForecast:
    result = issue.forecast(row.version, inputs)
    if result.version != row.version or tuple(day.day for day in result.days) != inputs.target_days:
        raise ValueError("A replay must keep the archived version and target days.")
    return result.days[inputs.target_days.index(row.target_date)]


def _hourly(day: DayForecast, inputs: MethodInput) -> list[dict[str, Any]]:
    start, end = local_day_bounds(day.day, inputs.plant.timezone)
    capacity = covering(inputs.plant.facts_by_date, day.day)
    result = forecast(
        tuple(PowerInterval(hour.start, hour.start + HOUR, hour.power_mw) for hour in day.hours),
        start=start,
        end=end,
        resolution_minutes=60,
        limit_mw=capacity.export_limit_mw,
    )
    if result["complete"] is not True:
        raise ValueError("A replay of an issued day requires complete hourly power.")
    return cast(list[dict[str, Any]], result["intervals"])


def _match_archived(stored: Sequence[dict[str, Any]], replay: Sequence[dict[str, Any]]) -> bool:
    return len(stored) == len(replay) and all(
        (before["start"], before["end"]) == (after["start"], after["end"])
        and isclose(before["energy_mwh"], after["energy_mwh"], rel_tol=1e-9, abs_tol=1e-9)
        for before, after in zip(stored, replay, strict=True)
    )


def _score(
    report: Trial,
    row: MethodIssue,
    baseline: list[dict[str, Any]],
    shadow: list[dict[str, Any]],
    now: datetime,
) -> Trial:
    [production] = native_production_days(
        row.plant, row.target_date, row.target_date, now, configuration=row.configuration
    ).days
    production = replace(
        production,
        slots=tuple(
            slot
            for slot in production.slots
            if slot.effective is not None and slot.effective["quality"] == "valid"
        ),
    )
    original = compared_hours(baseline, production)
    trial = compared_hours(shadow, production)
    errors, provisional = [], 0
    for base_hour, trial_hour in zip(original, trial, strict=True):
        base, changed = base_hour.error_mwh, trial_hour.error_mwh
        if base is not None and changed is not None:
            errors.append((abs(base), abs(changed)))
            provisional += base_hour.provisional_production
    return replace(
        report,
        status="paired" if errors else "no_paired_hours",
        daylight_hours=len(original),
        provisional_paired_hours=provisional,
        errors=tuple(errors),
    )


def with_outage_scope(issues: QuerySet[MethodIssue]) -> QuerySet[ScopedMethodIssue]:
    disconnected = PlantEvent.objects.filter(
        plant_id=OuterRef("connection__plant_id"),
        action=PlantEventAction.EPIAS_DISCONNECTED,
        details__revision=Func(OuterRef("revision"), function="TO_JSONB", output_field=JSONField()),
        created_at__gte=OuterRef("connected_at"),
        created_at__lt=OuterRef(OuterRef("reference_at")),
    )
    meters = (
        EpiasConnectionRevision.objects.filter(
            connection__plant_id=OuterRef("plant_id"), connected_at__lt=OuterRef("reference_at")
        )
        .annotate(
            active_id=Case(
                When(Exists(disconnected), then=Value(None)),
                default=meter_period_first_revision(),
            )
        )
        .order_by("-connected_at", "-revision")
    )
    scoped = issues.annotate(
        outage_meter_identity_id=Case(
            When(
                configuration__measurement_basis=MeasurementBasis.NET_EXPORT,
                then=Subquery(meters.values("active_id")[:1]),
            )
        )
    )
    decisions = (
        OutageReferenceDecision.objects.filter(
            configuration_id=OuterRef("configuration_id"), decided_at__lt=OuterRef("reference_at")
        )
        .alias(decision_meter=Coalesce(Cast("meter_identity_id", CharField()), Value("")))
        .filter(
            decision_meter=Coalesce(
                Cast(OuterRef("outage_meter_identity_id"), CharField()), Value("")
            )
        )
        .order_by("-decided_at", "-pk")
    )
    return scoped.annotate(outage_reference_source=Subquery(decisions.values("source")[:1]))


def _evaluate_issue(row: ScopedMethodIssue, now: datetime) -> Trial:
    report = Trial(row.target_date, "inputs_unavailable", row.pk, row.reference_at)
    if "as_of" not in row.inputs:
        return report
    configuration = cast(PlantConfiguration, row.configuration)
    zone = configuration.timezone
    try:
        _, target_end = local_day_bounds(row.target_date, zone)
        if target_end > now:
            return replace(report, status="target_not_complete")
        first, _ = local_day_bounds(history_start(row.facts.history_from, row.capacity), zone)
        support = pending_intervals_as_of(
            row.plant_id,
            known_by=row.reference_at - timedelta(microseconds=1),
            first=first,
            last=row.reference_at,
            configuration_id=configuration.pk,
            meter_identity_revision_id=row.outage_meter_identity_id,
            reference_source=row.outage_reference_source,
        )
        if not support:
            return replace(report, status="no_candidates")
        prepared = prepare_recorded_issue(row)
        if not recorded_inputs_match(row, prepared):
            return replace(report, status="baseline_mismatch", detail="input_digests")
        inputs = prepared.inputs
        if (inputs.plant.timezone, inputs.plant.site.latitude, inputs.plant.site.longitude) != (
            zone,
            configuration.latitude,
            configuration.longitude,
        ):
            return replace(report, status="binding_mismatch")
        masked = _without_supported_hours(inputs.meter, support)
        excluded = len(inputs.meter) - len(masked)
        if not excluded:
            return replace(report, status="no_training_hours_excluded")
        report = replace(report, excluded_training_hours=excluded)
        archive = retrospective_value(row, 60)["intervals"]
        original = _prediction(row, inputs)
        if original.status != "issued" or not _match_archived(archive, _hourly(original, inputs)):
            return replace(report, status="baseline_mismatch", detail="archived_hourly_forecast")
        changed = _prediction(row, replace(inputs, meter=masked))
        if changed.status != "issued":
            return replace(report, status="shadow_unavailable", detail=changed.status)
        return _score(report, row, archive, _hourly(changed, inputs), now)
    except (ArithmeticError, KeyError, TypeError, ValueError, StopIteration) as error:
        log_fault("plant", row.plant_id, row.target_date, "outage_shadow", error)
        return replace(report, status="invalid_data")


def _day_ahead(
    plant: Plant, first: date, last: date, now: datetime
) -> dict[date, ScopedMethodIssue]:
    rows = with_outage_scope(
        MethodIssue.objects.filter(
            plant=plant,
            plant__current_configuration__isnull=False,
            configuration__measurement_basis=F("plant__current_configuration__measurement_basis"),
            origin=MethodIssueOrigin.LIVE,
            status=MethodIssueStatus.ISSUED,
            mode="paid",
            target_date__range=(first, last),
            issued_at__lt=F("cutoff_at"),
            issued_at__lte=now,
        )
        .select_related("configuration", "facts", "capacity", "plant")
        .prefetch_related("capacity__rows__arrays", "capacity__rows__stations")
        .order_by("target_date", "-slot_at", "-issued_at", "-pk")
    )
    selected: dict[date, ScopedMethodIssue] = {}
    for row in rows:
        configuration = cast(PlantConfiguration, row.configuration)
        if slot_day(row.reference_at, configuration.timezone) + _DAY == row.target_date:
            selected.setdefault(row.target_date, row)
    return selected


def evaluate_outage_shadow(
    plant: Plant, first: date, last: date, now: datetime
) -> dict[str, object]:
    requested = (last - first).days + 1
    if not 1 <= requested <= MAX_SHADOW_DAYS:
        raise ValueError(f"Choose between 1 and {MAX_SHADOW_DAYS} consecutive days.")
    if last >= now.astimezone(ZoneInfo(plant.region.timezone)).date():
        raise ValueError("Choose dates before the plant's current day.")
    issues = _day_ahead(plant, first, last, now)
    trials = []
    for offset in range(requested):
        day = first + timedelta(days=offset)
        row = issues.get(day)
        if row is None:
            trials.append(Trial(day, "no_day_ahead_issue"))
        else:
            trials.append(_evaluate_issue(row, now))
    errors = tuple(pair for trial in trials for pair in trial.errors)
    return {
        "plant_id": plant.pk,
        "evaluated_at": now.isoformat(),
        "days": [trial.report() for trial in trials],
        "summary": {
            "status": "paired" if errors else "no_paired_hours",
            "requested_days": requested,
            "paired_days": sum(bool(trial.errors) for trial in trials),
            "excluded_training_hours": sum(trial.excluded_training_hours for trial in trials),
            "daylight_hours": sum(trial.daylight_hours for trial in trials),
            "missing_paired_hours": sum(trial.daylight_hours for trial in trials) - len(errors),
            "provisional_paired_hours": sum(trial.provisional_paired_hours for trial in trials),
            **_error_report(errors),
        },
    }
