import hashlib
import json
from bisect import bisect_left, bisect_right
from collections import defaultdict
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from enum import StrEnum
from functools import reduce
from operator import or_
from typing import Any
from zoneinfo import ZoneInfo

from django.db.models import F, Func, JSONField, Max, Min, Q, QuerySet, Subquery, Value
from django.db.models.functions import Coalesce

from pyracast.db import JsonPathExists
from pyracast.epias import TIMEZONE
from pyracast.incidents.evidence import IncidentEvidence, pinned_incidents, select_incidents
from pyracast.local_time import local_day_bounds
from pyracast.metering.meter_periods import (
    MeterIdentity,
    current_meter_period_start,
    meter_identity_at,
)
from pyracast.metering.models import (
    EpiasConnection,
    EpiasConnectionRevision,
    EpiasMeterEvidence,
    EpiasSnapshot,
    EpiasSourceKind,
    MeterWithdrawal,
    carries_reading,
)
from pyracast.plants.incident_policy import excludes_meter_hours, for_meter
from pyracast.plants.intervals import (
    SUPPORTED_INTERVAL_MINUTES,
    merge_spans,
    overlaps_any,
    sum_tiled_energy,
    tile_exact,
)
from pyracast.plants.measurement_policy import (
    LEGACY_MEASUREMENT_POLICY as LEGACY_MEASUREMENT_POLICY,
)
from pyracast.plants.measurement_policy import (
    LINKED_POLICY,
    LinkedPin,
    prefers_complete_meter_snapshots,
    uses_scoped_manual_policy,
)
from pyracast.plants.measurement_policy import (
    MEASUREMENT_POLICIES as MEASUREMENT_POLICIES,
)
from pyracast.plants.measurement_policy import (
    MEASUREMENT_POLICY as MEASUREMENT_POLICY,
)
from pyracast.plants.meter_outages import NO_OUTAGES, MeterOutages, meter_outages
from pyracast.plants.models import (
    MeasurementBasis,
    Plant,
    PlantCapacity,
    PlantConfiguration,
    ProductionObservation,
)
from pyracast.plants.observations import (
    boundary_overlap_filter,
    effective_entries,
    manual_observation_scope,
    observation_heads,
    resolve_window_manual_observations,
    select_manual_observations,
)
from pyracast.provider_readings import decode_provider_hour


def _source_kinds(policy: str) -> list[str]:
    if policy in MEASUREMENT_POLICIES:
        return ["settlement_injection", "realtime_generation"]
    raise ValueError("Unknown measurement selection policy")


@dataclass
class PairedReadings:
    configurations: frozenset[int]
    identity: MeterIdentity | None = None
    # Effective MWh and snapshot by source and UTC hour, before source precedence.
    hours: dict[str, dict[datetime, tuple[float, int]]] = field(default_factory=dict)
    invalid: set[tuple[str, date]] = field(default_factory=set)


@dataclass
class MeterEvidence:
    linked: LinkedPin | None = None
    unpublished_ids: set[int] = field(default_factory=set)
    snapshot_ids: set[int] = field(default_factory=set)
    withdrawal_ids: set[int] = field(default_factory=set)
    # The start of every reading that makes no whole hour.
    dropped: list[datetime] = field(default_factory=list)
    # Of the readings left out for an outage, by the start of their hour.
    outage_hours: set[datetime] = field(default_factory=set)
    # Every reading of the window, those left out for an outage too.
    filed: list[Measurement] = field(default_factory=list)
    paired: PairedReadings | None = None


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


def meter_snapshot_candidates(cutoff: datetime) -> QuerySet[EpiasSnapshot]:
    return EpiasSnapshot.objects.filter(
        available_at__lte=cutoff,
        collected_at__lte=cutoff,
        normalization_policy="hour-start-istanbul-v1",
        job__source_kind=F("source_kind"),
        job__configuration_id=F("configuration_id"),
        job__connection_id=F("connection_id"),
    )


def published_meter_snapshots(cutoff: datetime) -> QuerySet[EpiasSnapshot]:
    return meter_snapshot_candidates(cutoff).filter(carries_reading())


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
    paired: PairedReadings | None = None,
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
    if paired is not None and identity.established and identity.settlement_id:
        paired.identity = identity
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
) -> list[ProductionObservation]:
    heads_query = observation_heads(cutoff=cutoff)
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
    return [
        row for row in effective_entries(eligible) if row.starts_at < end and row.ends_at > start
    ]


# Bound empty-day cadence lookup to the newest snapshot days so a plant whose recent snapshots
# yield no effective rows (for example, withdrawn publications or readings outside the delivery
# window) never walks its full snapshot history during one production read.
CADENCE_PROVIDER_DAY_LOOKBACK = 7


def latest_stored_interval_minutes(configuration: PlantConfiguration | None, now: datetime) -> int:
    if configuration is None:
        return 60
    latest_manual = (
        observation_heads(cutoff=now)
        .filter(
            manual_observation_scope(configuration.plant_id, configuration.measurement_basis),
            ends_at__lte=now,
            is_reverted=False,
        )
        .order_by("-ends_at", "-code_run", "-pk")
        .values_list("starts_at", "ends_at")
        .first()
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
    production_snapshot_ids: list[int] | None = None,
    policy: str = MEASUREMENT_POLICY,
) -> tuple[list[Measurement], list[int]]:
    selection = _select_sources(
        [configuration],
        start,
        end,
        cutoff,
        production_snapshot_ids=production_snapshot_ids,
        policy=policy,
    )[configuration.pk]
    return selection.effective, selection.snapshot_ids


def select_production_measurements(
    plant: Plant,
    configuration: PlantConfiguration | None,
    start: datetime,
    end: datetime,
    cutoff: datetime,
    *,
    linked: Sequence[Measurement] = (),
    marks_outage: Callable[[IncidentEvidence], bool] | None = None,
) -> ProductionMeasurements:
    if configuration is None:
        all_heads = list(
            observation_heads(cutoff=cutoff)
            .filter(plant=plant, starts_at__lt=end, ends_at__gt=start)
            .order_by("starts_at", "id")
        )
        return ProductionMeasurements(all_heads, MeasurementSelection([], [], []))
    basis = configuration.measurement_basis
    scoped_heads = list(
        observation_heads(cutoff=cutoff)
        .filter(
            manual_observation_scope(plant.pk, MeasurementBasis.values),
            starts_at__lt=end,
            ends_at__gt=start,
        )
        .order_by("starts_at", "id")
    )
    basis_heads = [row for row in scoped_heads if row.measurement_basis == basis]
    live_by_basis: defaultdict[str, list[ProductionObservation]] = defaultdict(list)
    for row in scoped_heads:
        if not row.is_reverted and row.ends_at <= cutoff:
            live_by_basis[row.measurement_basis].append(row)
    eligible_manual, manual = resolve_window_manual_observations(
        live_by_basis.get(basis, ()),
        plant.pk,
        basis,
        cutoff,
        start=start,
        end=end,
    )
    other_basis_rows: list[ProductionObservation] = []
    for other_basis in sorted(candidate for candidate in live_by_basis if candidate != basis):
        _, chosen = resolve_window_manual_observations(
            live_by_basis[other_basis],
            plant.pk,
            other_basis,
            cutoff,
            start=start,
            end=end,
        )
        other_basis_rows.extend(chosen)
    other_basis_rows.sort(key=lambda row: (row.starts_at, row.measurement_basis, row.pk or 0))
    providers = _provider_selection([configuration], start, end, cutoff)[configuration.pk]
    if linked:
        providers = _ranked(providers[0], linked), providers[1]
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
        basis_heads,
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
    if uses_scoped_manual_policy(policy):
        selected_manual = select_manual_observations(
            plant_id,
            configurations[-1].measurement_basis,
            cutoff,
            start=start,
            end=end,
        )
        for row in configurations:
            manual[row.pk] = selected_manual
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
        uses_scoped_manual_policy(policy)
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
    marked = incidents if marks_outage is None else tuple(filter(marks_outage, incidents))
    outages = meter_outages(plant_id, marked, cutoff, configurations[-1].timezone, losses=incidents)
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


LONGEST_ENTRY = timedelta(minutes=max(SUPPORTED_INTERVAL_MINUTES))


class RevertPreviewIndex:
    """Indexed post-undo effective rows for individual reverts within one production selection."""

    def __init__(
        self,
        entries: Sequence[ProductionObservation],
        providers: Sequence[Measurement],
        outages: MeterOutages,
    ) -> None:
        self._entries = sorted(entries, key=lambda row: (row.starts_at, row.pk or 0))
        self._entry_starts = [row.starts_at for row in self._entries]
        self._providers = sorted(providers, key=lambda row: (row.starts_at, row.pk or 0))
        self._provider_starts = [row.starts_at for row in self._providers]
        self._provider_ends = [row.ends_at for row in self._providers]
        self._outages = outages

    def _entries_overlapping(self, start: datetime, end: datetime) -> list[ProductionObservation]:
        near = self._entries[
            bisect_right(self._entry_starts, start - LONGEST_ENTRY) : bisect_left(
                self._entry_starts, end
            )
        ]
        return [row for row in near if row.ends_at > start]

    def _providers_overlapping(self, start: datetime, end: datetime) -> list[Measurement]:
        return self._providers[
            bisect_right(self._provider_ends, start) : bisect_left(self._provider_starts, end)
        ]

    def _entries_without(
        self, reverted_id: int, start: datetime, end: datetime
    ) -> list[ProductionObservation]:
        # An entry just outside can hide one that crosses the edge.
        near = self._entries_overlapping(start - LONGEST_ENTRY, end + LONGEST_ENTRY)
        return [
            row
            for row in effective_entries(row for row in near if row.pk != reverted_id)
            if row.starts_at < end and row.ends_at > start
        ]

    def overlapping_after_revert(
        self, reverted_id: int, start: datetime, end: datetime
    ) -> list[Measurement]:
        first, last = self._outages.judged_span(start, end)
        providers = self._providers_overlapping(first, last)
        entries = self._entries_without(
            reverted_id,
            min([first, *(row.starts_at for row in providers)]),
            max([last, *(row.ends_at for row in providers)]),
        )
        entered = merge_spans((row.starts_at, row.ends_at) for row in entries)
        rows = [
            *(
                Measurement(
                    row.starts_at,
                    row.ends_at,
                    float(row.energy_mwh),
                    row.quality,
                    row.source,
                    row.pk,
                    row.created_at,
                )
                for row in entries
                if row.starts_at < last and row.ends_at > first
            ),
            *(row for row in providers if not overlaps_any(entered, row.starts_at, row.ends_at)),
        ]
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
    plant: Plant, cutoff: datetime, *, linked_use: Subquery | None = None
) -> tuple[Sequence[PlantConfiguration], int | None]:
    # Read the configurations and their evidence watermark in one database snapshot.
    latest = EpiasMeterEvidence.objects.filter(
        connection__plant=plant, known_at__lte=cutoff
    ).order_by("-pk")
    configurations = list(
        PlantConfiguration.objects.filter(plant=plant, created_at__lte=cutoff)
        .annotate(
            evidence_id=Subquery(latest.values("pk")[:1]),
            linked_use=linked_use
            if linked_use is not None
            else Value(None, output_field=JSONField()),
        )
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


def _ranked(providers: list[Measurement], linked: Sequence[Measurement]) -> list[Measurement]:
    hours = {row.starts_at: row for row in providers}
    for row in linked:
        prior = hours.get(row.starts_at)
        if prior is None or prior.source == EpiasSourceKind.REALTIME_GENERATION:
            hours[row.starts_at] = row
    return [hours[hour] for hour in sorted(hours)]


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
    linked: Sequence[Measurement] = (),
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
    manual = select_manual_observations(plant_id, active_basis, cutoff, start=start, end=end)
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
    if policy == LINKED_POLICY:
        provider_rows = _ranked(providers=provider_rows, linked=linked)
    incidents = (
        select_incidents(plant_id, start, end, cutoff, learning=True)
        if incident_revision_ids is None
        else pinned_incidents(plant_id, incident_revision_ids)
    )
    # By the line of the whole plant inside a loss too: an issue is replayed with the hours it
    # learnt from, and leaving out a weak hour of a planned stop costs the learning nothing.
    outages = meter_outages(
        plant_id,
        tuple(row for row in for_meter(incidents, active_basis) if excludes_meter_hours(row)),
        cutoff,
        configurations[-1].timezone,
        capacity=capacity,
    )
    combined = _combine(start, end, manual, (provider_rows, []), outages)
    if evidence is not None:
        evidence.filed = combined.effective
        evidence.outage_hours.update(
            row.starts_at.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
            for row in combined.effective
            if row.quality == "outage"
        )
    valid, _, dropped = _configuration_hours(combined.effective, meter_policy, evidence)
    return [valid[start_at] for start_at in sorted(valid)], dropped


def filed_hours(
    rows: Iterable[Measurement], start: datetime, end: datetime, meter_policy: MeterHourPolicy
) -> dict[datetime, float]:
    """MWh of each whole hour, whatever our own records say about it."""
    filed = [
        replace(row, quality="valid") if row.quality == "outage" else row
        for row in rows
        if row.starts_at >= start and row.ends_at <= end
    ]
    hours, _, _ = _configuration_hours(filed, meter_policy)
    return {hour: row.energy_mwh for hour, row in hours.items()}


def _configuration_hours(
    rows: Sequence[Measurement],
    meter_policy: MeterHourPolicy,
    evidence: MeterEvidence | None = None,
) -> tuple[dict[datetime, Measurement], set[datetime], int]:
    hour_length = timedelta(hours=1)
    half_hour = timedelta(minutes=30)
    valid_hours: dict[datetime, Measurement] = {}
    parts: defaultdict[datetime, list[Measurement]] = defaultdict(list)
    overlapping: set[datetime] = set()
    dropped: list[datetime] = []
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
            dropped.append(start_at)
            continue
        valid_hours[start_at] = replace(row, starts_at=start_at, ends_at=end_at)
    for hour, group in parts.items():
        combined = _combine_intervals(hour, group)
        if combined is None:
            dropped.extend(row.starts_at for row in group)
        else:
            valid_hours[hour] = combined
    if evidence is not None:
        evidence.dropped.extend(dropped)
    return valid_hours, overlapping, len(dropped)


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
    result = {}
    paired = evidence.paired if evidence is not None else None
    for pk, rows in snapshots.items():
        capture = paired if paired and pk in paired.configurations else None
        readings = _readings_by_kind(rows, start, end, cutoff, capture)
        result[pk] = _provider_rows(rows, readings, kinds)
    return result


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
            configurations,
            cutoff,
            policy,
            evidence_id_cutoff,
            through_hold=through_hold,
            paired=evidence.paired if evidence is not None else None,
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


def winning_meter_snapshot_rows(ranked: QuerySet[EpiasSnapshot]) -> QuerySet[EpiasSnapshot]:
    """Load full winning EpiasSnapshot rows (raw_payload deferred) from ranked PKs.

    The returned queryset uses a fresh EpiasSnapshot query so it does not inherit
    ordering, select_related, or field deferrals from `ranked`.
    """
    winner_ids = ranked.distinct(*SNAPSHOT_PARTITION).values("pk")
    return EpiasSnapshot.objects.filter(pk__in=Subquery(winner_ids)).defer("raw_payload")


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
    return effective_meter_snapshots(ranked, cutoff, pinned_ids, evidence)


def resolve_withdrawn_partitions(
    ranked: QuerySet[EpiasSnapshot],
    affected: Mapping[tuple[int, date, str], list[MeterWithdrawal]],
    notices: dict[int, list[MeterWithdrawal]],
    winning_ids: Collection[int],
    publications: set[int],
    cutoff: datetime,
    pinned_ids: list[int] | None = None,
    evidence: MeterEvidence | None = None,
) -> list[EpiasSnapshot]:
    scope = reduce(
        or_,
        (
            Q(configuration_id=configuration, target_date=day, source_kind=kind)
            for configuration, day, kind in affected
        ),
    )
    candidates = list(ranked.filter(scope).defer(None).defer("raw_payload"))
    older = {
        s.meter_publication_id for s in candidates if s.meter_publication_id is not None
    } - publications
    if older:
        notices.update(MeterWithdrawal.by_publication(older, cutoff, pinned_ids))
    resolved: list[EpiasSnapshot] = []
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
            resolved.append(snapshot)
    return resolved


def effective_meter_snapshots(
    ranked: QuerySet[EpiasSnapshot],
    cutoff: datetime,
    pinned_ids: list[int] | None = None,
    evidence: MeterEvidence | None = None,
) -> list[EpiasSnapshot]:
    winners = sorted(
        winning_meter_snapshot_rows(ranked),
        key=lambda s: (s.configuration_id, s.target_date, s.source_kind),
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
    result = [
        s for s in winners if (s.configuration_id, s.target_date, s.source_kind) not in affected
    ]
    result.extend(
        resolve_withdrawn_partitions(
            ranked,
            affected,
            notices,
            {s.pk for s in winners},
            publications,
            cutoff,
            pinned_ids,
            evidence,
        )
    )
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


def latest_provider_day(plant: Plant, after: date, cutoff: datetime) -> date | None:
    """The newest day after `after` with a meter reading that forecasts still learn from: also one
    of a held connection or of a plant restored from the recycle bin."""
    configurations = meter_configurations_at(plant, cutoff)
    zone = plant.region.timezone
    _, first = local_day_bounds(after, zone)
    market_days = (
        _current_meter_snapshots(configurations, cutoff, MEASUREMENT_POLICY, through_hold=True)
        .filter(target_date__gte=first.astimezone(TIMEZONE).date())
        .order_by("-target_date")
        .distinct("target_date")
        .values_list("target_date", flat=True)[:CADENCE_PROVIDER_DAY_LOOKBACK]
    )
    for market_day in market_days:
        start, end = local_day_bounds(market_day, str(TIMEZONE))
        rows = select_configuration_provider_hours(configurations, max(start, first), end, cutoff)
        if rows:
            return rows[-1].starts_at.astimezone(ZoneInfo(zone)).date()
    return None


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
    paired: PairedReadings | None = None,
) -> dict[str, dict[datetime, Measurement]]:
    readings: defaultdict[str, dict[datetime, Measurement]] = defaultdict(dict)
    for snapshot in snapshots:
        hours = readings[snapshot.source_kind]
        rows = _provider_measurements(snapshot, start, end, cutoff)
        if paired is not None and len({r.starts_at for r in rows}) != len(rows):
            paired.invalid.add((snapshot.source_kind, snapshot.target_date))
        for row in rows:
            hours.setdefault(row.starts_at, row)
    if paired is not None and paired.identity is not None:
        for kind, hours in readings.items():
            paired.hours.setdefault(kind, {}).update(
                (start.astimezone(UTC), (row.energy_mwh, row.snapshot.pk))
                for start, row in hours.items()
                if row.snapshot is not None
            )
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


def production_date_bounds(
    plant: Plant,
    configuration: PlantConfiguration | None,
    cutoff: datetime,
) -> tuple[date, date] | None:
    """First and last local dates with effective production data for the plant's current basis."""
    if configuration is None:
        return None
    zone = ZoneInfo(configuration.timezone)
    manual = (
        observation_heads(cutoff=cutoff)
        .filter(
            manual_observation_scope(plant.pk, [configuration.measurement_basis]),
            is_reverted=False,
            ends_at__lte=cutoff,
        )
        .aggregate(first=Min("starts_at"), last=Max("starts_at"))
    )
    dates: list[date] = []
    if manual["first"] is not None and manual["last"] is not None:
        dates.extend(
            (manual["first"].astimezone(zone).date(), manual["last"].astimezone(zone).date())
        )
    if configuration.measurement_basis == MeasurementBasis.NET_EXPORT:
        meter = _current_meter_snapshots([configuration], cutoff, MEASUREMENT_POLICY).aggregate(
            first=Min("target_date"), last=Max("target_date")
        )
        if meter["first"] is not None and meter["last"] is not None:
            dates.extend((meter["first"], meter["last"]))
    if not dates:
        return None
    return min(dates), max(dates)
