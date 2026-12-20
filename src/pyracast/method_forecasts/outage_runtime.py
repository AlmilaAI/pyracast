import logging
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from math import fsum
from typing import NotRequired, TypedDict, cast
from uuid import uuid4
from zoneinfo import ZoneInfo

from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import F, OuterRef, Q, QuerySet, Subquery
from django.utils import timezone
from dramatiq import Actor

from pyracast.accounts.authorization import Platform, require_platform_admin
from pyracast.accounts.fairness import preferred
from pyracast.background.deadlines import DISPATCH_RESERVATION, LEASE
from pyracast.background.failures import log_failure, queue_full
from pyracast.incidents.candidate_retirement import (
    CandidateScope,
    pay_owed_restart,
    retire_scan_results,
    withdraw_unbacked_candidates,
)
from pyracast.incidents.candidates import sync_signals
from pyracast.incidents.capacity_in_service import (
    DatedInService,
    DetectionInputs,
    capacity_in_service,
    detection_inputs,
)
from pyracast.incidents.detection_state import (
    DetectionDataStatus,
    OutageDetectionScan,
    OutageReferenceDecision,
    OutageReferenceSource,
    current_outage_meter_revisions,
    has_scanned,
)
from pyracast.incidents.evidence import current_incident_revision_ids, pinned_incidents
from pyracast.incidents.models import OutageCandidate, OutageCandidateKind, OutageReviewStatus
from pyracast.irradiance import local_day_bounds
from pyracast.metering.models import (
    EpiasConnection,
    EpiasConnectionRevision,
)
from pyracast.metering.subscriptions import expected_meter_delivery_days
from pyracast.method_forecasts.outage_reference_benchmark import (
    ReferenceBenchmark,
    coverage_suffices,
    iso_week_start,
    scope_digest,
)
from pyracast.method_forecasts.outage_sources import (
    PowerEvidence,
    ReferenceHours,
    comparable_day,
    current_reference_models,
    current_reference_series,
    measured_hours,
    reference_model,
    satellite_request,
    solcast_hours,
)
from pyracast.openmeteo.access import configured_access
from pyracast.openmeteo.client import OpenMeteoError
from pyracast.openmeteo.satellite import (
    SATELLITE_SOURCE,
    SatelliteSeries,
)
from pyracast.plants.capacity import (
    Row,
    capacity_rows,
    covering,
    current_capacity,
    first_capacity_day,
    in_force,
    latest_capacity,
)
from pyracast.plants.events import record_plant_event
from pyracast.plants.forecasting import power_limit
from pyracast.plants.incident_policy import hides_detection_hours
from pyracast.plants.measurements import select_measurements
from pyracast.plants.models import Plant, PlantConfiguration, PlantEventAction, active_plant
from pyracast.plants.outage_signals import (
    DetectionCheckpoint,
    DetectionHour,
    OutageSignal,
    SignalStatus,
    advance_derating,
    continue_stop,
    daily_comparison,
    initial_checkpoint,
    open_derating,
    recover_stop,
    short_stops,
)
from pyracast.regions.models import Region, approved_at_current_revision
from pyracast.update_clock import update_windows

from .weather_requests import fetch_outage_satellite as fetch_satellite

logger = logging.getLogger(__name__)
DAY = timedelta(days=1)
MAX_BATCH_DAYS = 11
MAX_HISTORY = timedelta(days=400)
RECENT_RETRY_DAYS = timedelta(days=3)
RECHECK = timedelta(hours=2)
CATCHUP = DISPATCH_RESERVATION + timedelta(seconds=30)
DISPATCH_LIMIT = 12


class StoredCheckpoint(TypedDict):
    detector: DetectionCheckpoint
    meter_identity: int | None
    generation: NotRequired[str | None]
    requested_by_id: NotRequired[int | None]


@dataclass(frozen=True, slots=True)
class ScanClaim:
    scan_id: int
    configuration: PlantConfiguration
    capacity_id: int
    capacity_rows: tuple[Row, ...]
    capacity_in_service: tuple[DatedInService, ...]
    lease_end: datetime
    generation: str | None
    requested_by_id: int | None
    start_day: date
    end_day: date
    today: date
    measured_identity: int | None
    previous: date | None
    last_usable_at: datetime | None
    state: DetectionCheckpoint
    reference_source: OutageReferenceSource | None
    # The connection's (revision, enabled) at the claim: a publication needs the same activation.
    measured_activation: tuple[int, bool] | None = None
    # One instant under the plant lock: the measurement cutoff and the days still being collected.
    measured_at: datetime | None = None
    collecting: frozenset[date] = frozenset()
    # The outage records the claim read under the plant lock over this window, its days.
    incident_window: tuple[datetime, datetime] | None = None
    incident_revision_ids: tuple[int, ...] = ()
    detection_inputs: DetectionInputs = field(default_factory=lambda: DetectionInputs((), ()))


@dataclass(frozen=True, slots=True)
class OutageMeter:
    identity: int | None
    activation: int | None
    replacement_starts_at: datetime | None


NO_METER = OutageMeter(None, None, None)


@dataclass(frozen=True, slots=True)
class ScanResult:
    signals: list[OutageSignal]
    processed_through: date | None
    last_usable_at: datetime | None
    state: DetectionCheckpoint
    status: DetectionDataStatus
    evaluated_bounds: tuple[datetime, datetime] | None


def _eligible_plants() -> QuerySet[Plant]:
    return Plant.objects.active().filter(
        approved_at_current_revision("region__"),
        current_configuration__region_revision=F("region__approved_revision"),
    )


def awaiting_reference() -> QuerySet[Plant]:
    """Plants whose scan of the current configuration waits for a recorded outage reference."""
    return _eligible_plants().filter(
        outagedetectionscan__configuration_id=F("current_configuration_id"),
        outagedetectionscan__data_status=DetectionDataStatus.REFERENCE_UNVERIFIED,
    )


def _due_scans(now: datetime) -> QuerySet[OutageDetectionScan]:
    return OutageDetectionScan.objects.filter(
        active_plant("plant__"),
        approved_at_current_revision("plant__region__"),
        plant__current_configuration__region_revision=F("plant__region__approved_revision"),
        next_scan_at__lte=now,
    ).filter(Q(claimed_until__isnull=True) | Q(claimed_until__lte=now))


def dispatch_outage_detection(actor: Actor[[int], None], *, now: datetime) -> int:
    if update_windows(now, LEASE) or queue_full(actor, logger):
        return 0
    new = (
        _eligible_plants()
        .filter(outagedetectionscan__isnull=True)
        .order_by("pk")
        .values_list("pk", "current_configuration_id")[:DISPATCH_LIMIT]
    )
    OutageDetectionScan.objects.bulk_create(
        [
            OutageDetectionScan(
                plant_id=plant_id,
                configuration_id=configuration_id,
                next_scan_at=now,
                data_status=DetectionDataStatus.REFERENCE_UNVERIFIED,
            )
            for plant_id, configuration_id in new
        ],
        ignore_conflicts=True,
    )
    due = preferred(_due_scans(now), "plant__region__tenant__is_internal")
    with transaction.atomic():
        reserved = list(
            due.select_for_update(of=("self",), skip_locked=True)
            .order_by("next_scan_at", "pk")
            .values_list("pk", flat=True)[:DISPATCH_LIMIT]
        )
        OutageDetectionScan.objects.filter(pk__in=reserved).update(
            next_scan_at=now + DISPATCH_RESERVATION
        )
    for pk in reserved:
        actor.send(pk)
    return len(reserved)


def _replacement_starts_at(revision: int, connected_at: datetime) -> datetime | None:
    # A plant's first verified meter can supply authorized historical readings.
    return connected_at if revision > 1 else None


def _meter_identity(configuration: PlantConfiguration) -> OutageMeter:
    """The meter period's first revision identifies the meter; the activation is the
    connection's current revision."""
    meter = (
        current_outage_meter_revisions(configuration)
        .annotate(
            activation_id=Subquery(
                EpiasConnectionRevision.objects.filter(
                    connection_id=OuterRef("connection_id"),
                    revision=OuterRef("connection__revision"),
                ).values("pk")[:1]
            )
        )
        .only("revision", "connected_at")
        .first()
    )
    if meter is None:
        return NO_METER
    return OutageMeter(
        meter.pk, meter.activation_id, _replacement_starts_at(meter.revision, meter.connected_at)
    )


def _checkpoint_meter(
    scan: OutageDetectionScan, configuration: PlantConfiguration, meter: OutageMeter
) -> int | None:
    """While the meter is away the scan keeps the meter it was scanning, so a restart in the
    gap waits for that meter instead of starting over without one."""
    stored = cast(StoredCheckpoint, scan.checkpoint).get("meter_identity")
    if meter.identity is None and scan.configuration_id == configuration.pk:
        return stored
    return meter.identity


def _first_full_meter_day(meter_starts_at: datetime, zone: ZoneInfo) -> date:
    day = meter_starts_at.astimezone(zone).date()
    start, _ = local_day_bounds(day, zone.key)
    return day + DAY if meter_starts_at > start else day


def _evidence_floor(
    configuration: PlantConfiguration,
    today: date,
    meter_starts_at: datetime | None = None,
    *,
    rows: tuple[Row, ...] | None = None,
) -> date:
    first_day = (
        first_capacity_day(configuration.plant_id)
        if rows is None
        else (rows[0].first_day if rows else None)
    )
    first = max(today - MAX_HISTORY, first_day) if first_day is not None else today
    binding = configuration.binding
    if binding is not None and binding.installation_date is not None:
        first = max(first, binding.installation_date)
    if meter_starts_at is not None:
        first = max(first, _first_full_meter_day(meter_starts_at, ZoneInfo(configuration.timezone)))
    return first


def _historical_limit(
    configuration: PlantConfiguration,
    today: date,
    meter_starts_at: datetime | None = None,
    *,
    rows: tuple[Row, ...] | None = None,
) -> date:
    first = _evidence_floor(configuration, today, meter_starts_at, rows=rows)
    if configuration.revision > 1:
        zone = ZoneInfo(configuration.timezone)
        first = max(first, configuration.created_at.astimezone(zone).date())
    return first


def reference_evidence_exists(configuration: PlantConfiguration, now: datetime) -> bool:
    """Whether the measured production a benchmark needs exists, read as record_outage_reference
    reads it: before the configuration began, but never before a replacement meter's first full
    day."""
    zone = configuration.timezone
    today = now.astimezone(ZoneInfo(zone)).date()
    first = _evidence_floor(
        configuration, today, _meter_identity(configuration).replacement_starts_at
    )
    if first >= today:
        return False
    start, end = local_day_bounds(first, zone)[0], local_day_bounds(today, zone)[0]
    measured = measured_hours(select_measurements(configuration, start, end, now)[0])
    valid = {hour: row.value_mwh for hour, row in measured.items() if row.value_mwh is not None}
    weeks = {iso_week_start(hour) for hour in valid}
    return coverage_suffices(len(valid), len(weeks), fsum(valid.values()))


def _steering_decision(
    configuration: PlantConfiguration, identity: int | None, rows: Sequence[Row]
) -> OutageReferenceDecision | None:
    """The newest decision of the configuration and meter, while the series it compared are the
    current ones."""
    decision = (
        OutageReferenceDecision.objects.filter(
            configuration_id=configuration.pk, meter_identity_id=identity
        )
        .order_by("-pk")
        .first()
    )
    if decision is None or decision.evidence.get("reference_models") != current_reference_models(
        configuration, rows
    ):
        return None
    return decision


def _series_state(
    configuration: PlantConfiguration, source: str | None, rows: Sequence[Row]
) -> DetectionCheckpoint:
    model = None if source is None else reference_model(configuration, source, rows)
    return {**initial_checkpoint(), "reference_source": source, "reference_model": model}


def _state_matches(state: DetectionCheckpoint, source: str, model: str) -> bool:
    # A checkpoint stored before series were named has no model and never matches.
    return state["reference_source"] == source and state.get("reference_model") == model


def _named_models(models: Mapping[str, str]) -> str:
    named = [
        f"{source.name.lower()}={models[source]}"
        for source in (OutageReferenceSource.SATELLITE, OutageReferenceSource.SOLCAST)
        if source in models
    ]
    return ", ".join(named) or "none"


@transaction.atomic
def record_outage_reference(
    plant_id: int,
    *,
    configuration_id: int,
    meter_identity_id: int | None,
    benchmark: ReferenceBenchmark,
    now: datetime,
) -> OutageReferenceDecision:
    configuration, decision, rows = _record_decision(
        plant_id,
        configuration_id=configuration_id,
        meter_identity_id=meter_identity_id,
        benchmark=benchmark,
        now=now,
    )
    _reconcile_candidates(configuration, decision, rows, timezone.now())
    return decision


def _apply_recorded_decision(
    plant: Plant,
    configuration: PlantConfiguration,
    rows: Sequence[Row],
    identity: int | None,
    meter_starts_at: datetime | None,
    benchmark: ReferenceBenchmark,
    now: datetime,
    *,
    scan: OutageDetectionScan | None = None,
    selection: tuple[OutageReferenceSource, dict[str, object]] | None = None,
) -> OutageReferenceDecision:
    """Validate and apply a reference decision while the caller holds the Region -> Plant locks."""
    source, evidence = benchmark.selection(now) if selection is None else selection
    if benchmark.scope_sha256 != scope_digest(plant.pk, configuration.pk, identity):
        raise ValidationError(
            "The outage benchmark report belongs to a different measurement scope."
        )
    current_models = current_reference_models(configuration, rows)
    if benchmark.reference_models != current_models:
        raise ValidationError(
            "The outage benchmark compared other reference series than the plant's current "
            f"ones: expected {_named_models(current_models)}; the report names "
            f"{_named_models(benchmark.reference_models)}."
        )
    if meter_starts_at is not None:
        zone = ZoneInfo(configuration.timezone)
        first_day = _first_full_meter_day(meter_starts_at, zone)
        first_hour, _ = local_day_bounds(first_day, zone.key)
        if benchmark.holdout_start < first_hour:
            raise ValidationError(
                "The holdout begins before the replacement meter's first full day."
            )
        if benchmark.fit_through < first_hour:
            raise ValidationError("The fit ends before the replacement meter's first full day.")
    current = _steering_decision(configuration, identity, rows)
    model = current_models[source]
    if current is not None and current.source == source and current.evidence == evidence:
        existing_scan = (
            scan
            if scan is not None
            else OutageDetectionScan.objects.select_for_update().filter(plant=plant).first()
        )
        if existing_scan is not None and not _scan_holds_series(
            existing_scan, configuration.pk, identity, source, model
        ):
            _restart_scan(existing_scan, configuration, identity, rows, now, actor_id=None)
        return current
    if OutageReferenceDecision.objects.filter(
        configuration_id=configuration.pk,
        meter_identity_id=identity,
        evidence__benchmark_id=benchmark.identifier,
    ).exists():
        raise ValidationError("An outage benchmark identifier cannot replace a recorded decision.")
    decision = OutageReferenceDecision.objects.create(
        configuration=configuration, meter_identity_id=identity, source=source, evidence=evidence
    )
    if scan is None:
        scan, _ = OutageDetectionScan.objects.select_for_update().get_or_create(
            plant=plant, defaults={"configuration": configuration, "next_scan_at": now}
        )
    series_kept = _scan_holds_series(scan, configuration.pk, identity, source, model)
    if current is not None and current.source == source and series_kept:
        return decision
    if not series_kept or (current is None and meter_starts_at is not None):
        _restart_scan(scan, configuration, identity, rows, now, actor_id=None)
        return decision
    scan.checkpoint = {**scan.checkpoint, "generation": uuid4().hex}
    scan.next_scan_at = now
    scan.claimed_until = None
    scan.data_status = DetectionDataStatus.PENDING
    scan.save()
    return decision


def _record_decision(
    plant_id: int,
    *,
    configuration_id: int,
    meter_identity_id: int | None,
    benchmark: ReferenceBenchmark,
    now: datetime,
) -> tuple[PlantConfiguration, OutageReferenceDecision, tuple[Row, ...]]:
    """The plant's locked current configuration and its steering decision once recorded."""
    selected = benchmark.selection(now)
    region_id = Plant.objects.values_list("region_id", flat=True).get(pk=plant_id)
    Region.objects.select_for_update().filter(pk=region_id).first()
    plant = _eligible_plants().select_for_update(of=("self",)).get(pk=plant_id)
    configuration = cast(PlantConfiguration, plant.current_configuration)
    rows = capacity_rows(current_capacity(plant.pk))
    meter = _meter_identity(configuration)
    identity, meter_starts_at = meter.identity, meter.replacement_starts_at
    if configuration.pk != configuration_id or identity != meter_identity_id:
        raise ValidationError(
            "The outage benchmark no longer matches the plant configuration or meter."
        )
    decision = _apply_recorded_decision(
        plant,
        configuration,
        rows,
        identity,
        meter_starts_at,
        benchmark,
        now,
        selection=selected,
    )
    return configuration, decision, rows


def _evaluated_scope(
    configuration: PlantConfiguration,
    decision: OutageReferenceDecision | None,
    rows: Sequence[Row],
) -> CandidateScope | None:
    if decision is None:
        return None
    return CandidateScope(
        configuration.pk,
        decision.meter_identity_id,
        decision.source,
        reference_model(configuration, decision.source, rows),
    )


def _reconcile_candidates(
    configuration: PlantConfiguration,
    decision: OutageReferenceDecision | None,
    rows: Sequence[Row],
    now: datetime,
) -> None:
    withdraw_unbacked_candidates(
        configuration.plant_id,
        built=current_reference_series(configuration.plant_id),
        evaluated=_evaluated_scope(configuration, decision, rows),
        now=now,
    )


def _scope_matches(scan: OutageDetectionScan, configuration_id: int, identity: int | None) -> bool:
    checkpoint = cast(StoredCheckpoint, scan.checkpoint)
    return scan.configuration_id == configuration_id and (
        checkpoint.get("meter_identity") == identity
    )


def _scan_holds_series(
    scan: OutageDetectionScan, configuration_id: int, identity: int | None, source: str, model: str
) -> bool:
    if not _scope_matches(scan, configuration_id, identity):
        return False
    state = cast(StoredCheckpoint, scan.checkpoint).get("detector", initial_checkpoint())
    return _state_matches(state, source, model)


def _history_start(
    configuration: PlantConfiguration, now: datetime, meter_identity: int | None
) -> tuple[date, date]:
    today = now.astimezone(ZoneInfo(configuration.timezone)).date()
    starts_at = None
    if meter_identity is not None:
        revision, connected_at = EpiasConnectionRevision.objects.values_list(
            "revision", "connected_at"
        ).get(pk=meter_identity)
        starts_at = _replacement_starts_at(revision, connected_at)
    return _historical_limit(configuration, today, starts_at), today


@transaction.atomic
def request_outage_rescan(access: Platform, plant_id: int, *, reason: str, now: datetime) -> date:
    actor = User.objects.select_for_update(no_key=True).get(pk=access.user.pk)
    require_platform_admin(actor)
    if not reason.strip():
        raise ValidationError("A reason is required.")
    plant = _eligible_plants().select_for_update(of=("self",)).get(pk=plant_id)
    configuration = cast(PlantConfiguration, plant.current_configuration)
    scan, _ = OutageDetectionScan.objects.select_for_update().get_or_create(
        plant=plant, defaults={"configuration": configuration, "next_scan_at": now}
    )
    meter = _checkpoint_meter(scan, configuration, _meter_identity(configuration))
    first, today = _history_start(configuration, now, meter)
    if first >= today:
        raise ValidationError("No completed day to check for this plant.")
    rows = capacity_rows(current_capacity(plant.pk))
    _restart_scan(scan, configuration, meter, rows, now, actor_id=actor.pk)
    record_plant_event(
        PlantEventAction.OUTAGE_HISTORY_RECHECKED,
        plant_id=plant.pk,
        actor=actor,
        details={"first_day": first.isoformat(), "reason": reason.strip()},
    )
    return first


def recheck_capacity_history(plant: Plant, first_day: date, now: datetime) -> None:
    scan = OutageDetectionScan.objects.select_for_update().filter(plant=plant).first()
    configuration = plant.current_configuration
    if scan is None or configuration is None or not has_scanned(scan, configuration.pk, first_day):
        return
    meter = _checkpoint_meter(scan, configuration, _meter_identity(configuration))
    rows = capacity_rows(current_capacity(plant.pk))
    _restart_scan(scan, configuration, meter, rows, now, actor_id=None)


def _restart_scan(
    scan: OutageDetectionScan,
    configuration: PlantConfiguration,
    identity: int | None,
    rows: Sequence[Row],
    now: datetime,
    *,
    actor_id: int | None,
) -> None:
    """Leave the scan as a fresh one would start: nothing it found or learned before is kept."""
    first, today = _history_start(configuration, now, identity)
    retired_at = timezone.now()
    # Every restart pays an owed one: the cards it hid go with it, whichever scope is seeded.
    pay_owed_restart(scan, retired_at)
    # Read after the plant lock: a publication committed while the caller waited precedes it.
    retire_scan_results(
        scan.plant_id,
        configuration_id=configuration.pk,
        meter_identity_id=identity,
        retired_at=retired_at,
    )
    decision = _steering_decision(configuration, identity, rows)
    scan.configuration = configuration
    scan.processed_through = first - DAY if first <= today else None
    scan.scanned_from = first if first <= today else None
    scan.last_usable_at = None
    scan.evaluated_at = None
    scan.data_status = DetectionDataStatus.PENDING
    scan.claimed_until = None
    scan.next_scan_at = now
    scan.checkpoint = StoredCheckpoint(
        detector=_series_state(configuration, None if decision is None else decision.source, rows),
        meter_identity=identity,
        generation=uuid4().hex,
        requested_by_id=actor_id,
    )
    scan.save()


@transaction.atomic
def _claim(scan_id: int, now: datetime | None = None) -> ScanClaim | None:
    plant_id = (
        OutageDetectionScan.objects.filter(pk=scan_id).values_list("plant_id", flat=True).first()
    )
    if plant_id is None:
        return None
    plant = (
        _eligible_plants()
        .select_for_update(of=("self",))
        .filter(pk=plant_id)
        .select_related("current_configuration")
        .first()
    )
    if plant is None or (configuration := plant.current_configuration) is None:
        return None
    scan = OutageDetectionScan.objects.select_for_update().get(pk=scan_id, plant=plant)
    if now is None:
        # Read once after the locks: every snapshot a collection job published under the
        # plant lock before this instant is available by it.
        now = timezone.now()
    if (
        scan.claimed_until is not None and scan.claimed_until > now
    ) or scan.next_scan_at > now + DISPATCH_RESERVATION:
        return None
    if (
        plant.region.tenant.is_internal
        and _due_scans(now).filter(plant__region__tenant__is_internal=False).exists()
    ):
        scan.next_scan_at = now
        scan.save(update_fields=("next_scan_at",))
        return None
    zone = ZoneInfo(configuration.timezone)
    today = now.astimezone(zone).date()
    meter = _meter_identity(configuration)
    checkpoint = cast(StoredCheckpoint, scan.checkpoint)
    identity = _checkpoint_meter(scan, configuration, meter)
    capacity = current_capacity(plant.pk)
    rows = capacity_rows(capacity)
    if scan.restart_owed_from is not None:
        _restart_scan(scan, configuration, identity, rows, now, actor_id=None)
        checkpoint = cast(StoredCheckpoint, scan.checkpoint)
    decision = _steering_decision(configuration, identity, rows)
    _reconcile_candidates(configuration, decision, rows, now)
    if meter.identity is None and identity is not None:
        # The meter is away: scanning without it would start the history over.
        scan.next_scan_at = now + RECHECK
        scan.save(update_fields=("next_scan_at",))
        return None
    meter_starts_at = meter.replacement_starts_at
    same_scope = (
        configuration.pk == scan.configuration_id and checkpoint.get("meter_identity") == identity
    )
    source = None if decision is None else OutageReferenceSource(decision.source)
    previous = scan.processed_through if same_scope else None
    usable = scan.last_usable_at if same_scope else None
    state = checkpoint.get("detector", initial_checkpoint()) if same_scope else initial_checkpoint()
    if source is not None and not _state_matches(
        state, source, reference_model(configuration, source, rows)
    ):
        state = _series_state(configuration, source, rows)
        previous = None
        usable = None
    first = _historical_limit(configuration, today, meter_starts_at, rows=rows)
    if previous is not None:
        first = max(first, previous + DAY)
    last = min(today - DAY, first + (MAX_BATCH_DAYS - 1) * DAY)
    lease_end = now + LEASE
    scan.claimed_until = lease_end
    scan.save(update_fields=("claimed_until",))
    link = EpiasConnection.objects.filter(plant=plant).first()
    window = (
        (
            local_day_bounds(first, configuration.timezone)[0],
            local_day_bounds(last, configuration.timezone)[1],
        )
        if first <= last
        else None
    )
    revision_ids = _incident_revision_ids(plant.pk, window)
    inputs = detection_inputs(pinned_incidents(plant.pk, list(revision_ids)))
    return ScanClaim(
        scan_id=scan.pk,
        configuration=configuration,
        capacity_id=capacity.pk,
        capacity_rows=rows,
        capacity_in_service=capacity_in_service(rows, inputs.partial, configuration.timezone),
        lease_end=lease_end,
        generation=checkpoint.get("generation"),
        requested_by_id=checkpoint.get("requested_by_id"),
        start_day=first,
        end_day=last,
        today=today,
        measured_identity=identity,
        previous=previous,
        last_usable_at=usable,
        state=state,
        reference_source=source,
        measured_activation=None if link is None else (link.revision, link.enabled),
        measured_at=now,
        collecting=(
            expected_meter_delivery_days(link, configuration, first, last, now)
            if identity is not None and link is not None
            else frozenset()
        ),
        incident_window=window,
        incident_revision_ids=revision_ids,
        detection_inputs=inputs,
    )


def _incident_revision_ids(
    plant_id: int, window: tuple[datetime, datetime] | None
) -> tuple[int, ...]:
    """Under the plant lock, with no time cutoff: every committed outage write is read."""
    return () if window is None else current_incident_revision_ids(plant_id, *window)


def _satellite(claim: ScanClaim, start: datetime, end: datetime) -> SatelliteSeries | None:
    request = satellite_request(claim.configuration, start, end)
    if request is None:
        return None
    try:
        return fetch_satellite(request, configured_access(), now=timezone.now)
    except OpenMeteoError as error:
        log_failure(
            logger,
            "outage_satellite_source_unavailable",
            error,
            code=error.code,
        )
        if error.retryable:
            raise
        return None


def _source_status(
    hours: tuple[DetectionHour, ...], recorded_outage: Callable[[DetectionHour], bool]
) -> DetectionDataStatus:
    if not hours:
        return DetectionDataStatus.INSUFFICIENT_SUPPORT
    unread = [hour for hour in hours if hour.valid_actual is None]
    missing = (
        DetectionDataStatus.RECORDED_OUTAGE
        if all(map(recorded_outage, unread))
        else DetectionDataStatus.MISSING_PRODUCTION
    )
    if len(unread) == len(hours):
        return missing
    if not all(hour.reference for hour in hours):
        return DetectionDataStatus.MISSING_REFERENCE
    if unread:
        return missing
    return DetectionDataStatus.INSUFFICIENT_SUPPORT


def _hidden_hour(inputs: DetectionInputs) -> Callable[[DetectionHour], bool]:
    """Whether one span of a full or unknown-effect record covers the whole hour."""
    return lambda hour: any(
        start <= hour.starts_at and (end is None or hour.ends_at <= end)
        for start, end in inputs.hidden
    )


def _day_iterator(start: date, end: date) -> Iterable[date]:
    return (start + offset * DAY for offset in range((end - start).days + 1))


def _collect(
    claim: ScanClaim, source: OutageReferenceSource, start: datetime, end: datetime, now: datetime
) -> ReferenceHours:
    if source == OutageReferenceSource.SOLCAST:
        return ReferenceHours(
            solcast_hours(
                claim.configuration,
                start,
                end,
                now,
                claim.capacity_in_service,
                claim.capacity_rows,
            ),
            None,
        )
    return ReferenceHours({}, _satellite(claim, start, end))


def _attach_scope(
    signal: OutageSignal, claim: ScanClaim, references: ReferenceHours, model: str
) -> OutageSignal:
    configuration = claim.configuration
    source = signal.evidence.get("reference_source")
    evidence = {
        **signal.evidence,
        "configuration_id": configuration.pk,
        "measurement_basis": configuration.measurement_basis,
        "reference_model": model,
        "meter_identity_revision_id": claim.measured_identity,
    }
    if source == SATELLITE_SOURCE and references.satellite is not None:
        satellite = references.satellite
        evidence["satellite_grid"] = [satellite.latitude, satellite.longitude]
    return replace(signal, evidence=evidence)


def _open_short_stops(claim: ScanClaim, scope: CandidateScope) -> list[OutageSignal]:
    configuration = claim.configuration
    # Only stops on days this scan has passed.
    rows = OutageCandidate.objects.filter(
        plant_id=configuration.plant_id,
        kind=OutageCandidateKind.SHORT_STOP,
        review_status=OutageReviewStatus.PENDING,
        retired_at__isnull=True,
        ends_at__isnull=True,
        observed_through__lte=local_day_bounds(claim.start_day, configuration.timezone)[0],
        **scope.lookups(),
    ).order_by("-observed_through", "-pk")[:MAX_BATCH_DAYS]
    return [
        OutageSignal(
            "short_stop",
            row.starts_at,
            None,
            row.observed_through,
            row.severity,
            row.actual_mwh,
            row.expected_mwh,
            cast(SignalStatus, row.status),
            row.evidence,
            row.algorithm_version,
        )
        for row in rows
    ]


def evaluate_claim(claim: ScanClaim, now: datetime) -> ScanResult:
    configuration = claim.configuration
    current = in_force(claim.capacity_rows, claim.today)
    cap = power_limit(configuration, current) if current is not None else None
    if cap is None or cap <= 0 or current is None:
        return ScanResult(
            [],
            claim.end_day,
            claim.last_usable_at,
            claim.state,
            DetectionDataStatus.UNSUPPORTED_CONFIGURATION,
            None,
        )
    if claim.start_day <= claim.end_day:
        for day in _day_iterator(claim.start_day, claim.end_day):
            day_row = in_force(claim.capacity_rows, day)
            day_cap = power_limit(configuration, day_row) if day_row is not None else None
            if day_cap is None or day_cap <= 0:
                return ScanResult(
                    [],
                    claim.end_day,
                    claim.last_usable_at,
                    claim.state,
                    DetectionDataStatus.UNSUPPORTED_CONFIGURATION,
                    None,
                )
    source = claim.reference_source
    if source is None:
        return ScanResult(
            [],
            claim.previous,
            claim.last_usable_at,
            claim.state,
            DetectionDataStatus.REFERENCE_UNVERIFIED,
            None,
        )
    model = reference_model(configuration, source, claim.capacity_rows)
    state = claim.state
    signals: list[OutageSignal] = []
    processed, usable = claim.previous, claim.last_usable_at
    status = DetectionDataStatus.PENDING
    bounds: tuple[datetime, datetime] | None = None
    references = ReferenceHours({}, None)
    awaiting_recovery = _open_short_stops(
        claim, CandidateScope(configuration.pk, claim.measured_identity, source, model)
    )
    hidden = _hidden_hour(claim.detection_inputs)
    if claim.start_day <= claim.end_day:
        zone = configuration.timezone
        start = local_day_bounds(claim.start_day, zone)[0]
        end = local_day_bounds(claim.end_day, zone)[1]
        measured = measured_hours(
            select_measurements(
                configuration,
                start,
                end,
                now,
                incident_revision_ids=list(claim.incident_revision_ids),
                marks_outage=hides_detection_hours,
            )[0]
        )
        if any(row.value_mwh is not None for row in measured.values()):
            try:
                references = _collect(claim, source, start, end, now)
            except OpenMeteoError:
                return ScanResult(
                    [],
                    claim.previous,
                    claim.last_usable_at,
                    claim.state,
                    DetectionDataStatus.PENDING,
                    None,
                )
        for day in _day_iterator(claim.start_day, claim.end_day):
            in_service = covering(claim.capacity_in_service, day)
            day_cap = cast(float, power_limit(configuration, covering(claim.capacity_rows, day)))
            hours = comparable_day(
                configuration,
                day,
                measured,
                references,
                source=source,
                dc_capacity_mw=in_service.dc_mw,
                rows=claim.capacity_rows,
            )
            if day in claim.collecting and any(
                hour.actual_mwh is None
                and not measured.get(hour.starts_at, PowerEvidence(None)).excluded
                and not hidden(hour)
                for hour in hours
            ):
                # A job of the meter period may still add this day's readings.
                status = DetectionDataStatus.MISSING_PRODUCTION
                break
            baseline = state["baseline"]
            daily = (
                daily_comparison(
                    day,
                    hours,
                    factor=1.0 if baseline is None else baseline["factor"],
                    dc_mw=in_service.dc_mw,
                    cap_mw=day_cap,
                )
                if all(hour.reference for hour in hours)
                else None
            )
            stops = short_stops(
                day,
                hours,
                baseline,
                dc_mw=in_service.dc_mw,
                cap_mw=day_cap,
                as_of=now,
                reference_source=source,
                in_service_share=in_service.dc_mw
                / covering(claim.capacity_rows, day).dc_capacity_mw,
            )
            good = [hour for hour in hours if hour.reference and hour.valid_actual is not None]
            if stops:
                for pending in awaiting_recovery:
                    continuation = continue_stop(pending, stops[0], day)
                    if continuation is not None:
                        stops[0] = continuation
                        awaiting_recovery.remove(pending)
                        break
            for pending in tuple(awaiting_recovery):
                recovered_stop = recover_stop(
                    pending,
                    day,
                    hours,
                    dc_mw=in_service.dc_mw,
                    cap_mw=day_cap,
                    as_of=pending.observed_through,
                )
                if recovered_stop.ends_at is not None:
                    signals.append(recovered_stop)
                    awaiting_recovery.remove(pending)
            awaiting_recovery.extend(stop for stop in stops if stop.ends_at is None)
            if daily is not None or stops:
                state, recovered = advance_derating(state, day, daily)
                signals.extend(stops)
                if recovered is not None:
                    signals.append(recovered)
                usable = good[-1].ends_at
                bounds = (good[0].starts_at if bounds is None else bounds[0], usable)
                status = DetectionDataStatus.AVAILABLE
            else:
                status = _source_status(hours, hidden)
                if claim.today - day <= RECENT_RETRY_DAYS and status in (
                    DetectionDataStatus.MISSING_PRODUCTION,
                    DetectionDataStatus.MISSING_REFERENCE,
                    DetectionDataStatus.RECORDED_OUTAGE,
                ):
                    break
            processed = day
    for pending in awaiting_recovery:
        stale = recover_stop(
            pending, claim.today, (), dc_mw=current.dc_capacity_mw, cap_mw=cap, as_of=now
        )
        if stale != pending:
            signals.append(stale)
    active = open_derating(state, now)
    if active is not None:
        signals.append(active)
    return ScanResult(
        [_attach_scope(signal, claim, references, model) for signal in signals],
        processed,
        usable,
        state,
        status,
        bounds,
    )


def _evidence_end(signal: OutageSignal) -> datetime:
    recovery = signal.evidence.get("recovery")
    if recovery is None:
        return signal.ends_at or signal.observed_through
    bounds = cast(dict[str, str], recovery)
    return datetime.fromisoformat(bounds.get("ends") or bounds["observed_through"])


@transaction.atomic
def _publish(claim: ScanClaim, result: ScanResult, now: datetime) -> None:
    configuration = claim.configuration
    plant = (
        _eligible_plants().select_for_update(of=("self",)).filter(pk=configuration.plant_id).first()
    )
    if plant is None:
        return
    scan = OutageDetectionScan.objects.select_for_update().get(pk=claim.scan_id, plant=plant)
    if (
        scan.claimed_until != claim.lease_end
        or now >= claim.lease_end
        or scan.checkpoint.get("generation") != claim.generation
    ):
        return
    capacity = latest_capacity(plant.pk)
    if (
        capacity is None
        or capacity.pk != claim.capacity_id
        or plant.current_configuration_id != configuration.pk
        or _meter_identity(configuration).identity != claim.measured_identity
        or _activation(plant) != claim.measured_activation
        # Read under the plant lock every outage write takes: a write it waited for is seen.
        or scan.restart_owed_from is not None
        or _incident_revision_ids(plant.pk, claim.incident_window) != claim.incident_revision_ids
    ):
        scan.claimed_until = None
        scan.next_scan_at = now
        scan.save(update_fields=("claimed_until", "next_scan_at"))
        return
    if result.signals:
        start = min(signal.starts_at for signal in result.signals)
        end = max(map(_evidence_end, result.signals))
        if result.evaluated_bounds is not None:
            start = min(start, result.evaluated_bounds[0])
            end = max(end, result.evaluated_bounds[1])
        sync_signals(
            plant.pk,
            signals=result.signals,
            evaluated_at=now,
            evidence_start=start,
            evidence_end=end,
        )
    behind = result.processed_through == claim.end_day and claim.end_day < claim.today - DAY
    scan.configuration = configuration
    if claim.previous is None and result.processed_through is not None:
        scan.scanned_from = claim.start_day
    scan.processed_through = result.processed_through
    scan.last_usable_at = result.last_usable_at
    scan.evaluated_at = now
    # Until the replay reaches yesterday the list keeps saying past days are being checked.
    if result.status != DetectionDataStatus.PENDING and not behind:
        scan.data_status = result.status
    scan.checkpoint = StoredCheckpoint(
        detector=result.state,
        meter_identity=claim.measured_identity,
        generation=claim.generation,
        requested_by_id=claim.requested_by_id,
    )
    scan.claimed_until = None
    scan.next_scan_at = now + (CATCHUP if behind else RECHECK)
    scan.save()


def _activation(plant: Plant) -> tuple[int, bool] | None:
    return EpiasConnection.objects.filter(plant=plant).values_list("revision", "enabled").first()


def deliver_outage_detection(scan_id: int) -> None:
    if update_windows(timezone.now(), LEASE):
        return
    claim = _claim(scan_id)
    if claim is not None:
        result = evaluate_claim(claim, cast(datetime, claim.measured_at))
        _publish(claim, result, timezone.now())
