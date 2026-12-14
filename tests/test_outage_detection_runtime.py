from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from typing import Any, cast

import httpx
import pytest
from django.conf import LazySettings
from django.contrib.auth.models import User
from django.test import Client
from django.utils import timezone
from dramatiq.brokers.stub import StubBroker

from pyracast.accounts.authorization import Member, Platform
from pyracast.accounts.models import Membership, WorkspaceRole
from pyracast.connections.models import ProviderAccount, SiteBinding
from pyracast.connections.secrets import encrypt_secret
from pyracast.incidents.capacity_in_service import capacity_in_service, partial_outages
from pyracast.incidents.detection_state import (
    DetectionDataStatus,
    OutageDetectionScan,
    OutageReferenceDecision,
    OutageReferenceSource,
)
from pyracast.incidents.evidence import pinned_incidents
from pyracast.incidents.models import IncidentRevision, OutageCandidate, OutageCandidateEvidence
from pyracast.irradiance import local_day_bounds
from pyracast.method_forecasts.outage_runtime import (
    _claim,
    _publish,
    deliver_outage_detection,
    dispatch_outage_detection,
    evaluate_claim,
)
from pyracast.method_forecasts.outage_sources import solcast_hours
from pyracast.openmeteo.access import Access
from pyracast.openmeteo.satellite import (
    SATELLITE_MODEL,
    SatelliteRequest,
    SatelliteSeries,
)
from pyracast.plants.capacity import Row, capacity_rows
from pyracast.plants.measurements import select_measurements
from pyracast.plants.models import Plant, PlantConfiguration, ProductionObservation
from pyracast.plants.outage_signals import DetectionCheckpoint, initial_checkpoint
from tests.support.domain import NOW, System, plant_today
from tests.support.method_issues import capacity_of, count_stations, enrol_capacity
from tests.support.outage_scan import (
    decision_evidence,
    hourly_readings,
    legacy_state,
    local_midnight,
    readings,
    record_outage,
    reference_models_of,
    reference_series,
    scan_through,
    serve_ghi,
)
from tests.support.plant_operations import make_plant, snapshot_for
from tests.support.satellite import serve_satellite, steady

HOUR = timedelta(hours=1)
DAY = timedelta(days=1)
TARGET_DAY = date(2026, 11, 8)


def configuration_of_plant(plant: Plant) -> PlantConfiguration:
    configuration = plant.current_configuration
    assert configuration is not None
    return configuration


def approved_configuration_id(plant: Plant) -> int:
    configuration_id = plant.current_configuration_id
    assert configuration_id is not None
    return configuration_id


def verified_scan(
    plant: Plant,
    *,
    processed_through: date | None = TARGET_DAY - DAY,
    state: DetectionCheckpoint | None = None,
    source: OutageReferenceSource = OutageReferenceSource.SATELLITE,
    identity: int | None = None,
    status: DetectionDataStatus = DetectionDataStatus.PENDING,
) -> OutageDetectionScan:
    configuration = plant.current_configuration
    assert configuration is not None
    OutageReferenceDecision.objects.create(
        configuration=configuration,
        meter_identity_id=identity,
        source=source,
        evidence=decision_evidence(configuration),
    )
    return OutageDetectionScan.objects.create(
        plant=plant,
        configuration=configuration,
        next_scan_at=NOW,
        processed_through=processed_through,
        data_status=status,
        checkpoint={
            "detector": {
                **(state or initial_checkpoint()),
                **reference_series(configuration, source),
            },
            "meter_identity": identity,
        },
    )


@pytest.mark.django_db(transaction=True)
def test_new_scan_is_scheduled_with_a_durable_dispatch_reservation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.orchestration.kinds import OUTAGE_DETECTION

    _, plant = make_plant(monkeypatch)
    broker = StubBroker()
    actor = OUTAGE_DETECTION.make_actor(broker)
    assert dispatch_outage_detection(actor, now=NOW) == 1
    [queued] = list(broker.queues[actor.queue_name].queue)
    scan = OutageDetectionScan.objects.get(plant=plant)
    assert str(scan.pk).encode() in queued
    assert scan.data_status == DetectionDataStatus.REFERENCE_UNVERIFIED
    assert dispatch_outage_detection(actor, now=NOW) == 0
    assert OutageDetectionScan.objects.filter(plant=plant).count() == 1


@pytest.mark.django_db(transaction=True)
def test_worker_publishes_using_actual_satellite_and_meter_evidence_only(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    system, plant = make_plant(monkeypatch)
    readings(system, plant, TARGET_DAY, {8, 9})
    settings.PYRACAST_OPENMETEO_API_KEY = "fake-paid-key"
    future = NOW + HOUR
    requests: list[SatelliteRequest] = []

    def response(request: SatelliteRequest, access: Access, **_: object) -> SatelliteSeries:
        assert access.key == "fake-paid-key"
        requests.append(request)
        return SatelliteSeries(
            {request.start + i * HOUR: 600 for i in range((request.end - request.start) // HOUR)},
            40,
            29.005,
            future,
        )

    # A stored issued forecast with overlapping hours is deliberately present.
    snapshot_for(system, TARGET_DAY, power_kw=0.99, available_at=NOW)
    monkeypatch.setattr("pyracast.method_forecasts.outage_runtime.fetch_satellite", response)
    monkeypatch.setattr(timezone, "now", lambda: future)
    scan = verified_scan(plant)

    deliver_outage_detection(scan.pk)
    deliver_outage_detection(scan.pk)

    report = OutageCandidate.objects.get(plant=plant)
    assert report.kind == "short_stop"
    assert report.status == "recovered"
    assert report.starts_at == datetime(2026, 11, 8, 8, tzinfo=UTC)
    assert report.ends_at == datetime(2026, 11, 8, 10, tzinfo=UTC)
    assert report.expected_mwh == pytest.approx(117)
    assert report.actual_mwh == 0
    assert report.evidence["configuration_id"] == plant.current_configuration_id
    assert report.evidence["reference_source"] == "dwd_mtg_open_meteo"
    assert report.evidence["meter_sources"] == ["manual"]
    assert report.evidence["reference_snapshot_ids"] == []
    assert report.evidence["satellite_grid"] == [40, 29.005]
    assert OutageCandidateEvidence.objects.filter(candidate=report).count() == 1
    assert len(requests) == 1
    scan.refresh_from_db()
    assert scan.processed_through == TARGET_DAY
    assert scan.data_status == "available"
    assert scan.last_usable_at is not None
    assert scan.evaluated_at == future
    assert scan.claimed_until is None


@pytest.mark.django_db(transaction=True)
def test_a_stop_under_an_open_partial_record_is_still_raised(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    system, plant = make_plant(monkeypatch)
    count_stations(plant, system.admin, NOW - HOUR)
    readings(system, plant, TARGET_DAY, {8, 9})
    future = NOW + HOUR
    start, end = local_day_bounds(TARGET_DAY, system.region.timezone)
    record_outage(system, plant, start, end, "stations_out", stations=(3, 7))
    requests = serve_ghi(monkeypatch, settings)
    monkeypatch.setattr(timezone, "now", lambda: future)
    scan = verified_scan(plant)

    deliver_outage_detection(scan.pk)
    deliver_outage_detection(scan.pk)

    measured = select_measurements(configuration_of_plant(plant), start, end, future)[0]
    assert measured
    assert {row.quality for row in measured} == {"outage"}
    [stop] = OutageCandidate.objects.filter(plant=plant)
    assert stop.kind == "short_stop"
    assert (stop.starts_at, stop.ends_at) == (at(TARGET_DAY, 8), at(TARGET_DAY, 10))
    assert stop.expected_mwh == pytest.approx(117 * 26 / 28)
    assert stop.actual_mwh == 0
    assert len(requests) == 1
    scan.refresh_from_db()
    assert (scan.processed_through, scan.data_status) == (TARGET_DAY, DetectionDataStatus.AVAILABLE)


def stations_half_out(system: System, plant: Plant, first: date, last: date) -> None:
    """Stations 1 to 14 of 28 out from `first` through `last`: 65 of 130 MWp in service."""
    count_stations(plant, system.admin, NOW - 2 * HOUR)
    record_outage(
        system,
        plant,
        local_midnight(plant, first),
        local_midnight(plant, last + DAY),
        "stations_out",
        stations=range(1, 15),
    )


@pytest.mark.django_db(transaction=True)
def test_a_stop_recovers_on_an_hour_above_the_floor_for_the_panels_in_service(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    system, plant = make_plant(monkeypatch)
    stations_half_out(system, plant, TARGET_DAY, TARGET_DAY)
    # At the stop factor 0.75: 65 MWp x 0.3 x 0.75 = 14.625 MWh, between 0.15 x 65 = 9.75 MWh
    # and 0.15 x 130 = 19.5 MWh.
    hourly_readings(system, plant, TARGET_DAY, {7: 39.0, 8: 0.0, 9: 0.0, 10: 19.5, 11: 39.0})
    serve_ghi(monkeypatch, settings, lambda hour: 300.0 if hour == at(TARGET_DAY, 10) else 600.0)
    monkeypatch.setattr(timezone, "now", lambda: NOW + HOUR)
    scan = verified_scan(plant)

    deliver_outage_detection(scan.pk)

    [stop] = OutageCandidate.objects.filter(plant=plant)
    assert (stop.starts_at, stop.ends_at, stop.status) == (
        at(TARGET_DAY, 8),
        at(TARGET_DAY, 10),
        "recovered",
    )
    assert stop.expected_mwh == pytest.approx(2 * 65 * 0.6 * 0.75)


@pytest.mark.django_db(transaction=True)
def test_a_stop_without_a_witness_recovers_the_next_day_above_the_floor_in_service(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    system, plant = make_plant(monkeypatch)
    stopped = TARGET_DAY - DAY
    stations_half_out(system, plant, stopped, TARGET_DAY)
    hourly_readings(system, plant, stopped, {8: 39.0, 9: 39.0, 10: 39.0, 11: 0.0, 12: 0.0})
    hourly_readings(system, plant, TARGET_DAY, {8: 19.5})
    serve_ghi(monkeypatch, settings, lambda hour: 300.0 if hour == at(TARGET_DAY, 8) else 600.0)
    monkeypatch.setattr(timezone, "now", lambda: NOW + HOUR)
    scan = verified_scan(plant, processed_through=stopped - DAY)

    deliver_outage_detection(scan.pk)

    [stop] = OutageCandidate.objects.filter(plant=plant)
    assert (stop.starts_at, stop.ends_at, stop.status) == (
        at(stopped, 11),
        at(TARGET_DAY, 8),
        "recovered",
    )


@pytest.mark.django_db(transaction=True)
def test_missing_meter_history_is_visible_without_calling_satellite(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, plant = make_plant(monkeypatch)
    scan = verified_scan(plant)
    monkeypatch.setattr(
        "pyracast.method_forecasts.outage_runtime.fetch_satellite",
        lambda *_args, **_kwargs: pytest.fail("Never call for a day without meter readings."),
    )
    deliver_outage_detection(scan.pk)
    scan.refresh_from_db()
    assert scan.processed_through == TARGET_DAY - DAY
    assert scan.data_status == "missing_production"
    assert scan.last_usable_at is None
    assert scan.evaluated_at == NOW
    assert not OutageCandidate.objects.filter(plant=plant).exists()


@pytest.mark.django_db(transaction=True)
def test_solcast_requires_current_authorization_and_uses_native_capacity_normalization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    configuration = plant.current_configuration
    assert configuration is not None
    start, end = local_day_bounds(TARGET_DAY, system.binding.timezone)
    snapshot_for(system, TARGET_DAY, power_kw=0.9, available_at=NOW)
    actual = snapshot_for(
        system,
        TARGET_DAY,
        power_kw=0.4,
        available_at=NOW,
        source_kind="estimated_actuals",
        collected_at=NOW,
    )
    actual.job.endpoint = "estimated_actuals"
    actual.job.status = "succeeded"
    actual.job.save(update_fields=("endpoint", "status"))
    rows = capacity_rows(capacity_of(configuration.plant))
    assert (
        solcast_hours(
            configuration,
            start,
            end,
            NOW,
            capacity_in_service(rows, (), configuration.timezone),
            rows,
        )
        == {}
    )

    ProviderAccount.objects.filter(pk=system.account.pk).update(
        provider="solcast",
        encrypted_api_key=encrypt_secret("fixture-solcast-key"),
        authorization_reference="Fixture commercial license",
        authorized_at=NOW - DAY,
        authorized_by=system.admin,
    )
    SiteBinding.objects.filter(pk=system.binding.pk).update(
        settings_verification_reference="Fixture horizontal AC",
    )
    configuration.refresh_from_db()
    result = solcast_hours(
        configuration,
        start,
        end,
        NOW,
        capacity_in_service(rows, (), configuration.timezone),
        rows,
    )
    [first, second] = result[start]
    assert first.snapshot_id == second.snapshot_id == actual.pk
    assert first.duration_hours + second.duration_hours == 1
    assert first.power_mw == second.power_mw == pytest.approx(52)
    assert not first.clipped
    assert (
        solcast_hours(
            configuration,
            start,
            end,
            NOW - HOUR,
            capacity_in_service(rows, (), configuration.timezone),
            rows,
        )
        == {}
    )


@pytest.mark.django_db(transaction=True)
def test_two_nights_and_next_day_recovery_preserve_separate_observed_intervals(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    system, plant = make_plant(monkeypatch)
    readings(system, plant, TARGET_DAY - DAY, {10, 11, 12, 13})
    readings(system, plant, TARGET_DAY, {5, 6, 7, 8, 9})
    settings.PYRACAST_OPENMETEO_API_KEY = "fake-paid-key"

    def response(request: SatelliteRequest, _access: Access, **_: object) -> SatelliteSeries:
        return SatelliteSeries(
            {request.start + i * HOUR: 600 for i in range((request.end - request.start) // HOUR)},
            40,
            29.005,
            NOW,
        )

    monkeypatch.setattr("pyracast.method_forecasts.outage_runtime.fetch_satellite", response)
    scan = verified_scan(plant, processed_through=TARGET_DAY - 2 * DAY)
    deliver_outage_detection(scan.pk)

    report = OutageCandidate.objects.get(plant=plant)
    assert report.starts_at.date() == TARGET_DAY - DAY
    assert report.ends_at == datetime(2026, 11, 8, 10, tzinfo=UTC)
    latest = OutageCandidateEvidence.objects.filter(candidate=report).latest("revision")
    assert len(latest.support) == 2
    assert report.status == "recovered"


@pytest.mark.django_db(transaction=True)
def test_worker_reports_a_reference_refusal_and_does_not_advance_recent_missing_days(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    from pyracast.openmeteo.client import OpenMeteoError

    system, plant = make_plant(monkeypatch)
    readings(system, plant, TARGET_DAY, set())
    settings.PYRACAST_OPENMETEO_API_KEY = "fake-paid-key"

    def reject(*_args: object, **_kwargs: object) -> SatelliteSeries:
        raise OpenMeteoError("provider_access_denied", retryable=False)

    monkeypatch.setattr("pyracast.method_forecasts.outage_runtime.fetch_satellite", reject)
    scan = verified_scan(plant)
    deliver_outage_detection(scan.pk)
    scan.refresh_from_db()
    assert scan.data_status == "missing_reference"
    assert scan.processed_through == TARGET_DAY - DAY
    assert scan.last_usable_at is None
    assert not OutageCandidate.objects.filter(plant=plant).exists()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "source",
    [None, OutageReferenceSource.SOLCAST, OutageReferenceSource.SATELLITE],
)
def test_scan_uses_only_the_verified_reference_even_if_it_has_no_data(
    monkeypatch: pytest.MonkeyPatch, source: OutageReferenceSource | None
) -> None:
    system, plant = make_plant(monkeypatch)
    readings(system, plant, TARGET_DAY, {8, 9})
    calls: list[OutageReferenceSource] = []

    def no_solcast(*_args: object) -> dict[datetime, tuple[()]]:
        calls.append(OutageReferenceSource.SOLCAST)
        return {}

    def no_satellite(*_args: object) -> None:
        calls.append(OutageReferenceSource.SATELLITE)

    runtime = "pyracast.method_forecasts.outage_runtime"
    monkeypatch.setattr(f"{runtime}.solcast_hours", no_solcast)
    monkeypatch.setattr(f"{runtime}._satellite", no_satellite)
    if source is None:
        configuration = plant.current_configuration
        assert configuration is not None
        scan = OutageDetectionScan.objects.create(
            plant=plant,
            configuration_id=approved_configuration_id(plant),
            next_scan_at=NOW,
            processed_through=TARGET_DAY - DAY,
            checkpoint={
                "detector": initial_checkpoint()
                | reference_series(configuration, OutageReferenceSource.SOLCAST),
                "meter_identity": None,
            },
        )
    else:
        scan = verified_scan(plant, source=source)

    deliver_outage_detection(scan.pk)

    scan.refresh_from_db()
    assert calls == ([] if source is None else [source])
    assert scan.data_status == ("reference_unverified" if source is None else "missing_reference")
    assert scan.processed_through == TARGET_DAY - DAY
    assert not OutageCandidate.objects.filter(plant=plant).exists()


@pytest.mark.django_db(transaction=True)
def test_worker_lease_rejects_duplicate_and_expired_publications(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.method_forecasts.outage_runtime import _claim, _publish, evaluate_claim

    system, plant = make_plant(monkeypatch)
    scan = verified_scan(plant)
    claim = _claim(scan.pk, NOW)
    assert claim is not None
    assert _claim(scan.pk, NOW + timedelta(seconds=1)) is None
    result = evaluate_claim(claim, NOW)
    _publish(claim, result, claim.lease_end)
    scan.refresh_from_db()
    assert scan.evaluated_at is None

    replacement = _claim(scan.pk, claim.lease_end)
    assert replacement is not None
    _publish(claim, result, replacement.lease_end - timedelta(seconds=1))
    scan.refresh_from_db()
    assert scan.evaluated_at is None
    assert scan.claimed_until == replacement.lease_end
    deliver_outage_detection(scan.pk + 170000)

    from pyracast.trash import trash_region

    trash_region(Member(system.member), system.tenant.pk, system.region.pk)
    assert _claim(scan.pk, replacement.lease_end) is None
    _publish(replacement, result, claim.lease_end)
    scan.refresh_from_db()
    assert scan.evaluated_at is None


@pytest.mark.django_db(transaction=True)
def test_unsupported_cap_does_not_run_a_scan(monkeypatch: pytest.MonkeyPatch) -> None:
    from pyracast.plants.models import PlantConfiguration

    _, plant = make_plant(monkeypatch)
    configuration_id = plant.current_configuration_id
    assert configuration_id is not None
    PlantConfiguration.objects.filter(pk=configuration_id).update(measurement_basis="ac_generation")
    scan = verified_scan(plant)
    deliver_outage_detection(scan.pk)
    scan.refresh_from_db()
    assert scan.data_status == "unsupported_configuration"


def test_outage_dispatch_waits_outside_the_live_forecast_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.orchestration.kinds import OUTAGE_DETECTION
    from pyracast.update_clock import MORNING_UTC

    near_issue = datetime.combine(TARGET_DAY, MORNING_UTC) - timedelta(minutes=13)
    monkeypatch.setattr(timezone, "now", lambda: near_issue)
    actor = OUTAGE_DETECTION.make_actor(StubBroker())
    assert dispatch_outage_detection(actor, now=near_issue) == 0
    deliver_outage_detection(1)


@pytest.mark.django_db(transaction=True)
def test_operator_rescan_retracts_old_shadow_support_and_invalidates_inflight_delivery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from django.core.management import CommandError, call_command

    from pyracast.incidents.candidates import (
        RejectCandidate,
        pending_intervals_as_of,
        review_candidate,
        sync_signals,
    )
    from pyracast.method_forecasts.outage_runtime import (
        _claim,
        _historical_limit,
        _publish,
        evaluate_claim,
    )
    from pyracast.plants.outage_signals import OutageSignal

    system, plant = make_plant(monkeypatch)
    configuration_id = approved_configuration_id(plant)
    first = TARGET_DAY - 120 * DAY
    left = datetime.combine(first, datetime.min.time(), tzinfo=UTC) + 8 * HOUR
    right = left + 2 * HOUR
    newer_left = left + 10 * DAY
    newer_right = newer_left + 2 * HOUR
    reported = NOW - DAY

    def signal(begin: datetime, finish: datetime) -> OutageSignal:
        return OutageSignal(
            "short_stop",
            begin,
            None if begin == left else finish,
            finish,
            1,
            0,
            100,
            "ongoing" if begin == left else "recovered",
            {
                "comparison_intervals": [[begin.isoformat(), finish.isoformat()]],
                "configuration_id": configuration_id,
                "reference_source": "solcast_estimated_actuals",
                "meter_identity_revision_id": None,
            },
            "fixture-stop-v1",
        )

    monkeypatch.setattr(timezone, "now", lambda: reported)
    sync_signals(
        plant.pk,
        signals=(signal(left, right), signal(newer_left, newer_right)),
        evaluated_at=reported,
        evidence_start=left,
        evidence_end=newer_right,
    )
    pending = OutageCandidate.objects.get(plant=plant, starts_at=left)
    reviewed = OutageCandidate.objects.get(plant=plant, starts_at=newer_left)
    reviewed = review_candidate(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        candidate_id=reviewed.pk,
        expected_revision=reviewed.revision,
        decision=RejectCandidate("Known meter test"),
    )
    reviewed_revision = reviewed.revision

    scan = verified_scan(plant, source=OutageReferenceSource.SOLCAST)
    original = _claim(scan.pk, NOW)
    assert original is not None
    evaluation = evaluate_claim(original, NOW)
    request_time = NOW
    monkeypatch.setattr(timezone, "now", lambda: request_time)
    reason = "Corrected meter readings"
    with pytest.raises(CommandError, match="platform administrator"):
        call_command(
            "rescan_outages", username=system.member.username, plant_id=plant.pk, reason=reason
        )
    with pytest.raises(CommandError, match="No active approved plant"):
        call_command(
            "rescan_outages",
            username=system.admin.username,
            plant_id=plant.pk + 170000,
            reason=reason,
        )
    call_command("rescan_outages", username=system.admin.username, plant_id=plant.pk, reason=reason)
    configuration = plant.current_configuration
    assert configuration is not None
    limit = _historical_limit(configuration, request_time.date())
    assert limit <= first
    rescan = _claim(scan.pk, request_time)
    assert rescan is not None
    assert rescan.start_day == limit
    assert rescan.lease_end == original.lease_end
    assert rescan.generation != original.generation
    _publish(original, evaluation, request_time)

    scan.refresh_from_db()
    pending.refresh_from_db()
    reviewed.refresh_from_db()
    assert scan.processed_through == limit - DAY
    assert scan.data_status == "pending"
    assert pending.retired_at == request_time
    assert (pending.status, pending.revision) == ("ongoing", 1)
    assert "recheck_requested_at" not in pending.evidence
    assert pending.review_status == "pending"
    assert reviewed.revision == reviewed_revision
    assert reviewed.review_status == "rejected"
    assert pending_intervals_as_of(
        plant.pk,
        known_by=reported,
        first=left,
        last=right,
    ) == ((left, right),)
    assert (
        pending_intervals_as_of(
            plant.pk,
            known_by=request_time,
            first=left,
            last=right,
        )
        == ()
    )
    rescanned = evaluate_claim(rescan, request_time)
    _publish(rescan, rescanned, request_time)
    scan.refresh_from_db()
    assert "recheck_until" not in scan.checkpoint
    assert scan.processed_through is not None
    assert scan.processed_through >= limit


@pytest.mark.django_db(transaction=True)
def test_four_month_old_history_collected_for_current_epias_identity_is_eligible(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.forecasts.models import CollectionJob, ForecastSnapshot, HistoricalReferenceImport
    from pyracast.metering.models import (
        EpiasCollectionJob,
        EpiasConnection,
        EpiasConnectionRevision,
        EpiasSnapshot,
    )
    from pyracast.method_forecasts.outage_runtime import _claim, _publish, evaluate_claim
    from tests.support.historical_production_identity import record_identity
    from tests.support.plant_operations import half_hours

    system, plant = make_plant(monkeypatch)
    configuration_id = approved_configuration_id(plant)
    ProviderAccount.objects.filter(pk=system.account.pk).update(
        provider="solcast",
        encrypted_api_key=encrypt_secret("fixture-solcast-key"),
        authorization_reference="Fixture commercial license",
        authorized_at=NOW - DAY,
        authorized_by=system.admin,
    )
    SiteBinding.objects.filter(pk=system.binding.pk).update(
        settings_verification_reference="Fixture horizontal AC"
    )
    day = TARGET_DAY - 120 * DAY
    start, end = local_day_bounds(day, system.binding.timezone)
    records = half_hours(start, end, 0.4)
    reference = HistoricalReferenceImport.objects.create(
        binding=system.binding,
        content_sha256="a" * 64,
        source_name="Authorized fixture archive",
        source_settings={},
        imported_by=system.admin,
        created_at=NOW,
        interval_count=len(records),
    )
    job = CollectionJob.objects.create(
        binding=system.binding,
        reference_import=reference,
        endpoint="historical_import",
        target_date=day,
        scheduled_for=NOW,
        available_at=NOW,
        status="succeeded",
    )
    archive = ForecastSnapshot.objects.create(
        job=job,
        binding=system.binding,
        raw_payload={},
        normalized_intervals=records,
        collected_at=NOW,
        available_at=NOW,
        source_kind="estimated_actuals",
        coverage_start=start,
        coverage_end=end,
    )
    connection = EpiasConnection.objects.create(
        plant=plant,
        provider_plant_id=2,
        eic="40X000000000001R",
        name="PV site",
        connected_by=system.member,
    )
    record_identity(monkeypatch, connection, NOW)
    provider = {"id": 2, "eic": "40X000000000001R", "name": "PV site"}
    meter_job = EpiasCollectionJob.objects.create(
        plant=plant,
        connection=connection,
        configuration_id=configuration_id,
        connection_revision=connection.revision,
        provider_plant=provider,
        source_kind="realtime_generation",
        target_date=day,
        scheduled_for=NOW,
        available_at=NOW,
        status="succeeded",
    )
    meter = EpiasSnapshot.objects.create(
        job=meter_job,
        attempt=1,
        connection=connection,
        configuration_id=configuration_id,
        target_date=day,
        source_kind="realtime_generation",
        provider_plant=provider,
        collected_at=NOW,
        available_at=NOW,
        readings=[
            {
                "period_start": (start + hour * HOUR).isoformat(),
                "period_end": (start + (hour + 1) * HOUR).isoformat(),
                "total_mwh": 0 if (start + hour * HOUR).hour in {8, 9} else 40,
                "reported": True,
            }
            for hour in range(24)
        ],
        raw_payload={},
        content_sha256="b" * 64,
    )
    identity = EpiasConnectionRevision.objects.get(
        connection=connection, revision=connection.revision
    )
    scan = verified_scan(
        plant, processed_through=None, source=OutageReferenceSource.SOLCAST, identity=identity.pk
    )
    first_claim = _claim(scan.pk, NOW)
    assert first_claim is not None
    assert first_claim.start_day <= day
    from dataclasses import replace

    # Exercise one normal-sized batch from the older end of the initialized range.
    claim = replace(first_claim, start_day=day, end_day=day)
    result = evaluate_claim(claim, NOW)
    _publish(claim, result, NOW)
    report = OutageCandidate.objects.get(plant=plant)
    assert report.starts_at.date() == day
    assert report.actual_mwh == 0
    assert report.expected_mwh == pytest.approx(78)
    assert report.evidence["reference_snapshot_ids"] == [archive.pk]
    assert report.evidence["meter_sources"] == ["realtime_generation"]
    assert report.evidence["meter_snapshot_ids"] == [meter.pk]

    changed_at = NOW + DAY
    connection.revision += 1
    connection.provider_plant_id = 3
    connection.eic = "40X000000000002P"
    record_identity(monkeypatch, connection, changed_at)
    rebound = _claim(scan.pk, changed_at)
    assert rebound is not None
    assert rebound.measured_identity != claim.measured_identity
    assert rebound.start_day == changed_at.date() + DAY
    rebound_result = evaluate_claim(rebound, changed_at)
    assert rebound_result.signals == []


@pytest.mark.django_db(transaction=True)
def test_rescan_reproduces_a_shorter_stop_from_corrected_readings(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    from pyracast.incidents.candidates import pending_intervals_as_of, sync_signals
    from pyracast.method_forecasts.outage_runtime import request_outage_rescan
    from pyracast.plants.outage_signals import OutageSignal

    system, plant = make_plant(monkeypatch)
    configuration_id = approved_configuration_id(plant)
    settings.PYRACAST_OPENMETEO_API_KEY = "fake-paid-key"
    left = datetime(2026, 11, 8, 8, tzinfo=UTC)
    old_end = left + 3 * HOUR
    reported = NOW - HOUR
    monkeypatch.setattr(timezone, "now", lambda: reported)
    sync_signals(
        plant.pk,
        signals=[
            OutageSignal(
                "short_stop",
                left,
                old_end,
                old_end,
                1,
                0,
                175.5,
                "recovered",
                {
                    "comparison_intervals": [[left.isoformat(), old_end.isoformat()]],
                    "configuration_id": configuration_id,
                    "measurement_basis": "net_export",
                    "reference_source": "dwd_mtg_open_meteo",
                    "reference_model": SATELLITE_MODEL,
                    "meter_identity_revision_id": None,
                },
                "strong-sun-stop-v1",
            )
        ],
        evaluated_at=reported,
        evidence_start=left,
        evidence_end=old_end,
    )
    readings(system, plant, TARGET_DAY, {8, 9})

    def response(request: SatelliteRequest, _access: Access, **_: object) -> SatelliteSeries:
        return SatelliteSeries(
            {request.start + i * HOUR: 600 for i in range((request.end - request.start) // HOUR)},
            40,
            29.005,
            NOW,
        )

    monkeypatch.setattr("pyracast.method_forecasts.outage_runtime.fetch_satellite", response)
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    SiteBinding.objects.filter(pk=system.binding.pk).update(installation_date=TARGET_DAY)
    verified_scan(plant)
    rewind = request_outage_rescan(
        Platform(system.admin), plant.pk, reason="Corrected meter readings", now=NOW
    )
    assert rewind == TARGET_DAY
    scan = OutageDetectionScan.objects.get(plant=plant)
    deliver_outage_detection(scan.pk)

    retired = OutageCandidate.objects.get(plant=plant, retired_at__isnull=False)
    assert (retired.retired_at, retired.observed_through) == (NOW, old_end)
    report = OutageCandidate.objects.get(plant=plant, retired_at__isnull=True)
    corrected_end = left + 2 * HOUR
    assert report.observed_through == corrected_end
    assert report.ends_at == corrected_end
    assert "recheck_requested_at" not in report.evidence
    assert pending_intervals_as_of(
        plant.pk,
        known_by=reported,
        first=left,
        last=old_end,
    ) == ((left, old_end),)
    assert pending_intervals_as_of(
        plant.pk,
        known_by=NOW,
        first=left,
        last=old_end,
    ) == ((left, corrected_end),)


@pytest.mark.django_db(transaction=True)
def test_worker_keeps_frozen_reference_and_does_not_infer_recovery_from_a_meter_gap(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    from pyracast.plants.outage_signals import (
        DetectionHour,
        FrozenReference,
        ReferencePiece,
        daily_comparison,
        initial_checkpoint,
    )

    system, plant = make_plant(monkeypatch)
    settings.PYRACAST_OPENMETEO_API_KEY = "fake-paid-key"
    first = TARGET_DAY - 7 * DAY
    seed_day = first - 30 * DAY
    seed_start = datetime.combine(seed_day, datetime.min.time(), tzinfo=UTC) + 8 * HOUR
    seed = daily_comparison(
        seed_day,
        tuple(
            DetectionHour(
                seed_start + i * HOUR,
                seed_start + (i + 1) * HOUR,
                (ReferencePiece(1, 78, None),),
                78.0,
            )
            for i in range(5)
        ),
        factor=1,
        dc_mw=130,
        cap_mw=100,
    )
    assert seed is not None
    state = initial_checkpoint()
    state["reference_source"] = "dwd_mtg_open_meteo"
    state["baseline"] = FrozenReference(factor=1, windows=[seed])
    state["healthy_through"] = seed["ends"]
    for index in range(8):
        readings(system, plant, first + index * DAY, set())

    def response(request: SatelliteRequest, _access: Access, **_: object) -> SatelliteSeries:
        return SatelliteSeries(
            {request.start + i * HOUR: 600 for i in range((request.end - request.start) // HOUR)},
            40,
            29.005,
            timezone.now(),
        )

    monkeypatch.setattr("pyracast.method_forecasts.outage_runtime.fetch_satellite", response)
    scan = verified_scan(plant, processed_through=first - DAY, state=state)
    deliver_outage_detection(scan.pk)

    report = OutageCandidate.objects.get(plant=plant)
    assert report.kind == "persistent_derating"
    earliest_observed = report.starts_at
    assert earliest_observed.date() == first
    assert report.status == "ongoing"
    assert report.evidence["baseline_factor"] == 1

    monkeypatch.setattr(timezone, "now", lambda: NOW + 9 * DAY)
    deliver_outage_detection(scan.pk)
    report.refresh_from_db()
    scan.refresh_from_db()
    assert report.starts_at == earliest_observed
    assert report.status == "stale"
    assert report.ends_at is None
    assert report.evidence["baseline_factor"] == 1
    assert scan.data_status == "missing_production"

    from pyracast.method_forecasts.outage_runtime import _historical_limit, request_outage_rescan

    later = NOW + 9 * DAY
    rewind = request_outage_rescan(
        Platform(system.admin), plant.pk, reason="Corrected meter readings", now=later
    )
    configuration = plant.current_configuration
    assert configuration is not None
    assert rewind == _historical_limit(configuration, later.date())
    assert rewind < seed_day
    scan.refresh_from_db()
    report.refresh_from_db()
    assert scan.processed_through == rewind - DAY
    assert scan.checkpoint["detector"] == initial_checkpoint() | reference_series(
        configuration, OutageReferenceSource.SATELLITE
    )
    assert report.retired_at == later


@pytest.mark.django_db(transaction=True)
def test_new_technical_revision_supersedes_a_scan_before_publication(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.method_forecasts.outage_runtime import (
        _claim,
        _publish,
        evaluate_claim,
        request_outage_rescan,
    )
    from pyracast.plants.models import PlantConfiguration

    system, plant = make_plant(monkeypatch)
    scan = verified_scan(plant)
    claim = _claim(scan.pk, NOW)
    assert claim is not None
    result = evaluate_claim(claim, NOW)
    replacement = PlantConfiguration.objects.create(
        production_start=plant_today(),
        plant=plant,
        region_id=plant.region_id,
        binding=system.binding,
        region_revision=system.binding.region_revision,
        latitude=system.binding.latitude,
        longitude=system.binding.longitude,
        timezone=system.binding.timezone,
        revision=2,
        measurement_basis="ac_generation",
        created_by=system.admin,
    )
    PlantConfiguration.objects.filter(pk=replacement.pk).update(created_at=NOW - 12 * DAY)
    SiteBinding.objects.filter(pk=system.binding.pk).update(installation_date=TARGET_DAY - 10 * DAY)
    Plant.objects.filter(pk=plant.pk).update(current_configuration=replacement)
    _publish(claim, result, NOW)

    scan.refresh_from_db()
    assert scan.claimed_until is None
    assert scan.evaluated_at is None
    new = _claim(scan.pk, NOW + HOUR)
    assert new is not None
    assert new.configuration.pk == replacement.pk
    assert new.start_day == TARGET_DAY - 10 * DAY
    assert new.previous is None
    assert new.last_usable_at is None

    limit = TARGET_DAY - 10 * DAY
    assert (
        request_outage_rescan(Platform(system.admin), plant.pk, reason="Meter fixed", now=NOW)
        == limit
    )
    scan.refresh_from_db()
    assert scan.configuration_id == replacement.pk
    assert scan.processed_through == limit - DAY
    assert scan.claimed_until is None


def test_data_status_distinguishes_low_sun_and_partial_meter_evidence() -> None:
    from pyracast.method_forecasts.outage_runtime import _source_status
    from pyracast.plants.outage_signals import DetectionHour, ReferencePiece

    begin = datetime(2026, 11, 8, 8, tzinfo=UTC)
    known = DetectionHour(begin, begin + HOUR, (ReferencePiece(1, 9, 1),), 2)
    missing = DetectionHour(begin + HOUR, begin + 2 * HOUR, (ReferencePiece(1, 9, 1),), None)
    assert _source_status((), lambda _hour: False) == "insufficient_support"
    assert _source_status((known, missing), lambda _hour: False) == "missing_production"
    assert _source_status((known,), lambda _hour: False) == "insufficient_support"


def test_persistent_recovery_evidence_includes_the_recovery_witness() -> None:
    from pyracast.method_forecasts.outage_runtime import _evidence_end
    from pyracast.plants.outage_signals import OutageSignal

    last = NOW - HOUR
    recovery = NOW
    signal = OutageSignal(
        "persistent_derating",
        last - DAY,
        last,
        last,
        1,
        0,
        20,
        "recovered",
        {"recovery": {"observed_through": recovery.isoformat()}},
        "fixture",
    )
    assert _evidence_end(signal) == recovery


def pending_short_stop(
    plant: Plant,
    day: date,
    *,
    source: str = OutageReferenceSource.SATELLITE,
    model: str | None = None,
) -> OutageCandidate:
    from pyracast.incidents.candidates import sync_signals
    from pyracast.plants.outage_signals import OutageSignal

    starts_at = datetime.combine(day, datetime.min.time(), tzinfo=UTC) + 8 * HOUR
    ends_at = starts_at + 2 * HOUR
    signal = OutageSignal(
        "short_stop",
        starts_at,
        None,
        ends_at,
        1,
        0,
        117,
        "ongoing",
        {
            "comparison_intervals": [[starts_at.isoformat(), ends_at.isoformat()]],
            "reference_factor": 0.75,
            "reference_source": source,
            "reference_model": model or reference_models_of(configuration_of_plant(plant))[source],
            "configuration_id": approved_configuration_id(plant),
            "meter_identity_revision_id": None,
            "measurement_basis": "net_export",
        },
        "strong-sun-stop-v1",
    )
    sync_signals(
        plant.pk, signals=[signal], evaluated_at=NOW, evidence_start=starts_at, evidence_end=ends_at
    )
    return OutageCandidate.objects.get(plant=plant)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("simultaneous_new_stop", [False, True])
def test_prior_short_stop_recovers_when_independent_meter_returns(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
    simultaneous_new_stop: bool,
) -> None:

    system, plant = make_plant(monkeypatch)
    settings.PYRACAST_OPENMETEO_API_KEY = "fake-paid-key"
    earlier = pending_short_stop(plant, TARGET_DAY - 2 * DAY)
    if simultaneous_new_stop:
        readings(system, plant, TARGET_DAY, {8, 9})
        first_supported = datetime(2026, 11, 8, 6, tzinfo=UTC)
    else:
        first_supported = datetime(2026, 11, 8, 8, tzinfo=UTC)
        ProductionObservation.objects.create(
            plant=plant,
            configuration_id=approved_configuration_id(plant),
            measurement_basis="net_export",
            starts_at=first_supported,
            ends_at=first_supported + HOUR,
            energy_mwh=55,
            recorded_by=system.member,
            source="operator",
        )

    def response(request: SatelliteRequest, _access: Access, **_: object) -> SatelliteSeries:
        return SatelliteSeries(
            {request.start + i * HOUR: 600 for i in range((request.end - request.start) // HOUR)},
            40,
            29.005,
            NOW,
        )

    monkeypatch.setattr("pyracast.method_forecasts.outage_runtime.fetch_satellite", response)
    state = initial_checkpoint()
    state["reference_source"] = "dwd_mtg_open_meteo"
    scan = verified_scan(plant, state=state)
    deliver_outage_detection(scan.pk)
    earlier.refresh_from_db()
    assert earlier.status == "recovered"
    assert earlier.ends_at == first_supported
    assert earlier.evidence_end >= first_supported + HOUR
    assert OutageCandidate.objects.filter(plant=plant).count() == 1 + int(simultaneous_new_stop)


@pytest.mark.django_db(transaction=True)
def test_unresolved_old_stop_becomes_stale_on_an_empty_scan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:

    _, plant = make_plant(monkeypatch)
    earlier = pending_short_stop(plant, TARGET_DAY - 10 * DAY)
    state = initial_checkpoint()
    state["reference_source"] = "dwd_mtg_open_meteo"
    scan = verified_scan(
        plant, processed_through=TARGET_DAY, state=state, status=DetectionDataStatus.AVAILABLE
    )
    deliver_outage_detection(scan.pk)
    earlier.refresh_from_db()
    scan.refresh_from_db()
    assert earlier.status == "stale"
    assert earlier.ends_at is None
    assert scan.data_status == "available"


def test_unsupported_satellite_archive_bounds_do_not_consume_a_request() -> None:
    from pyracast.method_forecasts.outage_runtime import ScanClaim, _satellite
    from pyracast.plants.models import PlantConfiguration

    start = datetime(2025, 10, 1, tzinfo=UTC)
    configuration = PlantConfiguration(latitude=40, longitude=30, timezone="Europe/Istanbul")
    claim = ScanClaim(
        scan_id=1,
        configuration=configuration,
        capacity_id=1,
        capacity_rows=(),
        capacity_in_service=(),
        lease_end=NOW + HOUR,
        generation=None,
        requested_by_id=None,
        start_day=start.date(),
        end_day=start.date(),
        today=NOW.date(),
        measured_identity=None,
        previous=None,
        last_usable_at=None,
        state=initial_checkpoint(),
        reference_source=OutageReferenceSource.SATELLITE,
    )
    assert _satellite(claim, start, start + DAY) is None


@pytest.mark.django_db(transaction=True)
def test_worker_records_persistent_recovery_from_three_qualified_days(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    from pyracast.plants.outage_signals import (
        DetectionHour,
        FrozenReference,
        ObservationWindow,
        OpenDerating,
        ReferencePiece,
        daily_comparison,
        initial_checkpoint,
    )

    system, plant = make_plant(monkeypatch)
    settings.PYRACAST_OPENMETEO_API_KEY = "fake-paid-key"
    first_recovery_day = TARGET_DAY - 2 * DAY
    first_loss_day = first_recovery_day - 3 * DAY

    def comparison(day: date, actual: float) -> ObservationWindow:
        begin = datetime.combine(day, datetime.min.time(), tzinfo=UTC) + 8 * HOUR
        row = daily_comparison(
            day,
            tuple(
                DetectionHour(
                    begin + index * HOUR,
                    begin + (index + 1) * HOUR,
                    (ReferencePiece(1, 78, None),),
                    actual,
                )
                for index in range(4)
            ),
            factor=1,
            dc_mw=130,
            cap_mw=100,
        )
        assert row is not None
        return row

    baseline = comparison(first_loss_day - 30 * DAY, 78)
    shortfall = comparison(first_loss_day, 55)
    state = initial_checkpoint()
    state["reference_source"] = "dwd_mtg_open_meteo"
    state["baseline"] = FrozenReference(factor=1, windows=[baseline])
    state["healthy_through"] = baseline["ends"]
    state["active"] = OpenDerating(start=shortfall["begins"], windows=[shortfall])
    for index in range(3):
        readings(system, plant, first_recovery_day + index * DAY, set(), healthy_mwh=77)

    def response(request: SatelliteRequest, _access: Access, **_: object) -> SatelliteSeries:
        return SatelliteSeries(
            {request.start + i * HOUR: 600 for i in range((request.end - request.start) // HOUR)},
            40,
            29.005,
            NOW,
        )

    monkeypatch.setattr("pyracast.method_forecasts.outage_runtime.fetch_satellite", response)
    scan = verified_scan(plant, processed_through=first_recovery_day - DAY, state=state)
    deliver_outage_detection(scan.pk)

    candidate = OutageCandidate.objects.get(plant=plant)
    assert candidate.kind == "persistent_derating"
    assert candidate.status == "recovered"
    assert candidate.starts_at.date() == first_loss_day
    assert candidate.ends_at is not None
    assert candidate.ends_at.date() == first_recovery_day
    assert candidate.evidence_end > candidate.ends_at


@pytest.mark.django_db(transaction=True)
def test_worker_does_not_treat_zero_power_under_dense_cloud_as_a_stop(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:

    system, plant = make_plant(monkeypatch)
    earlier = pending_short_stop(plant, TARGET_DAY - 2 * DAY)
    checkpoint = initial_checkpoint()
    checkpoint["reference_source"] = "dwd_mtg_open_meteo"
    readings(system, plant, TARGET_DAY, set(range(5, 14)))
    settings.PYRACAST_OPENMETEO_API_KEY = "fake-paid-key"

    def clouded(request: SatelliteRequest, _access: Access, **_: object) -> SatelliteSeries:
        return SatelliteSeries(
            {request.start + i * HOUR: 50 for i in range((request.end - request.start) // HOUR)},
            40,
            29.005,
            NOW,
        )

    monkeypatch.setattr("pyracast.method_forecasts.outage_runtime.fetch_satellite", clouded)
    scan = verified_scan(plant, state=checkpoint)
    deliver_outage_detection(scan.pk)
    scan.refresh_from_db()
    assert scan.processed_through == TARGET_DAY
    assert scan.data_status == "insufficient_support"
    assert OutageCandidate.objects.filter(plant=plant).count() == 1
    earlier.refresh_from_db()
    assert earlier.status == "ongoing"
    assert earlier.revision == 1


def tracking_configuration(
    system: System, plant: Plant, *, site: bool = True
) -> PlantConfiguration:
    from pyracast.plants.capacity import assumed_array_for_mounting
    from tests.support.method_issues import enrol_capacity

    SiteBinding.objects.filter(pk=system.binding.pk).update(dc_capacity_kw=130_000)
    if not site:
        PlantConfiguration.objects.filter(pk=approved_configuration_id(plant)).update(binding=None)
    rows = tuple(
        replace(row, arrays=(assumed_array_for_mounting("tracking"),))
        for row in capacity_rows(capacity_of(plant))
    )
    enrol_capacity(plant, system.admin, NOW - 12 * DAY, rows)
    plant.refresh_from_db()
    configuration = plant.current_configuration
    assert configuration is not None
    return configuration


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("source", "evidence"),
    [
        (OutageReferenceSource.SATELLITE, {}),
        (OutageReferenceSource.SOLCAST, {}),
        (
            OutageReferenceSource.SATELLITE,
            {
                "reference_models": {
                    OutageReferenceSource.SATELLITE: "dwd_sis_europe_africa_v4",
                    OutageReferenceSource.SOLCAST: "tracking-geometry-transfer-v1",
                }
            },
        ),
        (
            OutageReferenceSource.SOLCAST,
            {
                "reference_models": {
                    OutageReferenceSource.SATELLITE: (
                        "dwd_sis_europe_africa_v4/tracking-geometry-transfer-v1"
                    ),
                    OutageReferenceSource.SOLCAST: "tracking-geometry-transfer-v2",
                }
            },
        ),
    ],
    ids=[
        "satellite_without_models",
        "solcast_without_models",
        "satellite_of_the_provider_plane",
        "solcast_of_another_transfer",
    ],
)
def test_a_decision_of_other_reference_series_waits_and_retires_candidates_of_unbuilt_series(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
    source: OutageReferenceSource,
    evidence: dict[str, object],
) -> None:
    from django.test import Client

    from pyracast.method_forecasts.outage_runtime import (
        _claim,
        _publish,
        awaiting_reference,
        evaluate_claim,
    )

    system, plant = make_plant(monkeypatch)
    configuration = tracking_configuration(system, plant)
    readings(system, plant, TARGET_DAY, {8, 9})
    requests: list[httpx.Request] = []
    serve_satellite(monkeypatch, settings, steady(600, 650), requests)
    OutageReferenceDecision.objects.create(
        configuration=configuration, source=source, evidence=evidence
    )
    scan = OutageDetectionScan.objects.create(
        plant=plant,
        configuration=configuration,
        next_scan_at=NOW,
        processed_through=TARGET_DAY - DAY,
        checkpoint={
            "detector": legacy_state(source),
            "meter_identity": None,
        },
    )
    earlier = pending_short_stop(plant, TARGET_DAY - 2 * DAY, source=source, model="earlier-series")

    claim = _claim(scan.pk, NOW)
    assert claim is not None
    assert claim.reference_source is None
    _publish(claim, evaluate_claim(claim, NOW), NOW)

    assert requests == []
    scan.refresh_from_db()
    assert scan.data_status == DetectionDataStatus.REFERENCE_UNVERIFIED
    assert awaiting_reference().filter(pk=plant.pk).exists()
    client = Client()
    client.force_login(system.member)
    response = client.get(
        f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}/"
        "outage-candidates/"
    )
    assert response.status_code == 200, response.content
    assert response.json()["results"] == []
    retired = OutageCandidate.objects.get(pk=earlier.pk)
    assert (retired.retired_at, retired.observed_through, retired.revision) == (
        NOW,
        earlier.observed_through,
        earlier.revision,
    )


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("mounting", "site", "model"),
    [
        ("tracking", True, "dwd_sis_europe_africa_v4/tracking-geometry-transfer-v1"),
        ("tracking", False, "dwd_sis_europe_africa_v4/tracking-geometry-transfer-v1"),
        ("fixed", True, "dwd_sis_europe_africa_v4/horizontal-irradiance-v1"),
    ],
    ids=["tracking_with_reference_site", "tracking_without_reference_site", "fixed"],
)
def test_each_signal_records_the_satellite_series_it_was_compared_with(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
    mounting: str,
    site: bool,
    model: str,
) -> None:
    from dataclasses import replace

    from pyracast.method_forecasts.outage_runtime import _claim, evaluate_claim

    system, plant = make_plant(monkeypatch)
    if mounting == "tracking":
        tracking_configuration(system, plant, site=site)
    readings(system, plant, TARGET_DAY, {8, 9})
    serve_satellite(monkeypatch, settings, steady(600, 650))
    scan = verified_scan(plant)

    claim = _claim(scan.pk, NOW)
    assert claim is not None
    result = evaluate_claim(replace(claim, start_day=TARGET_DAY, end_day=TARGET_DAY), NOW)

    assert result.signals
    assert {signal.evidence["reference_model"] for signal in result.signals} == {model}


def at(day: date, hour: int) -> datetime:
    return datetime.combine(day, time(hour), UTC)


def seed_window(scan: OutageDetectionScan, day: date) -> dict[str, Any]:
    [window] = [row for row in scan.checkpoint["detector"]["seed"] if row["day"] == day.isoformat()]
    return cast(dict[str, Any], window)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("effect", "outage", "in_service_mw"),
    [
        ("stations_out", {"stations": (3, 7)}, 130 * 26 / 28),
        ("reduced_capacity", {"panels_mw": 120}, 120),
    ],
)
def test_expected_energy_scales_by_the_capacity_in_service(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
    effect: str,
    outage: dict[str, Any],
    in_service_mw: float,
) -> None:
    system, plant = make_plant(monkeypatch)
    count_stations(plant, system.admin, NOW - HOUR)
    record_outage(
        system, plant, local_midnight(plant, TARGET_DAY - 20 * DAY), None, effect, **outage
    )
    readings(system, plant, TARGET_DAY, set(), healthy_mwh=in_service_mw * 0.6)
    requests = serve_ghi(monkeypatch, settings)
    monkeypatch.setattr(timezone, "now", lambda: NOW + HOUR)
    scan = verified_scan(plant)

    deliver_outage_detection(scan.pk)

    scan.refresh_from_db()
    assert (scan.processed_through, scan.data_status) == (TARGET_DAY, DetectionDataStatus.AVAILABLE)
    assert not OutageCandidate.objects.filter(plant=plant).exists()
    assert len(requests) == 1
    window = seed_window(scan, TARGET_DAY)
    # GHI 600 W/m² on a fixed horizontal plant: 0.6 MWh per MWp in service and hour, under the
    # 100 MW inverter cap, at the factor 1 a scan without a baseline compares at.
    assert window["compared_hours"] >= 3
    assert window["expected_mwh"] == pytest.approx(
        window["compared_hours"] * min(in_service_mw * 0.6, 100)
    )
    assert window["actual_mwh"] == pytest.approx(window["expected_mwh"])


@pytest.mark.django_db(transaction=True)
def test_an_hour_above_the_comparison_floor_for_the_panels_in_service_is_compared(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    system, plant = make_plant(monkeypatch)
    stations_half_out(system, plant, TARGET_DAY, TARGET_DAY)
    weak = at(TARGET_DAY, 10)
    # 65 MWp x 0.25 = 16.25 MWh: above 0.20 x 65 = 13 MWh, below 0.20 x 130 = 26 MWh.
    hourly_readings(
        system, plant, TARGET_DAY, {hour: 16.25 if hour == 10 else 39.0 for hour in range(5, 14)}
    )
    serve_ghi(monkeypatch, settings, lambda hour: 250.0 if hour == weak else 600.0)
    monkeypatch.setattr(timezone, "now", lambda: NOW + HOUR)
    scan = verified_scan(plant)

    deliver_outage_detection(scan.pk)

    scan.refresh_from_db()
    assert scan.data_status == DetectionDataStatus.AVAILABLE
    window = seed_window(scan, TARGET_DAY)
    assert any(
        datetime.fromisoformat(begin) <= weak and weak + HOUR <= datetime.fromisoformat(end)
        for begin, end in window["comparison_intervals"]
    )
    assert window["expected_mwh"] == pytest.approx((window["compared_hours"] - 1) * 39 + 16.25)


@pytest.mark.django_db(transaction=True)
def test_a_claim_reads_the_capacity_in_service_the_forecast_builds_from_the_same_records(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    first = capacity_rows(capacity_of(plant))[0]
    enrol_capacity(
        plant,
        system.admin,
        NOW - HOUR,
        (
            Row(1, first.first_day, 100, 130, 28),
            Row(2, TARGET_DAY - 10 * DAY, 100, 140, 28),
        ),
    )
    zone = system.region.timezone
    open_record = record_outage(
        system,
        plant,
        local_midnight(plant, TARGET_DAY - 13 * DAY),
        None,
        "stations_out",
        stations=(3, 7),
    )
    overlapping = record_outage(
        system,
        plant,
        local_midnight(plant, TARGET_DAY - 12 * DAY),
        local_midnight(plant, TARGET_DAY - 5 * DAY),
        "stations_out",
        stations=(1, 3),
    )
    scan = verified_scan(plant, processed_through=TARGET_DAY - 15 * DAY)

    claim = _claim(scan.pk, NOW)

    assert claim is not None
    revisions = IncidentRevision.objects.filter(incident__in=(open_record, overlapping))
    assert claim.incident_revision_ids == tuple(sorted(row.pk for row in revisions))
    facts = [
        (fact.first_day, round(fact.dc_mw, 9), fact.export_limit_mw)
        for fact in claim.capacity_in_service
    ]
    assert facts == [
        (first.first_day, 130, 100),
        (TARGET_DAY - 13 * DAY, round(130 * 26 / 28, 9), 100),
        (TARGET_DAY - 12 * DAY, round(130 * 25 / 28, 9), 100),
        (TARGET_DAY - 10 * DAY, round(140 * 25 / 28, 9), 100),
        (TARGET_DAY - 5 * DAY, round(140 * 26 / 28, 9), 100),
    ]
    assert claim.capacity_in_service == capacity_in_service(
        capacity_rows(capacity_of(plant)),
        partial_outages(pinned_incidents(plant.pk, list(claim.incident_revision_ids))),
        zone,
    )


def low_days(
    system: System, plant: Plant, first: date, count: int, *, share: float, loss: float
) -> None:
    for offset in range(count):
        readings(system, plant, first + offset * DAY, set(), healthy_mwh=78 * share * (1 - loss))


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("loss", [0.16, 0.12, 0.0])
def test_a_further_loss_above_fifteen_percent_of_the_capacity_in_service_is_raised(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
    loss: float,
) -> None:
    system, plant = make_plant(monkeypatch)
    count_stations(plant, system.admin, NOW - HOUR)
    seeded, lowered = TARGET_DAY - 30 * DAY, TARGET_DAY - 16 * DAY
    record_outage(
        system, plant, local_midnight(plant, seeded), None, "stations_out", stations=(3, 7)
    )
    share = 26 / 28
    low_days(system, plant, seeded, 14, share=share, loss=0)
    low_days(system, plant, lowered, 10, share=share, loss=loss)
    serve_ghi(monkeypatch, settings)
    future = NOW + HOUR
    monkeypatch.setattr(timezone, "now", lambda: future)
    scan = verified_scan(plant, processed_through=seeded - DAY)

    scan_through(scan, lowered - DAY, now=future)
    scan.refresh_from_db()
    detector = scan.checkpoint["detector"]
    assert detector["baseline"] is not None
    assert detector["baseline"]["factor"] == pytest.approx(1.0)
    seeded_through = detector["healthy_through"]

    scan_through(scan, lowered + 5 * DAY, now=future)
    scan.refresh_from_db()
    assert scan.checkpoint["detector"]["active"] is None
    assert not OutageCandidate.objects.filter(plant=plant).exists()

    scan_through(scan, lowered + 6 * DAY, now=future)
    scan.refresh_from_db()
    detector = scan.checkpoint["detector"]
    found = OutageCandidate.objects.filter(plant=plant, kind="persistent_derating")
    if loss > 0.15:
        assert detector["active"] is not None
        [derating] = found
        assert derating.starts_at == datetime.fromisoformat(
            detector["active"]["windows"][0]["begins"]
        )
        assert derating.severity == pytest.approx(loss)
        assert derating.expected_mwh == pytest.approx(
            sum(window["compared_hours"] for window in detector["active"]["windows"]) * 78 * share
        )
        return
    scan_through(scan, lowered + 9 * DAY, now=future)
    scan.refresh_from_db()
    detector = scan.checkpoint["detector"]
    assert detector["active"] is None
    assert not found.exists()
    if loss > 0:
        assert detector["healthy_through"] == seeded_through
    else:
        assert detector["healthy_through"] > seeded_through
        assert datetime.fromisoformat(detector["healthy_through"]).date() == lowered + 9 * DAY


def view_candidates(system: System, plant: Plant, user: User) -> dict[str, Any]:
    client = Client()
    client.force_login(user)
    response = client.get(
        f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}/"
        "outage-candidates/"
    )
    assert response.status_code == 200, response.content
    return cast(dict[str, Any], response.json())


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("effect", ["plant_stopped", "unknown"])
def test_a_full_or_unknown_record_keeps_its_hours_out_and_the_status_names_it(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
    effect: str,
) -> None:
    system, plant = make_plant(monkeypatch)
    readings(system, plant, TARGET_DAY, {8, 9})
    start, end = local_day_bounds(TARGET_DAY, system.region.timezone)
    record_outage(system, plant, start, end, effect)
    requests = serve_ghi(monkeypatch, settings)
    future = NOW + HOUR
    monkeypatch.setattr(timezone, "now", lambda: future)
    scan = verified_scan(plant)

    deliver_outage_detection(scan.pk)

    measured = select_measurements(configuration_of_plant(plant), start, end, future)[0]
    assert measured
    assert {row.quality for row in measured} == {"outage"}
    assert not OutageCandidate.objects.filter(plant=plant).exists()
    assert requests == []
    scan.refresh_from_db()
    assert (scan.processed_through, scan.data_status) == (
        TARGET_DAY - DAY,
        "recorded_outage",
    )
    viewer = User.objects.create(username="viewer")
    Membership.objects.create(tenant=system.tenant, user=viewer, role=WorkspaceRole.VIEWER)
    for user in (system.member, viewer):
        assert view_candidates(system, plant, user)["data_status"] == "recorded_outage"


def unread_hour_beside_stops(system: System, plant: Plant) -> None:
    hourly_readings(system, plant, TARGET_DAY, {hour: 55.0 for hour in range(5, 14) if hour != 10})
    start, end = local_day_bounds(TARGET_DAY, system.region.timezone)
    record_outage(system, plant, start, at(TARGET_DAY, 10), "plant_stopped")
    record_outage(system, plant, at(TARGET_DAY, 10) + HOUR / 2, end, "plant_stopped")


def one_hour_stopped(system: System, plant: Plant) -> None:
    hourly_readings(system, plant, TARGET_DAY, {8: 55.0})
    record_outage(system, plant, at(TARGET_DAY, 8), at(TARGET_DAY, 9), "plant_stopped")


def manual_outage_readings(system: System, plant: Plant) -> None:
    hourly_readings(
        system, plant, TARGET_DAY, {hour: 0.0 for hour in range(5, 14)}, quality="outage"
    )


def partial_record_without_readings(system: System, plant: Plant) -> None:
    count_stations(plant, system.admin, NOW - HOUR)
    record_outage(
        system,
        plant,
        local_midnight(plant, TARGET_DAY - 2 * DAY),
        None,
        "stations_out",
        stations=(3, 7),
    )


def nothing_recorded(_system: System, _plant: Plant) -> None:
    return None


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "day_of",
    [
        one_hour_stopped,
        unread_hour_beside_stops,
        manual_outage_readings,
        partial_record_without_readings,
        nothing_recorded,
    ],
)
def test_a_day_with_hours_no_record_hides_reads_missing_production(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
    day_of: Callable[[System, Plant], None],
) -> None:
    system, plant = make_plant(monkeypatch)
    day_of(system, plant)
    serve_ghi(monkeypatch, settings)
    monkeypatch.setattr(timezone, "now", lambda: NOW + HOUR)
    scan = verified_scan(plant)

    deliver_outage_detection(scan.pk)

    scan.refresh_from_db()
    assert (scan.processed_through, scan.data_status) == (
        TARGET_DAY - DAY,
        DetectionDataStatus.MISSING_PRODUCTION,
    )
    assert not OutageCandidate.objects.filter(plant=plant).exists()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("stopped_until", "status"),
    [(None, "recorded_outage"), (12, "missing_production")],
)
def test_a_day_still_being_collected_awaits_only_hours_no_record_hides(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
    stopped_until: int | None,
    status: str,
) -> None:
    system, plant = make_plant(monkeypatch)
    start, end = local_day_bounds(TARGET_DAY, system.region.timezone)
    stop_end = end if stopped_until is None else at(TARGET_DAY, stopped_until)
    record_outage(system, plant, start, stop_end, "plant_stopped")
    serve_ghi(monkeypatch, settings)
    scan = verified_scan(plant)
    claim = _claim(scan.pk, NOW)
    assert claim is not None
    claim = replace(claim, collecting=frozenset({TARGET_DAY}))

    result = evaluate_claim(claim, NOW)

    assert (result.processed_through, result.status) == (TARGET_DAY - DAY, status)
    _publish(claim, result, NOW)
    scan.refresh_from_db()
    assert (scan.processed_through, scan.data_status) == (TARGET_DAY - DAY, status)


def authorize_solcast(system: System) -> None:
    ProviderAccount.objects.filter(pk=system.account.pk).update(
        provider="solcast",
        encrypted_api_key=encrypt_secret("fixture-solcast-key"),
        authorization_reference="Fixture commercial license",
        authorized_at=NOW - DAY,
        authorized_by=system.admin,
    )
    SiteBinding.objects.filter(pk=system.binding.pk).update(
        settings_verification_reference="Fixture horizontal AC",
    )


@pytest.mark.django_db(transaction=True)
def test_the_solcast_reference_scales_by_the_capacity_in_service(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    count_stations(plant, system.admin, NOW - HOUR)
    record_outage(
        system, plant, local_midnight(plant, TARGET_DAY), None, "stations_out", stations=(3, 7)
    )
    actual = snapshot_for(
        system,
        TARGET_DAY,
        power_kw=0.4,
        available_at=NOW,
        source_kind="estimated_actuals",
        collected_at=NOW,
    )
    actual.job.endpoint = "estimated_actuals"
    actual.job.status = "succeeded"
    actual.job.save(update_fields=("endpoint", "status"))
    authorize_solcast(system)
    # 0.4 of the site's rated power over 130 MWp is 52 MW unscaled.
    in_service_mw = 52 * 26 / 28
    readings(system, plant, TARGET_DAY, set(), healthy_mwh=in_service_mw)
    monkeypatch.setattr(timezone, "now", lambda: NOW + HOUR)
    scan = verified_scan(plant, source=OutageReferenceSource.SOLCAST)

    deliver_outage_detection(scan.pk)

    scan.refresh_from_db()
    assert (scan.processed_through, scan.data_status) == (TARGET_DAY, DetectionDataStatus.AVAILABLE)
    assert not OutageCandidate.objects.filter(plant=plant).exists()
    window = seed_window(scan, TARGET_DAY)
    assert window["expected_mwh"] == pytest.approx(window["compared_hours"] * in_service_mw)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(("measured_mwh", "stopped"), [(0.9, False), (0.0, True)])
def test_near_zero_under_a_severe_partial_record_is_scaled_to_the_panels_in_service(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
    measured_mwh: float,
    stopped: bool,
) -> None:
    system, plant = make_plant(monkeypatch)
    start, end = local_day_bounds(TARGET_DAY, system.region.timezone)
    record_outage(system, plant, start, end, "reduced_capacity", panels_mw=4)
    # GHI 800 W/m² on 4 MWp: 3.2 MW, 2.4 MWh at the stop factor 0.75. Near zero is
    # 0.02 x 100 MW x 4/130 = 0.062 MWh; unscaled it would be 2 MWh.
    healthy = 4 * 0.8
    hourly_readings(
        system,
        plant,
        TARGET_DAY,
        {hour: measured_mwh if hour in (8, 9) else healthy for hour in range(5, 14)},
    )
    serve_ghi(monkeypatch, settings, lambda _hour: 800.0)
    monkeypatch.setattr(timezone, "now", lambda: NOW + HOUR)
    scan = verified_scan(plant)

    deliver_outage_detection(scan.pk)

    stops = OutageCandidate.objects.filter(plant=plant, kind="short_stop")
    if not stopped:
        assert not stops.exists()
        scan.refresh_from_db()
        assert (scan.processed_through, scan.data_status) == (
            TARGET_DAY,
            DetectionDataStatus.AVAILABLE,
        )
        return
    [stop] = stops
    assert (stop.starts_at, stop.ends_at) == (at(TARGET_DAY, 8), at(TARGET_DAY, 10))
    assert stop.expected_mwh == pytest.approx(2 * 4 * 0.8 * 0.75)
