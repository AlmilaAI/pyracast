import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from django.core.exceptions import ValidationError
from django.core.management import CommandError, call_command
from django.utils import timezone

from pyracast.accounts.authorization import Member, Platform
from pyracast.accounts.models import Membership, Tenant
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
from pyracast.plants.outage_signals import OutageSignal, initial_checkpoint
from pyracast.trash import RETENTION, purge_expired, trash_region
from tests.support.concurrency import behind_open_transaction
from tests.support.domain import NOW
from tests.support.historical_production_identity import record_identity
from tests.support.metering import connect
from tests.support.outage_scan import benchmark
from tests.support.plant_operations import make_plant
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
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    system, plant = make_plant(monkeypatch)
    foreign_tenant = Tenant.objects.create(name="Foreign workspace")
    Membership.objects.create(tenant=foreign_tenant, user=system.member, role="admin")
    sibling = sibling_plant(replace(system, tenant=foreign_tenant))
    configuration_id = plant.current_configuration_id
    assert configuration_id is not None
    fit = replace(
        benchmark(OutageReferenceSource.SOLCAST),
        scope_sha256=scope_digest(plant.pk, configuration_id, None),
    )
    _, proof = fit.selection(NOW)
    del proof["evidence_sha256"]
    canonical = json.dumps(proof, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    proof["evidence_sha256"] = sha256(canonical.encode("utf-8")).hexdigest()
    path = tmp_path / "benchmark.json"
    path.write_text(json.dumps(proof), encoding="utf-8")
    options = {"plant_id": plant.pk, "configuration_id": configuration_id}

    with pytest.raises(CommandError, match="no longer matches"):
        call_command(
            "select_outage_reference",
            benchmark=path,
            **{**options, "configuration_id": sibling.current_configuration_id},
        )
    with pytest.raises(CommandError, match="different measurement scope"):
        call_command(
            "select_outage_reference",
            benchmark=path,
            configuration_id=sibling.current_configuration_id,
            plant_id=sibling.pk,
        )
    with pytest.raises(CommandError, match="no longer matches"):
        call_command("select_outage_reference", benchmark=path, meter_identity_id=1234, **options)
    with pytest.raises(CommandError, match="No active approved plant"):
        call_command("select_outage_reference", benchmark=path, **{**options, "plant_id": 0})
    with pytest.raises(CommandError, match="could not be read"):
        call_command("select_outage_reference", benchmark=tmp_path / "absent.json", **options)
    altered = tmp_path / "altered.json"
    weekly = proof["weekly"]
    assert isinstance(weekly, list)
    changed = [{**weekly[0], "actual_mwh": 82}, *weekly[1:]]
    altered.write_text(json.dumps({**proof, "weekly": changed}), encoding="utf-8")
    with pytest.raises(CommandError, match="digest does not match"):
        call_command("select_outage_reference", benchmark=altered, **options)
    assert not OutageReferenceDecision.objects.exists()

    call_command("select_outage_reference", benchmark=path, **options)
    call_command("select_outage_reference", benchmark=path, **options)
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
    fit = replace(
        benchmark(OutageReferenceSource.SATELLITE),
        scope_sha256=scope_digest(plant.pk, configuration_id, meter.pk),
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
    connection.eic = "CORRECTED"
    zone = ZoneInfo(system.binding.timezone)
    cutover_day = (NOW + DAY).astimezone(zone).date()
    later = datetime.combine(cutover_day, datetime.min.time(), zone) if at_midnight else NOW + DAY
    first_complete_day = cutover_day if at_midnight else cutover_day + DAY
    first_hour, _ = local_day_bounds(first_complete_day, zone.key)
    holdout_monday = first_hour.date() + timedelta(days=14 - first_hour.weekday())
    holdout_start = datetime.combine(holdout_monday, datetime.min.time(), UTC)
    replacement_fit = benchmark(OutageReferenceSource.SATELLITE, first=holdout_start)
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
                "detector": dict(
                    initial_checkpoint(), reference_source=OutageReferenceSource.SATELLITE
                ),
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
            "detector": dict(
                initial_checkpoint(), reference_source=OutageReferenceSource.SATELLITE
            ),
            "meter_identity": None,
        },
    )
    OutageReferenceDecision.objects.create(
        configuration=configuration, source=OutageReferenceSource.SOLCAST, evidence={}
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
            "detector": dict(initial_checkpoint(), reference_source=old_source),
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
                "reference_source": source,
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
                selected, scope_sha256=scope_digest(plant.pk, configuration.pk, None)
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
