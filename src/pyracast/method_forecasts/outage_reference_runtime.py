import logging
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from hashlib import sha256
from math import fsum, isfinite
from typing import TYPE_CHECKING, Any, Literal, NotRequired, Protocol, TypedDict, cast
from uuid import uuid4
from zoneinfo import ZoneInfo

from astral import Observer
from astral.sun import elevation
from django.db import connection, transaction
from django.db.models import Case, CharField, F, Max, OuterRef, Q, QuerySet, Subquery, Value, When
from django.db.models.functions import Cast, Coalesce, JSONObject
from django.utils import timezone

from pyracast.background.deadlines import DISPATCH_RESERVATION, LEASE
from pyracast.background.failures import log_failure
from pyracast.connections.models import SiteBinding
from pyracast.db import read_snapshot
from pyracast.forecasts.trust import reference_problems
from pyracast.hosted_weather.capacity import account_refusal, admission, capacity
from pyracast.hosted_weather.models import (
    IncidentKind,
    Usage,
    WeatherIncident,
    WeatherService,
    WeatherTerms,
)
from pyracast.incidents.candidate_retirement import (
    CandidateScope,
    pay_owed_restart,
    retire_scan_results,
    withdraw_unbacked_candidates,
)
from pyracast.incidents.capacity_in_service import (
    DatedInService,
    DetectionInputs,
    capacity_in_service,
    detection_inputs,
)
from pyracast.incidents.detection_state import (
    ADVISORY_ONLY_UNRESOLVED_REASONS,
    RULE_UNRESOLVED_REASONS,
    DetectionDataStatus,
    OutageDetectionScan,
    OutageReferenceDecision,
    OutageReferenceSource,
    OutageReferenceUnresolvedReason,
    current_outage_meter_revisions,
)
from pyracast.incidents.evidence import current_incident_revision_ids, pinned_incidents
from pyracast.irradiance import local_day_bounds
from pyracast.metering.meter_periods import current_meter_period_start
from pyracast.metering.models import EpiasConnection, EpiasConnectionRevision
from pyracast.metering.subscriptions import expected_meter_delivery_days
from pyracast.method_forecasts import outage_sources
from pyracast.method_forecasts.assemble import canonical_json
from pyracast.method_forecasts.outage_reference_benchmark import (
    BenchmarkDecided,
    BenchmarkRefused,
    BenchmarkWaiting,
    HistoryDay,
    PairedHistoryDay,
    ReferenceBenchmark,
    SingleSourceBenchmark,
    coverage_suffices,
    evaluate_paired_history,
    evaluate_single_source_history,
    fit_source_history,
    iso_week_start,
    scope_digest,
)
from pyracast.method_forecasts.outage_sources import (
    HALF_HOUR,
    MIN_ELEVATION_DEGREES,
    SOLCAST_SOURCE,
    PowerEvidence,
    ReferenceHours,
    _full_hours,
    current_reference_models,
    current_reference_series,
    measured_hours,
    reference_model,
    satellite_area_supported,
    satellite_request,
    solcast_hours_with_ids,
    solcast_snapshots,
)
from pyracast.method_forecasts.weather_requests import (
    fetch_outage_satellite,
    morning_forecast_active,
)
from pyracast.openmeteo.access import Access, Mode, configured_access
from pyracast.openmeteo.client import Endpoint, ExchangeKind, ExchangeSpec, OpenMeteoError
from pyracast.openmeteo.satellite import (
    ARCHIVE_START,
    HOUR,
    SATELLITE_MODEL,
    SATELLITE_SOURCE,
    SatelliteRequest,
    SatelliteSeries,
)
from pyracast.plants import measurements
from pyracast.plants.capacity import (
    CapacityRowJSON,
    Row,
    capacity_rows,
    capacity_rows_subquery,
    covering,
    current_capacity,
    decode_capacity_rows,
    first_capacity_day,
    in_force,
    latest_capacity,
    local_day,
)
from pyracast.plants.forecasting import power_limit
from pyracast.plants.incident_policy import hides_detection_hours
from pyracast.plants.models import (
    MeasurementBasis,
    Plant,
    PlantCapacity,
    PlantConfiguration,
    ProductionImportJob,
    ProductionImportJobStatus,
    ProductionObservation,
)
from pyracast.plants.observations import manual_observation_scope
from pyracast.plants.outage_signals import (
    SEED_DAYS,
    DetectionCheckpoint,
    DetectionHour,
    comparable_hour,
    initial_checkpoint,
)
from pyracast.plants.transfer import HORIZONTAL_IRRADIANCE_MODEL, satellite_transfer_model
from pyracast.regions.models import Region, approved_at_current_revision

if TYPE_CHECKING:
    from django_stubs_ext import WithAnnotations

logger = logging.getLogger(__name__)

DAY = timedelta(days=1)
MAX_BATCH_DAYS = 11
MAX_HISTORY = timedelta(days=400)
RECENT_RETRY_DAYS = timedelta(days=3)
RECHECK = timedelta(hours=2)
CATCHUP = DISPATCH_RESERVATION + timedelta(seconds=30)
MAX_DAILY_SATELLITE_ATTEMPTS = 40
SATELLITE_FIRST_DAY = ARCHIVE_START.date()

SATELLITE_ACCESS_BLOCKER_CODES = frozenset(
    {
        "invalid_api_key",
        "paid_mode_required",
        "admission_paused",
        "stale_credential_generation",
        "provider_authentication_failed",
        "provider_access_denied",
        "provider_quota_exceeded",
        "no_safe_capacity_bound",
        "request_refused",
        "provider_refused",
    }
)
_QUICK_TRANSIENT_CODES = frozenset(
    {
        "processing_busy",
        "reset_pending",
        "reservation_expired",
        "reservation_changed",
    }
)
_IMPORT_ACTIVE_STATUSES = (
    ProductionImportJobStatus.QUEUED,
    ProductionImportJobStatus.WRITING,
)


class StoredCheckpoint(TypedDict):
    detector: DetectionCheckpoint
    meter_identity: int | None
    generation: NotRequired[str | None]
    requested_by_id: NotRequired[int | None]


@dataclass(frozen=True, slots=True)
class OutageMeter:
    identity: int | None
    activation: int | None
    replacement_starts_at: datetime | None


NO_METER = OutageMeter(None, None, None)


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
    meter_starts_at: datetime | None = None
    reference_unresolved_reason: str = ""
    reference_unresolved_configuration_id: int | None = None
    reference_unresolved_meter_id: int | None = None
    reference_unresolved_models: Mapping[str, str] = field(default_factory=dict)
    reference_work: Mapping[str, Any] = field(default_factory=dict)
    replaying: bool = False


type OutageBenchmark = ReferenceBenchmark | SingleSourceBenchmark
type SatelliteFetcher = Callable[..., SatelliteSeries]


class DecisionApplier(Protocol):
    def __call__(
        self,
        plant: Plant,
        configuration: PlantConfiguration,
        rows: Sequence[Row],
        identity: int | None,
        meter_starts_at: datetime | None,
        benchmark: OutageBenchmark,
        now: datetime,
        *,
        scan: OutageDetectionScan | None = None,
    ) -> OutageReferenceDecision:
        """Validate and persist a reference decision under held Region -> Plant locks."""


@dataclass(frozen=True, slots=True)
class DebitOutcome:
    status: Literal["debited", "cap_reached", "aborted"]
    next_scan_at: datetime | None = None
    debit_day: date | None = None


class SatelliteCapReachedError(Exception):
    def __init__(self, next_scan_at: datetime) -> None:
        super().__init__("Daily satellite attempt cap reached")
        self.next_scan_at = next_scan_at


class ClaimLostError(Exception):
    pass


def eligible_plants() -> QuerySet[Plant]:
    return Plant.objects.active().filter(
        approved_at_current_revision("region__"),
        current_configuration__region_revision=F("region__approved_revision"),
    )


def replacement_starts_at(revision: int, connected_at: datetime) -> datetime | None:
    # A plant's first verified meter can supply authorized historical readings.
    return connected_at if revision > 1 else None


def meter_identity(configuration: PlantConfiguration) -> OutageMeter:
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
        meter.pk, meter.activation_id, replacement_starts_at(meter.revision, meter.connected_at)
    )


def first_full_meter_day(meter_starts_at: datetime, zone: ZoneInfo) -> date:
    day = meter_starts_at.astimezone(zone).date()
    start, _ = local_day_bounds(day, zone.key)
    return day + DAY if meter_starts_at > start else day


def evidence_floor(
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
    if configuration.binding_id is not None:
        binding = configuration.binding
        if binding is not None and binding.installation_date is not None:
            first = max(first, binding.installation_date)
    if meter_starts_at is not None:
        first = max(first, first_full_meter_day(meter_starts_at, ZoneInfo(configuration.timezone)))
    return first


def historical_limit(
    configuration: PlantConfiguration,
    today: date,
    meter_starts_at: datetime | None = None,
    *,
    rows: tuple[Row, ...] | None = None,
) -> date:
    first = evidence_floor(configuration, today, meter_starts_at, rows=rows)
    if configuration.revision > 1:
        zone = ZoneInfo(configuration.timezone)
        first = max(first, configuration.created_at.astimezone(zone).date())
    return first


def steering_decision(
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


def series_state(
    configuration: PlantConfiguration, source: str | None, rows: Sequence[Row]
) -> DetectionCheckpoint:
    model = None if source is None else reference_model(configuration, source, rows)
    return {**initial_checkpoint(), "reference_source": source, "reference_model": model}


def state_matches(state: DetectionCheckpoint, source: str, model: str) -> bool:
    # A checkpoint stored before series were named has no model and never matches.
    return state["reference_source"] == source and state.get("reference_model") == model


def evaluated_scope(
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


def reconcile_candidates(
    configuration: PlantConfiguration,
    decision: OutageReferenceDecision | None,
    rows: Sequence[Row],
    now: datetime,
) -> None:
    withdraw_unbacked_candidates(
        configuration.plant_id,
        built=current_reference_series(configuration.plant_id),
        evaluated=evaluated_scope(configuration, decision, rows),
        now=now,
    )


def plant_activation(plant: Plant) -> tuple[int, bool] | None:
    return EpiasConnection.objects.filter(plant=plant).values_list("revision", "enabled").first()


def hidden_hour(inputs: DetectionInputs) -> Callable[[DetectionHour], bool]:
    """Whether one span of a full or unknown-effect record covers the whole hour."""
    return lambda hour: any(
        start <= hour.starts_at and (end is None or hour.ends_at <= end)
        for start, end in inputs.hidden
    )


def day_iterator(start: date, end: date) -> Iterable[date]:
    return (start + offset * DAY for offset in range((end - start).days + 1))


def clear_unresolved_fields(scan: OutageDetectionScan) -> list[str]:
    if not scan.reference_unresolved_reason:
        return []
    scan.reference_unresolved_reason = ""
    scan.reference_unresolved_configuration = None
    scan.reference_unresolved_meter = None
    scan.reference_unresolved_models = {}
    scan.reference_unresolved_at = None
    return [
        "reference_unresolved_reason",
        "reference_unresolved_configuration",
        "reference_unresolved_meter",
        "reference_unresolved_models",
        "reference_unresolved_at",
    ]


def _set_unresolved_fields(
    scan: OutageDetectionScan,
    *,
    reason: OutageReferenceUnresolvedReason,
    configuration: PlantConfiguration,
    meter_id: int | None,
    models: Mapping[str, str],
    now: datetime,
) -> None:
    model_dict = dict(models)
    same = (
        scan.reference_unresolved_reason == reason
        and scan.reference_unresolved_configuration_id == configuration.pk
        and scan.reference_unresolved_meter_id == meter_id
        and scan.reference_unresolved_models == model_dict
    )
    scan.reference_unresolved_reason = reason
    scan.reference_unresolved_configuration = configuration
    scan.reference_unresolved_meter_id = meter_id
    scan.reference_unresolved_models = model_dict
    if not same or scan.reference_unresolved_at is None:
        scan.reference_unresolved_at = now


def _unresolved_scope_matches(
    *,
    reason: str,
    configuration_id: int | None,
    meter_id: int | None,
    models: Mapping[str, str],
    current_configuration_id: int,
    current_meter_id: int | None,
    current_models: Mapping[str, str],
) -> bool:
    return (
        bool(reason)
        and configuration_id == current_configuration_id
        and meter_id == current_meter_id
        and dict(models) == dict(current_models)
    )


def restart_scan(
    scan: OutageDetectionScan,
    configuration: PlantConfiguration,
    identity: int | None,
    rows: Sequence[Row],
    now: datetime,
    *,
    actor_id: int | None,
) -> None:
    """Leave the scan as a fresh one would start: nothing it found or learned before is kept."""
    today = now.astimezone(ZoneInfo(configuration.timezone)).date()
    starts_at = None
    if identity is not None:
        revision, connected_at = EpiasConnectionRevision.objects.values_list(
            "revision", "connected_at"
        ).get(pk=identity)
        starts_at = replacement_starts_at(revision, connected_at)
    first = historical_limit(configuration, today, starts_at, rows=tuple(rows))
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
    decision = steering_decision(configuration, identity, rows)
    current_models = current_reference_models(configuration, rows)
    if decision is not None or not _unresolved_scope_matches(
        reason=scan.reference_unresolved_reason,
        configuration_id=scan.reference_unresolved_configuration_id,
        meter_id=scan.reference_unresolved_meter_id,
        models=scan.reference_unresolved_models,
        current_configuration_id=configuration.pk,
        current_meter_id=identity,
        current_models=current_models,
    ):
        clear_unresolved_fields(scan)
    scan.configuration = configuration
    scan.processed_through = first - DAY if first <= today else None
    scan.scanned_from = first if first <= today else None
    scan.last_usable_at = None
    scan.evaluated_at = None
    scan.data_status = (
        DetectionDataStatus.PENDING
        if decision is not None
        else DetectionDataStatus.REFERENCE_UNVERIFIED
    )
    scan.claimed_until = None
    scan.next_scan_at = now
    work = dict(scan.reference_work)
    if decision is not None and first < today:
        work["replay_open"] = True
    else:
        work.pop("replay_open", None)
    scan.reference_work = work
    scan.checkpoint = StoredCheckpoint(
        detector=series_state(configuration, None if decision is None else decision.source, rows),
        meter_identity=identity,
        generation=uuid4().hex,
        requested_by_id=actor_id,
    )
    scan.save()


class _UnresolvedAnnotations(TypedDict):
    active_meter_id: int | None
    latest_capacity_payload: dict[str, list[CapacityRowJSON]]
    latest_decision_evidence: dict[str, object] | None


def current_unresolved_references() -> dict[int, OutageReferenceUnresolvedReason]:
    """Map region_id to the current scoped unresolved reason for active approved plants."""
    active_meter = EpiasConnectionRevision.objects.filter(
        connection__plant_id=OuterRef("plant_id"),
        connection__enabled=True,
        revision=current_meter_period_start(),
    ).values("pk")[:1]
    latest_capacity_json = (
        PlantCapacity.objects.filter(plant_id=OuterRef("plant_id"))
        .order_by("-revision")
        .values(item=JSONObject(rows=capacity_rows_subquery(OuterRef("pk"))))[:1]
    )
    latest_decision = (
        OutageReferenceDecision.objects.filter(
            configuration_id=OuterRef("reference_unresolved_configuration_id"),
        )
        .alias(decision_meter=Coalesce(Cast("meter_identity_id", CharField()), Value("")))
        .filter(
            decision_meter=Coalesce(
                Cast(OuterRef("reference_unresolved_meter_id"), CharField()), Value("")
            )
        )
        .order_by("-pk")
        .values("evidence")[:1]
    )
    candidates: QuerySet[WithAnnotations[OutageDetectionScan, _UnresolvedAnnotations]] = (
        OutageDetectionScan.objects.filter(
            plant__in=eligible_plants(),
            reference_unresolved_configuration_id=F("plant__current_configuration_id"),
        )
        .exclude(reference_unresolved_reason="")
        .select_related(
            "plant",
            "plant__current_configuration",
            "plant__current_configuration__binding",
        )
        .defer("reference_work", "checkpoint")
        .annotate(
            active_meter_id=Case(
                When(
                    plant__current_configuration__measurement_basis=MeasurementBasis.NET_EXPORT,
                    then=Subquery(active_meter),
                )
            ),
            latest_capacity_payload=Subquery(latest_capacity_json),
            latest_decision_evidence=Subquery(latest_decision),
        )
        .order_by("pk")
    )
    result: dict[int, OutageReferenceUnresolvedReason] = {}
    for scan in candidates:
        configuration = cast(PlantConfiguration, scan.plant.current_configuration)
        if scan.reference_unresolved_meter_id != scan.active_meter_id:
            continue
        rows = decode_capacity_rows(scan.latest_capacity_payload["rows"])
        current_models = current_reference_models(configuration, rows)
        if scan.reference_unresolved_models != current_models:
            continue
        decision_evidence = scan.latest_decision_evidence
        if (
            isinstance(decision_evidence, Mapping)
            and decision_evidence.get("reference_models") == current_models
        ):
            continue
        result[scan.plant.region_id] = OutageReferenceUnresolvedReason(
            scan.reference_unresolved_reason
        )
    return result


# ---------------------------------------------------------------------------
# Compact GHI batch cache helpers (stored inside OutageDetectionScan.reference_work)
# ---------------------------------------------------------------------------


def _parse_batch(raw: object, configuration: PlantConfiguration) -> dict[str, Any] | None:
    if not isinstance(raw, dict) or raw.get("model") != SATELLITE_MODEL:
        return None
    point = raw.get("point")
    grid = raw.get("grid")
    values = raw.get("values")
    start_raw = raw.get("start_hour")
    fetched_raw = raw.get("fetched_at")
    if (
        not isinstance(point, list)
        or point != [configuration.latitude, configuration.longitude]
        or not isinstance(grid, list)
        or len(grid) != 2
        or not all(
            isinstance(v, int | float) and not isinstance(v, bool) and isfinite(v) for v in grid
        )
        or not isinstance(values, list)
        or not values
        or not isinstance(start_raw, str)
        or not isinstance(fetched_raw, str)
    ):
        return None
    try:
        start_hour = datetime.fromisoformat(start_raw).astimezone(UTC)
        fetched_at = datetime.fromisoformat(fetched_raw).astimezone(UTC)
    except ValueError:
        return None
    if start_hour.minute or start_hour.second or start_hour.microsecond:
        return None
    return {
        "start_hour": start_hour.isoformat(),
        "values": values,
        "point": [configuration.latitude, configuration.longitude],
        "grid": [float(grid[0]), float(grid[1])],
        "model": SATELLITE_MODEL,
        "fetched_at": fetched_at.isoformat(),
    }


def compatible_batches(
    reference_work: Mapping[str, Any], configuration: PlantConfiguration
) -> list[dict[str, Any]]:
    raw_batches = reference_work.get("batches")
    if not isinstance(raw_batches, list):
        return []
    parsed: list[dict[str, Any]] = []
    for entry in raw_batches:
        item = _parse_batch(entry, configuration)
        if item is not None:
            parsed.append(item)
    return parsed


def _covered_ghi(
    batches: Sequence[Mapping[str, Any]],
) -> dict[datetime, tuple[float | None, datetime, tuple[float, float]]]:
    ordered = sorted(
        batches,
        key=lambda item: (
            datetime.fromisoformat(str(item["fetched_at"])).astimezone(UTC),
            datetime.fromisoformat(str(item["start_hour"])).astimezone(UTC),
        ),
    )
    covered: dict[datetime, tuple[float | None, datetime, tuple[float, float]]] = {}
    for batch in ordered:
        start = datetime.fromisoformat(str(batch["start_hour"])).astimezone(UTC)
        fetched_at = datetime.fromisoformat(str(batch["fetched_at"])).astimezone(UTC)
        grid = (float(batch["grid"][0]), float(batch["grid"][1]))
        for index, value in enumerate(batch["values"]):
            hour = start + index * HOUR
            ghi = (
                float(value)
                if value is not None
                and isinstance(value, int | float)
                and not isinstance(value, bool)
                and isfinite(value)
                else None
            )
            covered[hour] = (ghi, fetched_at, grid)
    return covered


def _make_batch(
    configuration: PlantConfiguration, request: SatelliteRequest, series: SatelliteSeries
) -> dict[str, Any]:
    count = (request.end - request.start) // HOUR
    return {
        "start_hour": request.start.astimezone(UTC).isoformat(),
        "values": [series.ghi_wm2.get(request.start + index * HOUR) for index in range(count)],
        "point": [configuration.latitude, configuration.longitude],
        "grid": [series.latitude, series.longitude],
        "model": SATELLITE_MODEL,
        "fetched_at": series.fetched_at.astimezone(UTC).isoformat(),
    }


def _merge_batch(
    existing: Sequence[dict[str, Any]],
    new_batch: dict[str, Any],
    *,
    today: date,
    zone: str,
) -> list[dict[str, Any]]:
    cutoff_day = today - MAX_HISTORY - 2 * DAY
    cutoff_utc = local_day_bounds(cutoff_day, zone)[0].astimezone(UTC)
    new_start = datetime.fromisoformat(str(new_batch["start_hour"])).astimezone(UTC)
    new_end = new_start + len(new_batch["values"]) * HOUR
    kept: list[dict[str, Any]] = []
    for batch in existing:
        b_start = datetime.fromisoformat(str(batch["start_hour"])).astimezone(UTC)
        b_end = b_start + len(batch["values"]) * HOUR
        if b_end <= cutoff_utc:
            continue
        # Drop older batches completely subsumed by the freshly fetched batch.
        if new_start <= b_start and b_end <= new_end:
            continue
        kept.append(batch)
    kept.append(new_batch)
    kept.sort(key=lambda item: (str(item["start_hour"]), str(item["fetched_at"])))
    return kept


def prune_cached_batches(reference_work: Mapping[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in reference_work.items() if key != "batches"}


def cached_satellite_series(
    reference_work: Mapping[str, Any],
    configuration: PlantConfiguration,
    start: datetime,
    end: datetime,
    today: date,
) -> SatelliteSeries | None:
    """Build a SatelliteSeries from compatible cached batches when every hour is covered cleanly."""
    request = satellite_request(configuration, start, end)
    if request is None:
        return None
    batches = compatible_batches(reference_work, configuration)
    if not batches:
        return None
    covered = _covered_ghi(batches)
    required = _full_hours(request.start, request.end)
    if not required or not all(hour in covered for hour in required):
        return None
    grids = {covered[hour][2] for hour in required}
    if len(grids) != 1:
        return None
    recent_floor = max(
        request.start,
        local_day_bounds(today - RECENT_RETRY_DAYS, configuration.timezone)[0].astimezone(UTC),
    )
    if any(hour >= recent_floor and covered[hour][0] is None for hour in required):
        return None
    ghi_wm2 = {hour: value for hour in required if (value := covered[hour][0]) is not None}
    grid_lat, grid_lon = next(iter(grids))
    latest_fetched = max(covered[hour][1] for hour in required)
    return SatelliteSeries(ghi_wm2, grid_lat, grid_lon, latest_fetched)


def _cached_series_for_scoring(
    batches: Sequence[Mapping[str, Any]],
    configuration: PlantConfiguration,
    gather_first: date,
    evidence_last: date,
) -> SatelliteSeries:
    zone = configuration.timezone
    req_start = max(local_day_bounds(gather_first, zone)[0].astimezone(UTC), ARCHIVE_START)
    req_end = local_day_bounds(evidence_last, zone)[1].astimezone(UTC)
    required = _full_hours(req_start, req_end)
    covered = _covered_ghi(batches)
    present = [hour for hour in required if hour in covered]
    ghi_wm2 = {hour: val for hour in present if (val := covered[hour][0]) is not None}
    newest = max(present, key=lambda hour: covered[hour][1])
    grid_lat, grid_lon = covered[newest][2]
    return SatelliteSeries(ghi_wm2, grid_lat, grid_lon, covered[newest][1])


def _ghi_coverage_digest(
    batches: Sequence[Mapping[str, Any]],
    configuration: PlantConfiguration,
    gather_first: date | None,
    evidence_last: date,
) -> str:
    if gather_first is None or gather_first > evidence_last:
        return ""
    zone = configuration.timezone
    req_start = max(local_day_bounds(gather_first, zone)[0].astimezone(UTC), ARCHIVE_START)
    req_end = local_day_bounds(evidence_last, zone)[1].astimezone(UTC)
    covered = _covered_ghi(batches)
    entries = [
        [hour.isoformat(), covered[hour][0]]
        for hour in _full_hours(req_start, req_end)
        if hour in covered
    ]
    return sha256(canonical_json(entries).encode("utf-8")).hexdigest()


def _has_retryable_recent_gap(
    batches: Sequence[Mapping[str, Any]],
    configuration: PlantConfiguration,
    gather_first: date,
    evidence_last: date,
    today: date,
    now: datetime,
) -> bool:
    zone = configuration.timezone
    req_start = max(local_day_bounds(gather_first, zone)[0].astimezone(UTC), ARCHIVE_START)
    req_end = local_day_bounds(evidence_last, zone)[1].astimezone(UTC)
    recent_floor = max(
        req_start, local_day_bounds(today - RECENT_RETRY_DAYS, zone)[0].astimezone(UTC)
    )
    covered = _covered_ghi(batches)
    return any(
        hour in covered
        and hour >= recent_floor
        and covered[hour][0] is None
        and now - covered[hour][1] >= RECHECK
        for hour in _full_hours(req_start, req_end)
    )


def _next_missing_batch(
    batches: Sequence[Mapping[str, Any]],
    configuration: PlantConfiguration,
    gather_first: date,
    evidence_last: date,
    today: date,
    now: datetime,
) -> SatelliteRequest | None:
    zone = configuration.timezone
    req_start = max(local_day_bounds(gather_first, zone)[0].astimezone(UTC), ARCHIVE_START)
    req_end = local_day_bounds(evidence_last, zone)[1].astimezone(UTC)
    required = _full_hours(req_start, req_end)
    covered = _covered_ghi(batches)
    recent_floor = max(
        req_start, local_day_bounds(today - RECENT_RETRY_DAYS, zone)[0].astimezone(UTC)
    )
    first_missing = next(
        (
            hour
            for hour in required
            if hour not in covered
            or (
                hour >= recent_floor
                and covered[hour][0] is None
                and now - covered[hour][1] >= RECHECK
            )
        ),
        None,
    )
    if first_missing is None:
        return None
    first_day = max(gather_first, local_day(first_missing, zone))
    last_day = min(evidence_last, first_day + (MAX_BATCH_DAYS - 1) * DAY)
    b_start = local_day_bounds(first_day, zone)[0].astimezone(UTC)
    b_end = local_day_bounds(last_day, zone)[1].astimezone(UTC)
    return satellite_request(configuration, b_start, b_end)


def _lock_claimed_scan(
    claim: ScanClaim,
    *,
    lock_region: bool = False,
    select_config: bool = False,
) -> tuple[Plant, OutageDetectionScan, datetime] | None:
    """Lock Plant (after optional Region) -> OutageDetectionScan and verify claim lease & gen."""
    plant_id = claim.configuration.plant_id
    if lock_region:
        region_id = Plant.objects.values_list("region_id", flat=True).filter(pk=plant_id).first()
        if region_id is None:
            return None
        Region.objects.select_for_update().filter(pk=region_id).first()
    query = eligible_plants().select_for_update(of=("self",)).filter(pk=plant_id)
    if select_config:
        query = query.select_related("current_configuration")
    plant = query.first()
    if plant is None:
        return None
    scan = (
        OutageDetectionScan.objects.select_for_update()
        .filter(pk=claim.scan_id, plant=plant)
        .first()
    )
    current_now = timezone.now()
    if (
        scan is None
        or scan.claimed_until != claim.lease_end
        or current_now >= claim.lease_end
        or scan.checkpoint.get("generation") != claim.generation
    ):
        return None
    return plant, scan, current_now


# ---------------------------------------------------------------------------
# Pre-send daily attempt debit and satellite admission probe
# ---------------------------------------------------------------------------


@transaction.atomic
def debit_satellite_attempt(
    claim: ScanClaim,
    *,
    clear_actionable: bool = False,
    require_unverified: bool = False,
) -> DebitOutcome:
    """Durably debit one satellite attempt under Plant -> OutageDetectionScan lock before HTTP."""
    locked = _lock_claimed_scan(claim)
    if locked is None:
        return DebitOutcome("aborted")
    plant, scan, now = locked
    if (
        plant.current_configuration_id != claim.configuration.pk
        or scan.restart_owed_from is not None
    ):
        return DebitOutcome("aborted")
    if require_unverified:
        rows = capacity_rows(current_capacity(plant.pk))
        meter = meter_identity(claim.configuration)
        if steering_decision(claim.configuration, meter.identity, rows) is not None:
            return DebitOutcome("aborted")
    utc_day = now.astimezone(UTC).date()
    next_midnight = datetime.combine(utc_day + DAY, time.min, UTC)
    if (
        scan.satellite_attempt_day == utc_day
        and scan.satellite_attempts >= MAX_DAILY_SATELLITE_ATTEMPTS
    ):
        if require_unverified:
            scan.data_status = DetectionDataStatus.REFERENCE_UNVERIFIED
            if clear_actionable:
                clear_unresolved_fields(scan)
            scan.claimed_until = None
            scan.next_scan_at = next_midnight
            scan.save()
        return DebitOutcome("cap_reached", next_midnight)
    if scan.satellite_attempt_day == utc_day:
        scan.satellite_attempts += 1
    else:
        scan.satellite_attempt_day = utc_day
        scan.satellite_attempts = 1
    fields = ["satellite_attempt_day", "satellite_attempts"]
    if require_unverified:
        scan.data_status = DetectionDataStatus.REFERENCE_UNVERIFIED
        fields.append("data_status")
        if clear_actionable:
            fields.extend(clear_unresolved_fields(scan))
    scan.save(update_fields=fields)
    return DebitOutcome("debited", debit_day=utc_day)


def _durable_satellite_blocker(
    service: WeatherService,
    terms: WeatherTerms,
    access: Access,
    probe: ExchangeSpec,
    now: datetime,
) -> str | None:
    if reason := account_refusal(service, access):
        return reason
    blocked = Q(kind=IncidentKind.ENDPOINT, endpoint=probe.endpoint) | Q(
        kind=IncidentKind.PRICE, endpoint=probe.endpoint, exchange_kind=probe.kind
    )
    if WeatherIncident.objects.filter(blocked, service=service, status="open").exists():
        return "request_refused"
    room = capacity(service, terms, now)
    if terms.monthly_allowance is None or (
        room.rolling and service.unverified_opening_weight is None
    ):
        return "no_safe_capacity_bound"
    return None


def _satellite_access_probe(
    now: datetime, request: SatelliteRequest | None = None
) -> tuple[str | None, str | None]:
    """Read-only admission probe outside locks: returns (blocker_code, transient_code)."""
    try:
        access = configured_access()
    except OpenMeteoError as error:
        return error.code, None
    if access.mode != Mode.PAID:
        return "paid_mode_required", None
    service = WeatherService.objects.select_related("active_terms").filter(mode=Mode.PAID).first()
    if service is None or (terms := service.active_terms) is None:
        return "no_safe_capacity_bound", None
    hours = 24 if request is None else (request.end - request.start) // HOUR
    probe = ExchangeSpec(
        Mode.PAID, Endpoint.SATELLITE, ExchangeKind.SATELLITE, "/v1/archive", 1, hours
    )
    if (blocker := _durable_satellite_blocker(service, terms, access, probe, now)) is not None:
        return blocker, None
    decision = admission(service, access, probe, Usage.SATELLITE_BACKFILL, now)
    if isinstance(decision, str):
        return None, decision
    return None, None


def _binding_of(configuration: PlantConfiguration) -> SiteBinding | None:
    if configuration.binding_id is None:
        return None
    return SiteBinding.objects.select_related("provider_account").get(pk=configuration.binding_id)


def _binding_available(binding: SiteBinding) -> bool:
    account = binding.provider_account
    return (
        not reference_problems(binding)
        and account.enabled
        and account.authentication_failed_revision != account.credential_revision
    )


def _observation_watermark(
    plant_id: int, configuration: PlantConfiguration, cutoff: datetime
) -> int | None:
    latest: int | None = ProductionObservation.objects.filter(
        manual_observation_scope(plant_id, configuration.measurement_basis, configuration.code_run),
        created_at__lte=cutoff,
    ).aggregate(latest=Max("pk"))["latest"]
    return latest


def _solcast_ids_for_fence(
    binding: SiteBinding | None,
    solcast_start: datetime | None,
    end: datetime,
    cutoff: datetime,
) -> tuple[int, ...]:
    if binding is None or solcast_start is None:
        return ()
    return tuple(
        solcast_snapshots(binding, solcast_start, end, cutoff).values_list("pk", flat=True)
    )


def _input_fingerprint(
    *,
    scope_sha256: str,
    current_models: Mapping[str, str],
    capacity_id: int,
    evidence_first: date,
    evidence_last: date,
    gather_first: date | None,
    incident_revision_ids: Sequence[int],
    observation_watermark: int | None,
    effective_meter_snapshot_ids: Sequence[int],
    meter_withdrawal_ids: Sequence[int],
    eligible_solcast_snapshot_ids: Sequence[int],
    ghi_coverage_digest: str,
) -> str:
    payload: dict[str, object] = {
        "scope_sha256": scope_sha256,
        "reference_models": dict(current_models),
        "capacity_id": capacity_id,
        "evidence_first": evidence_first.isoformat(),
        "evidence_last": evidence_last.isoformat(),
        "gather_first": None if gather_first is None else gather_first.isoformat(),
        "incident_revision_ids": list(incident_revision_ids),
        "observation_watermark": observation_watermark,
        "effective_meter_snapshot_ids": list(effective_meter_snapshot_ids),
        "meter_withdrawal_ids": list(meter_withdrawal_ids),
        "eligible_solcast_snapshot_ids": list(eligible_solcast_snapshot_ids),
        "ghi_coverage_digest": ghi_coverage_digest,
    }
    return sha256(canonical_json(payload).encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Fenced locked exits for unverified reference advancement
# ---------------------------------------------------------------------------


@transaction.atomic
def _publish_unsupported(claim: ScanClaim) -> None:
    locked = _lock_claimed_scan(claim)
    if locked is None:
        return
    plant, scan, now = locked
    configuration = claim.configuration
    capacity = latest_capacity(plant.pk)
    if (
        capacity is None
        or capacity.pk != claim.capacity_id
        or plant.current_configuration_id != configuration.pk
        or meter_identity(configuration).identity != claim.measured_identity
        or plant_activation(plant) != claim.measured_activation
        or scan.restart_owed_from is not None
    ):
        scan.claimed_until = None
        scan.next_scan_at = now
        scan.save(update_fields=("claimed_until", "next_scan_at"))
        return
    scan.configuration = configuration
    scan.processed_through = claim.previous
    scan.scanned_from = None
    scan.last_usable_at = claim.last_usable_at
    scan.checkpoint = StoredCheckpoint(
        detector=claim.state,
        meter_identity=claim.measured_identity,
        generation=claim.generation,
        requested_by_id=claim.requested_by_id,
    )
    work = dict(scan.reference_work)
    work.pop("replay_open", None)
    scan.reference_work = work
    scan.data_status = DetectionDataStatus.UNSUPPORTED_CONFIGURATION
    scan.evaluated_at = now
    clear_unresolved_fields(scan)
    scan.claimed_until = None
    scan.next_scan_at = now + RECHECK
    scan.save()


@transaction.atomic
def _finish_unverified(
    claim: ScanClaim,
    *,
    next_scan_at: datetime,
    set_evaluated_at: bool,
    clear_unresolved: bool = False,
    set_unresolved: tuple[
        OutageReferenceUnresolvedReason, PlantConfiguration, int | None, Mapping[str, str]
    ]
    | None = None,
    work_updates: Mapping[str, Any] | None = None,
    increment_backoff: bool = False,
) -> None:
    """Single fenced exit for every non-decided outcome of advance_outage_reference."""
    locked = _lock_claimed_scan(claim)
    if locked is None:
        return
    plant, scan, now = locked
    configuration = claim.configuration
    if scan.restart_owed_from is not None or plant.current_configuration_id != configuration.pk:
        if clear_unresolved:
            clear_unresolved_fields(scan)
        scan.claimed_until = None
        scan.next_scan_at = now
        scan.save()
        return
    rows = capacity_rows(current_capacity(plant.pk))
    meter = meter_identity(configuration)
    if steering_decision(configuration, meter.identity, rows) is not None:
        clear_unresolved_fields(scan)
        scan.claimed_until = None
        scan.next_scan_at = now
        scan.save()
        return
    scan.data_status = DetectionDataStatus.REFERENCE_UNVERIFIED
    if set_evaluated_at:
        scan.evaluated_at = now
    if set_unresolved is not None:
        reason, cfg, meter_id, models = set_unresolved
        _set_unresolved_fields(
            scan, reason=reason, configuration=cfg, meter_id=meter_id, models=models, now=now
        )
    elif clear_unresolved:
        clear_unresolved_fields(scan)
    if work_updates is not None or increment_backoff:
        work = dict(scan.reference_work)
        if work_updates is not None:
            work.update(work_updates)
        if increment_backoff:
            previous = work.get("backoff_failures", 0)
            failures = (previous if isinstance(previous, int) else 0) + 1
            work["backoff_failures"] = failures
            delay = min(RECHECK, CATCHUP * (2 ** min(failures - 1, 4)))
            next_scan_at = max(next_scan_at, now + delay)
        scan.reference_work = work
    scan.claimed_until = None
    scan.next_scan_at = next_scan_at
    scan.save()


def _quiet_backoff_for_code(code: str, now: datetime) -> tuple[datetime, bool]:
    """Map non-blocker OpenMeteoError codes to (next_scan_at, increment_backoff)."""
    if code == "debit_day_changed":
        return now, False
    if code == "live_priority" or code in _QUICK_TRANSIENT_CODES:
        return now + CATCHUP, False
    if code == "insufficient_capacity":
        return now + RECHECK, False
    rate_limited_until = (
        WeatherService.objects.filter(mode=Mode.PAID)
        .values_list("rate_limited_until", flat=True)
        .first()
    )
    base = max(rate_limited_until, now) if rate_limited_until is not None else now
    return base, True


@dataclass(frozen=True, slots=True)
class _SnapshotInputs:
    snapshot_now: datetime
    configuration: PlantConfiguration
    capacity_id: int
    rows: tuple[Row, ...]
    in_service: tuple[DatedInService, ...]
    meter: OutageMeter
    activation: tuple[int, bool] | None
    current_models: dict[str, str]
    scope_sha256: str
    today: date
    evidence_first: date
    evidence_last: date
    start: datetime
    end: datetime
    solcast_start: datetime | None
    gather_first: date | None
    incident_revision_ids: tuple[int, ...]
    observation_watermark: int | None
    effective_meter_snapshot_ids: tuple[int, ...]
    meter_withdrawal_ids: tuple[int, ...]
    eligible_solcast_snapshot_ids: tuple[int, ...]
    measured: dict[datetime, PowerEvidence]
    solcast_map: dict[datetime, tuple[Any, ...]]
    batches: list[dict[str, Any]]
    input_fingerprint: str
    early_outcome: Literal[
        "stale",
        "waiting",
        "area_unsupported",
        "paired_unavailable",
        "fit_not_established",
        "ready",
    ]


def cap_supported(
    configuration: PlantConfiguration, rows: tuple[Row, ...], today: date, first: date, last: date
) -> bool:
    current = in_force(rows, today)
    cap = power_limit(configuration, current) if current is not None else None
    if current is None or cap is None or cap <= 0:
        return False
    if first <= last:
        for day in day_iterator(first, last):
            row = in_force(rows, day)
            day_cap = power_limit(configuration, row) if row is not None else None
            if day_cap is None or day_cap <= 0:
                return False
    return True


def _trim_collecting_days(
    configuration: PlantConfiguration,
    evidence_last: date,
    measured: Mapping[datetime, PowerEvidence],
    inputs: DetectionInputs,
    collecting: frozenset[date],
) -> date:
    if not collecting:
        return evidence_last
    observer = Observer(configuration.latitude, configuration.longitude)
    zone = configuration.timezone
    for day in sorted(collecting):
        d_start, d_end = local_day_bounds(day, zone)
        for hour in _full_hours(d_start, d_end):
            if elevation(observer, hour + HALF_HOUR, with_refraction=False) < MIN_ELEVATION_DEGREES:
                continue
            power = measured.get(hour, PowerEvidence(None))
            if (
                power.value_mwh is None
                and not power.excluded
                and not any(
                    start <= hour and (end is None or hour + HOUR <= end)
                    for start, end in inputs.hidden
                )
            ):
                return day - DAY
    return evidence_last


def _read_reference_snapshot(claim: ScanClaim) -> _SnapshotInputs:
    with nullcontext() if connection.in_atomic_block else read_snapshot():
        snapshot_now = timezone.now()
        plant = (
            eligible_plants()
            .filter(pk=claim.configuration.plant_id)
            .select_related("current_configuration")
            .first()
        )
        if (
            plant is None
            or plant.current_configuration is None
            or (capacity := latest_capacity(plant.pk)) is None
        ):
            return _stale_snapshot(claim, snapshot_now)
        configuration = plant.current_configuration
        rows = capacity_rows(capacity)
        meter = meter_identity(configuration)
        activation = plant_activation(plant)
        if (
            configuration.pk != claim.configuration.pk
            or capacity.pk != claim.capacity_id
            or meter.identity != claim.measured_identity
            or meter.replacement_starts_at != claim.meter_starts_at
            or activation != claim.measured_activation
        ):
            return _stale_snapshot(claim, snapshot_now)
        zone = configuration.timezone
        today = snapshot_now.astimezone(ZoneInfo(zone)).date()
        current_models = current_reference_models(configuration, rows)
        scope_sha256 = scope_digest(plant.pk, configuration.pk, meter.identity)
        batches = compatible_batches(claim.reference_work, configuration)
        ev_first = evidence_floor(configuration, today, meter.replacement_starts_at, rows=rows)
        ev_last = today - DAY
        if ev_first > ev_last:
            obs_watermark = _observation_watermark(plant.pk, configuration, snapshot_now)
            fp = _input_fingerprint(
                scope_sha256=scope_sha256,
                current_models=current_models,
                capacity_id=capacity.pk,
                evidence_first=ev_first,
                evidence_last=ev_last,
                gather_first=None,
                incident_revision_ids=(),
                observation_watermark=obs_watermark,
                effective_meter_snapshot_ids=(),
                meter_withdrawal_ids=(),
                eligible_solcast_snapshot_ids=(),
                ghi_coverage_digest="",
            )
            return _SnapshotInputs(
                snapshot_now=snapshot_now,
                configuration=configuration,
                capacity_id=capacity.pk,
                rows=rows,
                in_service=(),
                meter=meter,
                activation=activation,
                current_models=current_models,
                scope_sha256=scope_sha256,
                today=today,
                evidence_first=ev_first,
                evidence_last=ev_last,
                start=local_day_bounds(today, zone)[0],
                end=local_day_bounds(today, zone)[0],
                solcast_start=None,
                gather_first=None,
                incident_revision_ids=(),
                observation_watermark=obs_watermark,
                effective_meter_snapshot_ids=(),
                meter_withdrawal_ids=(),
                eligible_solcast_snapshot_ids=(),
                measured={},
                solcast_map={},
                batches=batches,
                input_fingerprint=fp,
                early_outcome="waiting",
            )
        start = local_day_bounds(ev_first, zone)[0]
        end = local_day_bounds(ev_last, zone)[1]
        incident_revision_ids = current_incident_revision_ids(plant.pk, start, end)
        inputs = detection_inputs(pinned_incidents(plant.pk, list(incident_revision_ids)))
        in_service = capacity_in_service(rows, inputs.partial, zone)
        obs_watermark = _observation_watermark(plant.pk, configuration, snapshot_now)
        raw_measurements, _ = measurements.select_measurements(
            configuration,
            start,
            end,
            snapshot_now,
            incident_revision_ids=list(incident_revision_ids),
            marks_outage=hides_detection_hours,
        )
        measured = measured_hours(raw_measurements)
        link = (
            EpiasConnection.objects.filter(plant_id=plant.pk).first()
            if meter.identity is not None
            else None
        )
        collecting = (
            expected_meter_delivery_days(link, configuration, ev_first, ev_last, snapshot_now)
            if meter.identity is not None and link is not None
            else frozenset()
        )
        trimmed_last = _trim_collecting_days(configuration, ev_last, measured, inputs, collecting)
        if trimmed_last != ev_last:
            ev_last = trimmed_last
            if ev_last >= ev_first:
                end = local_day_bounds(ev_last, zone)[1]
                incident_revision_ids = current_incident_revision_ids(plant.pk, start, end)
                inputs = detection_inputs(pinned_incidents(plant.pk, list(incident_revision_ids)))
                in_service = capacity_in_service(rows, inputs.partial, zone)
                measured = {hour: row for hour, row in measured.items() if start <= hour < end}
            else:
                end = start
                incident_revision_ids = ()
                measured = {}
        eff_snap_ids, withdrawal_ids = (
            measurements.effective_meter_evidence(configuration, start, end, snapshot_now)
            if ev_first <= ev_last
            else ((), ())
        )
        valid_measured = {
            hour: row.value_mwh
            for hour, row in measured.items()
            if start <= hour < end and row.value_mwh is not None
        }
        measured_weeks = {iso_week_start(hour) for hour in valid_measured}
        measured_ok = ev_first <= ev_last and coverage_suffices(
            len(valid_measured), len(measured_weeks), fsum(valid_measured.values())
        )
        if not measured_ok:
            fp = _input_fingerprint(
                scope_sha256=scope_sha256,
                current_models=current_models,
                capacity_id=capacity.pk,
                evidence_first=ev_first,
                evidence_last=ev_last,
                gather_first=None,
                incident_revision_ids=incident_revision_ids,
                observation_watermark=obs_watermark,
                effective_meter_snapshot_ids=eff_snap_ids,
                meter_withdrawal_ids=withdrawal_ids,
                eligible_solcast_snapshot_ids=(),
                ghi_coverage_digest="",
            )
            return _SnapshotInputs(
                snapshot_now=snapshot_now,
                configuration=configuration,
                capacity_id=capacity.pk,
                rows=rows,
                in_service=in_service,
                meter=meter,
                activation=activation,
                current_models=current_models,
                scope_sha256=scope_sha256,
                today=today,
                evidence_first=ev_first,
                evidence_last=ev_last,
                start=start,
                end=end,
                solcast_start=None,
                gather_first=None,
                incident_revision_ids=incident_revision_ids,
                observation_watermark=obs_watermark,
                effective_meter_snapshot_ids=eff_snap_ids,
                meter_withdrawal_ids=withdrawal_ids,
                eligible_solcast_snapshot_ids=(),
                measured=measured,
                solcast_map={},
                batches=batches,
                input_fingerprint=fp,
                early_outcome="waiting",
            )
        if not satellite_area_supported(configuration.latitude, configuration.longitude):
            fp = _input_fingerprint(
                scope_sha256=scope_sha256,
                current_models=current_models,
                capacity_id=capacity.pk,
                evidence_first=ev_first,
                evidence_last=ev_last,
                gather_first=None,
                incident_revision_ids=incident_revision_ids,
                observation_watermark=obs_watermark,
                effective_meter_snapshot_ids=eff_snap_ids,
                meter_withdrawal_ids=withdrawal_ids,
                eligible_solcast_snapshot_ids=(),
                ghi_coverage_digest="",
            )
            return _SnapshotInputs(
                snapshot_now=snapshot_now,
                configuration=configuration,
                capacity_id=capacity.pk,
                rows=rows,
                in_service=in_service,
                meter=meter,
                activation=activation,
                current_models=current_models,
                scope_sha256=scope_sha256,
                today=today,
                evidence_first=ev_first,
                evidence_last=ev_last,
                start=start,
                end=end,
                solcast_start=None,
                gather_first=None,
                incident_revision_ids=incident_revision_ids,
                observation_watermark=obs_watermark,
                effective_meter_snapshot_ids=eff_snap_ids,
                meter_withdrawal_ids=withdrawal_ids,
                eligible_solcast_snapshot_ids=(),
                measured=measured,
                solcast_map={},
                batches=batches,
                input_fingerprint=fp,
                early_outcome="area_unsupported",
            )
        solcast_map: dict[datetime, tuple[Any, ...]] = {}
        solcast_ids: tuple[int, ...] = ()
        solcast_start: datetime | None = None
        initial_gather = max(ev_first, SATELLITE_FIRST_DAY)
        gather_first: date | None = initial_gather
        early_outcome: Literal[
            "stale",
            "waiting",
            "area_unsupported",
            "paired_unavailable",
            "fit_not_established",
            "ready",
        ] = "ready"
        binding = _binding_of(configuration)
        if binding is not None:
            if not _binding_available(binding):
                early_outcome = "paired_unavailable"
                gather_first = None
            elif initial_gather > ev_last:
                early_outcome = "waiting"
                gather_first = None
            else:
                solcast_start_day = initial_gather
                solcast_start = local_day_bounds(solcast_start_day, zone)[0]
                solcast_map, solcast_ids = solcast_hours_with_ids(
                    configuration, solcast_start, end, snapshot_now, in_service, rows
                )
                solcast_refs = ReferenceHours(solcast_map, None)
                solcast_days: list[HistoryDay] = []
                first_solcast_day: date | None = None
                for day in day_iterator(solcast_start_day, ev_last):
                    day_in_service = covering(in_service, day)
                    day_cap = cast(float, power_limit(configuration, covering(rows, day)))
                    day_hours = outage_sources.comparable_day(
                        configuration,
                        day,
                        measured,
                        solcast_refs,
                        source=SOLCAST_SOURCE,
                        dc_capacity_mw=day_in_service.dc_mw,
                        rows=rows,
                    )
                    if first_solcast_day is None and any(hour.reference for hour in day_hours):
                        first_solcast_day = day
                    solcast_days.append(HistoryDay(day, day_in_service.dc_mw, day_cap, day_hours))
                solcast_fit = fit_source_history(solcast_days)
                if solcast_fit.freeze_day is None or solcast_fit.factor is None:
                    early_outcome = (
                        "fit_not_established"
                        if solcast_fit.compared_days >= SEED_DAYS
                        else "waiting"
                    )
                    gather_first = None
                else:
                    post_hours = 0
                    post_weeks: set[date] = set()
                    post_actual = 0.0
                    for entry in solcast_days:
                        if entry.day <= solcast_fit.freeze_day:
                            continue
                        for hour in entry.hours:
                            pair = comparable_hour(
                                hour,
                                factor=solcast_fit.factor,
                                dc_mw=entry.dc_mw,
                                cap_mw=entry.cap_mw,
                            )
                            if pair is not None:
                                post_hours += 1
                                post_weeks.add(iso_week_start(hour.starts_at))
                                post_actual += pair[0]
                    if not coverage_suffices(post_hours, len(post_weeks), post_actual):
                        early_outcome = "waiting"
                        gather_first = None
                    else:
                        gather_first = max(
                            first_solcast_day or solcast_start_day, SATELLITE_FIRST_DAY
                        )
        elif initial_gather > ev_last:
            early_outcome = "waiting"
            gather_first = None
        fp = _input_fingerprint(
            scope_sha256=scope_sha256,
            current_models=current_models,
            capacity_id=capacity.pk,
            evidence_first=ev_first,
            evidence_last=ev_last,
            gather_first=gather_first,
            incident_revision_ids=incident_revision_ids,
            observation_watermark=obs_watermark,
            effective_meter_snapshot_ids=eff_snap_ids,
            meter_withdrawal_ids=withdrawal_ids,
            eligible_solcast_snapshot_ids=solcast_ids,
            ghi_coverage_digest=_ghi_coverage_digest(batches, configuration, gather_first, ev_last),
        )
        return _SnapshotInputs(
            snapshot_now=snapshot_now,
            configuration=configuration,
            capacity_id=capacity.pk,
            rows=rows,
            in_service=in_service,
            meter=meter,
            activation=activation,
            current_models=current_models,
            scope_sha256=scope_sha256,
            today=today,
            evidence_first=ev_first,
            evidence_last=ev_last,
            start=start,
            end=end,
            solcast_start=solcast_start,
            gather_first=gather_first,
            incident_revision_ids=incident_revision_ids,
            observation_watermark=obs_watermark,
            effective_meter_snapshot_ids=eff_snap_ids,
            meter_withdrawal_ids=withdrawal_ids,
            eligible_solcast_snapshot_ids=solcast_ids,
            measured=measured,
            solcast_map=solcast_map,
            batches=batches,
            input_fingerprint=fp,
            early_outcome=early_outcome,
        )


def _stale_snapshot(claim: ScanClaim, snapshot_now: datetime) -> _SnapshotInputs:
    return _SnapshotInputs(
        snapshot_now=snapshot_now,
        configuration=claim.configuration,
        capacity_id=claim.capacity_id,
        rows=claim.capacity_rows,
        in_service=(),
        meter=OutageMeter(claim.measured_identity, None, claim.meter_starts_at),
        activation=claim.measured_activation,
        current_models={},
        scope_sha256="",
        today=claim.today,
        evidence_first=claim.today,
        evidence_last=claim.today - DAY,
        start=snapshot_now,
        end=snapshot_now,
        solcast_start=None,
        gather_first=None,
        incident_revision_ids=(),
        observation_watermark=None,
        effective_meter_snapshot_ids=(),
        meter_withdrawal_ids=(),
        eligible_solcast_snapshot_ids=(),
        measured={},
        solcast_map={},
        batches=[],
        input_fingerprint="",
        early_outcome="stale",
    )


def _should_clear_standing_refusal(
    claim: ScanClaim,
    *,
    clear_actionable: bool,
    configuration_id: int,
    meter_id: int | None,
    current_models: Mapping[str, str],
    fresh_fingerprint: str,
) -> bool:
    if clear_actionable:
        return True
    reason = claim.reference_unresolved_reason
    if not reason:
        return False
    if not _unresolved_scope_matches(
        reason=reason,
        configuration_id=claim.reference_unresolved_configuration_id,
        meter_id=claim.reference_unresolved_meter_id,
        models=claim.reference_unresolved_models,
        current_configuration_id=configuration_id,
        current_meter_id=meter_id,
        current_models=current_models,
    ):
        return True
    return (
        reason in RULE_UNRESOLVED_REASONS
        and claim.reference_work.get("input_fingerprint") != fresh_fingerprint
    )


def _save_gathered_batch(
    claim: ScanClaim,
    snapshot: _SnapshotInputs,
    gather_first: date,
    request: SatelliteRequest,
    series: SatelliteSeries,
    *,
    clear_actionable: bool,
) -> None:
    configuration = snapshot.configuration
    with transaction.atomic():
        locked = _lock_claimed_scan(claim)
        if locked is None:
            return
        plant, scan, now = locked
        existing = compatible_batches(scan.reference_work, configuration)
        updated_batches = _merge_batch(
            existing,
            _make_batch(configuration, request, series),
            today=snapshot.today,
            zone=configuration.timezone,
        )
        more_remain = (
            _next_missing_batch(
                updated_batches,
                configuration,
                gather_first,
                snapshot.evidence_last,
                snapshot.today,
                now,
            )
            is not None
        )
        work = dict(scan.reference_work)
        work["scope"] = snapshot.scope_sha256
        work["batches"] = updated_batches
        work["backoff_failures"] = 0
        scan.reference_work = work
        if (
            scan.restart_owed_from is None
            and plant.current_configuration_id == configuration.pk
            and steering_decision(
                configuration,
                meter_identity(configuration).identity,
                capacity_rows(current_capacity(plant.pk)),
            )
            is None
        ):
            scan.data_status = DetectionDataStatus.REFERENCE_UNVERIFIED
            scan.evaluated_at = now
        if clear_actionable or scan.reference_unresolved_reason == (
            OutageReferenceUnresolvedReason.SATELLITE_ACCESS_UNAVAILABLE
        ):
            clear_unresolved_fields(scan)
        scan.claimed_until = None
        scan.next_scan_at = now + CATCHUP if more_remain else now
        scan.save()


def _commit_evaluation(
    claim: ScanClaim,
    snapshot: _SnapshotInputs,
    outcome: BenchmarkWaiting | BenchmarkRefused | BenchmarkDecided,
    *,
    clear_actionable: bool,
    apply_decision: DecisionApplier,
) -> None:
    configuration = snapshot.configuration
    with transaction.atomic():
        locked = _lock_claimed_scan(claim, lock_region=True, select_config=True)
        if locked is None:
            return
        plant, scan, now = locked
        current_config = cast(PlantConfiguration, plant.current_configuration)
        current_cap = current_capacity(plant.pk)
        current_rows = capacity_rows(current_cap)
        current_meter = meter_identity(current_config)
        if steering_decision(current_config, current_meter.identity, current_rows) is not None:
            clear_unresolved_fields(scan)
            scan.claimed_until = None
            scan.next_scan_at = now
            scan.save()
            return
        current_binding = _binding_of(current_config)
        fence_intact = (
            current_config.pk == configuration.pk
            and current_cap.pk == snapshot.capacity_id
            and current_meter.identity == snapshot.meter.identity
            and current_meter.replacement_starts_at == snapshot.meter.replacement_starts_at
            and plant_activation(plant) == snapshot.activation
            and current_reference_models(current_config, current_rows) == snapshot.current_models
            and scan.restart_owed_from is None
            and not ProductionImportJob.objects.filter(
                plant_id=plant.pk, status__in=_IMPORT_ACTIVE_STATUSES
            ).exists()
            and current_incident_revision_ids(plant.pk, snapshot.start, snapshot.end)
            == snapshot.incident_revision_ids
            and _observation_watermark(plant.pk, current_config, now)
            == snapshot.observation_watermark
            and measurements.effective_meter_evidence(
                current_config, snapshot.start, snapshot.end, now
            )
            == (snapshot.effective_meter_snapshot_ids, snapshot.meter_withdrawal_ids)
            and (current_binding is None or _binding_available(current_binding))
            and _solcast_ids_for_fence(current_binding, snapshot.solcast_start, snapshot.end, now)
            == snapshot.eligible_solcast_snapshot_ids
        )
        if not fence_intact:
            kept_batches = compatible_batches(scan.reference_work, current_config)
            work = dict(scan.reference_work)
            work["batches"] = kept_batches
            scan.reference_work = work
            if (
                scan.restart_owed_from is None
                and plant.current_configuration_id == configuration.pk
                and scan.configuration_id == configuration.pk
            ):
                scan.data_status = DetectionDataStatus.REFERENCE_UNVERIFIED
            if clear_actionable:
                clear_unresolved_fields(scan)
            scan.claimed_until = None
            scan.next_scan_at = now
            scan.save()
            return
        if isinstance(outcome, BenchmarkDecided):
            decision = apply_decision(
                plant,
                current_config,
                current_rows,
                current_meter.identity,
                current_meter.replacement_starts_at,
                outcome.benchmark,
                now,
                scan=scan,
            )
            reconcile_candidates(current_config, decision, current_rows, now)
            clear_unresolved_fields(scan)
            work = dict(scan.reference_work)
            work["backoff_failures"] = 0
            if decision.source == OutageReferenceSource.SOLCAST:
                work = prune_cached_batches(work)
            else:
                work["batches"] = compatible_batches(work, current_config)
            scan.reference_work = work
            scan.save()
            return
        work = dict(scan.reference_work)
        work["scope"] = snapshot.scope_sha256
        work["input_fingerprint"] = snapshot.input_fingerprint
        work["backoff_failures"] = 0
        work["batches"] = compatible_batches(work, current_config)
        scan.reference_work = work
        if isinstance(outcome, BenchmarkRefused):
            _set_unresolved_fields(
                scan,
                reason=outcome.reason,
                configuration=current_config,
                meter_id=current_meter.identity,
                models=snapshot.current_models,
                now=now,
            )
        elif _should_clear_standing_refusal(
            claim,
            clear_actionable=clear_actionable,
            configuration_id=current_config.pk,
            meter_id=current_meter.identity,
            current_models=snapshot.current_models,
            fresh_fingerprint=snapshot.input_fingerprint,
        ):
            clear_unresolved_fields(scan)
        scan.data_status = DetectionDataStatus.REFERENCE_UNVERIFIED
        scan.evaluated_at = now
        scan.claimed_until = None
        scan.next_scan_at = now + RECHECK
        scan.save()


def _reference_was_tested(configuration: PlantConfiguration, rows: Sequence[Row]) -> bool:
    """How far horizontal light drifts by season against fixed panels was never tested on one
    source alone, so such a plant gets no new reference and no suggestions of short stops."""
    return (
        configuration.binding_id is not None
        or satellite_transfer_model(rows) != HORIZONTAL_IRRADIANCE_MODEL
    )


def advance_outage_reference(
    claim: ScanClaim,
    *,
    fetch_satellite: SatelliteFetcher = fetch_outage_satellite,
    apply_decision: DecisionApplier,
) -> None:
    """Gather missing satellite GHI batches and score/record the plant's outage reference."""
    configuration = claim.configuration
    ev_first = evidence_floor(
        configuration, claim.today, claim.meter_starts_at, rows=claim.capacity_rows
    )
    ev_last = claim.today - DAY

    # Step 1: configuration cap check (0 HTTP calls).
    if not cap_supported(configuration, claim.capacity_rows, claim.today, ev_first, ev_last):
        _publish_unsupported(claim)
        return

    if not _reference_was_tested(configuration, claim.capacity_rows):
        _finish_unverified(
            claim,
            next_scan_at=timezone.now() + RECHECK,
            set_evaluated_at=True,
            clear_unresolved=True,
        )
        return

    # Step 2: immediate actionable-reason resolution check.
    now = timezone.now()
    clear_actionable = False
    if (
        claim.reference_unresolved_reason
        == OutageReferenceUnresolvedReason.PAIRED_REFERENCE_UNAVAILABLE
    ):
        binding = _binding_of(configuration)
        if binding is None or _binding_available(binding):
            clear_actionable = True
    elif (
        claim.reference_unresolved_reason
        == OutageReferenceUnresolvedReason.SATELLITE_ACCESS_UNAVAILABLE
    ):
        blocker, _ = _satellite_access_probe(now)
        if blocker is None:
            clear_actionable = True

    # Step 3: defer while a production import is queued or writing (0 HTTP calls).
    if ProductionImportJob.objects.filter(
        plant_id=configuration.plant_id, status__in=_IMPORT_ACTIVE_STATUSES
    ).exists():
        _finish_unverified(
            claim,
            next_scan_at=now + CATCHUP,
            set_evaluated_at=False,
            clear_unresolved=clear_actionable,
        )
        return

    # Step 4: consistent read_snapshot(), measured gate, area/binding checks, Solcast pre-check.
    snapshot = _read_reference_snapshot(claim)
    now = timezone.now()
    if snapshot.early_outcome == "stale":
        _finish_unverified(
            claim,
            next_scan_at=now,
            set_evaluated_at=False,
            clear_unresolved=clear_actionable,
        )
        return
    if snapshot.early_outcome == "waiting":
        clear_refusal = _should_clear_standing_refusal(
            claim,
            clear_actionable=clear_actionable,
            configuration_id=snapshot.configuration.pk,
            meter_id=snapshot.meter.identity,
            current_models=snapshot.current_models,
            fresh_fingerprint=snapshot.input_fingerprint,
        )
        _finish_unverified(
            claim,
            next_scan_at=now + RECHECK,
            set_evaluated_at=True,
            clear_unresolved=clear_refusal,
            work_updates={
                "scope": snapshot.scope_sha256,
                "input_fingerprint": snapshot.input_fingerprint,
                "backoff_failures": 0,
            },
        )
        return
    if snapshot.early_outcome == "area_unsupported":
        _finish_unverified(
            claim,
            next_scan_at=now + RECHECK,
            set_evaluated_at=True,
            set_unresolved=(
                OutageReferenceUnresolvedReason.SATELLITE_AREA_UNSUPPORTED,
                snapshot.configuration,
                snapshot.meter.identity,
                snapshot.current_models,
            ),
            work_updates={
                "scope": snapshot.scope_sha256,
                "input_fingerprint": snapshot.input_fingerprint,
                "backoff_failures": 0,
            },
        )
        return
    if snapshot.early_outcome == "paired_unavailable":
        _finish_unverified(
            claim,
            next_scan_at=now + RECHECK,
            set_evaluated_at=True,
            set_unresolved=(
                OutageReferenceUnresolvedReason.PAIRED_REFERENCE_UNAVAILABLE,
                snapshot.configuration,
                snapshot.meter.identity,
                snapshot.current_models,
            ),
            work_updates={"scope": snapshot.scope_sha256, "backoff_failures": 0},
        )
        return
    if snapshot.early_outcome == "fit_not_established":
        _finish_unverified(
            claim,
            next_scan_at=now + RECHECK,
            set_evaluated_at=True,
            set_unresolved=(
                OutageReferenceUnresolvedReason.FIT_NOT_ESTABLISHED,
                snapshot.configuration,
                snapshot.meter.identity,
                snapshot.current_models,
            ),
            work_updates={
                "scope": snapshot.scope_sha256,
                "input_fingerprint": snapshot.input_fingerprint,
                "backoff_failures": 0,
            },
        )
        return

    gather_first = cast(date, snapshot.gather_first)

    # Step 5: unchanged advisory/rule refusal short-circuit (0 HTTP calls).
    if (
        not clear_actionable
        and claim.reference_unresolved_reason in ADVISORY_ONLY_UNRESOLVED_REASONS
        and _unresolved_scope_matches(
            reason=claim.reference_unresolved_reason,
            configuration_id=claim.reference_unresolved_configuration_id,
            meter_id=claim.reference_unresolved_meter_id,
            models=claim.reference_unresolved_models,
            current_configuration_id=snapshot.configuration.pk,
            current_meter_id=snapshot.meter.identity,
            current_models=snapshot.current_models,
        )
        and claim.reference_work.get("input_fingerprint") == snapshot.input_fingerprint
        and not _has_retryable_recent_gap(
            snapshot.batches,
            snapshot.configuration,
            gather_first,
            snapshot.evidence_last,
            snapshot.today,
            now,
        )
    ):
        _finish_unverified(
            claim,
            next_scan_at=now + RECHECK,
            set_evaluated_at=True,
            clear_unresolved=False,
        )
        return

    # Step 6: bounded satellite gathering (one <= 11-day batch per claim).
    next_batch = _next_missing_batch(
        snapshot.batches,
        snapshot.configuration,
        gather_first,
        snapshot.evidence_last,
        snapshot.today,
        now,
    )
    if next_batch is not None:
        blocker, transient = _satellite_access_probe(now, next_batch)
        if blocker is not None:
            _finish_unverified(
                claim,
                next_scan_at=now + RECHECK,
                set_evaluated_at=True,
                set_unresolved=(
                    OutageReferenceUnresolvedReason.SATELLITE_ACCESS_UNAVAILABLE,
                    snapshot.configuration,
                    snapshot.meter.identity,
                    snapshot.current_models,
                ),
            )
            return
        if transient is not None:
            backoff_at, inc = _quiet_backoff_for_code(transient, now)
            _finish_unverified(
                claim,
                next_scan_at=backoff_at,
                set_evaluated_at=False,
                clear_unresolved=clear_actionable,
                increment_backoff=inc,
            )
            return
        if morning_forecast_active(now, LEASE):
            _finish_unverified(
                claim,
                next_scan_at=now + CATCHUP,
                set_evaluated_at=False,
                clear_unresolved=clear_actionable,
            )
            return
        debit = debit_satellite_attempt(
            claim, clear_actionable=clear_actionable, require_unverified=True
        )
        if debit.status != "debited":
            return
        try:
            series = fetch_satellite(
                next_batch,
                configured_access(),
                now=timezone.now,
                usage=Usage.SATELLITE_BACKFILL,
                debit_day=debit.debit_day,
            )
        except OpenMeteoError as error:
            now = timezone.now()
            if error.code in SATELLITE_ACCESS_BLOCKER_CODES:
                _finish_unverified(
                    claim,
                    next_scan_at=now + RECHECK,
                    set_evaluated_at=True,
                    set_unresolved=(
                        OutageReferenceUnresolvedReason.SATELLITE_ACCESS_UNAVAILABLE,
                        snapshot.configuration,
                        snapshot.meter.identity,
                        snapshot.current_models,
                    ),
                )
                return
            backoff_at, inc = _quiet_backoff_for_code(error.code, now)
            if inc:
                log_failure(
                    logger,
                    "outage_reference_satellite_unavailable",
                    error,
                    code=error.code,
                )
            _finish_unverified(
                claim,
                next_scan_at=backoff_at,
                set_evaluated_at=False,
                clear_unresolved=clear_actionable,
                increment_backoff=inc,
            )
            return
        _save_gathered_batch(
            claim, snapshot, gather_first, next_batch, series, clear_actionable=clear_actionable
        )
        return

    # Step 7: lock-free evaluation from snapshot data and fenced final commit.
    satellite_series = _cached_series_for_scoring(
        snapshot.batches, snapshot.configuration, gather_first, snapshot.evidence_last
    )
    references = ReferenceHours(snapshot.solcast_map, satellite_series)
    zone = snapshot.configuration.timezone
    outcome: BenchmarkWaiting | BenchmarkRefused | BenchmarkDecided
    if snapshot.configuration.binding_id is not None:
        paired_days: list[PairedHistoryDay] = []
        for day in day_iterator(gather_first, snapshot.evidence_last):
            day_in_service = covering(snapshot.in_service, day)
            day_cap = cast(float, power_limit(snapshot.configuration, covering(snapshot.rows, day)))
            sol_hours = outage_sources.comparable_day(
                snapshot.configuration,
                day,
                snapshot.measured,
                references,
                source=SOLCAST_SOURCE,
                dc_capacity_mw=day_in_service.dc_mw,
                rows=snapshot.rows,
            )
            sat_hours = outage_sources.comparable_day(
                snapshot.configuration,
                day,
                snapshot.measured,
                references,
                source=SATELLITE_SOURCE,
                dc_capacity_mw=day_in_service.dc_mw,
                rows=snapshot.rows,
            )
            paired_days.append(
                PairedHistoryDay(day, day_in_service.dc_mw, day_cap, sol_hours, sat_hours)
            )
        outcome = evaluate_paired_history(
            paired_days,
            zone=zone,
            scope_sha256=snapshot.scope_sha256,
            reference_models=snapshot.current_models,
            input_fingerprint=snapshot.input_fingerprint,
            now=snapshot.snapshot_now,
        )
    else:
        single_days: list[HistoryDay] = []
        for day in day_iterator(gather_first, snapshot.evidence_last):
            day_in_service = covering(snapshot.in_service, day)
            day_cap = cast(float, power_limit(snapshot.configuration, covering(snapshot.rows, day)))
            sat_hours = outage_sources.comparable_day(
                snapshot.configuration,
                day,
                snapshot.measured,
                references,
                source=SATELLITE_SOURCE,
                dc_capacity_mw=day_in_service.dc_mw,
                rows=snapshot.rows,
            )
            single_days.append(HistoryDay(day, day_in_service.dc_mw, day_cap, sat_hours))
        outcome = evaluate_single_source_history(
            single_days,
            zone=zone,
            scope_sha256=snapshot.scope_sha256,
            reference_models=snapshot.current_models,
            input_fingerprint=snapshot.input_fingerprint,
            now=snapshot.snapshot_now,
        )
    _commit_evaluation(
        claim,
        snapshot,
        outcome,
        clear_actionable=clear_actionable,
        apply_decision=apply_decision,
    )
