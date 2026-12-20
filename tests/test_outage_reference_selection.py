import re
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from zoneinfo import ZoneInfo

import pytest
from django.conf import LazySettings
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.utils import timezone

from pyracast.accounts.authorization import Member, Platform
from pyracast.accounts.models import Membership, Tenant
from pyracast.connections.models import SiteBinding
from pyracast.incidents.candidates import (
    RejectCandidate,
    pending_intervals_as_of,
    review_candidate,
    sync_signals,
)
from pyracast.incidents.detection_state import (
    OutageDetectionScan,
    OutageReferenceDecision,
    OutageReferenceSource,
)
from pyracast.incidents.models import OutageCandidate, OutageCandidateEvidence
from pyracast.irradiance import local_day_bounds
from pyracast.metering.models import EpiasConnectionRevision
from pyracast.method_forecasts.outage_reference_benchmark import (
    ReferenceBenchmark,
    scope_digest,
)
from pyracast.method_forecasts.outage_runtime import (
    _claim,
    _historical_limit,
    _publish,
    evaluate_claim,
    record_outage_reference,
    request_outage_rescan,
)
from pyracast.plants.models import Plant, PlantConfiguration
from pyracast.plants.outage_signals import (
    DetectionHour,
    OutageSignal,
    ReferencePiece,
    initial_checkpoint,
    short_stops,
)
from pyracast.trash import RETENTION, purge_expired, trash_region
from tests.support.concurrency import behind_open_transaction
from tests.support.domain import NOW
from tests.support.historical_production_identity import record_identity
from tests.support.metering import connect
from tests.support.outage_scan import (
    EARLIER_SATELLITE_MODEL,
    benchmark,
    decision_evidence,
    legacy_state,
    readings,
    reference_models_of,
    reference_series,
)
from tests.support.plant_operations import make_plant
from tests.support.satellite import serve_satellite, steady
from tests.support.trash_operations import sibling_plant

DAY = timedelta(days=1)
HOUR = timedelta(hours=1)
FIRST = datetime(2026, 10, 5, tzinfo=UTC)


def test_scope_digest_uses_the_documented_canonical_object() -> None:
    canonical = b'{"configuration_id":11,"meter_identity_id":null,"plant_id":7}'
    assert scope_digest(7, 11, None) == sha256(canonical).hexdigest()


@pytest.mark.parametrize("winner", list(OutageReferenceSource))
def test_selection_weights_the_same_hours_and_actual_energy(winner: OutageReferenceSource) -> None:
    source, evidence = benchmark(winner).selection(NOW)
    assert source == winner
    assert evidence["paired_hours"] == 64
    assert evidence["actual_mwh"] == 320
    assert evidence["normalization"] == "sum_absolute_error_over_sum_measured_energy"
    sources = evidence["sources"]
    assert isinstance(sources, dict)
    assert sources[winner]["mae_mwh"] == pytest.approx(0.5)
    assert sources[winner]["wape"] == pytest.approx(0.1)
    assert sources[winner]["winning_weeks"] == 3
    assert sources[OutageReferenceSource.SATELLITE]["mean_bias_mwh"] == -3 / 64


@pytest.mark.parametrize(
    ("updates", "message"),
    [
        ({"identifier": ""}, "identifier"),
        ({"evidence_sha256": "invalid"}, "digest"),
        ({"scope_sha256": "invalid"}, "digest"),
        ({"fit_through": FIRST.replace(tzinfo=None)}, "must follow"),
        ({"fit_through": FIRST + DAY}, "must follow"),
        ({"holdout_end": NOW + DAY}, "must follow"),
        ({"holdout_start": FIRST + timedelta(minutes=30)}, "complete UTC hours"),
        ({"holdout_start": FIRST + 7 * DAY}, "ISO week once"),
        ({"weeks": ()}, "insufficient"),
    ],
)
def test_benchmark_validation(updates: dict[str, object], message: str) -> None:
    valid = benchmark(OutageReferenceSource.SOLCAST)
    with pytest.raises(ValidationError, match=message):
        replace(valid, **updates).selection(NOW)  # type: ignore[arg-type]


def test_insufficient_or_inconsistent_weekly_evidence_cannot_choose_a_source() -> None:
    valid = benchmark(OutageReferenceSource.SOLCAST)
    tied = tuple(replace(week, satellite_absolute=week.solcast_absolute) for week in valid.weeks)
    with pytest.raises(ValidationError, match="does not distinguish"):
        replace(valid, weeks=tied).selection(NOW)
    first, second, third = valid.weeks
    with pytest.raises(ValidationError, match="ISO week once"):
        replace(valid, weeks=(first, first, third)).selection(NOW)
    inconsistent = (
        replace(first, satellite_absolute=200),
        replace(second, satellite_absolute=3),
        replace(third, satellite_absolute=4),
    )
    with pytest.raises(ValidationError, match="not consistent"):
        replace(valid, weeks=inconsistent).selection(NOW)
    with pytest.raises(ValidationError, match="paired-hour"):
        replace(first, hours=0)


@pytest.mark.django_db(transaction=True)
def test_privileged_benchmark_command_is_idempotent_and_checks_the_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    foreign_tenant = Tenant.objects.create(name="Foreign workspace")
    Membership.objects.create(tenant=foreign_tenant, user=system.member, role="admin")
    sibling = sibling_plant(replace(system, tenant=foreign_tenant))
    configuration = plant.current_configuration
    assert configuration is not None
    configuration_id = configuration.pk
    current_models = reference_models_of(configuration)
    fit = replace(
        benchmark(OutageReferenceSource.SOLCAST),
        scope_sha256=scope_digest(plant.pk, configuration_id, None),
        reference_models=current_models,
    )
    _, proof = fit.selection(NOW)

    with pytest.raises(ValidationError, match="no longer matches"):
        record_outage_reference(
            plant.pk,
            configuration_id=sibling.current_configuration_id or 0,
            meter_identity_id=None,
            benchmark=fit,
            now=NOW,
        )
    with pytest.raises(ValidationError, match="different measurement scope"):
        record_outage_reference(
            sibling.pk,
            configuration_id=sibling.current_configuration_id or 0,
            meter_identity_id=None,
            benchmark=fit,
            now=NOW,
        )
    with pytest.raises(ValidationError, match="no longer matches"):
        record_outage_reference(
            plant.pk,
            configuration_id=configuration_id,
            meter_identity_id=1234,
            benchmark=fit,
            now=NOW,
        )
    with pytest.raises(Plant.DoesNotExist):
        record_outage_reference(
            0,
            configuration_id=configuration_id,
            meter_identity_id=None,
            benchmark=fit,
            now=NOW,
        )
    assert not OutageReferenceDecision.objects.exists()

    record_outage_reference(
        plant.pk,
        configuration_id=configuration_id,
        meter_identity_id=None,
        benchmark=fit,
        now=NOW,
    )
    record_outage_reference(
        plant.pk,
        configuration_id=configuration_id,
        meter_identity_id=None,
        benchmark=fit,
        now=NOW,
    )
    decision = OutageReferenceDecision.objects.get()
    assert decision.configuration_id == plant.current_configuration_id
    assert decision.meter_identity_id is None
    assert decision.source == OutageReferenceSource.SOLCAST
    assert decision.evidence == proof
    assert (
        OutageDetectionScan.objects.get(plant=plant).checkpoint["detector"]["reference_source"]
        == OutageReferenceSource.SOLCAST
    )


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("publish_first", "at_midnight", "legacy_checkpoint"),
    [(True, False, False), (False, True, False), (True, False, True)],
)
def test_verified_meter_identity_limits_the_decision_and_respects_plant_purge(
    monkeypatch: pytest.MonkeyPatch,
    publish_first: bool,
    at_midnight: bool,
    legacy_checkpoint: bool,
) -> None:
    system, plant = make_plant(monkeypatch)
    configuration_id = plant.current_configuration_id
    assert configuration_id is not None
    connection = connect(plant, system.admin)
    meter = EpiasConnectionRevision.objects.get(connection=connection, revision=connection.revision)
    configuration = plant.current_configuration
    assert configuration is not None
    fit = replace(
        benchmark(OutageReferenceSource.SATELLITE),
        scope_sha256=scope_digest(plant.pk, configuration_id, meter.pk),
        reference_models=reference_models_of(configuration),
    )
    decision = record_outage_reference(
        plant.pk,
        configuration_id=configuration_id,
        meter_identity_id=meter.pk,
        benchmark=fit,
        now=NOW,
    )
    scan = OutageDetectionScan.objects.get(plant=plant)
    assert decision.meter_identity_id == meter.pk
    assert scan.checkpoint["meter_identity"] == meter.pk
    assert scan.processed_through is not None
    assert scan.processed_through < FIRST.date()
    OutageDetectionScan.objects.filter(pk=scan.pk).update(evaluated_at=NOW)

    connection.revision += 1
    connection.provider_plant_id += 1
    connection.eic = "40X000000000002P"
    zone = ZoneInfo(system.binding.timezone)
    cutover_day = (NOW + DAY).astimezone(zone).date()
    later = datetime.combine(cutover_day, datetime.min.time(), zone) if at_midnight else NOW + DAY
    first_complete_day = cutover_day if at_midnight else cutover_day + DAY
    first_hour, _ = local_day_bounds(first_complete_day, zone.key)
    holdout_monday = first_hour.date() + timedelta(days=14 - first_hour.weekday())
    holdout_start = datetime.combine(holdout_monday, datetime.min.time(), UTC)
    replacement_fit = replace(
        benchmark(OutageReferenceSource.SATELLITE, first=holdout_start),
        reference_models=reference_models_of(configuration),
    )
    approved_at = replacement_fit.holdout_end + HOUR
    record_identity(monkeypatch, connection, later)
    monkeypatch.setattr(timezone, "now", lambda: approved_at)
    claim = _claim(scan.pk, approved_at)
    assert claim is not None
    assert claim.measured_identity != meter.pk
    assert claim.reference_source is None
    result = evaluate_claim(claim, approved_at)
    assert result.status == "reference_unverified"
    if publish_first:
        _publish(claim, result, approved_at)
        scan = OutageDetectionScan.objects.get(pk=scan.pk)
        assert scan.checkpoint["meter_identity"] == claim.measured_identity
        assert scan.processed_through is None
    with pytest.raises(ValidationError, match="no longer matches"):
        record_outage_reference(
            plant.pk,
            configuration_id=configuration_id,
            meter_identity_id=meter.pk,
            benchmark=fit,
            now=approved_at,
        )
    assert OutageReferenceDecision.objects.get() == decision

    current_identity = claim.measured_identity
    assert current_identity is not None
    replacement_scope = scope_digest(plant.pk, configuration_id, current_identity)
    with pytest.raises(ValidationError, match="holdout begins before"):
        record_outage_reference(
            plant.pk,
            configuration_id=configuration_id,
            meter_identity_id=current_identity,
            benchmark=replace(fit, scope_sha256=replacement_scope),
            now=approved_at,
        )
    assert OutageReferenceDecision.objects.get() == decision
    if legacy_checkpoint:
        OutageDetectionScan.objects.filter(pk=scan.pk).update(
            processed_through=cutover_day - 2 * DAY,
            last_usable_at=later - 2 * DAY,
            checkpoint={
                **scan.checkpoint,
                "detector": initial_checkpoint()
                | reference_series(configuration, OutageReferenceSource.SATELLITE),
            },
        )
    replacement = replace(
        replacement_fit, fit_through=holdout_start - DAY, scope_sha256=replacement_scope
    )
    with pytest.raises(ValidationError, match="fit ends before"):
        record_outage_reference(
            plant.pk,
            configuration_id=configuration_id,
            meter_identity_id=current_identity,
            benchmark=replace(replacement, fit_through=first_hour - HOUR),
            now=approved_at,
        )
    assert OutageReferenceDecision.objects.get() == decision

    def select_replacement() -> OutageReferenceDecision:
        return record_outage_reference(
            plant.pk,
            configuration_id=configuration_id,
            meter_identity_id=current_identity,
            benchmark=replacement,
            now=approved_at,
        )

    if publish_first:
        current = select_replacement()
    else:
        current, _ = behind_open_transaction(
            select_replacement, lambda: _publish(claim, result, approved_at)
        )
    assert current.pk != decision.pk
    scan = OutageDetectionScan.objects.get(pk=scan.pk)
    assert scan.processed_through == first_complete_day - DAY
    assert scan.last_usable_at is None
    assert scan.evaluated_at is None
    assert scan.checkpoint["detector"]["reference_source"] == OutageReferenceSource.SATELLITE
    verified = _claim(scan.pk, approved_at)
    assert verified is not None
    assert verified.start_day == first_complete_day
    assert (
        request_outage_rescan(
            Platform(system.admin), plant.pk, reason="Corrected meter readings", now=approved_at
        )
        == first_complete_day
    )

    trash_region(Member(system.member), system.tenant.pk, system.region.pk)
    assert purge_expired(approved_at + RETENTION + DAY)["plants"] == 1
    assert not OutageReferenceDecision.objects.exists()


@pytest.mark.django_db(transaction=True)
def test_a_stale_checkpoint_cannot_reuse_its_prior_reference_or_cursor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, plant = make_plant(monkeypatch)
    configuration = plant.current_configuration
    assert configuration is not None
    scan = OutageDetectionScan.objects.create(
        plant=plant,
        configuration=configuration,
        next_scan_at=NOW,
        processed_through=NOW.date() - DAY,
        last_usable_at=NOW - DAY,
        checkpoint={
            "detector": initial_checkpoint()
            | reference_series(configuration, OutageReferenceSource.SATELLITE),
            "meter_identity": None,
        },
    )
    OutageReferenceDecision.objects.create(
        configuration=configuration,
        source=OutageReferenceSource.SOLCAST,
        evidence=decision_evidence(configuration),
    )
    claim = _claim(scan.pk, NOW)
    assert claim is not None
    assert claim.start_day == _historical_limit(configuration, claim.today)
    assert claim.reference_source == OutageReferenceSource.SOLCAST
    assert claim.state["reference_source"] == claim.reference_source
    assert claim.previous is None
    assert claim.last_usable_at is None


@pytest.mark.django_db(transaction=True)
def test_switch_rescans_and_isolates_older_source_evidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    configuration = plant.current_configuration
    assert configuration is not None
    old_source, next_source = OutageReferenceSource.SOLCAST, OutageReferenceSource.SATELLITE
    earlier, revised = NOW - 2 * DAY, NOW - DAY
    begin = FIRST + 7 * DAY
    scan = OutageDetectionScan.objects.create(
        plant=plant,
        configuration=configuration,
        next_scan_at=NOW,
        processed_through=NOW.date() - DAY,
        data_status="available",
        checkpoint={
            "detector": initial_checkpoint() | reference_series(configuration, old_source),
            "meter_identity": None,
        },
    )

    def signal(start: datetime, hours: int, source: OutageReferenceSource) -> OutageSignal:
        stop = start + hours * HOUR
        return OutageSignal(
            "short_stop",
            start,
            stop,
            stop,
            1,
            0,
            40,
            "recovered",
            {
                "configuration_id": configuration.pk,
                **reference_series(configuration, source),
                "comparison_intervals": [[start.isoformat(), stop.isoformat()]],
            },
            "fixture-v1",
        )

    monkeypatch.setattr(timezone, "now", lambda: earlier)
    sync_signals(
        plant.pk,
        signals=(signal(begin, 3, old_source), signal(begin + DAY, 3, old_source)),
        evaluated_at=earlier,
        evidence_start=begin,
        evidence_end=begin + DAY + 3 * HOUR,
    )
    prior = OutageCandidate.objects.get(starts_at=begin)
    reviewed = OutageCandidate.objects.get(starts_at=begin + DAY)
    reviewed = review_candidate(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        candidate_id=reviewed.pk,
        expected_revision=reviewed.revision,
        decision=RejectCandidate("Known meter service"),
    )

    def record(selected: ReferenceBenchmark, now: datetime) -> None:
        record_outage_reference(
            plant.pk,
            configuration_id=configuration.pk,
            meter_identity_id=None,
            benchmark=replace(
                selected,
                scope_sha256=scope_digest(plant.pk, configuration.pk, None),
                reference_models=reference_models_of(configuration),
            ),
            now=now,
        )

    record(benchmark(old_source), earlier)
    scan.refresh_from_db()
    assert scan.processed_through == NOW.date() - DAY
    claim = _claim(scan.pk, NOW)
    assert claim is not None
    assert claim.reference_source == old_source
    result = evaluate_claim(claim, NOW)
    new_proof = replace(benchmark(old_source), identifier="fixture-v2")
    record(new_proof, NOW)
    scan.refresh_from_db()
    assert scan.claimed_until == claim.lease_end
    assert scan.processed_through == NOW.date() - DAY

    monkeypatch.setattr(timezone, "now", lambda: revised)
    record(replace(benchmark(next_source), identifier="fixture-v3"), NOW)
    with pytest.raises(ValidationError, match="cannot replace"):
        record(benchmark(old_source), NOW)
    _publish(claim, result, NOW)
    scan.refresh_from_db()
    assert scan.evaluated_at is None
    assert scan.checkpoint["detector"]["reference_source"] == next_source
    assert scan.processed_through == _historical_limit(configuration, NOW.date()) - DAY
    assert pending_intervals_as_of(plant.pk, known_by=earlier, first=begin, last=begin + DAY) == (
        (begin, begin + 3 * HOUR),
    )
    assert pending_intervals_as_of(plant.pk, known_by=NOW, first=begin, last=begin + DAY) == ()

    monkeypatch.setattr(timezone, "now", lambda: NOW)
    sync_signals(
        plant.pk,
        signals=(signal(begin, 2, next_source), signal(begin + DAY, 2, next_source)),
        evaluated_at=NOW,
        evidence_start=begin,
        evidence_end=begin + DAY + 2 * HOUR,
    )
    prior.refresh_from_db()
    assert prior.evidence["reference_source"] == old_source
    assert prior.retired_at == revised
    assert OutageCandidateEvidence.objects.filter(candidate=prior).count() == 1
    assert OutageCandidate.objects.filter(starts_at=begin).count() == 2
    assert OutageCandidate.objects.filter(starts_at=begin + DAY).count() == 1
    assert pending_intervals_as_of(plant.pk, known_by=NOW, first=begin, last=begin + DAY) == (
        (begin, begin + 2 * HOUR),
    )
    revision = reviewed.revision
    reviewed.refresh_from_db()
    assert reviewed.revision == revision
    assert reviewed.review_status == "rejected"
    assert reviewed.evidence["reference_source"] == old_source


def short_stop(
    configuration: PlantConfiguration,
    start: datetime,
    *,
    ends: bool,
    model: str,
    source: str = OutageReferenceSource.SATELLITE,
) -> OutageSignal:
    stop = start + 2 * HOUR
    return OutageSignal(
        "short_stop",
        start,
        stop if ends else None,
        stop,
        1,
        0,
        40,
        "recovered" if ends else "ongoing",
        {
            "configuration_id": configuration.pk,
            "measurement_basis": configuration.measurement_basis,
            "meter_identity_revision_id": None,
            "reference_source": source,
            "reference_model": model,
            "comparison_intervals": [[start.isoformat(), stop.isoformat()]],
        },
        "fixture-v1",
    )


def stop_at_the_day_end(configuration: PlantConfiguration, day: date, model: str) -> OutageSignal:
    """An open stop the detector found through the day's last strong hour, under a given satellite
    series."""
    start = datetime.combine(day, datetime.min.time(), UTC) + 9 * HOUR
    hours = tuple(
        DetectionHour(
            start + index * HOUR,
            start + (index + 1) * HOUR,
            (ReferencePiece(1, 80.0, None),),
            actual,
        )
        for index, actual in enumerate((60.0, 60.0, 60.0, 0.0, 0.0))
    )
    (stop,) = short_stops(
        day,
        hours,
        None,
        dc_mw=100.0,
        cap_mw=100.0,
        as_of=hours[-1].ends_at,
        reference_source=OutageReferenceSource.SATELLITE,
    )
    scope = {
        "configuration_id": configuration.pk,
        "measurement_basis": configuration.measurement_basis,
        "meter_identity_revision_id": None,
        "reference_model": model,
    }
    return replace(stop, evidence=stop.evidence | scope)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("stop_model", "continues"),
    [
        (EARLIER_SATELLITE_MODEL, False),
        ("dwd_sis_europe_africa_v4/tracking-geometry-transfer-v1", True),
    ],
)
def test_a_detector_state_of_other_series_is_never_applied_to_the_current_one(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings, stop_model: str, continues: bool
) -> None:
    system, plant = make_plant(monkeypatch, mounting_type="tracking")
    plant.refresh_from_db()
    configuration = plant.current_configuration
    assert configuration is not None
    satellite = OutageReferenceSource.SATELLITE
    day = NOW.date() - DAY
    seed_start = datetime(2026, 10, 1, 9, tzinfo=UTC)
    window = {
        "day": "2026-10-01",
        "begins": seed_start.isoformat(),
        "ends": (seed_start + HOUR).isoformat(),
        "actual_mwh": 102.0,
        "expected_mwh": 78.0,
        "compared_hours": 1,
        "comparison_intervals": [[seed_start.isoformat(), (seed_start + HOUR).isoformat()]],
        "deficit_intervals": [],
        "satellite_gti": [[seed_start.isoformat(), 600.0]],
        "reference_snapshot_ids": [],
        "meter_sources": ["manual"],
        "meter_observation_ids": [],
        "meter_snapshot_ids": [],
    }
    scan = OutageDetectionScan.objects.create(
        plant=plant,
        configuration=configuration,
        next_scan_at=NOW,
        processed_through=day - DAY,
        last_usable_at=NOW - 2 * DAY,
        checkpoint={
            "detector": legacy_state(
                satellite,
                seed=[window],
                baseline={"factor": 1.31, "windows": [window]},
                healthy_through=window["ends"],
            ),
            "meter_identity": None,
        },
    )
    OutageReferenceDecision.objects.create(
        configuration=configuration, source=satellite, evidence=decision_evidence(configuration)
    )
    earlier_stop = stop_at_the_day_end(configuration, day - DAY, stop_model)
    sync_signals(
        plant.pk,
        signals=(earlier_stop,),
        evaluated_at=NOW - DAY,
        evidence_start=earlier_stop.starts_at,
        evidence_end=earlier_stop.observed_through,
    )
    earlier_start = earlier_stop.starts_at
    # The day's comparable hours begin at 06:00 UTC, its first strong hour.
    stop_start = datetime.combine(day, datetime.min.time(), UTC) + 6 * HOUR
    earlier = OutageCandidate.objects.get(plant=plant)
    readings(system, plant, day, {6, 7})
    serve_satellite(monkeypatch, settings, steady(600, 650))

    claim = _claim(scan.pk, NOW)

    assert claim is not None
    assert claim.state == initial_checkpoint() | reference_series(configuration, satellite)
    assert (claim.previous, claim.last_usable_at) == (None, None)
    one_day = replace(claim, start_day=day, end_day=day)
    _publish(one_day, evaluate_claim(one_day, NOW), NOW)
    found = OutageCandidate.objects.filter(plant=plant).latest("evaluated_at", "pk")
    assert found.evidence["reference_model"] == (
        "dwd_sis_europe_africa_v4/tracking-geometry-transfer-v1"
    )
    assert {value for _, value in found.evidence["satellite_ghi_wm2"]} == {600.0}
    recovered_at = stop_start + 2 * HOUR
    candidates = {
        (row.starts_at, row.ends_at, row.status)
        for row in OutageCandidate.objects.filter(plant=plant)
    }
    if continues:
        assert candidates == {(earlier_start, recovered_at, "recovered")}
        assert found.pk == earlier.pk
        assert found.evidence["observed_from"] == earlier_start.isoformat()
    else:
        assert candidates == {
            (earlier_start, None, "ongoing"),
            (stop_start, recovered_at, "recovered"),
        }
        kept = OutageCandidate.objects.get(pk=earlier.pk)
        assert (kept.observed_through, kept.revision) == (
            earlier.observed_through,
            earlier.revision,
        )


@pytest.mark.django_db(transaction=True)
def test_a_report_of_other_reference_series_is_refused_and_one_of_the_current_series_steers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, plant = make_plant(monkeypatch)
    configuration = plant.current_configuration
    assert configuration is not None
    selected = replace(
        benchmark(OutageReferenceSource.SATELLITE),
        scope_sha256=scope_digest(plant.pk, configuration.pk, None),
    )
    provider_plane: dict[str, str] = {
        OutageReferenceSource.SATELLITE: EARLIER_SATELLITE_MODEL,
        OutageReferenceSource.SOLCAST: "reference-power-transfer-v1",
    }

    with pytest.raises(
        ValidationError,
        match=re.escape(
            "The outage benchmark compared other reference series than the plant's current "
            "ones: expected satellite=dwd_sis_europe_africa_v4/horizontal-irradiance-v1, "
            "solcast=reference-power-transfer-v1; the report names "
            "satellite=dwd_sis_europe_africa_v4, solcast=reference-power-transfer-v1."
        ),
    ):
        record_outage_reference(
            plant.pk,
            configuration_id=configuration.pk,
            meter_identity_id=None,
            benchmark=replace(selected, reference_models=provider_plane),
            now=NOW,
        )
    assert not OutageReferenceDecision.objects.exists()

    current = reference_models_of(configuration)
    record_outage_reference(
        plant.pk,
        configuration_id=configuration.pk,
        meter_identity_id=None,
        benchmark=replace(selected, reference_models=current),
        now=NOW,
    )
    decision = OutageReferenceDecision.objects.get()
    assert decision.evidence["reference_models"] == current
    claim = _claim(OutageDetectionScan.objects.get(plant=plant).pk, NOW)
    assert claim is not None
    assert claim.reference_source == OutageReferenceSource.SATELLITE


@pytest.mark.django_db(transaction=True)
def test_a_report_without_reference_models_is_refused_with_the_models_it_needs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch, mounting_type="tracking")
    configuration_id = plant.current_configuration_id
    assert configuration_id is not None
    SiteBinding.objects.filter(pk=system.binding.pk).update(dc_capacity_kw=130_000)

    with pytest.raises(
        ValidationError,
        match=re.escape(
            "The outage benchmark compared other reference series than the plant's current "
            "ones: expected satellite=dwd_sis_europe_africa_v4/tracking-geometry-transfer-v1, "
            "solcast=tracking-geometry-transfer-v1; the report names none."
        ),
    ):
        record_outage_reference(
            plant.pk,
            configuration_id=configuration_id,
            meter_identity_id=None,
            benchmark=replace(
                benchmark(OutageReferenceSource.SATELLITE),
                scope_sha256=scope_digest(plant.pk, configuration_id, None),
                reference_models={},
            ),
            now=NOW,
        )
    assert not OutageReferenceDecision.objects.exists()


@pytest.mark.django_db(transaction=True)
def test_recording_a_reference_over_a_state_of_other_series_restarts_the_scan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    configuration = plant.current_configuration
    assert configuration is not None
    satellite = OutageReferenceSource.SATELLITE
    earlier = NOW - DAY
    OutageReferenceDecision.objects.create(
        configuration=configuration, source=satellite, evidence={"benchmark_id": "before"}
    )
    scan = OutageDetectionScan.objects.create(
        plant=plant,
        configuration=configuration,
        next_scan_at=NOW,
        processed_through=NOW.date() - DAY,
        data_status="available",
        checkpoint={
            "detector": legacy_state(satellite),
            "meter_identity": None,
        },
    )
    begin = FIRST + 7 * DAY
    monkeypatch.setattr(timezone, "now", lambda: earlier)
    sync_signals(
        plant.pk,
        signals=tuple(
            short_stop(configuration, start, ends=True, model=EARLIER_SATELLITE_MODEL)
            for start in (begin, begin + DAY)
        ),
        evaluated_at=earlier,
        evidence_start=begin,
        evidence_end=begin + DAY + 2 * HOUR,
    )
    pending = OutageCandidate.objects.get(starts_at=begin)
    reviewed = OutageCandidate.objects.get(starts_at=begin + DAY)
    review_candidate(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        candidate_id=reviewed.pk,
        expected_revision=reviewed.revision,
        decision=RejectCandidate("Known meter service"),
    )
    monkeypatch.setattr(timezone, "now", lambda: NOW)

    record_outage_reference(
        plant.pk,
        configuration_id=configuration.pk,
        meter_identity_id=None,
        benchmark=replace(
            benchmark(satellite),
            scope_sha256=scope_digest(plant.pk, configuration.pk, None),
            reference_models=reference_models_of(configuration),
        ),
        now=NOW,
    )

    pending.refresh_from_db()
    reviewed.refresh_from_db()
    assert pending.retired_at == NOW
    assert (reviewed.retired_at, reviewed.review_status) == (None, "rejected")
    scan.refresh_from_db()
    assert scan.processed_through == _historical_limit(configuration, NOW.date()) - DAY
    assert scan.checkpoint["detector"] == initial_checkpoint() | reference_series(
        configuration, satellite
    )


def replay_over(
    monkeypatch: pytest.MonkeyPatch, detector: Mapping[str, object], stop_model: str
) -> tuple[OutageReferenceDecision, OutageReferenceDecision, OutageCandidate, OutageDetectionScan]:
    """Record the current series' report, leave the scan holding the given detector state with a
    pending stop of the given series, and record the identical report again."""
    _, plant = make_plant(monkeypatch)
    configuration = plant.current_configuration
    assert configuration is not None
    selected = replace(
        benchmark(OutageReferenceSource.SATELLITE),
        scope_sha256=scope_digest(plant.pk, configuration.pk, None),
        reference_models=reference_models_of(configuration),
    )

    def record() -> OutageReferenceDecision:
        return record_outage_reference(
            plant.pk,
            configuration_id=configuration.pk,
            meter_identity_id=None,
            benchmark=selected,
            now=NOW,
        )

    recorded = record()
    scan = OutageDetectionScan.objects.get(plant=plant)
    scan.processed_through = NOW.date() - DAY
    scan.data_status = "available"
    scan.checkpoint = {**scan.checkpoint, "detector": detector}
    scan.save()
    begin = FIRST + 7 * DAY
    monkeypatch.setattr(timezone, "now", lambda: NOW - DAY)
    sync_signals(
        plant.pk,
        signals=(short_stop(configuration, begin, ends=True, model=stop_model),),
        evaluated_at=NOW - DAY,
        evidence_start=begin,
        evidence_end=begin + 2 * HOUR,
    )
    monkeypatch.setattr(timezone, "now", lambda: NOW)

    replayed = record()

    return recorded, replayed, OutageCandidate.objects.get(plant=plant), scan


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("model", [None, EARLIER_SATELLITE_MODEL])
def test_replaying_the_recorded_report_restarts_a_scan_of_other_series(
    monkeypatch: pytest.MonkeyPatch, model: str | None
) -> None:
    satellite = OutageReferenceSource.SATELLITE
    detector = (
        legacy_state(satellite)
        if model is None
        else initial_checkpoint() | {"reference_source": satellite, "reference_model": model}
    )

    recorded, replayed, pending, scan = replay_over(
        monkeypatch, detector, model or EARLIER_SATELLITE_MODEL
    )

    assert replayed.pk == recorded.pk
    assert OutageReferenceDecision.objects.count() == 1
    assert pending.retired_at == NOW
    configuration = replayed.configuration
    stored = OutageDetectionScan.objects.get(pk=scan.pk)
    assert stored.processed_through == _historical_limit(configuration, NOW.date()) - DAY
    assert stored.checkpoint["detector"] == initial_checkpoint() | reference_series(
        configuration, satellite
    )
    assert stored.checkpoint["generation"] != scan.checkpoint["generation"]


@pytest.mark.django_db(transaction=True)
def test_replaying_the_recorded_report_leaves_a_scan_of_its_series_untouched(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    satellite = OutageReferenceSource.SATELLITE
    current = "dwd_sis_europe_africa_v4/horizontal-irradiance-v1"
    detector = initial_checkpoint() | {"reference_source": satellite, "reference_model": current}

    recorded, replayed, pending, scan = replay_over(monkeypatch, detector, current)

    assert replayed.pk == recorded.pk
    assert OutageReferenceDecision.objects.count() == 1
    assert pending.retired_at is None
    stored = OutageDetectionScan.objects.get(pk=scan.pk)
    assert (stored.processed_through, stored.data_status, stored.checkpoint) == (
        scan.processed_through,
        scan.data_status,
        scan.checkpoint,
    )


def record_the_held_series_while_waiting(
    monkeypatch: pytest.MonkeyPatch, plant: Plant, meter_identity: int | None
) -> tuple[OutageDetectionScan, OutageCandidate]:
    """Leave the plant waiting on a decision of other series while its scan holds the current
    Solcast series and a pending stop, record a report of the current series, and return the
    scan as it stood before and the stop."""
    configuration = plant.current_configuration
    assert configuration is not None
    solcast = OutageReferenceSource.SOLCAST
    current = reference_models_of(configuration)
    OutageReferenceDecision.objects.create(
        configuration=configuration,
        meter_identity_id=meter_identity,
        source=solcast,
        evidence={
            "benchmark_id": "before",
            "reference_models": current
            | {OutageReferenceSource.SATELLITE: EARLIER_SATELLITE_MODEL},
        },
    )
    detector = initial_checkpoint() | reference_series(configuration, solcast)
    scan = OutageDetectionScan.objects.create(
        plant=plant,
        configuration=configuration,
        next_scan_at=NOW + DAY,
        processed_through=NOW.date() - DAY,
        data_status="reference_unverified",
        checkpoint={
            "detector": detector,
            "meter_identity": meter_identity,
            "generation": "waiting",
        },
    )
    stop = short_stop(
        configuration, FIRST + 7 * DAY, ends=True, model=current[solcast], source=solcast
    )
    monkeypatch.setattr(timezone, "now", lambda: NOW - DAY)
    sync_signals(
        plant.pk,
        signals=(
            replace(stop, evidence=stop.evidence | {"meter_identity_revision_id": meter_identity}),
        ),
        evaluated_at=NOW - DAY,
        evidence_start=stop.starts_at,
        evidence_end=stop.observed_through,
    )
    monkeypatch.setattr(timezone, "now", lambda: NOW)

    record_outage_reference(
        plant.pk,
        configuration_id=configuration.pk,
        meter_identity_id=meter_identity,
        benchmark=replace(
            benchmark(solcast),
            scope_sha256=scope_digest(plant.pk, configuration.pk, meter_identity),
            reference_models=current,
        ),
        now=NOW,
    )

    return scan, OutageCandidate.objects.get(plant=plant)


@pytest.mark.django_db(transaction=True)
def test_recording_the_series_a_waiting_plant_already_holds_keeps_its_candidates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, plant = make_plant(monkeypatch)

    scan, pending = record_the_held_series_while_waiting(monkeypatch, plant, None)

    assert pending.retired_at is None
    detector = scan.checkpoint["detector"]
    scan.refresh_from_db()
    assert (scan.processed_through, scan.checkpoint["detector"]) == (NOW.date() - DAY, detector)
    assert scan.checkpoint["generation"] != "waiting"
    assert (scan.next_scan_at, scan.data_status) == (NOW, "pending")


@pytest.mark.django_db(transaction=True)
def test_recording_the_series_a_waiting_plant_holds_on_a_replacement_meter_restarts_the_scan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    connection = connect(plant, system.admin)
    connection.revision += 1
    connection.provider_plant_id += 1
    connection.eic = "40X000000000002P"
    connected_at = datetime(2026, 10, 1, 9, tzinfo=UTC)
    record_identity(monkeypatch, connection, connected_at)
    meter = EpiasConnectionRevision.objects.get(connection=connection, revision=connection.revision)

    scan, pending = record_the_held_series_while_waiting(monkeypatch, plant, meter.pk)

    assert pending.retired_at == NOW
    scan.refresh_from_db()
    first_full_meter_day = connected_at.date() + DAY
    assert scan.processed_through == first_full_meter_day - DAY
    assert scan.checkpoint["generation"] != "waiting"
    assert (scan.next_scan_at, scan.data_status) == (NOW, "pending")


@pytest.mark.django_db(transaction=True)
def test_document_reference_commands_are_removed_and_rescan_outages_remains(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from django.core.management import get_commands

    from pyracast.incidents.detection_state import (
        DetectionDataStatus,
        OutageReferenceUnresolvedReason,
    )
    from pyracast.plants.models import PlantEvent, PlantEventAction

    commands = get_commands()
    assert "build_outage_reference_benchmark" not in commands
    assert "select_outage_reference" not in commands
    assert "rescan_outages" in commands

    system, plant = make_plant(monkeypatch)
    configuration = plant.current_configuration
    assert configuration is not None
    models = reference_models_of(configuration)
    scan = OutageDetectionScan.objects.create(
        plant=plant,
        configuration=configuration,
        next_scan_at=NOW,
        data_status=DetectionDataStatus.REFERENCE_UNVERIFIED,
        reference_unresolved_reason=OutageReferenceUnresolvedReason.FIT_NOT_ESTABLISHED,
        reference_unresolved_configuration=configuration,
        reference_unresolved_models=models,
        reference_unresolved_at=NOW,
        satellite_attempt_day=NOW.date(),
        satellite_attempts=17,
    )
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    call_command(
        "rescan_outages",
        username=system.admin.username,
        plant_id=plant.pk,
        reason="Recheck after meter correction",
    )
    assert PlantEvent.objects.filter(
        plant=plant, action=PlantEventAction.OUTAGE_HISTORY_RECHECKED
    ).exists()
    scan.refresh_from_db()
    assert scan.data_status == DetectionDataStatus.REFERENCE_UNVERIFIED
    assert scan.reference_unresolved_reason == OutageReferenceUnresolvedReason.FIT_NOT_ESTABLISHED
    assert (scan.satellite_attempt_day, scan.satellite_attempts) == (NOW.date(), 17)
