from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from math import isfinite

from astral import Observer
from astral.sun import elevation
from django.db.models import Q, QuerySet

from pyracast.connections.models import SiteBinding
from pyracast.forecasts.models import (
    CollectionEndpoint,
    CollectionJobStatus,
    ForecastSnapshot,
    SnapshotSourceKind,
)
from pyracast.forecasts.sources import stored_intervals
from pyracast.forecasts.trust import reference_problems
from pyracast.incidents.candidate_retirement import ReferenceSeries
from pyracast.incidents.capacity_in_service import DatedInService
from pyracast.irradiance import local_day_bounds
from pyracast.openmeteo.satellite import (
    ARCHIVE_START,
    HOUR,
    SATELLITE_MODEL,
    SATELLITE_SOURCE,
    SatelliteRequest,
    SatelliteSeries,
)
from pyracast.plants.capacity import Row, capacity_rows, covering, current_capacity, local_day
from pyracast.plants.intervals import tile_exact
from pyracast.plants.measurements import Measurement
from pyracast.plants.models import ObservationQuality, PlantConfiguration
from pyracast.plants.outage_signals import DetectionHour, ReferencePiece
from pyracast.plants.transfer import (
    irradiance_power_mw,
    reference_power_mw,
    satellite_transfer_model,
    transfer_model,
)

SOLCAST_SOURCE = "solcast_estimated_actuals"
HALF_HOUR = HOUR / 2
MIN_ELEVATION_DEGREES = 15
# The part of the earth that the satellites behind the light see.
SOUTH, NORTH = -38, 65
WEST, EAST = -20, 60


@dataclass(frozen=True, slots=True)
class ReferenceHours:
    solcast: dict[datetime, tuple[ReferencePiece, ...]]
    satellite: SatelliteSeries | None


@dataclass(frozen=True, slots=True)
class PowerEvidence:
    value_mwh: float | None
    sources: tuple[str, ...] = ()
    observation_ids: tuple[int, ...] = ()
    snapshot_ids: tuple[int, ...] = ()
    # The hour's readings arrived but do not count: no collection job can change them.
    excluded: bool = False


def reference_model(configuration: PlantConfiguration, source: str, rows: Sequence[Row]) -> str:
    # Any change of how a series is built changes its name: decisions and detector state key on it.
    if source == SATELLITE_SOURCE:
        return f"{SATELLITE_MODEL}/{satellite_transfer_model(rows)}"
    return transfer_model(configuration, None, rows)


def current_reference_models(
    configuration: PlantConfiguration, rows: Sequence[Row]
) -> dict[str, str]:
    sources: tuple[str, ...] = (
        (SATELLITE_SOURCE, SOLCAST_SOURCE)
        if configuration.binding_id is not None
        else (SATELLITE_SOURCE,)
    )
    return {source: reference_model(configuration, source, rows) for source in sources}


def current_reference_series(plant_id: int) -> frozenset[ReferenceSeries]:
    # Prefetched, not joined: a plant without a reference site reads no provider table.
    configurations = PlantConfiguration.objects.filter(plant_id=plant_id).prefetch_related(
        "binding"
    )
    rows = capacity_rows(current_capacity(plant_id))
    return frozenset(
        ReferenceSeries(configuration.pk, source, model)
        for configuration in configurations
        for source, model in current_reference_models(configuration, rows).items()
    )


def solcast_snapshots(
    binding: SiteBinding,
    start: datetime,
    end: datetime,
    cutoff: datetime,
) -> QuerySet[ForecastSnapshot]:
    return (
        ForecastSnapshot.objects.filter(
            binding=binding,
            job__binding=binding,
            job__status=CollectionJobStatus.SUCCEEDED,
            job__available_at__lte=cutoff,
            source_kind=SnapshotSourceKind.ESTIMATED_ACTUALS,
            issued_at__isnull=True,
            coverage_start__lt=end,
            coverage_end__gt=start,
            available_at__lte=cutoff,
            collected_at__lte=cutoff,
        )
        .filter(
            Q(
                job__endpoint=CollectionEndpoint.ESTIMATED_ACTUALS,
                job__reference_import__isnull=True,
            )
            | Q(
                job__endpoint=CollectionEndpoint.HISTORICAL_IMPORT,
                job__reference_import__binding=binding,
            )
        )
        .select_related("job")
        .defer("raw_payload")
        .order_by("job__endpoint", "-collected_at", "-pk")
    )


def solcast_hours_with_ids(
    configuration: PlantConfiguration,
    start: datetime,
    end: datetime,
    cutoff: datetime,
    capacity_in_service: tuple[DatedInService, ...],
    rows: Sequence[Row],
) -> tuple[dict[datetime, tuple[ReferencePiece, ...]], tuple[int, ...]]:
    binding = configuration.binding
    if binding is None or reference_problems(binding):
        return {}, ()
    snapshots = list(solcast_snapshots(binding, start, end, cutoff))
    snapshot_ids = tuple(snapshot.pk for snapshot in snapshots)
    pieces: dict[datetime, ReferencePiece] = {}
    model = transfer_model(configuration, None, rows)
    for snapshot in snapshots:
        for row in stored_intervals(snapshot):
            left, right = row.start.astimezone(UTC), row.end.astimezone(UTC)
            if (
                left < start
                or right > end
                or right > cutoff
                or right - left != HALF_HOUR
                or left.minute not in (0, 30)
                or left.second
                or left.microsecond
                or (row.original_start is not None and row.original_start != left)
                or (row.original_end is not None and row.original_end != right)
                or row.power_kw is None
                or row.power_kw < 0
                or left in pieces
            ):
                continue
            in_service = covering(capacity_in_service, local_day(left, configuration.timezone))
            power = reference_power_mw(
                configuration,
                left,
                right,
                row.power_kw,
                model_version=model,
                dc_capacity_mw=in_service.dc_mw,
                rows=rows,
            )
            if isfinite(power) and power >= 0:
                pieces[left] = ReferencePiece(
                    0.5, power, snapshot.pk, row.power_kw >= 0.98 * binding.capacity_kw
                )
    hours: dict[datetime, tuple[ReferencePiece, ...]] = {
        hour: (piece, pieces[hour + HALF_HOUR])
        for hour, piece in pieces.items()
        if hour.minute == 0 and hour + HALF_HOUR in pieces
    }
    return hours, snapshot_ids


def solcast_hours(
    configuration: PlantConfiguration,
    start: datetime,
    end: datetime,
    cutoff: datetime,
    capacity_in_service: tuple[DatedInService, ...],
    rows: Sequence[Row],
) -> dict[datetime, tuple[ReferencePiece, ...]]:
    return solcast_hours_with_ids(configuration, start, end, cutoff, capacity_in_service, rows)[0]


def _anchor_hour(moment: datetime) -> datetime:
    return moment.astimezone(UTC).replace(minute=0, second=0, microsecond=0)


def _full_hours(start: datetime, end: datetime) -> tuple[datetime, ...]:
    first = _anchor_hour(start)
    if first < start:
        first += HOUR
    return tuple(first + i * HOUR for i in range((end - first) // HOUR))


def measured_hours(rows: Iterable[Measurement]) -> dict[datetime, PowerEvidence]:
    by_hour: dict[datetime, list[Measurement]] = {}
    for row in rows:
        start = _anchor_hour(row.starts_at)
        last = max(start, _anchor_hour(row.ends_at - timedelta(microseconds=1)))
        for index in range((last - start) // HOUR + 1):
            by_hour.setdefault(start + index * HOUR, []).append(row)
    return {hour: _measurement_evidence(hour, readings) for hour, readings in by_hour.items()}


def _spans_hour(hour: datetime, rows: list[Measurement]) -> bool:
    return tile_exact(rows, hour, hour + HOUR) is not None and all(
        isfinite(row.energy_mwh) and row.energy_mwh >= 0 for row in rows
    )


def _measurement_evidence(hour: datetime, rows: list[Measurement]) -> PowerEvidence:
    spans = _spans_hour(hour, rows)
    if not spans or any(row.quality != ObservationQuality.VALID for row in rows):
        # Manual precedence drops every provider reading a manual one overlaps.
        manual = any(row.snapshot is None for row in rows)
        return PowerEvidence(None, excluded=spans or manual)
    return PowerEvidence(
        sum(row.energy_mwh for row in sorted(rows, key=lambda reading: reading.starts_at)),
        tuple(sorted({"manual" if row.snapshot is None else row.source for row in rows})),
        tuple(sorted(row.pk for row in rows if row.pk is not None)),
        tuple(sorted({row.snapshot.pk for row in rows if row.snapshot is not None})),
    )


def satellite_area_supported(latitude: float, longitude: float) -> bool:
    return SOUTH <= latitude <= NORTH and WEST <= longitude < EAST


def in_satellite_area(configuration: str) -> Q:
    """The same area for rows that reach a plant configuration through `configuration`."""
    return Q(
        **{
            f"{configuration}__latitude__range": (SOUTH, NORTH),
            f"{configuration}__longitude__gte": WEST,
            f"{configuration}__longitude__lt": EAST,
        }
    )


def satellite_request(
    configuration: PlantConfiguration, start: datetime, end: datetime
) -> SatelliteRequest | None:
    if not satellite_area_supported(configuration.latitude, configuration.longitude):
        return None
    utc_hours = _full_hours(max(start, ARCHIVE_START), end)
    if not utc_hours:
        return None
    return SatelliteRequest(
        configuration.latitude, configuration.longitude, utc_hours[0], utc_hours[-1] + HOUR
    )


def _satellite_piece(
    configuration: PlantConfiguration,
    hour: datetime,
    ghi_wm2: float,
    transfer: str,
    dc_capacity_mw: float,
) -> ReferencePiece:
    power = irradiance_power_mw(
        configuration,
        hour,
        hour + HOUR,
        ghi_wm2,
        model_version=transfer,
        dc_capacity_mw=dc_capacity_mw,
    )
    return ReferencePiece(1, power, None)


def comparable_day(
    configuration: PlantConfiguration,
    day: date,
    measured: dict[datetime, PowerEvidence],
    references: ReferenceHours,
    *,
    source: str,
    dc_capacity_mw: float,
    rows: Sequence[Row],
) -> tuple[DetectionHour, ...]:
    start, end = local_day_bounds(day, configuration.timezone)
    observer = Observer(configuration.latitude, configuration.longitude)
    radiation = references.satellite.ghi_wm2 if references.satellite is not None else {}
    transfer = satellite_transfer_model(rows)
    result = []
    for hour in _full_hours(start, end):
        if elevation(observer, hour + HALF_HOUR, with_refraction=False) < MIN_ELEVATION_DEGREES:
            continue
        power = measured.get(hour, PowerEvidence(None))
        ghi = None
        if source == SOLCAST_SOURCE:
            pieces = references.solcast.get(hour, ())
        else:
            ghi = radiation.get(hour)
            pieces = (
                ()
                if ghi is None
                else (_satellite_piece(configuration, hour, ghi, transfer, dc_capacity_mw),)
            )
        result.append(
            DetectionHour(
                hour,
                hour + HOUR,
                pieces,
                power.value_mwh,
                power.sources,
                power.observation_ids,
                power.snapshot_ids,
                ghi,
            )
        )
    return tuple(result)
