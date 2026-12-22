import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime
from typing import cast
from uuid import uuid4
from zoneinfo import ZoneInfo

from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import F, Q, QuerySet
from django.utils import timezone
from dramatiq import Actor

from pyracast.accounts.authorization import Platform, require_platform_admin
from pyracast.accounts.fairness import preferred
from pyracast.background.deadlines import DISPATCH_RESERVATION, LEASE
from pyracast.background.failures import log_failure, queue_full
from pyracast.hosted_weather.models import Usage
from pyracast.incidents.candidate_retirement import CandidateScope
from pyracast.incidents.candidates import sync_signals
from pyracast.incidents.capacity_in_service import capacity_in_service, detection_inputs
from pyracast.incidents.detection_state import (
    DetectionDataStatus,
    OutageDetectionScan,
    OutageReferenceDecision,
    OutageReferenceSource,
    has_scanned,
)
from pyracast.incidents.evidence import current_incident_revision_ids, pinned_incidents
from pyracast.incidents.models import OutageCandidate, OutageCandidateKind, OutageReviewStatus
from pyracast.irradiance import local_day_bounds
from pyracast.metering.models import EpiasConnection, EpiasConnectionRevision
from pyracast.metering.subscriptions import expected_meter_delivery_days
from pyracast.method_forecasts.outage_reference_benchmark import scope_digest
from pyracast.method_forecasts.outage_reference_runtime import (
    CATCHUP,
    DAY,
    MAX_BATCH_DAYS,
    RECENT_RETRY_DAYS,
    ClaimLostError,
    OutageBenchmark,
    OutageMeter,
    SatelliteCapReachedError,
    StoredCheckpoint,
    advance_outage_reference,
    cached_satellite_series,
    cap_supported,
    clear_unresolved_fields,
    debit_satellite_attempt,
    evidence_floor,
    historical_limit,
    meter_identity,
    prune_cached_batches,
)
from pyracast.method_forecasts.outage_reference_runtime import (
    RECHECK as RECHECK,
)
from pyracast.method_forecasts.outage_reference_runtime import (
    ScanClaim as ScanClaim,
)
from pyracast.method_forecasts.outage_reference_runtime import day_iterator as _day_iterator
from pyracast.method_forecasts.outage_reference_runtime import eligible_plants as _eligible_plants
from pyracast.method_forecasts.outage_reference_runtime import (
    first_full_meter_day as _first_full_meter_day,
)
from pyracast.method_forecasts.outage_reference_runtime import hidden_hour as _hidden_hour
from pyracast.method_forecasts.outage_reference_runtime import plant_activation as _activation
from pyracast.method_forecasts.outage_reference_runtime import (
    reconcile_candidates as _reconcile_candidates,
)
from pyracast.method_forecasts.outage_reference_runtime import (
    replacement_starts_at as _replacement_starts_at,
)
from pyracast.method_forecasts.outage_reference_runtime import restart_scan as _restart_scan
from pyracast.method_forecasts.outage_reference_runtime import series_state as _series_state
from pyracast.method_forecasts.outage_reference_runtime import state_matches as _state_matches
from pyracast.method_forecasts.outage_reference_runtime import (
    steering_decision as _steering_decision,
)
from pyracast.method_forecasts.outage_sources import (
    PowerEvidence,
    ReferenceHours,
    comparable_day,
    current_reference_models,
    measured_hours,
    reference_model,
    satellite_request,
    solcast_hours,
)
from pyracast.openmeteo.access import configured_access
from pyracast.openmeteo.client import OpenMeteoError
from pyracast.openmeteo.satellite import SATELLITE_SOURCE, SatelliteSeries
from pyracast.plants.capacity import (
    Row,
    capacity_rows,
    covering,
    current_capacity,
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

from .weather_requests import fetch_outage_satellite, morning_forecast_active

fetch_satellite = fetch_outage_satellite
_historical_limit = historical_limit
_meter_identity = meter_identity

logger = logging.getLogger(__name__)
DISPATCH_LIMIT = 12


@dataclass(frozen=True, slots=True)
class ScanResult:
    signals: list[OutageSignal]
    processed_through: date | None
    last_usable_at: datetime | None
    state: DetectionCheckpoint
    status: DetectionDataStatus
    evaluated_bounds: tuple[datetime, datetime] | None
    next_scan_at: datetime | None = None


def _due_scans(now: datetime) -> QuerySet[OutageDetectionScan]:
    return OutageDetectionScan.objects.filter(
        active_plant("plant__"),
        approved_at_current_revision("plant__region__"),
        plant__current_configuration__region_revision=F("plant__region__approved_revision"),
        next_scan_at__lte=now,
    ).filter(Q(claimed_until__isnull=True) | Q(claimed_until__lte=now))


def dispatch_outage_detection(actor: Actor[[int], None], *, now: datetime) -> int:
    if morning_forecast_active(now, LEASE) or queue_full(actor, logger):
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


def _checkpoint_meter(
    scan: OutageDetectionScan, configuration: PlantConfiguration, meter: OutageMeter
) -> int | None:
    """While the meter is away the scan keeps the meter it was scanning, so a restart in the
    gap waits for that meter instead of starting over without one."""
    stored = cast(StoredCheckpoint, scan.checkpoint).get("meter_identity")
    if meter.identity is None and scan.configuration_id == configuration.pk:
        return stored
    return meter.identity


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
    benchmark: OutageBenchmark,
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
    benchmark: OutageBenchmark,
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
        if existing_scan is not None:
            if not _scan_holds_series(existing_scan, configuration.pk, identity, source, model):
                _restart_scan(existing_scan, configuration, identity, rows, now, actor_id=None)
            elif cleared := clear_unresolved_fields(existing_scan):
                existing_scan.save(update_fields=cleared)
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
        if cleared := clear_unresolved_fields(scan):
            scan.save(update_fields=cleared)
        return decision
    if not series_kept or (current is None and meter_starts_at is not None):
        _restart_scan(scan, configuration, identity, rows, now, actor_id=None)
        return decision
    clear_unresolved_fields(scan)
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
    benchmark: OutageBenchmark,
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


def recheck_capacity_history(
    plant: Plant,
    first_day: date | None,
    now: datetime,
    *,
    models_changed: bool = False,
) -> None:
    scan = OutageDetectionScan.objects.select_for_update().filter(plant=plant).first()
    configuration = plant.current_configuration
    if configuration is None or (scan is None and not models_changed):
        return
    meter_info = _meter_identity(configuration)
    rows = capacity_rows(current_capacity(plant.pk))
    meter = (
        _checkpoint_meter(scan, configuration, meter_info)
        if scan is not None
        else meter_info.identity
    )
    decision = _steering_decision(configuration, meter, rows)
    if models_changed:
        _reconcile_candidates(configuration, decision, rows, now)
    if scan is None:
        return
    if first_day is not None and has_scanned(scan, configuration.pk, first_day):
        _restart_scan(scan, configuration, meter, rows, now, actor_id=None)
        return
    today = now.astimezone(ZoneInfo(configuration.timezone)).date()
    if models_changed:
        if scan.restart_owed_from is not None:
            clear_unresolved_fields(scan)
            scan.data_status = DetectionDataStatus.PENDING
            scan.checkpoint = {**scan.checkpoint, "generation": uuid4().hex}
            scan.claimed_until = None
            scan.next_scan_at = now
            scan.save()
            return
        if decision is not None:
            _restart_scan(scan, configuration, meter, rows, now, actor_id=None)
            return
        clear_unresolved_fields(scan)
        cap_first = evidence_floor(
            configuration, today, meter_info.replacement_starts_at, rows=rows
        )
        supported = cap_supported(configuration, rows, today, cap_first, today - DAY)
        scan.configuration = configuration
        scan.processed_through = None
        scan.scanned_from = None
        scan.last_usable_at = None
        scan.evaluated_at = None
        scan.data_status = (
            DetectionDataStatus.REFERENCE_UNVERIFIED
            if supported
            else DetectionDataStatus.UNSUPPORTED_CONFIGURATION
        )
        scan.checkpoint = StoredCheckpoint(
            detector=_series_state(configuration, None, rows),
            meter_identity=meter,
            generation=uuid4().hex,
            requested_by_id=None,
        )
        work = dict(scan.reference_work)
        work.pop("replay_open", None)
        scan.reference_work = work
        scan.claimed_until = None
        scan.next_scan_at = now
        scan.save()
        return
    if scan.data_status == DetectionDataStatus.UNSUPPORTED_CONFIGURATION:
        cap_first = (
            evidence_floor(configuration, today, meter_info.replacement_starts_at, rows=rows)
            if decision is None
            else historical_limit(configuration, today, meter_info.replacement_starts_at, rows=rows)
        )
        if scan.restart_owed_from is None and cap_supported(
            configuration, rows, today, cap_first, today - DAY
        ):
            scan.data_status = (
                DetectionDataStatus.PENDING
                if decision is not None
                else DetectionDataStatus.REFERENCE_UNVERIFIED
            )
            scan.evaluated_at = None
            scan.checkpoint = {**scan.checkpoint, "generation": uuid4().hex}
            if decision is not None and cap_first < today:
                scan.reference_work = {**scan.reference_work, "replay_open": True}
            scan.claimed_until = None
            scan.next_scan_at = now
            scan.save()
            return
        scan.next_scan_at = now
        scan.save(update_fields=("next_scan_at",))
        return
    if scan.data_status == DetectionDataStatus.REFERENCE_UNVERIFIED or bool(
        scan.reference_unresolved_reason
    ):
        scan.next_scan_at = now
        scan.save(update_fields=("next_scan_at",))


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
    # Production calls _claim with now=None; direct tests may pass a morning fixture clock.
    respect_morning = now is None
    if now is None:
        # Read once after the locks: every snapshot a collection job published under the
        # plant lock before this instant is available by it.
        now = timezone.now()
    if respect_morning and morning_forecast_active(now, LEASE):
        return None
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
    replay_open = bool(scan.reference_work.get("replay_open"))
    opened_replay = (
        source is not None
        and first <= last
        and not replay_open
        and (previous is None or last < today - DAY or (today - DAY - first) > RECENT_RETRY_DAYS)
    )
    if opened_replay:
        replay_open = True
        scan.reference_work = {**scan.reference_work, "replay_open": True}
    lease_end = now + LEASE
    scan.claimed_until = lease_end
    scan.save(
        update_fields=("claimed_until", "reference_work") if opened_replay else ("claimed_until",)
    )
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
        meter_starts_at=meter_starts_at,
        reference_unresolved_reason=scan.reference_unresolved_reason,
        reference_unresolved_configuration_id=scan.reference_unresolved_configuration_id,
        reference_unresolved_meter_id=scan.reference_unresolved_meter_id,
        reference_unresolved_models=dict(scan.reference_unresolved_models),
        reference_work=dict(scan.reference_work),
        replaying=replay_open if source is not None else False,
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
    cached = cached_satellite_series(
        claim.reference_work, claim.configuration, start, end, claim.today
    )
    if cached is not None:
        return cached
    debit = debit_satellite_attempt(claim, require_unverified=False)
    if debit.status == "cap_reached" and debit.next_scan_at is not None:
        raise SatelliteCapReachedError(debit.next_scan_at)
    if debit.status == "aborted":
        raise ClaimLostError()
    usage = Usage.SATELLITE_BACKFILL if claim.replaying else Usage.SATELLITE
    try:
        return fetch_satellite(
            request,
            configured_access(),
            now=timezone.now,
            usage=usage,
            debit_day=debit.debit_day,
        )
    except OpenMeteoError as error:
        if error.code != "debit_day_changed":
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
            except SatelliteCapReachedError as cap_error:
                return ScanResult(
                    [],
                    claim.previous,
                    claim.last_usable_at,
                    claim.state,
                    DetectionDataStatus.PENDING,
                    None,
                    next_scan_at=cap_error.next_scan_at,
                )
            except OpenMeteoError as error:
                return ScanResult(
                    [],
                    claim.previous,
                    claim.last_usable_at,
                    claim.state,
                    DetectionDataStatus.PENDING,
                    None,
                    next_scan_at=timezone.now() if error.code == "debit_day_changed" else None,
                )
            except ClaimLostError:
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
    compared = bounds is not None
    for pending in awaiting_recovery:
        still_open = recover_stop(
            pending, claim.today, (), dc_mw=current.dc_capacity_mw, cap_mw=cap, as_of=now
        )
        if still_open != pending and (compared or still_open.status == "stale"):
            signals.append(still_open)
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
    caught_up = claim.start_day > claim.end_day or (
        result.processed_through is not None and result.processed_through >= claim.today - DAY
    )
    replay_done = caught_up or result.status == DetectionDataStatus.UNSUPPORTED_CONFIGURATION
    if (caught_up and "batches" in scan.reference_work) or (
        replay_done and scan.reference_work.get("replay_open")
    ):
        work = prune_cached_batches(scan.reference_work) if caught_up else dict(scan.reference_work)
        work.pop("replay_open", None)
        scan.reference_work = work
    scan.checkpoint = StoredCheckpoint(
        detector=result.state,
        meter_identity=claim.measured_identity,
        generation=claim.generation,
        requested_by_id=claim.requested_by_id,
    )
    scan.claimed_until = None
    scan.next_scan_at = (
        result.next_scan_at
        if result.next_scan_at is not None
        else now + (CATCHUP if behind else RECHECK)
    )
    scan.save()


def deliver_outage_detection(scan_id: int) -> None:
    if morning_forecast_active(timezone.now(), LEASE):
        return
    claim = _claim(scan_id)
    if claim is None:
        return
    if claim.reference_source is None:
        advance_outage_reference(
            claim,
            fetch_satellite=fetch_satellite,
            apply_decision=_apply_recorded_decision,
        )
        return
    result = evaluate_claim(claim, cast(datetime, claim.measured_at))
    _publish(claim, result, timezone.now())
