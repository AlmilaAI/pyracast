import hashlib
import json
from collections import defaultdict
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from enum import StrEnum
from functools import reduce
from math import isfinite
from operator import or_
from typing import Any
from zoneinfo import ZoneInfo

from django.db.models import F, Func, JSONField, Q, QuerySet

from pyracast.epias import TIMEZONE
from pyracast.forecasts.actuals import ACTUAL_COMPOSITION_POLICY, select_archived_actual_source
from pyracast.forecasts.history import HISTORY_SELECTION_POLICY
from pyracast.forecasts.intraday import completed_actual_intervals
from pyracast.forecasts.models import CollectionEndpoint
from pyracast.incidents.evidence import IncidentEvidence, pinned_incidents, select_incidents
from pyracast.irradiance import local_day_bounds
from pyracast.metering.meter_periods import meter_period_jobs
from pyracast.metering.models import (
    EpiasCollectionJob,
    EpiasConnection,
    EpiasConnectionRevision,
    EpiasSnapshot,
    EpiasSourceKind,
    carries_reading,
)
from pyracast.plants.forecast_sources import compose_snapshots
from pyracast.plants.incident_policy import ExcludedPeriods, excludes_meter_hours
from pyracast.plants.measurement_policy import (
    MEASUREMENT_POLICY as MEASUREMENT_POLICY,
)
from pyracast.plants.models import (
    CalibrationRun,
    Plant,
    PlantConfiguration,
    ProductionObservation,
)
from pyracast.plants.observations import observation_heads
from pyracast.provider_readings import decode_provider_reading


def _source_kinds(policy: str) -> list[str]:
    if policy == MEASUREMENT_POLICY:
        return ["settlement_injection", "realtime_generation"]
    raise ValueError("Unknown measurement selection policy")


@dataclass(frozen=True)
class Measurement:
    starts_at: datetime
    ends_at: datetime
    energy_mwh: float
    quality: str
    source: str
    pk: int | None
    recorded_at: datetime
    snapshot: EpiasSnapshot | None = None


@dataclass(frozen=True)
class MeasurementSelection:
    effective: list[Measurement]
    providers: list[Measurement]
    snapshot_ids: list[int]


@dataclass(frozen=True)
class ProductionMeasurements:
    heads: list[ProductionObservation]
    selection: MeasurementSelection


# A JSON key lookup compares JSON values, so a column on the right-hand side is converted too.
def _json(column: str) -> Func:
    return Func(F(column), function="to_jsonb", output_field=JSONField())


def _current_meter_snapshots(
    configurations: Sequence[PlantConfiguration],
    cutoff: datetime,
    policy: str,
    *,
    settlement_of_current_period: bool = False,
) -> QuerySet[EpiasSnapshot]:
    """Snapshots of the plant's enabled connection for its current provider identities;
    the configurations belong to one plant. Calibration inputs take settlement readings only
    from the current meter period: a period's settlement id may have meant another meter."""
    net_export = [row for row in configurations if row.measurement_basis == "net_export"]
    query = EpiasSnapshot.objects.filter(
        configuration__in=net_export,
        source_kind__in=_source_kinds(policy),
        available_at__lte=cutoff,
        collected_at__lte=cutoff,
    )
    if not net_export:
        return query.none()
    settlement = Q(
        source_kind="settlement_injection",
        provider_plant__id=_json("connection__settlement_plant_id"),
    )
    if settlement_of_current_period:
        connection = EpiasConnection.objects.filter(
            plant_id=net_export[0].plant_id, enabled=True
        ).first()
        if connection is not None:
            settlement &= meter_period_jobs(connection, prefix="job__")
    return query.filter(
        Q(
            source_kind="realtime_generation",
            provider_plant__id=_json("connection__provider_plant_id"),
        )
        | settlement,
        connection__plant_id=net_export[0].plant_id,
        connection__enabled=True,
        provider_plant__eic=_json("connection__eic"),
    )


def latest_measurement_day(
    configuration: PlantConfiguration,
    completed_before: datetime,
    cutoff: datetime,
    observation_id_cutoff: int,
    *,
    policy: str = MEASUREMENT_POLICY,
    settlement_of_current_period: bool = False,
) -> date | None:
    zone = ZoneInfo(configuration.timezone)
    last_manual = (
        observation_heads(cutoff=cutoff, observation_id_cutoff=observation_id_cutoff)
        .filter(
            configuration=configuration,
            ends_at__lte=completed_before,
            is_reverted=False,
        )
        .order_by("-ends_at")
        .values_list("ends_at", flat=True)
        .first()
    )
    manual_day = (
        (last_manual - timedelta(microseconds=1)).astimezone(zone).date()
        if last_manual is not None
        else None
    )
    days = (
        _current_meter_snapshots(
            [configuration],
            cutoff,
            policy,
            settlement_of_current_period=settlement_of_current_period,
        )
        .filter(
            target_date__lte=(completed_before - timedelta(microseconds=1))
            .astimezone(TIMEZONE)
            .date()
        )
        .order_by("-target_date", "-collected_at", "-available_at", "-pk")
        .distinct("target_date")
        .values_list("target_date", flat=True)
        .iterator(chunk_size=100)
    )
    seen: set[date] = set()
    for provider_day in days:
        provider_start, provider_end = local_day_bounds(provider_day, str(TIMEZONE))
        first_day = provider_start.astimezone(zone).date()
        day = (provider_end - timedelta(microseconds=1)).astimezone(zone).date()
        while day >= first_day:
            if manual_day is not None and day <= manual_day:
                return manual_day
            start, end = local_day_bounds(day, configuration.timezone)
            if day not in seen and end <= completed_before:
                rows, _ = select_measurements(
                    configuration,
                    start,
                    end,
                    cutoff,
                    observation_id_cutoff=observation_id_cutoff,
                    policy=policy,
                    settlement_of_current_period=settlement_of_current_period,
                )
                if rows:
                    return day
                seen.add(day)
            day -= timedelta(days=1)
    return manual_day


def select_measurements(
    configuration: PlantConfiguration,
    start: datetime,
    end: datetime,
    cutoff: datetime,
    *,
    observation_id_cutoff: int | None = None,
    production_snapshot_ids: list[int] | None = None,
    incident_revision_ids: list[int] | None = None,
    policy: str = MEASUREMENT_POLICY,
    settlement_of_current_period: bool = False,
) -> tuple[list[Measurement], list[int]]:
    selection = _select_sources(
        [configuration],
        start,
        end,
        cutoff,
        observation_id_cutoff=observation_id_cutoff,
        production_snapshot_ids=production_snapshot_ids,
        incident_revision_ids=incident_revision_ids,
        policy=policy,
        settlement_of_current_period=settlement_of_current_period,
    )[configuration.pk]
    return selection.effective, selection.snapshot_ids


def select_production_measurements(
    plant: Plant,
    configuration: PlantConfiguration | None,
    start: datetime,
    end: datetime,
    cutoff: datetime,
) -> ProductionMeasurements:
    heads = list(
        observation_heads(cutoff=cutoff)
        .filter(plant=plant, starts_at__lt=end, ends_at__gt=start)
        .order_by("starts_at", "id")
    )
    if configuration is None:
        return ProductionMeasurements(heads, MeasurementSelection([], [], []))
    manual = [
        row
        for row in heads
        if row.configuration_id == configuration.pk
        and not row.is_reverted
        and row.ends_at <= cutoff
    ]
    providers = _provider_selection([configuration], start, end, cutoff)[configuration.pk]
    incidents = select_incidents(configuration.plant_id, start, end, cutoff)
    return ProductionMeasurements(heads, _combine(start, end, manual, providers, incidents))


def _select_sources(
    configurations: Sequence[PlantConfiguration],
    start: datetime,
    end: datetime,
    cutoff: datetime,
    *,
    observation_id_cutoff: int | None = None,
    production_snapshot_ids: list[int] | None = None,
    incident_revision_ids: list[int] | None = None,
    policy: str = MEASUREMENT_POLICY,
    marks_outage: Callable[[IncidentEvidence], bool] | None = None,
    settlement_of_current_period: bool = False,
) -> dict[int, MeasurementSelection]:
    manual: dict[int, list[ProductionObservation]] = {row.pk: [] for row in configurations}
    for observation in observation_heads(
        cutoff=cutoff, observation_id_cutoff=observation_id_cutoff
    ).filter(
        configuration__in=configurations,
        starts_at__lt=end,
        ends_at__gt=start,
        is_reverted=False,
        ends_at__lte=cutoff,
    ):
        manual[observation.configuration_id].append(observation)
    providers = _provider_selection(
        configurations,
        start,
        end,
        cutoff,
        production_snapshot_ids=production_snapshot_ids,
        policy=policy,
        settlement_of_current_period=settlement_of_current_period,
    )
    plant_id = configurations[0].plant_id
    incidents = (
        select_incidents(plant_id, start, end, cutoff)
        if incident_revision_ids is None
        else pinned_incidents(plant_id, incident_revision_ids)
    )
    if marks_outage is not None:
        incidents = tuple(row for row in incidents if marks_outage(row))
    return {
        row.pk: _combine(start, end, manual[row.pk], providers[row.pk], incidents)
        for row in configurations
    }


def _combine(
    start: datetime,
    end: datetime,
    overlapping_manual: list[ProductionObservation],
    providers: tuple[list[Measurement], list[int]],
    incidents: tuple[IncidentEvidence, ...],
) -> MeasurementSelection:
    provider_rows, selected_ids = providers
    rows = [
        Measurement(r.starts_at, r.ends_at, r.energy_mwh, r.quality, r.source, r.pk, r.created_at)
        for r in overlapping_manual
        if r.starts_at >= start and r.ends_at <= end
    ]
    rows.extend(
        row
        for row in provider_rows
        if not any(
            manual.starts_at < row.ends_at and manual.ends_at > row.starts_at
            for manual in overlapping_manual
        )
    )
    rows = [
        replace(row, quality="outage")
        if row.quality == "valid"
        and any(
            incident.starts_at < row.ends_at
            and (incident.ends_at is None or incident.ends_at > row.starts_at)
            for incident in incidents
        )
        else row
        for row in rows
    ]
    used = {row.snapshot.pk for row in rows if row.snapshot is not None}
    return MeasurementSelection(
        sorted(rows, key=lambda r: (r.starts_at, r.pk or 0)),
        provider_rows,
        [pk for pk in selected_ids if pk in used],
    )


class MeterHourPolicy(StrEnum):
    WHOLE_HOURS = "whole_utc_hours_v1"
    COMPLETE_PAIRS = "whole_utc_hours_and_complete_pairs_v2"


def meter_configurations_at(plant: Plant, cutoff: datetime) -> list[PlantConfiguration]:
    return list(
        PlantConfiguration.objects.filter(plant=plant, created_at__lte=cutoff).order_by("revision")
    )


def select_plant_meter(
    plant: Plant,
    start: datetime,
    end: datetime,
    cutoff: datetime,
    *,
    snapshot_ids: list[int] | None = None,
    incident_revision_ids: list[int] | None = None,
    meter_policy: MeterHourPolicy = MeterHourPolicy.COMPLETE_PAIRS,
) -> tuple[list[Measurement], int]:
    return select_configuration_meter(
        meter_configurations_at(plant, cutoff),
        start,
        end,
        cutoff,
        snapshot_ids=snapshot_ids,
        incident_revision_ids=incident_revision_ids,
        meter_policy=meter_policy,
    )


def select_configuration_meter(
    configurations: Sequence[PlantConfiguration],
    start: datetime,
    end: datetime,
    cutoff: datetime,
    *,
    snapshot_ids: list[int] | None = None,
    incident_revision_ids: list[int] | None = None,
    meter_policy: MeterHourPolicy = MeterHourPolicy.COMPLETE_PAIRS,
) -> tuple[list[Measurement], int]:
    if not configurations or cutoff <= start:
        return [], 0
    selected = _select_sources(
        configurations,
        start,
        end,
        cutoff,
        production_snapshot_ids=snapshot_ids,
        incident_revision_ids=incident_revision_ids,
        marks_outage=excludes_meter_hours,
    )
    hours: dict[datetime, Measurement] = {}
    dropped = 0
    for configuration in configurations:
        valid, overlapping, discarded = _configuration_hours(
            selected[configuration.pk].effective, meter_policy
        )
        for hour in overlapping:
            hours.pop(hour, None)
        hours.update(valid)
        dropped += discarded
    return [hours[start_at] for start_at in sorted(hours)], dropped


def _configuration_hours(
    rows: Sequence[Measurement],
    meter_policy: MeterHourPolicy,
) -> tuple[dict[datetime, Measurement], set[datetime], int]:
    hour_length = timedelta(hours=1)
    half_hour = timedelta(minutes=30)
    valid_hours: dict[datetime, Measurement] = {}
    halves: defaultdict[datetime, list[Measurement]] = defaultdict(list)
    overlapping: set[datetime] = set()
    dropped = 0
    for row in rows:
        start_at = row.starts_at.astimezone(UTC)
        end_at = row.ends_at.astimezone(UTC)
        first_hour = start_at.replace(minute=0, second=0, microsecond=0)
        hour = first_hour
        while hour < end_at:
            overlapping.add(hour)
            hour += hour_length
        if meter_policy == MeterHourPolicy.COMPLETE_PAIRS and end_at - start_at == half_hour:
            halves[first_hour].append(replace(row, starts_at=start_at, ends_at=end_at))
            continue
        if row.quality != "valid":
            continue
        if start_at != first_hour or end_at - start_at != hour_length:
            dropped += 1
            continue
        valid_hours[start_at] = replace(row, starts_at=start_at, ends_at=end_at)
    for hour, pair in halves.items():
        combined = _combine_half_hours(hour, pair)
        if combined is None:
            dropped += len(pair)
        else:
            valid_hours[hour] = combined
    return valid_hours, overlapping, dropped


def _combine_half_hours(hour: datetime, rows: list[Measurement]) -> Measurement | None:
    if len(rows) != 2:
        return None
    first, second = rows
    end = hour + timedelta(hours=1)
    if (
        first.starts_at != hour
        or first.ends_at != second.starts_at
        or second.ends_at != end
        or first.quality != "valid"
        or second.quality != "valid"
    ):
        return None
    total = first.energy_mwh + second.energy_mwh
    if not isfinite(total):
        return None
    return Measurement(
        hour,
        end,
        total,
        "valid",
        first.source if first.source == second.source else "multiple_manual",
        None,
        max(first.recorded_at, second.recorded_at),
    )


def select_provider_measurements(
    configuration: PlantConfiguration,
    start: datetime,
    end: datetime,
    cutoff: datetime,
    *,
    production_snapshot_ids: list[int] | None = None,
    policy: str = MEASUREMENT_POLICY,
) -> tuple[list[Measurement], list[int]]:
    return _provider_selection(
        [configuration],
        start,
        end,
        cutoff,
        production_snapshot_ids=production_snapshot_ids,
        policy=policy,
    )[configuration.pk]


def _provider_selection(
    configurations: Sequence[PlantConfiguration],
    start: datetime,
    end: datetime,
    cutoff: datetime,
    *,
    production_snapshot_ids: list[int] | None = None,
    policy: str = MEASUREMENT_POLICY,
    settlement_of_current_period: bool = False,
) -> dict[int, tuple[list[Measurement], list[int]]]:
    kinds = _source_kinds(policy)
    snapshots = _latest_meter_snapshots(
        configurations,
        start,
        end,
        cutoff,
        production_snapshot_ids=production_snapshot_ids,
        policy=policy,
        settlement_of_current_period=settlement_of_current_period,
    )
    return {
        pk: _provider_rows(rows, _readings_by_kind(pk, rows, start, end, cutoff), kinds)
        for pk, rows in snapshots.items()
    }


def _latest_meter_snapshots(
    configurations: Sequence[PlantConfiguration],
    start: datetime,
    end: datetime,
    cutoff: datetime,
    *,
    production_snapshot_ids: list[int] | None = None,
    policy: str = MEASUREMENT_POLICY,
    settlement_of_current_period: bool = False,
) -> dict[int, list[EpiasSnapshot]]:
    kinds = _source_kinds(policy)
    if production_snapshot_ids is None:
        snapshots = _current_meter_snapshots(
            configurations,
            cutoff,
            policy,
            settlement_of_current_period=settlement_of_current_period,
        )
    else:
        snapshots = EpiasSnapshot.objects.filter(
            configuration__in=configurations,
            source_kind__in=kinds,
            available_at__lte=cutoff,
            collected_at__lte=cutoff,
            pk__in=production_snapshot_ids,
        )
    grouped: dict[int, list[EpiasSnapshot]] = {row.pk: [] for row in configurations}
    for snapshot in _effective_snapshots(snapshots, start, end):
        grouped[snapshot.configuration_id].append(snapshot)
    return grouped


def _effective_snapshots(
    snapshots: QuerySet[EpiasSnapshot], start: datetime, end: datetime
) -> QuerySet[EpiasSnapshot]:
    """Per configuration, market day and kind, the newest answer at or before the cutoff that
    carries a reading counts; an answer without one never hides an earlier answer."""
    return (
        snapshots.filter(
            carries_reading(),
            target_date__gte=start.astimezone(TIMEZONE).date(),
            target_date__lte=(end - timedelta(microseconds=1)).astimezone(TIMEZONE).date(),
        )
        .order_by(
            "configuration_id",
            "target_date",
            "source_kind",
            "-collected_at",
            "-available_at",
            "-pk",
        )
        .distinct("configuration_id", "target_date", "source_kind")
        .select_related("job")
        .defer("raw_payload")
    )


def _readings_by_kind(
    configuration_id: int,
    snapshots: list[EpiasSnapshot],
    start: datetime,
    end: datetime,
    cutoff: datetime,
) -> dict[str, dict[datetime, Measurement]]:
    readings: defaultdict[str, dict[datetime, Measurement]] = defaultdict(dict)
    for snapshot in snapshots:
        if (
            snapshot.job.source_kind != snapshot.source_kind
            or snapshot.job.configuration_id != configuration_id
            or snapshot.normalization_policy != "hour-start-istanbul-v1"
        ):
            continue
        hours = readings[snapshot.source_kind]
        for row in _provider_measurements(snapshot, start, end, cutoff):
            hours.setdefault(row.starts_at, row)
    return dict(readings)


def _provider_rows(
    snapshots: list[EpiasSnapshot],
    readings: dict[str, dict[datetime, Measurement]],
    kinds: list[str],
) -> tuple[list[Measurement], list[int]]:
    provider_rows: dict[datetime, Measurement] = {}
    for kind in kinds:
        for starts_at, row in readings.get(kind, {}).items():
            provider_rows.setdefault(starts_at, row)
    used = {row.snapshot.pk for row in provider_rows.values() if row.snapshot is not None}
    return sorted(provider_rows.values(), key=lambda r: r.starts_at), [
        snapshot.pk
        for snapshot in sorted(snapshots, key=lambda s: (s.target_date, s.pk))
        if snapshot.pk in used
    ]


def _provider_measurements(
    snapshot: EpiasSnapshot, start: datetime, end: datetime, cutoff: datetime
) -> list[Measurement]:
    rows = []
    for value in snapshot.readings:
        reading = decode_provider_reading(value)
        if reading is None:
            continue
        begin, finish = reading.start, reading.end
        local_begin = begin.astimezone(TIMEZONE) if begin.utcoffset() is not None else begin
        if (
            begin.utcoffset() is None
            or finish.utcoffset() is None
            or finish - begin != timedelta(hours=1)
            or local_begin.date() != snapshot.target_date
            or any((local_begin.minute, local_begin.second, local_begin.microsecond))
            or begin < start
            or finish > end
            or finish > cutoff
        ):
            continue
        rows.append(
            Measurement(
                begin,
                finish,
                reading.energy_mwh,
                "valid",
                snapshot.source_kind,
                None,
                snapshot.available_at,
                snapshot,
            )
        )
    return rows


@dataclass(frozen=True, slots=True)
class MeterHoursBySource:
    provisional: Mapping[datetime, float]
    settlement: Mapping[datetime, float]


def meter_hours_by_source(
    plant: Plant, start: datetime, end: datetime, known_by: datetime
) -> MeterHoursBySource:
    """Hourly MWh of each meter by UTC hour start, without entered values or outage marks;
    settlement only from the current meter period, as calibration reads it."""
    configurations = meter_configurations_at(plant, known_by)
    snapshots = _latest_meter_snapshots(
        configurations, start, end, known_by, settlement_of_current_period=True
    )
    provisional: dict[datetime, float] = {}
    settlement: dict[datetime, float] = {}
    for configuration in configurations:
        readings = _readings_by_kind(
            configuration.pk, snapshots[configuration.pk], start, end, known_by
        )
        provisional |= _energies(readings.get(EpiasSourceKind.REALTIME_GENERATION, {}))
        settlement |= _energies(readings.get(EpiasSourceKind.SETTLEMENT_INJECTION, {}))
    return MeterHoursBySource(provisional, settlement)


def _energies(rows: Mapping[datetime, Measurement]) -> dict[datetime, float]:
    return {starts_at.astimezone(UTC): row.energy_mwh for starts_at, row in rows.items()}


def selection_fingerprint(
    configuration: PlantConfiguration,
    rows: list[Measurement],
    cutoff: datetime,
    excluded_periods: ExcludedPeriods = (),
    *,
    policy: str = MEASUREMENT_POLICY,
) -> tuple[str, dict[str, object]]:
    zone = ZoneInfo(configuration.timezone)
    days = sorted({r.starts_at.astimezone(zone).date() for r in rows})
    references: dict[str, object] = {}
    reference_content: dict[str, Any] = {}
    for day in days:
        source = select_archived_actual_source(configuration.binding, day, cutoff)
        snapshot = source.snapshot if source is not None else None
        references[day.isoformat()] = source.pin if source is not None else None
        reference_content[day.isoformat()] = (
            {
                "intervals": snapshot.normalized_intervals,
                "endpoint": snapshot.job.endpoint,
                "historical_import": snapshot.job.reference_import_id is not None,
            }
            if snapshot
            else None
        )
        if (
            source is not None
            and snapshot is not None
            and snapshot.job.endpoint == CollectionEndpoint.ESTIMATED_ACTUALS
            and snapshot.job.reference_import_id is None
        ):
            start, end = local_day_bounds(day, configuration.timezone)
            composition = source.composition or compose_snapshots([snapshot], start, end)
            reference_content[day.isoformat()] = {
                "intervals": [
                    {
                        key: value
                        for key, value in row.items()
                        if key not in {"source_snapshot_id", "source_kind"}
                    }
                    for row in completed_actual_intervals(composition.intervals, cutoff)
                ],
                "endpoint": "estimated_actuals",
                "historical_import": False,
                "selection_policy": ACTUAL_COMPOSITION_POLICY,
            }
    values = [
        {
            "start": r.starts_at.isoformat(),
            "end": r.ends_at.isoformat(),
            "energy": r.energy_mwh,
            "quality": r.quality,
            "source": r.source,
            "manual_id": r.pk,
            "provider": r.snapshot.provider_plant if r.snapshot else None,
        }
        for r in rows
    ]
    payload = {
        "policy": policy,
        "reference_selection_policy": HISTORY_SELECTION_POLICY,
        "native_composition_policy": ACTUAL_COMPOSITION_POLICY,
        "configuration": configuration.pk,
        "rows": values,
        "reference": reference_content,
        "excluded_periods": [
            (start.isoformat(), end.isoformat()) for start, end in excluded_periods
        ],
    }
    digest = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    ).hexdigest()
    return digest, references


def production_identity_current(run: CalibrationRun) -> bool:
    return run.pk in current_production_identities((run,))


def current_production_identities(runs: Collection[CalibrationRun]) -> set[int]:
    """The runs whose production evidence still names the plant's EPİAŞ identity, read at once."""
    current = {run.pk for run in runs if not run.production_snapshot_ids}
    bound = [run for run in runs if run.production_snapshot_ids]
    connections = {
        row.plant_id: row
        for row in EpiasConnection.objects.filter(plant_id__in={run.plant_id for run in bound})
    }
    scoped = [(run, connections[run.plant_id]) for run in bound if run.plant_id in connections]
    if not scoped:
        return current
    starts = dict(
        EpiasConnectionRevision.objects.filter(
            reduce(
                or_,
                (
                    Q(connection_id=connection.pk, revision=connection.revision)
                    for _, connection in scoped
                ),
            )
        ).values_list("connection_id", "meter_period_start")
    )
    snapshots = {
        row.pk: row
        for row in EpiasSnapshot.objects.filter(
            reduce(or_, (_evidence_scope(run, connection) for run, connection in scoped))
        ).select_related("job")
    }
    current.update(
        run.pk
        for run, connection in scoped
        if _evidence_current(
            run,
            connection,
            snapshots,
            range(starts.get(connection.pk, connection.revision), connection.revision + 1),
        )
    )
    return current


def _evidence_scope(run: CalibrationRun, connection: EpiasConnection) -> Q:
    return Q(
        pk__in=run.production_snapshot_ids,
        configuration_id=run.configuration_id,
        connection=connection,
        source_kind__in=_source_kinds(run.measurement_selection_policy),
    )


def _collected_in_period(snapshot: EpiasSnapshot, connection_id: int, revisions: range) -> bool:
    """A settlement id may name another meter outside the period that collected under it."""
    return snapshot.source_kind != "settlement_injection" or (
        snapshot.job.connection_id == connection_id
        and snapshot.job.connection_revision in revisions
    )


def _evidence_current(
    run: CalibrationRun,
    connection: EpiasConnection,
    snapshots: dict[int, EpiasSnapshot],
    period: range,
) -> bool:
    kinds = _source_kinds(run.measurement_selection_policy)
    # The batched read holds every run's scope, so each run checks its rows against its own.
    evidence = {
        pk: snapshot
        for pk in run.production_snapshot_ids
        if (snapshot := snapshots.get(pk)) is not None
        and snapshot.configuration_id == run.configuration_id
        and snapshot.connection_id == connection.pk
        and snapshot.source_kind in kinds
    }
    return len(evidence) == len(run.production_snapshot_ids) and all(
        snapshot.provider_plant.get("id") is not None
        and snapshot.provider_plant.get("id")
        == (
            connection.settlement_plant_id
            if snapshot.source_kind == "settlement_injection"
            else connection.provider_plant_id
        )
        and snapshot.provider_plant.get("eic") == connection.eic
        and snapshot.job.source_kind == snapshot.source_kind
        and snapshot.job.configuration_id == run.configuration_id
        and snapshot.normalization_policy == "hour-start-istanbul-v1"
        and _collected_in_period(snapshot, connection.pk, period)
        for snapshot in evidence.values()
    )


def production_identity_at(run: CalibrationRun, as_of: datetime) -> bool:
    if not run.production_snapshot_ids:
        return True
    identity = (
        EpiasConnectionRevision.objects.filter(
            connection__plant_id=run.plant_id, connected_at__lte=as_of
        )
        .order_by("-connected_at", "-revision")
        .first()
    )
    if (
        identity is None
        # A job of a later activation proves a revision whose row is missing was in force.
        or EpiasCollectionJob.objects.filter(
            connection_id=identity.connection_id,
            connection_revision__gt=identity.revision,
            created_at__lte=as_of,
        ).exists()
    ):
        return False
    period = range(identity.meter_period_start, identity.revision + 1)
    snapshots = list(
        EpiasSnapshot.objects.filter(
            pk__in=run.production_snapshot_ids,
            configuration_id=run.configuration_id,
            configuration__plant_id=run.plant_id,
            connection__plant_id=run.plant_id,
            job__connection_id=F("connection_id"),
            job__configuration_id=run.configuration_id,
            job__plant_id=run.plant_id,
            job__created_at__lte=as_of,
            source_kind__in=_source_kinds(run.measurement_selection_policy),
            collected_at__lte=as_of,
            available_at__lte=as_of,
        ).select_related("job")
    )
    if len(snapshots) != len(run.production_snapshot_ids):
        return False
    settlement_providers = (
        list(
            EpiasCollectionJob.objects.filter(
                connection_id=identity.connection_id,
                plant_id=run.plant_id,
                connection_revision__gte=period.start,
                connection_revision__lte=identity.revision,
                source_kind="settlement_injection",
                created_at__lte=as_of,
            ).values_list("provider_plant", flat=True)
        )
        if any(snapshot.source_kind == "settlement_injection" for snapshot in snapshots)
        else []
    )
    return all(
        _historical_provider_matches(snapshot, identity, settlement_providers)
        and _collected_in_period(snapshot, identity.connection_id, period)
        for snapshot in snapshots
    )


def _historical_provider_matches(
    snapshot: EpiasSnapshot,
    identity: EpiasConnectionRevision,
    settlement_providers: list[dict[str, Any]],
) -> bool:
    provider = snapshot.provider_plant
    if (
        _provider_identifier(provider.get("id")) is None
        or provider.get("eic") != identity.eic
        or snapshot.job.source_kind != snapshot.source_kind
        or snapshot.normalization_policy != "hour-start-istanbul-v1"
    ):
        return False
    if snapshot.source_kind == "realtime_generation":
        return bool(provider.get("id") == identity.provider_plant_id)
    # Settlement IDs occupy a separate namespace and are absent from connection revisions.
    return bool(settlement_providers) and all(
        _provider_identifier(row.get("id")) == provider.get("id")
        and row.get("eic") == provider.get("eic")
        for row in settlement_providers
    )


def _provider_identifier(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None
