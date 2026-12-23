import hashlib
import json
from bisect import bisect_left, bisect_right
from collections import defaultdict
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from enum import StrEnum
from functools import reduce
from operator import or_
from typing import Any
from zoneinfo import ZoneInfo

from django.db.models import Exists, F, Func, JSONField, OuterRef, Q, QuerySet, Subquery, Value
from django.db.models.functions import Coalesce

from pyracast.db import JsonPathExists
from pyracast.epias import TIMEZONE
from pyracast.forecasts.actuals import ACTUAL_COMPOSITION_POLICY, select_archived_actual_source
from pyracast.forecasts.history import HISTORY_SELECTION_POLICY
from pyracast.forecasts.intraday import completed_actual_intervals
from pyracast.forecasts.models import CollectionEndpoint
from pyracast.incidents.evidence import IncidentEvidence, pinned_incidents, select_incidents
from pyracast.irradiance import local_day_bounds
from pyracast.metering.meter_periods import current_meter_period_start, meter_identity_at
from pyracast.metering.models import (
    EpiasCollectionJob,
    EpiasConnection,
    EpiasConnectionRevision,
    EpiasMeterEvidence,
    EpiasSnapshot,
    EpiasSourceKind,
    MeterWithdrawal,
    carries_reading,
)
from pyracast.plants.forecast_sources import compose_snapshots
from pyracast.plants.incident_policy import ExcludedPeriods, excludes_meter_hours
from pyracast.plants.intervals import SUPPORTED_INTERVAL_MINUTES, sum_tiled_energy, tile_exact
from pyracast.plants.measurement_policy import (
    LEGACY_MEASUREMENT_POLICY as LEGACY_MEASUREMENT_POLICY,
)
from pyracast.plants.measurement_policy import (
    MEASUREMENT_POLICIES as MEASUREMENT_POLICIES,
)
from pyracast.plants.measurement_policy import (
    MEASUREMENT_POLICY as MEASUREMENT_POLICY,
)
from pyracast.plants.measurement_policy import (
    prefers_complete_meter_snapshots,
    uses_scoped_manual_policy,
)
from pyracast.plants.meter_outages import NO_OUTAGES, MeterOutages, meter_outages
from pyracast.plants.models import (
    CalibrationRun,
    MeasurementBasis,
    Plant,
    PlantCapacity,
    PlantConfiguration,
    ProductionObservation,
)
from pyracast.plants.observations import (
    boundary_overlap_filter,
    manual_observation_scope,
    observation_heads,
    resolve_window_manual_observations,
    run_values,
    select_manual_observations,
)
from pyracast.provider_readings import decode_provider_hour


def _source_kinds(policy: str) -> list[str]:
    if policy in MEASUREMENT_POLICIES:
        return ["settlement_injection", "realtime_generation"]
    raise ValueError("Unknown measurement selection policy")


@dataclass
class MeterEvidence:
    unpublished_ids: set[int] = field(default_factory=set)
    snapshot_ids: set[int] = field(default_factory=set)
    withdrawal_ids: set[int] = field(default_factory=set)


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
    observation_ids: tuple[int, ...] = ()


@dataclass(frozen=True)
class MeasurementSelection:
    effective: list[Measurement]
    providers: list[Measurement]
    snapshot_ids: list[int]


@dataclass(frozen=True)
class ProductionMeasurements:
    heads: list[ProductionObservation]
    selection: MeasurementSelection
    eligible_manual: tuple[ProductionObservation, ...] = ()
    outages: MeterOutages = NO_OUTAGES
    other_basis_heads: tuple[ProductionObservation, ...] = ()


def unbound_observation_floors(
    plant_ids: Collection[int], cutoff: datetime, *, evidence_id_cutoff: int | None = None
) -> dict[int, datetime]:
    replacements = EpiasMeterEvidence.objects.filter(
        connection__plant_id__in=plant_ids,
        entry_kind="opening",
        connection_revision__code_run_start=F("connection_revision__revision"),
        effective_at__lte=cutoff,
        known_at__lte=cutoff,
    ).exclude(local_replacement_reason="")
    if evidence_id_cutoff is not None:
        replacements = replacements.filter(pk__lte=evidence_id_cutoff)
    return dict(
        replacements.order_by("connection__plant_id", "-effective_at", "-known_at", "-pk")
        .distinct("connection__plant_id")
        .values_list("connection__plant_id", "effective_at")
    )


def unbound_observation_floor(
    plant_id: int, cutoff: datetime, *, evidence_id_cutoff: int | None = None
) -> datetime | None:
    return unbound_observation_floors(
        (plant_id,), cutoff, evidence_id_cutoff=evidence_id_cutoff
    ).get(plant_id)


# A JSON key lookup compares JSON values, so a column on the right-hand side is converted too.
def _json(column: str) -> Func:
    return Func(F(column), function="to_jsonb", output_field=JSONField())


def _current_meter_identity() -> Q:
    return Q(
        Q(
            source_kind=EpiasSourceKind.REALTIME_GENERATION,
            provider_plant__id=_json("connection__provider_plant_id"),
            job__provider_plant__id=_json("connection__provider_plant_id"),
        )
        | Q(
            source_kind=EpiasSourceKind.SETTLEMENT_INJECTION,
            connection__settlement_plant_id__isnull=False,
            provider_plant__id=_json("connection__settlement_plant_id"),
            job__provider_plant__id=_json("connection__settlement_plant_id"),
        ),
        provider_plant__eic=_json("connection__eic"),
        job__provider_plant__eic=_json("connection__eic"),
    )


def published_meter_snapshots(cutoff: datetime) -> QuerySet[EpiasSnapshot]:
    return EpiasSnapshot.objects.filter(
        carries_reading(),
        available_at__lte=cutoff,
        collected_at__lte=cutoff,
        normalization_policy="hour-start-istanbul-v1",
        job__source_kind=F("source_kind"),
        job__configuration_id=F("configuration_id"),
        job__connection_id=F("connection_id"),
    )


def current_meter_publications(cutoff: datetime) -> QuerySet[EpiasSnapshot]:
    return published_meter_snapshots(cutoff).filter(
        _current_meter_identity(),
        connection__enabled=True,
        job__connection_revision__gte=Coalesce(
            current_meter_period_start(), F("connection__revision")
        ),
        job__connection_revision__lte=F("connection__revision"),
    )


def _current_meter_snapshots(
    configurations: Sequence[PlantConfiguration],
    cutoff: datetime,
    policy: str,
    evidence_id_cutoff: int | None = None,
    *,
    through_hold: bool = False,
) -> QuerySet[EpiasSnapshot]:
    net_export = [
        row for row in configurations if row.measurement_basis == MeasurementBasis.NET_EXPORT
    ]
    if not net_export:
        return EpiasSnapshot.objects.none()
    plant_id = net_export[0].plant_id
    identity = meter_identity_at(
        plant_id,
        effective_at=cutoff,
        known_at=cutoff,
        evidence_id_cutoff=evidence_id_cutoff,
        through_hold=through_hold,
    )
    if identity is None:
        return EpiasSnapshot.objects.none()
    valid = Q(source_kind="realtime_generation", provider_plant__id=identity.realtime_id)
    if identity.settlement_id is not None:
        valid |= Q(source_kind="settlement_injection", provider_plant__id=identity.settlement_id)
    elif identity.legacy_unknown:
        valid |= Q(
            JsonPathExists(
                "provider_plant",
                Value('strict $.id ? (@.type() == "number" && @ >= 1 && @.floor() == @)'),
            ),
            source_kind="settlement_injection",
        )
    return published_meter_snapshots(cutoff).filter(
        valid,
        configuration__in=net_export,
        configuration__plant_id=plant_id,
        source_kind__in=_source_kinds(policy),
        connection_id=identity.connection_id,
        job__plant_id=plant_id,
        job__connection_revision__range=(identity.period_start, identity.revision),
        provider_plant__eic=identity.eic,
        job__provider_plant__eic=identity.eic,
        job__provider_plant__id=F("provider_plant__id"),
    )


def meter_days(
    configurations: Sequence[PlantConfiguration], since: date, cutoff: datetime
) -> set[tuple[str, date]]:
    """The market days, by kind of reading, that these configurations hold of the current meter."""
    return set(
        _current_meter_snapshots(configurations, cutoff, MEASUREMENT_POLICY)
        .filter(target_date__gte=since)
        .values_list("source_kind", "target_date")
        .distinct()
    )


def _code_run_starts(plant_id: int, runs: Collection[int]) -> dict[int, datetime]:
    positive = {run for run in runs if run > 0}
    if not positive:
        return {}
    return dict(
        EpiasConnectionRevision.objects.filter(
            connection__plant_id=plant_id,
            code_run_start__in=positive,
        )
        .order_by("code_run_start", "revision")
        .distinct("code_run_start")
        .values_list("code_run_start", "connected_at")
    )


def _resolved_run(code_run: int, starts: Mapping[int, datetime], cutoff: datetime) -> int:
    if code_run == 0:
        return 0
    started = starts.get(code_run)
    return 0 if started is not None and started > cutoff else code_run


def _code_run_at(configuration: PlantConfiguration, cutoff: datetime) -> int:
    starts = _code_run_starts(configuration.plant_id, (configuration.code_run,))
    return _resolved_run(configuration.code_run, starts, cutoff)


def _legacy_manual_scope(
    configurations: Sequence[PlantConfiguration], run: int, measurement_basis: str
) -> Q:
    own = Q(configuration_id__in=[row.pk for row in configurations], code_run=run)
    if run == 0:
        return own
    return own | Q(
        plant_id=configurations[0].plant_id,
        code_run=0,
        configuration__measurement_basis=measurement_basis,
    )


def _legacy_select_manual(
    configurations: Sequence[PlantConfiguration],
    run: int,
    measurement_basis: str,
    cutoff: datetime,
    *,
    start: datetime,
    end: datetime,
    observation_id_cutoff: int | None = None,
) -> list[ProductionObservation]:
    heads_query = observation_heads(cutoff=cutoff, observation_id_cutoff=observation_id_cutoff)
    eligible = list(
        heads_query.filter(
            _legacy_manual_scope(configurations, run, measurement_basis),
            is_reverted=False,
            starts_at__lt=end,
            ends_at__gt=start,
            ends_at__lte=cutoff,
        ).order_by("starts_at", "id")
    )
    if run > 0:
        bounds = boundary_overlap_filter([row for row in eligible if row.code_run == 0], start, end)
        if bounds is not None:
            eligible.extend(
                heads_query.filter(
                    bounds,
                    configuration_id__in=[row.pk for row in configurations],
                    code_run=run,
                    is_reverted=False,
                    ends_at__lte=cutoff,
                )
            )
    return [row for row in run_values(eligible, run) if row.starts_at < end and row.ends_at > start]


def latest_measurement_day(
    configuration: PlantConfiguration,
    completed_before: datetime,
    cutoff: datetime,
    observation_id_cutoff: int,
    *,
    policy: str = MEASUREMENT_POLICY,
) -> date | None:
    _source_kinds(policy)
    zone = ZoneInfo(configuration.timezone)
    run = _code_run_at(configuration, cutoff)
    heads = observation_heads(cutoff=cutoff, observation_id_cutoff=observation_id_cutoff)
    if uses_scoped_manual_policy(policy):
        scope = manual_observation_scope(
            configuration.plant_id,
            configuration.measurement_basis,
            run,
            unbound_floor=unbound_observation_floor(configuration.plant_id, cutoff),
        )
        active_run_scope = Q(
            plant_id=configuration.plant_id,
            measurement_basis=configuration.measurement_basis,
        )
    else:
        scope = _legacy_manual_scope((configuration,), run, configuration.measurement_basis)
        active_run_scope = Q(configuration=configuration)
    manual_heads = heads.filter(scope, ends_at__lte=completed_before, is_reverted=False)
    if run > 0:
        run_heads = heads.filter(
            active_run_scope,
            code_run=run,
            is_reverted=False,
            ends_at__lte=cutoff,
            starts_at__lt=OuterRef("ends_at"),
            ends_at__gt=OuterRef("starts_at"),
        )
        manual_heads = manual_heads.exclude(Q(code_run=0) & Exists(run_heads))
    last_manual = manual_heads.order_by("-ends_at").values_list("ends_at", flat=True).first()
    manual_day = (
        (last_manual - timedelta(microseconds=1)).astimezone(zone).date()
        if last_manual is not None
        else None
    )
    if (
        uses_scoped_manual_policy(policy)
        and configuration.measurement_basis != MeasurementBasis.NET_EXPORT
    ):
        return manual_day
    days = (
        _current_meter_snapshots([configuration], cutoff, policy)
        .filter(
            target_date__lte=(completed_before - timedelta(microseconds=1))
            .astimezone(TIMEZONE)
            .date()
        )
        .order_by("-target_date", "-collected_at", "-available_at", "-pk")
        .distinct("target_date")
        .values_list("target_date", flat=True)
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
                )
                if rows:
                    return day
                seen.add(day)
            day -= timedelta(days=1)
    return manual_day


# Bound empty-day cadence lookup to the newest snapshot days so a plant whose recent snapshots
# yield no effective rows (for example, withdrawn publications or readings outside the delivery
# window) never walks its full snapshot history during one production read.
CADENCE_PROVIDER_DAY_LOOKBACK = 7


def latest_stored_interval_minutes(configuration: PlantConfiguration | None, now: datetime) -> int:
    if configuration is None:
        return 60
    run = configuration.code_run
    floor = unbound_observation_floor(configuration.plant_id, now) if run else None
    heads = observation_heads(cutoff=now)
    scope = manual_observation_scope(
        configuration.plant_id,
        configuration.measurement_basis,
        run,
        unbound_floor=floor,
    )
    manual_heads = heads.filter(scope, ends_at__lte=now, is_reverted=False)
    if run > 0:
        run_heads = heads.filter(
            plant_id=configuration.plant_id,
            measurement_basis=configuration.measurement_basis,
            code_run=run,
            is_reverted=False,
            ends_at__lte=now,
            starts_at__lt=OuterRef("ends_at"),
            ends_at__gt=OuterRef("starts_at"),
        )
        manual_heads = manual_heads.exclude(Q(code_run=0) & Exists(run_heads))
    latest_manual = (
        manual_heads.order_by("-ends_at", "-pk").values_list("starts_at", "ends_at").first()
    )
    latest_effective: tuple[datetime, datetime] | None = None
    if configuration.measurement_basis == MeasurementBasis.NET_EXPORT:
        snapshots = _current_meter_snapshots([configuration], now, MEASUREMENT_POLICY).filter(
            target_date__lte=(now - timedelta(microseconds=1)).astimezone(TIMEZONE).date()
        )
        if latest_manual is not None:
            snapshots = snapshots.filter(
                target_date__gte=latest_manual[1].astimezone(TIMEZONE).date()
            )
        days = list(
            snapshots.order_by("-target_date")
            .distinct("target_date")
            .values_list("target_date", flat=True)[:CADENCE_PROVIDER_DAY_LOOKBACK]
        )
        for provider_day in days:
            p_start, p_end = local_day_bounds(provider_day, str(TIMEZONE))
            rows, _ = select_measurements(configuration, p_start, p_end, now)
            if rows:
                candidate = max(rows, key=lambda row: row.ends_at)
                if latest_manual is None or candidate.ends_at > latest_manual[1]:
                    latest_effective = (candidate.starts_at, candidate.ends_at)
                break
    chosen = latest_effective or latest_manual
    if chosen is None:
        return 60
    minutes = int((chosen[1] - chosen[0]).total_seconds() // 60)
    return minutes if minutes in SUPPORTED_INTERVAL_MINUTES else 60


def select_measurements(
    configuration: PlantConfiguration,
    start: datetime,
    end: datetime,
    cutoff: datetime,
    *,
    observation_id_cutoff: int | None = None,
    code_run: int | None = None,
    configuration_only: bool = False,
    production_snapshot_ids: list[int] | None = None,
    incident_revision_ids: list[int] | None = None,
    evidence: MeterEvidence | None = None,
    policy: str = MEASUREMENT_POLICY,
    marks_outage: Callable[[IncidentEvidence], bool] | None = None,
) -> tuple[list[Measurement], list[int]]:
    selection = _select_sources(
        [configuration],
        start,
        end,
        cutoff,
        observation_id_cutoff=observation_id_cutoff,
        code_run=code_run,
        configuration_only=configuration_only,
        production_snapshot_ids=production_snapshot_ids,
        incident_revision_ids=incident_revision_ids,
        evidence=evidence,
        policy=policy,
        marks_outage=marks_outage,
    )[configuration.pk]
    return selection.effective, selection.snapshot_ids


def effective_meter_evidence(
    configuration: PlantConfiguration,
    start: datetime,
    end: datetime,
    cutoff: datetime,
    *,
    policy: str = MEASUREMENT_POLICY,
) -> tuple[tuple[int, ...], tuple[int, ...]]:
    """Effective meter snapshot and withdrawal IDs for `configuration` in `[start, end)`."""
    if configuration.measurement_basis != MeasurementBasis.NET_EXPORT:
        return (), ()
    evidence = MeterEvidence()
    snapshots = _latest_meter_snapshots(
        [configuration], start, end, cutoff, evidence=evidence, policy=policy
    )[configuration.pk]
    return (
        tuple(sorted({snapshot.pk for snapshot in snapshots} | evidence.snapshot_ids)),
        tuple(sorted(evidence.withdrawal_ids)),
    )


def select_production_measurements(
    plant: Plant,
    configuration: PlantConfiguration | None,
    start: datetime,
    end: datetime,
    cutoff: datetime,
    *,
    marks_outage: Callable[[IncidentEvidence], bool] | None = None,
) -> ProductionMeasurements:
    if configuration is None:
        all_heads = list(
            observation_heads(cutoff=cutoff)
            .filter(plant=plant, starts_at__lt=end, ends_at__gt=start)
            .order_by("starts_at", "id")
        )
        return ProductionMeasurements(all_heads, MeasurementSelection([], [], []))
    run = configuration.code_run
    basis = configuration.measurement_basis
    floor = unbound_observation_floor(plant.pk, cutoff) if run else None
    scoped_heads = list(
        observation_heads(cutoff=cutoff)
        .filter(
            manual_observation_scope(plant.pk, MeasurementBasis.values, run, unbound_floor=floor),
            starts_at__lt=end,
            ends_at__gt=start,
        )
        .order_by("starts_at", "id")
    )
    active_heads: list[ProductionObservation] = []
    live_by_basis: defaultdict[str, list[ProductionObservation]] = defaultdict(list)
    for row in scoped_heads:
        if row.code_run == run and row.measurement_basis == basis:
            active_heads.append(row)
        if not row.is_reverted and row.ends_at <= cutoff:
            live_by_basis[row.measurement_basis].append(row)
    eligible_manual, manual = resolve_window_manual_observations(
        live_by_basis.get(basis, ()),
        plant.pk,
        basis,
        run,
        cutoff,
        start=start,
        end=end,
        unbound_floor=floor,
    )
    other_basis_rows: list[ProductionObservation] = []
    for other_basis in sorted(candidate for candidate in live_by_basis if candidate != basis):
        _, chosen = resolve_window_manual_observations(
            live_by_basis[other_basis],
            plant.pk,
            other_basis,
            run,
            cutoff,
            start=start,
            end=end,
            unbound_floor=floor,
        )
        other_basis_rows.extend(chosen)
    other_basis_rows.sort(key=lambda row: (row.starts_at, row.measurement_basis, row.pk or 0))
    providers = _provider_selection([configuration], start, end, cutoff)[configuration.pk]
    # Only readings and their revert previews need outage labels.
    outages = meter_outages(
        configuration.plant_id,
        select_incidents(configuration.plant_id, start, end, cutoff)
        if eligible_manual or providers[0]
        else (),
        cutoff,
        configuration.timezone,
    )
    marked = (
        outages
        if marks_outage is None
        else replace(outages, incidents=tuple(filter(marks_outage, outages.incidents)))
    )
    return ProductionMeasurements(
        active_heads,
        _combine(start, end, manual, providers, marked),
        tuple(eligible_manual),
        outages,
        tuple(other_basis_rows),
    )


def _select_sources(
    configurations: Sequence[PlantConfiguration],
    start: datetime,
    end: datetime,
    cutoff: datetime,
    *,
    observation_id_cutoff: int | None = None,
    code_run: int | None = None,
    configuration_only: bool = False,
    production_snapshot_ids: list[int] | None = None,
    incident_revision_ids: list[int] | None = None,
    meter_withdrawal_ids: list[int] | None = None,
    evidence: MeterEvidence | None = None,
    policy: str = MEASUREMENT_POLICY,
    marks_outage: Callable[[IncidentEvidence], bool] | None = None,
) -> dict[int, MeasurementSelection]:
    _source_kinds(policy)
    plant_id = configurations[0].plant_id
    manual: dict[int, list[ProductionObservation]] = {row.pk: [] for row in configurations}
    fallback_manual: list[ProductionObservation] = []
    heads_query = observation_heads(cutoff=cutoff, observation_id_cutoff=observation_id_cutoff)
    if configuration_only:
        for observation in heads_query.filter(
            configuration_id__in=manual,
            is_reverted=False,
            starts_at__lt=end,
            ends_at__gt=start,
            ends_at__lte=cutoff,
        ).order_by("starts_at", "id"):
            manual[observation.configuration_id].append(observation)
    elif uses_scoped_manual_policy(policy):
        active_run = code_run if code_run is not None else _code_run_at(configurations[-1], cutoff)
        active_basis = configurations[-1].measurement_basis
        selected_manual = select_manual_observations(
            plant_id,
            active_basis,
            active_run,
            cutoff,
            unbound_floor=unbound_observation_floor(plant_id, cutoff) if active_run else None,
            start=start,
            end=end,
            observation_id_cutoff=observation_id_cutoff,
        )
        for row in configurations:
            manual[row.pk] = selected_manual
    else:
        if code_run is not None:
            active_run = code_run
            active_configs = list(configurations)
        else:
            starts = _code_run_starts(plant_id, {row.code_run for row in configurations})
            active_run = _resolved_run(configurations[-1].code_run, starts, cutoff)
            active_configs = [
                row
                for row in configurations
                if _resolved_run(row.code_run, starts, cutoff) == active_run
            ]
        active_basis = configurations[-1].measurement_basis
        # Active-run entries stay scoped to their own configuration for pairing and provider
        # masking; eligible pre-meter fallbacks keep their original configuration for pairing
        # when present, and also mask overlapping provider readings across configurations.
        for observation in _legacy_select_manual(
            active_configs,
            active_run,
            active_basis,
            cutoff,
            start=start,
            end=end,
            observation_id_cutoff=observation_id_cutoff,
        ):
            if observation.code_run == active_run:
                manual[observation.configuration_id].append(observation)
            else:
                target = (
                    observation.configuration_id
                    if observation.configuration_id in manual
                    else active_configs[0].pk
                )
                manual[target].append(observation)
                fallback_manual.append(observation)
    if (
        not configuration_only
        and uses_scoped_manual_policy(policy)
        and configurations[-1].measurement_basis != MeasurementBasis.NET_EXPORT
    ):
        providers: dict[int, tuple[list[Measurement], list[int]]] = {
            row.pk: ([], []) for row in configurations
        }
    else:
        providers = _provider_selection(
            configurations,
            start,
            end,
            cutoff,
            production_snapshot_ids=production_snapshot_ids,
            meter_withdrawal_ids=meter_withdrawal_ids,
            evidence=evidence,
            policy=policy,
        )
    incidents = (
        select_incidents(plant_id, start, end, cutoff)
        if incident_revision_ids is None
        else pinned_incidents(plant_id, incident_revision_ids)
    )
    if marks_outage is not None:
        incidents = tuple(row for row in incidents if marks_outage(row))
    outages = meter_outages(plant_id, incidents, cutoff, configurations[-1].timezone)
    return {
        row.pk: _combine(
            start,
            end,
            manual[row.pk],
            providers[row.pk],
            outages,
            extra_mask=fallback_manual,
        )
        for row in configurations
    }


def _mark_outages(rows: list[Measurement], outages: MeterOutages) -> list[Measurement]:
    incidents = outages.answered_by(
        (row.starts_at, row.ends_at, row.energy_mwh) for row in rows if row.quality != "invalid"
    )
    return [
        replace(row, quality="outage")
        if row.quality == "valid"
        and any(incident.overlaps(row.starts_at, row.ends_at) for incident in incidents)
        else row
        for row in rows
    ]


def _revert_interval(row: Measurement) -> dict[str, Any]:
    return {
        "starts_at": row.starts_at,
        "ends_at": row.ends_at,
        "energy_mwh": 0.0 if row.energy_mwh == 0 else row.energy_mwh,
        "quality": row.quality,
        "source_kind": "earlier_entered" if row.snapshot is None else "meter",
        "provisional": row.snapshot is not None
        and row.snapshot.source_kind == "realtime_generation",
    }


def revert_outcome_token(intervals: Sequence[Mapping[str, Any]]) -> str:
    canonical = [
        {
            "starts_at": row["starts_at"].astimezone(UTC).isoformat(),
            "ends_at": row["ends_at"].astimezone(UTC).isoformat(),
            "energy_mwh": 0.0 if row["energy_mwh"] == 0 else row["energy_mwh"],
            "quality": row["quality"],
            "source_kind": row["source_kind"],
            "provisional": row["provisional"],
        }
        for row in intervals
    ]
    encoded = json.dumps(canonical, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return "v1:" + hashlib.sha256(encoded.encode()).hexdigest()


def revert_outcome(rows: Sequence[Measurement]) -> dict[str, Any]:
    """Customer-safe post-undo outcome with actual restored bounds and a server-derived source."""
    intervals = [_revert_interval(row) for row in rows]
    return {"intervals": intervals, "token": revert_outcome_token(intervals)}


class RevertPreviewIndex:
    """Indexed post-undo effective rows for individual reverts within one production selection."""

    def __init__(
        self,
        code_run: int,
        eligible_manual: Sequence[ProductionObservation],
        providers: Sequence[Measurement],
        outages: MeterOutages,
    ) -> None:
        self._live = sorted(
            (row for row in eligible_manual if row.code_run == code_run and not row.is_reverted),
            key=lambda row: (row.starts_at, row.pk or 0),
        )
        self._live_starts = [row.starts_at for row in self._live]
        self._live_ends = [row.ends_at for row in self._live]
        self._run0 = (
            sorted(
                (row for row in eligible_manual if row.code_run == 0 and not row.is_reverted),
                key=lambda row: (row.starts_at, row.pk or 0),
            )
            if code_run > 0
            else []
        )
        self._run0_starts = [row.starts_at for row in self._run0]
        self._run0_ends = [row.ends_at for row in self._run0]
        self._providers = sorted(providers, key=lambda row: (row.starts_at, row.pk or 0))
        self._provider_starts = [row.starts_at for row in self._providers]
        self._provider_ends = [row.ends_at for row in self._providers]
        self._outages = outages

    def _live_overlapping(self, start: datetime, end: datetime) -> list[ProductionObservation]:
        return self._live[
            bisect_right(self._live_ends, start) : bisect_left(self._live_starts, end)
        ]

    def _run0_overlapping(self, start: datetime, end: datetime) -> list[ProductionObservation]:
        return self._run0[
            bisect_right(self._run0_ends, start) : bisect_left(self._run0_starts, end)
        ]

    def _providers_overlapping(self, start: datetime, end: datetime) -> list[Measurement]:
        return self._providers[
            bisect_right(self._provider_ends, start) : bisect_left(self._provider_starts, end)
        ]

    def _run0_effective_without(self, row: ProductionObservation, reverted_id: int) -> bool:
        return all(
            other.pk == reverted_id for other in self._live_overlapping(row.starts_at, row.ends_at)
        )

    def overlapping_after_revert(
        self, reverted_id: int, start: datetime, end: datetime
    ) -> list[Measurement]:
        first, last = self._outages.judged_span(start, end)
        rows = [
            Measurement(
                r.starts_at,
                r.ends_at,
                float(r.energy_mwh),
                r.quality,
                r.source,
                r.pk,
                r.created_at,
            )
            for r in (
                *(r for r in self._live_overlapping(first, last) if r.pk != reverted_id),
                *(
                    r
                    for r in self._run0_overlapping(first, last)
                    if self._run0_effective_without(r, reverted_id)
                ),
            )
        ]
        for provider in self._providers_overlapping(first, last):
            if any(
                other.pk != reverted_id
                for other in self._live_overlapping(provider.starts_at, provider.ends_at)
            ):
                continue
            if not any(
                self._run0_effective_without(other, reverted_id)
                for other in self._run0_overlapping(provider.starts_at, provider.ends_at)
            ):
                rows.append(provider)
        rows.sort(key=lambda r: (r.starts_at, r.pk or 0))
        return [
            row
            for row in _mark_outages(rows, self._outages)
            if row.starts_at < end and row.ends_at > start
        ]


def combine_with_incidents(
    configuration: PlantConfiguration,
    start: datetime,
    end: datetime,
    cutoff: datetime,
    manual: list[ProductionObservation],
    providers: list[Measurement],
) -> list[Measurement]:
    window_start = min(
        [start, *(row.starts_at for row in manual), *(row.starts_at for row in providers)]
    )
    window_end = max([end, *(row.ends_at for row in manual), *(row.ends_at for row in providers)])
    incidents = select_incidents(configuration.plant_id, window_start, window_end, cutoff)
    outages = meter_outages(configuration.plant_id, incidents, cutoff, configuration.timezone)
    return _combine(window_start, window_end, manual, (providers, []), outages).effective


def _combine(
    start: datetime,
    end: datetime,
    overlapping_manual: list[ProductionObservation],
    providers: tuple[list[Measurement], list[int]],
    outages: MeterOutages,
    *,
    extra_mask: Sequence[ProductionObservation] = (),
) -> MeasurementSelection:
    provider_rows, selected_ids = providers
    rows = [
        Measurement(
            r.starts_at, r.ends_at, float(r.energy_mwh), r.quality, r.source, r.pk, r.created_at
        )
        for r in overlapping_manual
        if r.starts_at >= start and r.ends_at <= end
    ]
    mask = (*overlapping_manual, *extra_mask) if extra_mask else overlapping_manual
    rows.extend(
        row
        for row in provider_rows
        if not any(
            manual.starts_at < row.ends_at and manual.ends_at > row.starts_at for manual in mask
        )
    )
    rows = _mark_outages(rows, outages)
    used = {row.snapshot.pk for row in rows if row.snapshot is not None}
    return MeasurementSelection(
        sorted(rows, key=lambda r: (r.starts_at, r.pk or 0)),
        provider_rows,
        [pk for pk in selected_ids if pk in used],
    )


class MeterHourPolicy(StrEnum):
    WHOLE_HOURS = "whole_utc_hours_v1"
    COMPLETE_HOURS = "complete_utc_hours_v3"
    COMPLETE_PAIRS = "whole_utc_hours_and_complete_pairs_v2"


def _opened_code_run(
    plant: Plant, cutoff: datetime, *, evidence_id_cutoff: int | None = None
) -> Subquery:
    # A code change saves its configuration before recording the opening.
    openings = EpiasMeterEvidence.objects.filter(
        connection__plant=plant,
        entry_kind="opening",
        known_at__lte=cutoff,
        effective_at__lte=cutoff,
    ).order_by("-connection_revision__revision")
    if evidence_id_cutoff is not None:
        openings = openings.filter(pk__lte=evidence_id_cutoff)
    return Subquery(openings.values("connection_revision__code_run_start")[:1])


def meter_configuration_snapshot(
    plant: Plant, cutoff: datetime
) -> tuple[Sequence[PlantConfiguration], int | None]:
    # Read the configurations and their evidence watermark in one database snapshot.
    latest = EpiasMeterEvidence.objects.filter(
        connection__plant=plant, known_at__lte=cutoff
    ).order_by("-pk")
    configurations = list(
        PlantConfiguration.objects.filter(plant=plant, created_at__lte=cutoff)
        .annotate(evidence_id=Subquery(latest.values("pk")[:1]))
        .filter(Q(evidence_id__isnull=True) | Q(code_run__lte=_opened_code_run(plant, cutoff)))
        .order_by("revision")
    )
    return configurations, configurations[-1].evidence_id if configurations else None


def meter_configurations_at(
    plant: Plant,
    cutoff: datetime,
    *,
    evidence_id_cutoff: int | None = None,
) -> list[PlantConfiguration]:
    configurations = PlantConfiguration.objects.filter(plant=plant, created_at__lte=cutoff)
    if evidence_id_cutoff is not None:
        configurations = configurations.filter(
            code_run__lte=_opened_code_run(plant, cutoff, evidence_id_cutoff=evidence_id_cutoff)
        )
    return list(configurations.order_by("revision"))


def select_plant_meter(
    plant: Plant,
    start: datetime,
    end: datetime,
    cutoff: datetime,
    *,
    measurement_basis: str | None = None,
    evidence_id_cutoff: int | None = None,
    snapshot_ids: list[int] | None = None,
    incident_revision_ids: list[int] | None = None,
    meter_policy: MeterHourPolicy = MeterHourPolicy.COMPLETE_HOURS,
    meter_withdrawal_ids: list[int] | None = None,
    evidence: MeterEvidence | None = None,
    policy: str = MEASUREMENT_POLICY,
) -> tuple[list[Measurement], int]:
    return select_configuration_meter(
        meter_configurations_at(plant, cutoff, evidence_id_cutoff=evidence_id_cutoff),
        start,
        end,
        cutoff,
        measurement_basis=measurement_basis,
        snapshot_ids=snapshot_ids,
        evidence_id_cutoff=evidence_id_cutoff,
        incident_revision_ids=incident_revision_ids,
        meter_policy=meter_policy,
        meter_withdrawal_ids=meter_withdrawal_ids,
        evidence=evidence,
        policy=policy,
    )


def select_configuration_meter(
    configurations: Sequence[PlantConfiguration],
    start: datetime,
    end: datetime,
    cutoff: datetime,
    *,
    measurement_basis: str | None = None,
    evidence_id_cutoff: int | None = None,
    snapshot_ids: list[int] | None = None,
    incident_revision_ids: list[int] | None = None,
    meter_policy: MeterHourPolicy = MeterHourPolicy.COMPLETE_HOURS,
    meter_withdrawal_ids: list[int] | None = None,
    evidence: MeterEvidence | None = None,
    capacity: PlantCapacity | None = None,
    policy: str = MEASUREMENT_POLICY,
) -> tuple[list[Measurement], int]:
    _source_kinds(policy)
    if not configurations or cutoff <= start:
        return [], 0
    if policy == LEGACY_MEASUREMENT_POLICY:
        selected = _select_sources(
            configurations,
            start,
            end,
            cutoff,
            production_snapshot_ids=snapshot_ids,
            incident_revision_ids=incident_revision_ids,
            meter_withdrawal_ids=meter_withdrawal_ids,
            evidence=evidence,
            policy=policy,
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
    plant_id = configurations[0].plant_id
    active_basis = measurement_basis or configurations[-1].measurement_basis
    starts = _code_run_starts(plant_id, {row.code_run for row in configurations})
    active_run = _resolved_run(configurations[-1].code_run, starts, cutoff)
    manual = select_manual_observations(
        plant_id,
        active_basis,
        active_run,
        cutoff,
        unbound_floor=unbound_observation_floor(
            plant_id, cutoff, evidence_id_cutoff=evidence_id_cutoff
        )
        if active_run
        else None,
        start=start,
        end=end,
    )
    provider_rows: list[Measurement] = []
    if active_basis == MeasurementBasis.NET_EXPORT and snapshot_ids != []:
        provider_rows = select_configuration_provider_hours(
            configurations,
            start,
            end,
            cutoff,
            evidence_id_cutoff=evidence_id_cutoff,
            production_snapshot_ids=snapshot_ids,
            meter_withdrawal_ids=meter_withdrawal_ids,
            evidence=evidence,
            policy=policy,
        )
    incidents = (
        select_incidents(plant_id, start, end, cutoff)
        if incident_revision_ids is None
        else pinned_incidents(plant_id, incident_revision_ids)
    )
    outages = meter_outages(
        plant_id,
        tuple(row for row in incidents if excludes_meter_hours(row)),
        cutoff,
        configurations[-1].timezone,
        capacity=capacity,
    )
    combined = _combine(start, end, manual, (provider_rows, []), outages)
    valid, _, dropped = _configuration_hours(combined.effective, meter_policy)
    return [valid[start_at] for start_at in sorted(valid)], dropped


def _configuration_hours(
    rows: Sequence[Measurement],
    meter_policy: MeterHourPolicy,
) -> tuple[dict[datetime, Measurement], set[datetime], int]:
    hour_length = timedelta(hours=1)
    half_hour = timedelta(minutes=30)
    valid_hours: dict[datetime, Measurement] = {}
    parts: defaultdict[datetime, list[Measurement]] = defaultdict(list)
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
        if (meter_policy == MeterHourPolicy.COMPLETE_PAIRS and end_at - start_at == half_hour) or (
            meter_policy == MeterHourPolicy.COMPLETE_HOURS and end_at - start_at < hour_length
        ):
            parts[first_hour].append(replace(row, starts_at=start_at, ends_at=end_at))
            continue
        if row.quality != "valid":
            continue
        if start_at != first_hour or end_at - start_at != hour_length:
            dropped += 1
            continue
        valid_hours[start_at] = replace(row, starts_at=start_at, ends_at=end_at)
    for hour, group in parts.items():
        combined = _combine_intervals(hour, group)
        if combined is None:
            dropped += len(group)
        else:
            valid_hours[hour] = combined
    return valid_hours, overlapping, dropped


def _combine_intervals(hour: datetime, rows: list[Measurement]) -> Measurement | None:
    end = hour + timedelta(hours=1)
    if tile_exact(rows, hour, end) is None or any(row.quality != "valid" for row in rows):
        return None
    total = sum_tiled_energy(row.energy_mwh for row in rows)
    sources = {row.source for row in rows}
    return Measurement(
        hour,
        end,
        total,
        "valid",
        rows[0].source if len(sources) == 1 else "multiple_manual",
        None,
        max(row.recorded_at for row in rows),
        observation_ids=tuple(row.pk for row in rows if row.pk is not None),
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
    evidence_id_cutoff: int | None = None,
    production_snapshot_ids: list[int] | None = None,
    meter_withdrawal_ids: list[int] | None = None,
    evidence: MeterEvidence | None = None,
    policy: str = MEASUREMENT_POLICY,
    through_hold: bool = False,
) -> dict[int, tuple[list[Measurement], list[int]]]:
    kinds = _source_kinds(policy)
    snapshots = _latest_meter_snapshots(
        configurations,
        start,
        end,
        cutoff,
        production_snapshot_ids=production_snapshot_ids,
        evidence_id_cutoff=evidence_id_cutoff,
        meter_withdrawal_ids=meter_withdrawal_ids,
        evidence=evidence,
        policy=policy,
        through_hold=through_hold,
    )
    return {
        pk: _provider_rows(rows, _readings_by_kind(rows, start, end, cutoff), kinds)
        for pk, rows in snapshots.items()
    }


def _latest_meter_snapshots(
    configurations: Sequence[PlantConfiguration],
    start: datetime,
    end: datetime,
    cutoff: datetime,
    *,
    evidence_id_cutoff: int | None = None,
    production_snapshot_ids: list[int] | None = None,
    meter_withdrawal_ids: list[int] | None = None,
    evidence: MeterEvidence | None = None,
    policy: str = MEASUREMENT_POLICY,
    through_hold: bool = False,
) -> dict[int, list[EpiasSnapshot]]:
    kinds = _source_kinds(policy)
    grouped: dict[int, list[EpiasSnapshot]] = {row.pk: [] for row in configurations}
    if production_snapshot_ids is None:
        snapshots = _current_meter_snapshots(
            configurations, cutoff, policy, evidence_id_cutoff, through_hold=through_hold
        )
    else:
        eligible = (
            [row for row in configurations if row.measurement_basis == MeasurementBasis.NET_EXPORT]
            if uses_scoped_manual_policy(policy)
            else configurations
        )
        if not eligible:
            return grouped
        snapshots = published_meter_snapshots(cutoff).filter(
            configuration__in=eligible,
            source_kind__in=kinds,
            pk__in=production_snapshot_ids,
        )
    for snapshot in _effective_snapshots(
        snapshots, start, end, policy, cutoff, meter_withdrawal_ids, evidence
    ):
        grouped[snapshot.configuration_id].append(snapshot)
    return grouped


SNAPSHOT_PARTITION = ("configuration_id", "target_date", "source_kind")


def rank_meter_snapshots(
    snapshots: QuerySet[EpiasSnapshot],
    first_day: date,
    last_day: date,
    *,
    prefer_complete: bool = True,
) -> QuerySet[EpiasSnapshot]:
    priority = ("-complete",) if prefer_complete else ()
    return (
        snapshots.filter(target_date__gte=first_day, target_date__lte=last_day)
        .order_by(*SNAPSHOT_PARTITION, *priority, "-collected_at", "-available_at", "-pk")
        .select_related("job", "meter_publication")
        .defer("raw_payload")
    )


def winning_meter_snapshots(
    snapshots: QuerySet[EpiasSnapshot],
    first_day: date,
    last_day: date,
    *,
    prefer_complete: bool = True,
) -> QuerySet[EpiasSnapshot]:
    return rank_meter_snapshots(
        snapshots, first_day, last_day, prefer_complete=prefer_complete
    ).distinct(*SNAPSHOT_PARTITION)


def _effective_snapshots(
    snapshots: QuerySet[EpiasSnapshot],
    start: datetime,
    end: datetime,
    policy: str,
    cutoff: datetime,
    pinned_ids: list[int] | None,
    evidence: MeterEvidence | None,
) -> list[EpiasSnapshot]:
    first_day = start.astimezone(TIMEZONE).date()
    last_day = (end - timedelta(microseconds=1)).astimezone(TIMEZONE).date()
    prefer_complete = prefers_complete_meter_snapshots(policy)
    ranked = rank_meter_snapshots(snapshots, first_day, last_day, prefer_complete=prefer_complete)
    winners = list(
        winning_meter_snapshots(snapshots, first_day, last_day, prefer_complete=prefer_complete)
    )
    publications = {s.meter_publication_id for s in winners if s.meter_publication_id is not None}
    if not publications:
        if evidence is not None:
            evidence.unpublished_ids.update(s.pk for s in winners)
        return winners
    if evidence is not None:
        evidence.snapshot_ids.update(s.pk for s in winners)
    notices = MeterWithdrawal.by_publication(publications, cutoff, pinned_ids)
    affected = {}
    for winner in winners:
        if winner.meter_publication_id is None:
            continue
        windows = [
            w
            for w in notices.get(winner.meter_publication_id, [])
            if w.overlaps_day(winner.target_date)
        ]
        if windows:
            affected[(winner.configuration_id, winner.target_date, winner.source_kind)] = windows
    if not affected:
        return winners
    scope = reduce(
        or_,
        (
            Q(configuration_id=configuration, target_date=day, source_kind=kind)
            for configuration, day, kind in affected
        ),
    )
    candidates = list(ranked.filter(scope))
    older = {
        s.meter_publication_id for s in candidates if s.meter_publication_id is not None
    } - publications
    if older:
        notices.update(MeterWithdrawal.by_publication(older, cutoff, pinned_ids))
    result = [
        s for s in winners if (s.configuration_id, s.target_date, s.source_kind) not in affected
    ]
    winning_ids = {s.pk for s in winners}
    for snapshot in candidates:
        windows = affected[(snapshot.configuration_id, snapshot.target_date, snapshot.source_kind)]
        exclusions = notices.get(snapshot.meter_publication_id or 0, [])
        if evidence is not None:
            evidence.snapshot_ids.add(snapshot.pk)
            evidence.withdrawal_ids.update(
                w.pk for w in exclusions if w.overlaps_day(snapshot.target_date)
            )
        # Older snapshots may fill only explicitly withdrawn intervals, never ordinary gaps.
        rows = []
        for value in snapshot.readings:
            hour = decode_provider_hour(value, snapshot.target_date, TIMEZONE)
            if hour is None or any(w.overlaps(hour.start, hour.end) for w in exclusions):
                continue
            if snapshot.pk in winning_ids or any(w.overlaps(hour.start, hour.end) for w in windows):
                rows.append(value)
        if rows:
            snapshot.readings = rows
            result.append(snapshot)
    return result


def merge_configuration_provider_hours(
    per_configuration: Sequence[Sequence[Measurement]],
) -> list[Measurement]:
    merged: dict[datetime, Measurement] = {}
    for rows in per_configuration:
        for row in rows:
            merged[row.starts_at] = row
    return sorted(merged.values(), key=lambda row: row.starts_at)


def pre_exclusion_meter_evidence(
    configurations: Sequence[PlantConfiguration],
    start: datetime,
    end: datetime,
    cutoff: datetime,
    *,
    evidence_id_cutoff: int | None = None,
    meter_withdrawal_ids: list[int] | None = None,
    policy: str = MEASUREMENT_POLICY,
) -> MeterEvidence:
    evidence = MeterEvidence()
    net_export = [
        row for row in configurations if row.measurement_basis == MeasurementBasis.NET_EXPORT
    ]
    if not net_export or end <= start or cutoff <= start:
        return evidence
    _latest_meter_snapshots(
        net_export,
        start,
        end,
        cutoff,
        production_snapshot_ids=None,
        evidence_id_cutoff=evidence_id_cutoff,
        meter_withdrawal_ids=meter_withdrawal_ids,
        evidence=evidence,
        policy=policy,
        through_hold=True,
    )
    return evidence


def select_configuration_provider_hours(
    configurations: Sequence[PlantConfiguration],
    start: datetime,
    end: datetime,
    cutoff: datetime,
    *,
    evidence_id_cutoff: int | None = None,
    production_snapshot_ids: list[int] | None = None,
    meter_withdrawal_ids: list[int] | None = None,
    evidence: MeterEvidence | None = None,
    policy: str = MEASUREMENT_POLICY,
) -> list[Measurement]:
    net_export = [
        row for row in configurations if row.measurement_basis == MeasurementBasis.NET_EXPORT
    ]
    if not net_export:
        return []
    selected_providers = _provider_selection(
        net_export,
        start,
        end,
        cutoff,
        production_snapshot_ids=production_snapshot_ids,
        evidence_id_cutoff=evidence_id_cutoff,
        meter_withdrawal_ids=meter_withdrawal_ids,
        evidence=evidence,
        policy=policy,
        through_hold=True,
    )
    return merge_configuration_provider_hours(
        [selected_providers[configuration.pk][0] for configuration in net_export]
    )


def effective_connection_snapshots(
    connection: EpiasConnection, configuration: PlantConfiguration, cutoff: datetime
) -> list[EpiasSnapshot]:
    # The console reports collection for either basis, even when generation uses entered values.
    start, _ = local_day_bounds(configuration.production_start, configuration.timezone)
    if not connection.enabled or start >= cutoff:
        return []
    snapshots = current_meter_publications(cutoff).filter(
        connection=connection, configuration=configuration
    )
    return _effective_snapshots(snapshots, start, cutoff, MEASUREMENT_POLICY, cutoff, None, None)


def _readings_by_kind(
    snapshots: list[EpiasSnapshot],
    start: datetime,
    end: datetime,
    cutoff: datetime,
) -> dict[str, dict[datetime, Measurement]]:
    readings: defaultdict[str, dict[datetime, Measurement]] = defaultdict(dict)
    for snapshot in snapshots:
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
        reading = decode_provider_hour(value, snapshot.target_date, TIMEZONE)
        if reading is None:
            continue
        begin, finish = reading.start, reading.end
        if begin < start or finish > end or finish > cutoff:
            continue
        rows.append(
            Measurement(
                begin,
                finish,
                float(reading.energy_mwh),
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
    both realtime and settlement come from the current meter period."""
    configurations = meter_configurations_at(plant, known_by)
    if not configurations or configurations[-1].measurement_basis != MeasurementBasis.NET_EXPORT:
        return MeterHoursBySource({}, {})
    snapshots = _latest_meter_snapshots(configurations, start, end, known_by)
    provisional: dict[datetime, float] = {}
    settlement: dict[datetime, float] = {}
    for configuration in configurations:
        readings = _readings_by_kind(snapshots[configuration.pk], start, end, known_by)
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


def _collecting_identity(as_of: datetime | None = None) -> QuerySet[EpiasSnapshot]:
    revision = EpiasConnectionRevision.objects.filter(
        connection_id=OuterRef("connection_id"), revision=OuterRef("job__connection_revision")
    )
    evidence = EpiasMeterEvidence.objects.filter(
        connection_id=OuterRef("connection_id"),
        connection_revision__revision=OuterRef("job__connection_revision"),
    ).order_by("-effective_at", "-known_at", "-pk")
    if as_of is not None:
        evidence = evidence.filter(known_at__lte=as_of, effective_at__lte=as_of)
    return EpiasSnapshot.objects.alias(
        realtime=Subquery(revision.values("provider_plant_id")[:1]),
        settlement=Subquery(evidence.values("settlement_plant_id")[:1]),
        outcome=Subquery(evidence.values("outcome")[:1]),
    ).filter(
        Q(
            source_kind="realtime_generation",
            provider_plant__id=Func(F("realtime"), function="to_jsonb", output_field=JSONField()),
        )
        | (
            Q(source_kind="settlement_injection")
            & (
                Q(outcome__isnull=True)
                | Q(outcome="unknown")
                | Q(
                    provider_plant__id=Func(
                        F("settlement"), function="to_jsonb", output_field=JSONField()
                    )
                )
            )
        ),
        realtime__isnull=False,
        job__plant_id=F("connection__plant_id"),
        configuration__plant_id=F("connection__plant_id"),
    )


def current_production_identities(runs: Collection[CalibrationRun]) -> set[int]:
    """The runs whose production evidence still belongs to the plant's current code run."""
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
        ).values_list("connection_id", "code_run_start")
    )
    snapshots = {
        row.pk: row
        for row in _collecting_identity()
        .filter(reduce(or_, (_evidence_scope(run, connection) for run, connection in scoped)))
        .select_related("job")
    }
    current.update(
        run.pk
        for run, connection in scoped
        if (start := starts.get(connection.pk)) is not None
        and _evidence_current(
            run,
            connection,
            snapshots,
            range(start, connection.revision + 1),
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


def _collected_in_code_run(snapshot: EpiasSnapshot, connection_id: int, revisions: range) -> bool:
    return (
        snapshot.job.connection_id == connection_id
        and snapshot.job.connection_revision in revisions
    )


def _snapshot_provider_matches(snapshot: EpiasSnapshot, eic: str) -> bool:
    provider = snapshot.provider_plant
    provider_id = _provider_identifier(provider.get("id"))
    job_provider = snapshot.job.provider_plant
    return (
        provider_id is not None
        and provider.get("eic") == eic
        and _provider_identifier(job_provider.get("id")) == provider_id
        and job_provider.get("eic") == eic
        and snapshot.job.source_kind == snapshot.source_kind
        and snapshot.normalization_policy == "hour-start-istanbul-v1"
    )


def _evidence_current(
    run: CalibrationRun,
    connection: EpiasConnection,
    snapshots: dict[int, EpiasSnapshot],
    code_run: range,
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
        _snapshot_provider_matches(snapshot, connection.eic)
        and snapshot.job.configuration_id == run.configuration_id
        and _collected_in_code_run(snapshot, connection.pk, code_run)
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
    code_run = range(identity.code_run_start, identity.revision + 1)
    snapshots = list(
        _collecting_identity(as_of)
        .filter(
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
        )
        .select_related("job")
    )
    if len(snapshots) != len(run.production_snapshot_ids):
        return False
    return all(
        _historical_provider_matches(snapshot, identity)
        and _collected_in_code_run(snapshot, identity.connection_id, code_run)
        for snapshot in snapshots
    )


def _historical_provider_matches(
    snapshot: EpiasSnapshot,
    identity: EpiasConnectionRevision,
) -> bool:
    return _snapshot_provider_matches(snapshot, identity.eic)


def _provider_identifier(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None
