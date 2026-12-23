from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from typing import Any, cast
from zoneinfo import ZoneInfo

import pytest
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.db import transaction
from django.test import Client
from django.utils import timezone

from pyracast.accounts.authorization import Member, Platform
from pyracast.accounts.models import Membership
from pyracast.incidents.detection_state import (
    OutageDetectionScan,
    OutageReferenceDecision,
    OutageReferenceSource,
)
from pyracast.incidents.models import OutageCandidate, OutageCandidateEvidence, PlantIncident
from pyracast.incidents.operations import create_incident, finish_incident, save_incident
from pyracast.irradiance import local_day_bounds
from pyracast.method_forecasts import outage_runtime
from pyracast.method_forecasts.outage_reference_benchmark import (
    ReferenceBenchmark,
    WeeklyErrors,
    scope_digest,
)
from pyracast.method_forecasts.outage_reference_runtime import (
    OutageBenchmark,
    eligible_plants,
    reconcile_candidates,
)
from pyracast.method_forecasts.outage_runtime import (
    _apply_recorded_decision,
    _claim,
    _historical_limit,
    _meter_identity,
    _publish,
    evaluate_claim,
    request_outage_rescan,
)
from pyracast.openmeteo.satellite import SatelliteRequest, SatelliteSeries
from pyracast.plants.capacity import capacity_rows, current_capacity
from pyracast.plants.models import Plant, PlantConfiguration, ProductionObservation
from pyracast.plants.outage_signals import DetectionHour, ReferencePiece, initial_checkpoint
from pyracast.regions.models import Region
from tests.support.domain import System
from tests.support.plant_capacity import MORNING, CapacitySite

HOUR = timedelta(hours=1)
DAY = timedelta(days=1)
BENCHMARK_START = datetime(2026, 10, 5, tzinfo=UTC)
UNSERIALIZED = frozenset({"id", "revision", "evaluated_at"})
EARLIER_SATELLITE_MODEL = "dwd_sis_europe_africa_v4"

type Hours = list[tuple[float, float]]

HEALTHY: Hours = [(60.0, 60.0)] * 5
STOP_AT_END: Hours = [(60.0, 60.0), (60.0, 60.0), (60.0, 0.0), (60.0, 0.0), (20.0, 20.0)]
STOP_AT_START: Hours = [(60.0, 0.0), (60.0, 0.0), (60.0, 60.0), (60.0, 60.0)]
STOP_THEN_RECOVERY: Hours = [(60.0, 0.0), (60.0, 0.0), (60.0, 60.0)]
J1_STOP_AT_END: Hours = [(60.0, 60.0), (60.0, 60.0), (60.0, 0.0), (60.0, 0.0)]
J1_WEAK_THEN_STOP: Hours = [(60.0, 15.0), (60.0, 0.0), (60.0, 0.0), (60.0, 60.0)]


def benchmark(
    winner: OutageReferenceSource, *, first: datetime = BENCHMARK_START
) -> ReferenceBenchmark:
    weeks = []
    for offset, hours, actual, lower in ((0, 16, 80, 2), (1, 18, 90, 9), (2, 30, 150, 21)):
        solcast, satellite = (lower, hours)
        if winner == OutageReferenceSource.SATELLITE:
            solcast, satellite = satellite, solcast
        weeks.append(
            WeeklyErrors(
                first.date() + offset * 7 * DAY,
                hours,
                actual,
                solcast,
                1,
                satellite,
                -1,
            )
        )
    return ReferenceBenchmark(
        "fixture-v1", "a" * 64, "b" * 64, first, first, first + 21 * DAY, tuple(weeks), {}
    )


def scan_days(monkeypatch: pytest.MonkeyPatch, days: dict[date, Hours]) -> None:
    """Serve each day's hours from 09:00 UTC as (reference MW, measured MWh) pairs."""

    def comparable_day(
        configuration: object, day: date, *args: object, **kwargs: object
    ) -> tuple[DetectionHour, ...]:
        start = datetime.combine(day, time(9), UTC)
        return tuple(
            DetectionHour(
                start + index * HOUR,
                start + (index + 1) * HOUR,
                (ReferencePiece(1, power, None),),
                measured,
            )
            for index, (power, measured) in enumerate(days.get(day, ()))
        )

    monkeypatch.setattr(outage_runtime, "comparable_day", comparable_day)


def reference_models_of(configuration: PlantConfiguration) -> dict[str, str]:
    """The reference model of each source's series for a configuration, written out by hand."""
    from pyracast.plants.capacity import capacity_rows, latest_capacity
    from pyracast.plants.layout import single_axis_for_reference

    binding = configuration.binding
    latest = latest_capacity(configuration.plant_id)
    tracker = single_axis_for_reference(capacity_rows(latest)) if latest is not None else False
    solcast_tracker = (
        tracker
        and binding is not None
        and binding.dc_capacity_kw is not None
        and binding.dc_capacity_kw > 0
        and 0 <= binding.losses_percent < 100
    )
    plane = "tracking-geometry-transfer-v1" if tracker else "horizontal-irradiance-v1"
    models: dict[str, str] = {
        OutageReferenceSource.SATELLITE: f"dwd_sis_europe_africa_v4/{plane}",
    }
    if binding is not None:
        models[OutageReferenceSource.SOLCAST] = (
            "tracking-geometry-transfer-v1" if solcast_tracker else "reference-power-transfer-v1"
        )
    return models


def reference_series(configuration: PlantConfiguration, source: str) -> dict[str, str]:
    return {
        "reference_source": source,
        "reference_model": reference_models_of(configuration)[source],
    }


def legacy_state(source: str, **fields: object) -> dict[str, object]:
    """A detector state as stored before reference series were named: it has no reference_model
    key at all."""
    state: dict[str, object] = {**initial_checkpoint(), **fields, "reference_source": source}
    del state["reference_model"]
    return state


def decision_evidence(configuration: PlantConfiguration) -> dict[str, object]:
    return {"reference_models": reference_models_of(configuration)}


def configuration_of(site: CapacitySite) -> PlantConfiguration:
    site.plant.refresh_from_db()
    configuration = site.plant.current_configuration
    assert configuration is not None
    return configuration


def recorded_support(candidate: OutageCandidate) -> tuple[tuple[datetime, datetime], ...]:
    """The hours the candidate's newest evidence rests on."""
    newest = OutageCandidateEvidence.objects.filter(candidate=candidate).latest("revision")
    return tuple(
        (datetime.fromisoformat(start), datetime.fromisoformat(end))
        for start, end in newest.support
    )


def new_scan(site: CapacitySite, *, now: datetime = MORNING) -> OutageDetectionScan:
    configuration = configuration_of(site)
    identity = _meter_identity(configuration).identity
    decisions = OutageReferenceDecision.objects.filter(
        configuration=configuration, meter_identity_id=identity
    )
    decision = decisions.order_by("-pk").first() or OutageReferenceDecision.objects.create(
        configuration=configuration,
        meter_identity_id=identity,
        source=OutageReferenceSource.SOLCAST,
        evidence=decision_evidence(configuration),
    )
    OutageDetectionScan.objects.filter(plant=site.plant).delete()
    return OutageDetectionScan.objects.create(
        plant=site.plant,
        configuration=configuration,
        next_scan_at=now,
        checkpoint={
            "detector": initial_checkpoint() | reference_series(configuration, decision.source),
            "meter_identity": identity,
        },
    )


def scan_through(scan: OutageDetectionScan, last: date, *, now: datetime = MORNING) -> None:
    for _ in range(60):
        scan.refresh_from_db()
        if scan.processed_through is not None and scan.processed_through >= last:
            return
        OutageDetectionScan.objects.filter(pk=scan.pk).update(next_scan_at=now)
        claim = _claim(scan.pk, now)
        assert claim is not None
        claim = replace(claim, end_day=min(claim.end_day, last))
        _publish(claim, evaluate_claim(claim, now), now)
    raise AssertionError(f"the scan did not reach {last}")


def listed(site: CapacitySite) -> list[dict[str, Any]]:
    response = site.client.get(f"{site.plant_url}outage-candidates/")
    assert response.status_code == 200, response.content
    return [
        {key: value for key, value in row.items() if key not in UNSERIALIZED}
        for row in response.json()["results"]
    ]


@dataclass(frozen=True)
class ScanOutcome:
    candidates: list[dict[str, Any]]
    processed_through: date | None
    detector: object


def outcome(site: CapacitySite) -> ScanOutcome:
    scan = OutageDetectionScan.objects.get(plant=site.plant)
    return ScanOutcome(listed(site), scan.processed_through, scan.checkpoint["detector"])


def history_limit(site: CapacitySite, *, now: datetime = MORNING) -> date:
    configuration = configuration_of(site)
    today = now.astimezone(ZoneInfo(configuration.timezone)).date()
    return _historical_limit(
        configuration, today, _meter_identity(configuration).replacement_starts_at
    )


def fresh_scan(site: CapacitySite, *batch_ends: date, now: datetime = MORNING) -> ScanOutcome:
    """Scan again from nothing but the reviewed candidates, their evidence and recorded outages."""
    rows = OutageCandidate.objects.filter(plant=site.plant)
    pending = rows.filter(review_status="pending")
    OutageCandidateEvidence.objects.filter(candidate__in=pending).delete()
    pending.delete()
    for row in rows:
        reviewed = OutageCandidateEvidence.objects.filter(candidate=row).latest("revision")
        row.tracked_from = row.starts_at
        row.tracked_through = row.observed_through
        row.tracked_support = reviewed.support
        row.save(update_fields=("tracked_from", "tracked_through", "tracked_support"))
    scan = new_scan(site, now=now)
    for last in batch_ends:
        scan_through(scan, last, now=now)
    return outcome(site)


@transaction.atomic
def record_outage_reference(
    plant_id: int,
    *,
    configuration_id: int,
    meter_identity_id: int | None,
    benchmark: OutageBenchmark,
    now: datetime,
) -> OutageReferenceDecision:
    """Record the benchmark's decision as an accepted evaluation does, without gathering light."""
    selected = benchmark.selection(now)
    region_id = Plant.objects.values_list("region_id", flat=True).get(pk=plant_id)
    Region.objects.select_for_update().filter(pk=region_id).first()
    plant = eligible_plants().select_for_update(of=("self",)).get(pk=plant_id)
    configuration = cast(PlantConfiguration, plant.current_configuration)
    rows = capacity_rows(current_capacity(plant.pk))
    meter = _meter_identity(configuration)
    if (configuration.pk, meter.identity) != (configuration_id, meter_identity_id):
        raise ValidationError(
            "The outage benchmark no longer matches the plant configuration or meter."
        )
    decision = _apply_recorded_decision(
        plant,
        configuration,
        rows,
        meter.identity,
        meter.replacement_starts_at,
        benchmark,
        now,
        selection=selected,
    )
    reconcile_candidates(configuration, decision, rows, timezone.now())
    return decision


def restart(
    kind: str,
    site: CapacitySite,
    *,
    entry: int = 2,
    row: dict[str, Any] | None = None,
    now: datetime = MORNING,
) -> None:
    configuration = configuration_of(site)
    if kind == "capacity":
        assert row is not None
        response = site.save("correct", entry=entry, **row)
        assert response.status_code == 200, response.content
    elif kind == "rescan":
        request_outage_rescan(
            Platform(site.system.admin), site.plant.pk, reason="Corrected meter readings", now=now
        )
    else:
        assert kind == "reference"
        record_outage_reference(
            site.plant.pk,
            configuration_id=configuration.pk,
            meter_identity_id=_meter_identity(configuration).identity,
            benchmark=replace(
                benchmark(OutageReferenceSource.SATELLITE),
                scope_sha256=scope_digest(
                    site.plant.pk, configuration.pk, _meter_identity(configuration).identity
                ),
                reference_models=reference_models_of(configuration),
            ),
            now=now,
        )


def serve_ghi(
    monkeypatch: pytest.MonkeyPatch,
    settings: Any,
    ghi: Callable[[datetime], float] = lambda _hour: 600.0,
) -> list[SatelliteRequest]:
    """Serve the satellite archive with each UTC hour's GHI in W/m² and record every request."""
    settings.PYRACAST_OPENMETEO_API_KEY = "fake-paid-key"
    requests: list[SatelliteRequest] = []

    def fetch(request: SatelliteRequest, *_: object, **__: object) -> SatelliteSeries:
        requests.append(request)
        hours = (
            request.start + index * HOUR for index in range((request.end - request.start) // HOUR)
        )
        return SatelliteSeries({hour: ghi(hour) for hour in hours}, 40, 29.005, request.end)

    monkeypatch.setattr(outage_runtime, "fetch_satellite", fetch)
    return requests


def record_outage(
    system: System,
    plant: Plant,
    starts_at: datetime,
    ends_at: datetime | None,
    effect: str,
    *,
    stations: Sequence[int] = (),
    panels_mw: float | None = None,
) -> PlantIncident:
    return create_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        kind="inverter",
        title="Recorded outage",
        notes="",
        starts_at=starts_at,
        ends_at=ends_at,
        effect=effect,
        stations_out=list(stations),
        available_dc_mw=panels_mw,
    )


def local_midnight(plant: Plant, day: date) -> datetime:
    configuration = plant.current_configuration
    assert configuration is not None
    return local_day_bounds(day, configuration.timezone)[0]


def hourly_readings(
    system: System,
    plant: Plant,
    day: date,
    energy_mwh: Mapping[int, float],
    *,
    quality: str = "valid",
) -> None:
    """Entered readings of the UTC hours of `day` named in `energy_mwh`."""
    utc_start = datetime.combine(day, time(0), UTC)
    configuration = plant.current_configuration
    assert configuration is not None
    ProductionObservation.objects.bulk_create(
        [
            ProductionObservation(
                plant=plant,
                configuration=configuration,
                measurement_basis=configuration.measurement_basis,
                starts_at=utc_start + hour * HOUR,
                ends_at=utc_start + (hour + 1) * HOUR,
                energy_mwh=energy,
                quality=quality,
                recorded_by=system.member,
                source="tenant-entered",
            )
            for hour, energy in energy_mwh.items()
        ],
    )


def readings(
    system: System, plant: Plant, day: date, low_indices: set[int], *, healthy_mwh: float = 55.0
) -> None:
    utc_start = datetime.combine(day, datetime.min.time(), tzinfo=UTC)
    configuration = plant.current_configuration
    assert configuration is not None
    ProductionObservation.objects.bulk_create(
        [
            ProductionObservation(
                plant=plant,
                configuration=configuration,
                measurement_basis=configuration.measurement_basis,
                starts_at=utc_start + index * HOUR,
                ends_at=utc_start + (index + 1) * HOUR,
                energy_mwh=0 if index in low_indices else healthy_mwh,
                recorded_by=system.member,
                source="tenant-entered",
            )
            for index in range(5, 14)
        ],
    )


def site_midnight(site: CapacitySite, day: date) -> datetime:
    return local_midnight(site.plant, day)


def earlier_configuration(
    site: CapacitySite, monkeypatch: pytest.MonkeyPatch, changed_at: datetime
) -> int:
    """Replace the plant's configuration at `changed_at` and answer the one it replaced."""
    earlier = configuration_of(site)
    monkeypatch.setattr(timezone, "now", lambda: changed_at)
    response = site.client.put(
        site.plant_url,
        {
            "name": site.plant.name,
            "production_start": (earlier.production_start - timedelta(days=1)).isoformat(),
            "expected_revision": site.plant.parameters_revision,
        },
        content_type="application/json",
    )
    monkeypatch.setattr(timezone, "now", lambda: MORNING)
    assert response.status_code == 200, response.content
    assert configuration_of(site).pk != earlier.pk
    return earlier.pk


def _shifted(support: list[list[str]], by: timedelta) -> list[list[str]]:
    return [
        [
            (datetime.fromisoformat(start) + by).isoformat(),
            (datetime.fromisoformat(end) + by).isoformat(),
        ]
        for start, end in support
    ]


def stale_card_of(
    template: OutageCandidate, configuration_id: int, by: timedelta
) -> OutageCandidate:
    """A pending card an earlier configuration's scan left, out of date, `by` from the template."""
    row = OutageCandidate.objects.get(pk=template.pk)
    support = OutageCandidateEvidence.objects.filter(candidate=row).latest("revision").support
    row.pk = None
    row.evidence = {**row.evidence, "configuration_id": configuration_id}
    row.status = "stale"
    row.ends_at = None
    for name in (
        "starts_at",
        "observed_through",
        "tracked_from",
        "tracked_through",
        "evidence_start",
        "evidence_end",
    ):
        setattr(row, name, getattr(row, name) + by)
    row.tracked_support = _shifted(row.tracked_support, by)
    row.save()
    OutageCandidateEvidence.objects.create(
        candidate=row, revision=row.revision, support=_shifted(support, by)
    )
    return row


def stations_record(site: CapacitySite, first: date, stations: list[int]) -> PlantIncident:
    return record_outage(
        site.system,
        site.plant,
        site_midnight(site, first),
        None,
        "stations_out",
        stations=stations,
    )


def viewer_client(site: CapacitySite) -> Client:
    viewer = User.objects.create(username="viewer")
    Membership.objects.create(tenant=site.system.tenant, user=viewer)
    client = Client()
    client.force_login(viewer)
    return client


def candidates_page(client: Client, site: CapacitySite) -> dict[str, Any]:
    response = client.get(f"{site.plant_url}outage-candidates/")
    assert response.status_code == 200, response.content
    return cast(dict[str, Any], response.json())


def listed_ids(site: CapacitySite) -> list[int]:
    return [row["id"] for row in candidates_page(site.client, site)["results"]]


def edit_outage(site: CapacitySite, record: PlantIncident, **values: Any) -> PlantIncident:
    record.refresh_from_db()
    fields = {
        "kind": record.kind,
        "title": record.title,
        "notes": record.notes,
        "starts_at": record.starts_at,
        "ends_at": record.ends_at,
        "effect": record.effect,
        "stations_out": list(record.stations_out),
        "available_dc_mw": record.available_dc_mw,
    }
    return save_incident(
        Member(site.system.member),
        site.system.tenant.pk,
        site.system.region.pk,
        site.plant.pk,
        incident_id=record.pk,
        expected_revision=record.revision,
        **(fields | values),
    )


def finish_outage(site: CapacitySite, record: PlantIncident, **how: Any) -> PlantIncident:
    record.refresh_from_db()
    return finish_incident(
        Member(site.system.member),
        site.system.tenant.pk,
        site.system.region.pk,
        site.plant.pk,
        incident_id=record.pk,
        expected_revision=record.revision,
        **how,
    )


def scan_again(scan: OutageDetectionScan, last: date, *, now: datetime = MORNING) -> None:
    """One claim whatever the cursor says, then on to `last`: a claim pays an owed restart."""
    OutageDetectionScan.objects.filter(pk=scan.pk).update(next_scan_at=now)
    claim = _claim(scan.pk, now)
    assert claim is not None
    _publish(claim, evaluate_claim(claim, now), now)
    scan_through(scan, last, now=now)


def outage_body(site: CapacitySite, effect: str, day: date) -> dict[str, Any]:
    """A whole local day for a partial effect, 09:00 to 10:00 UTC for a full or unknown one."""
    whole_days = effect in ("stations_out", "reduced_capacity")
    first_hour = datetime.combine(day, time(9), UTC)
    return {
        "kind": "inverter",
        "title": "Recorded outage",
        "notes": "",
        "starts_at": (site_midnight(site, day) if whole_days else first_hour).isoformat(),
        "ends_at": (
            site_midnight(site, day + timedelta(days=1)) if whole_days else first_hour + HOUR
        ).isoformat(),
        "effect": effect,
        "stations_out": [3, 7] if effect == "stations_out" else [],
        "available_dc_mw": 100 if effect == "reduced_capacity" else None,
    }


def write_outage(site: CapacitySite, effect: str, day: date) -> None:
    response = site.client.post(
        f"{site.plant_url}outages/", outage_body(site, effect, day), content_type="application/json"
    )
    assert response.status_code == 201, response.content
