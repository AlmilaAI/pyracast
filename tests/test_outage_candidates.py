from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date, datetime, timedelta
from threading import Barrier
from typing import Any

import pytest
from django.contrib.auth.models import User
from django.db import IntegrityError, connections, transaction
from django.test import Client
from django.utils import timezone
from psycopg.errors import ForeignKeyViolation
from pytest_django.fixtures import DjangoAssertNumQueries

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import Membership, Tenant
from pyracast.incidents.candidates import Interval, pending_intervals_as_of, sync_signals
from pyracast.incidents.detection_state import OutageDetectionScan, detection_status
from pyracast.incidents.evidence import select_incidents
from pyracast.incidents.models import IncidentRevision, OutageCandidate, OutageCandidateEvidence
from pyracast.metering.models import EpiasConnectionRevision
from pyracast.plants.capacity import Values
from pyracast.plants.incident_policy import excluded_periods
from pyracast.plants.models import Plant
from pyracast.plants.operations import create_plant
from pyracast.plants.outage_signals import OutageSignal, SignalStatus
from pyracast.plants.parameters import PlantParameters
from pyracast.trash import RETENTION, purge_expired, restore_region, trash_region
from tests.support.domain import NOW, System, make_system, plant_today
from tests.support.historical_production_identity import record_identity
from tests.support.incident_calibration import incident
from tests.support.metering import connect
from tests.support.plant_operations import make_plant
from tests.support.trash_operations import sibling

pytestmark = pytest.mark.django_db(transaction=True)

DAY = timedelta(days=1)
HOUR = timedelta(hours=1)
START = NOW - 120 * DAY


def signal(
    *support: Interval,
    starts_at: datetime | None = None,
    status: SignalStatus = "ongoing",
    severity: float = 0.78,
    recovered_at: datetime | None = None,
) -> OutageSignal:
    return OutageSignal(
        kind="persistent_derating",
        status=status,
        starts_at=starts_at or support[0][0],
        ends_at=recovered_at,
        observed_through=support[-1][1],
        severity=severity,
        actual_mwh=10 * (1 - severity),
        expected_mwh=10,
        algorithm_version="frozen-v1",
        evidence={
            "comparison_intervals": [
                [start.isoformat(), end.isoformat()] for start, end in support
            ],
            "meter_sources": ["realtime_generation"],
            "reference_source": "solcast_estimated_actuals",
            "compared_hours": 2,
            "observed_from": support[0][0].isoformat(),
            "observed_through": support[-1][1].isoformat(),
            "expected_lower_mwh": 8,
            "reference_snapshot_ids": [42],
        },
    )


def record(
    plant: Plant, *signals: OutageSignal, evaluated_at: datetime = NOW, end: datetime = NOW
) -> None:
    sync_signals(
        plant.pk,
        signals=signals,
        evaluated_at=evaluated_at,
        evidence_start=START - DAY,
        evidence_end=end,
    )


def create(system: System) -> Plant:
    return create_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(production_start=date(2025, 10, 23), name="Solar"),
        Values(10, 10, plant_today()),
    )


def scoped_path(plant: Plant) -> str:
    return f"/api/tenants/{plant.region.tenant_id}/regions/{plant.region_id}/plants/{plant.pk}/"


def client_for(user: User) -> Client:
    client = Client()
    client.force_login(user)
    return client


def reviewed_incident(*, start: datetime, end: datetime, revision: int = 1) -> dict[str, Any]:
    return {
        "expected_revision": revision,
        "kind": "inverter",
        "title": "Verified loss",
        "notes": "Inspected the inverter",
        "starts_at": start.isoformat(),
        "ends_at": end.isoformat(),
        "effect": "plant_stopped",
    }


def test_current_meter_scope_controls_scan_status_without_hiding_old_candidates(
    monkeypatch: pytest.MonkeyPatch, django_assert_max_num_queries: DjangoAssertNumQueries
) -> None:
    system, plant = make_plant(monkeypatch)
    configuration_id = plant.current_configuration_id
    assert configuration_id is not None
    connection = connect(plant, system.admin)
    meter = EpiasConnectionRevision.objects.get(connection=connection, revision=connection.revision)
    reading = signal((START, START + HOUR))
    record(
        plant,
        replace(
            reading,
            evidence={
                **reading.evidence,
                "configuration_id": configuration_id,
                "meter_identity_revision_id": meter.pk,
            },
        ),
    )
    scan = OutageDetectionScan.objects.create(
        plant=plant,
        configuration_id=configuration_id,
        next_scan_at=NOW,
        data_status="available",
        processed_through=NOW.date() - DAY,
        evaluated_at=NOW,
        last_usable_at=NOW - HOUR,
        checkpoint={"meter_identity": meter.pk},
    )
    client = client_for(system.member)
    path = f"{scoped_path(plant)}outage-candidates/"
    with django_assert_max_num_queries(24):
        before = client.get(path).json()
    assert before["data_status"] == "available"
    assert "last_usable_at" not in before
    assert detection_status(plant)["last_usable_at"] == NOW - HOUR

    connection.revision += 1
    connection.provider_plant_id += 1
    connection.eic = "40X000000000002P"
    record_identity(monkeypatch, connection, NOW + HOUR)
    with django_assert_max_num_queries(14) as queries:
        after = client.get(path).json()
    [meter_query] = [
        row["sql"] for row in queries if "metering_epiasconnectionrevision" in row["sql"]
    ]
    assert "incidents_outagedetectionscan" in meter_query
    assert after["data_status"] == "reference_unverified"
    assert "last_usable_at" not in after
    assert detection_status(plant)["last_usable_at"] is None
    assert after["evaluated_at"] is None
    assert after["processed_through"] is None
    assert after["results"] == before["results"]
    assert after["results"]
    for candidate in after["results"]:
        assert "reference_source" not in candidate
    scan.refresh_from_db()
    assert scan.data_status == "available"


@pytest.mark.parametrize("offset", [timedelta(), HOUR])
@pytest.mark.parametrize("prior_source", ["solcast_estimated_actuals", None])
def test_reviewing_old_reference_does_not_steal_current_candidate_recovery(
    offset: timedelta,
    prior_source: str | None,
) -> None:
    system = make_system(approved=True)
    plant = create(system)
    old_packet = signal((START, START + 4 * HOUR))
    new_packet = signal((START + offset, START + 4 * HOUR))
    old = replace(old_packet, evidence={**old_packet.evidence, "reference_source": prior_source})
    current = replace(
        new_packet, evidence={**new_packet.evidence, "reference_source": "dwd_mtg_open_meteo"}
    )
    record(plant, old, current)
    prior = OutageCandidate.objects.get(evidence__reference_source=prior_source)
    active = OutageCandidate.objects.get(evidence__reference_source="dwd_mtg_open_meteo")
    reject = client_for(system.member).post(
        f"{scoped_path(plant)}outage-candidates/{prior.pk}/reject/",
        {"expected_revision": prior.revision, "reason": "Old transfer is unsuitable"},
        content_type="application/json",
    )
    assert reject.status_code == 200

    recovery = START + 5 * HOUR
    record(plant, replace(current, starts_at=START, status="recovered", ends_at=recovery))

    active.refresh_from_db()
    prior.refresh_from_db()
    assert active.review_status == "pending"
    assert active.status == "recovered"
    assert active.ends_at == recovery
    assert prior.review_status == "rejected"
    assert prior.ends_at is None
    assert OutageCandidate.objects.filter(plant=plant).count() == 2


def test_unpinned_provider_support_cannot_merge_into_manual_measurements() -> None:
    system = make_system(approved=True)
    plant = create(system)
    previous = signal((START, START + 4 * HOUR))
    updated = signal((START + HOUR, START + 5 * HOUR), starts_at=START)
    scope = {
        "configuration_id": plant.current_configuration_id,
        "measurement_basis": "net_export",
    }
    record(plant, replace(previous, evidence={**previous.evidence, **scope}))
    record(
        plant,
        replace(
            updated,
            evidence={
                **updated.evidence,
                **scope,
                "meter_sources": ["manual"],
                "meter_identity_revision_id": None,
            },
        ),
    )

    previous_row = OutageCandidate.objects.get(evidence__meter_sources=["realtime_generation"])
    updated_row = OutageCandidate.objects.get(evidence__meter_sources=["manual"])
    assert previous_row.tracked_support == [[START.isoformat(), (START + 4 * HOUR).isoformat()]]
    assert updated_row.tracked_support == [
        [(START + HOUR).isoformat(), (START + 5 * HOUR).isoformat()]
    ]


def test_history_preserves_gaps_and_the_evidence_known_at_each_decision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system = make_system()
    plant = create(system)
    first, later, last = START, START + 31 * DAY, START + 90 * DAY
    first_evidence = ((first, first + HOUR), (later, later + HOUR))
    later_evidence = ((last, last + HOUR),)
    first_publish, second_publish = NOW + HOUR, NOW + 2 * HOUR
    monkeypatch.setattr(timezone, "now", lambda: first_publish)
    initial = signal(*first_evidence)
    record(plant, initial)
    record(plant, initial)
    assert OutageCandidateEvidence.objects.count() == 1
    candidate = OutageCandidate.objects.get(plant=plant)
    before = first_publish - HOUR
    assert pending_intervals_as_of(plant.pk, known_by=before, first=first, last=NOW) == ()
    assert pending_intervals_as_of(
        plant.pk, known_by=first_publish, first=first + HOUR / 2, last=NOW
    ) == ((first + HOUR / 2, first + HOUR), first_evidence[-1])

    monkeypatch.setattr(timezone, "now", lambda: second_publish)
    continuing = signal(*later_evidence, starts_at=first, status="stale")
    record(plant, continuing, evaluated_at=second_publish)
    record(plant)
    record(plant, initial, evaluated_at=second_publish, end=later + 2 * HOUR)
    candidate.refresh_from_db()
    assert candidate.revision == 2
    assert candidate.starts_at == first
    assert candidate.observed_through == last + HOUR
    assert candidate.status == "stale"
    assert OutageCandidate.objects.count() == 1
    assert (
        pending_intervals_as_of(plant.pk, known_by=first_publish, first=first, last=NOW)
        == first_evidence
    )
    assert pending_intervals_as_of(plant.pk, known_by=second_publish, first=first, last=NOW) == (
        *first_evidence,
        *later_evidence,
    )

    monkeypatch.setattr(timezone, "now", lambda: second_publish + HOUR)
    client = client_for(system.member)
    result = client.post(
        f"{scoped_path(plant)}outage-candidates/{candidate.pk}/reject/",
        {"expected_revision": 2, "reason": "Known non-fault constraint"},
        content_type="application/json",
    )
    assert result.status_code == 200, result.json()
    assert pending_intervals_as_of(plant.pk, known_by=second_publish, first=first, last=NOW) == (
        *first_evidence,
        *later_evidence,
    )
    assert (
        pending_intervals_as_of(plant.pk, known_by=second_publish + HOUR, first=first, last=NOW)
        == ()
    )


def test_rejected_event_is_not_reopened_by_continuations_or_clipped_replays() -> None:
    system = make_system()
    plant = create(system)
    start = START
    initial = signal((start, start + 3 * HOUR))
    record(plant, initial)
    row = OutageCandidate.objects.get(plant=plant)
    client = client_for(system.member)
    path = f"{scoped_path(plant)}outage-candidates/{row.pk}/reject/"
    result = client.post(
        path, {"expected_revision": 1, "reason": "Scheduled"}, content_type="application/json"
    )
    assert result.status_code == 200
    assert result.json()["review_status"] == "rejected"

    extra = start + 35 * DAY
    continued = signal((extra, extra + HOUR), starts_at=start)
    replay = signal((extra, extra + HOUR))
    new_event = signal((extra + DAY, extra + DAY + HOUR), severity=0.25)
    inside_unobserved_gap = signal((start + DAY, start + DAY + HOUR), severity=0.30)
    record(plant, continued, replay, new_event)
    record(plant, inside_unobserved_gap)
    assert OutageCandidate.objects.filter(plant=plant).count() == 3
    row.refresh_from_db()
    assert row.observed_through == initial.observed_through
    assert row.revision == 2
    assert row.decision_reason == "Scheduled"
    assert list(
        OutageCandidate.objects.filter(plant=plant, review_status="pending")
        .order_by("starts_at")
        .values_list("starts_at", "priority")
    ) == [(start + DAY, "yellow"), (extra + DAY, "yellow")]


def test_member_visibility_admin_review_and_normal_incident_exclusion() -> None:
    system = make_system(approved=True)
    plant = create(system)
    admin = client_for(system.member)
    viewer = User.objects.create(username="viewer")
    Membership.objects.create(tenant=system.tenant, user=viewer)
    member = client_for(viewer)
    outsider = client_for(User.objects.create(username="outsider"))
    path = f"{scoped_path(plant)}outage-candidates/"
    assert Client().get(path).status_code == 401
    assert outsider.get(path).status_code == 403
    assert member.get(path).json()["data_status"] == "reference_unverified"
    configuration = plant.current_configuration
    assert configuration is not None
    OutageDetectionScan.objects.update_or_create(
        plant=plant,
        defaults={
            "configuration": configuration,
            "next_scan_at": NOW + DAY,
            "data_status": "missing_reference",
            "evaluated_at": NOW,
            "last_usable_at": START,
            "processed_through": NOW.date(),
        },
    )

    latest = (START + DAY, START + DAY + HOUR)
    red = replace(signal((START, START + 3 * HOUR), status="stale"), kind="short_stop")
    record(plant, red, signal(latest, severity=0.30))
    result = member.get(path)
    assert result.status_code == 200
    page = result.json()
    assert page["data_status"] == "missing_reference"
    assert "last_usable_at" not in page
    assert page["processed_through"] == NOW.date().isoformat()
    listed, yellow = page["results"]
    assert [listed["priority"], yellow["priority"]] == ["red", "yellow"]
    assert "reference_source" not in listed
    assert "algorithm_version" not in listed
    assert listed["actual_mwh"] == pytest.approx(2.2)
    assert listed["expected_mwh"] == 10
    assert datetime.fromisoformat(listed["observed_through"]) == START + 3 * HOUR
    for retired in (
        "evaluated_at",
        "meter_sources",
        "comparison_start",
        "comparison_end",
        "compared_hours",
        "expected_lower_mwh",
    ):
        assert retired not in listed
    stored = OutageCandidate.objects.get(pk=listed["id"])
    assert stored.evidence["expected_lower_mwh"] == 8
    assert datetime.fromisoformat(stored.evidence["observed_from"]) == START
    assert datetime.fromisoformat(stored.evidence["observed_through"]) == START + 3 * HOUR
    assert stored.evidence["meter_sources"] == ["realtime_generation"]
    assert "evidence" not in listed
    assert "reviewed_by" not in listed

    target = f"{path}{listed['id']}/confirm/"
    changed = reviewed_incident(start=START + HOUR, end=START + 2 * HOUR)
    assert member.post(target, changed, content_type="application/json").status_code == 403
    assert outsider.post(target, changed, content_type="application/json").status_code == 403
    assert IncidentRevision.objects.count() == 0
    assert (
        excluded_periods(select_incidents(plant.pk, START, NOW, timezone.now()), START, NOW) == ()
    )

    stale = admin.post(
        target, {**changed, "expected_revision": 20}, content_type="application/json"
    )
    assert stale.status_code == 409
    assert stale.json()["code"] == "outage_candidate_changed"
    assert stale.json()["current"] == listed
    accepted = admin.post(target, changed, content_type="application/json")
    assert accepted.status_code == 200, accepted.json()
    decision = accepted.json()
    assert set(decision) == set(listed)
    assert decision["review_status"] == "confirmed"
    assert decision["revision"] == 2
    assert decision["status"] == "stale"
    revision = IncidentRevision.objects.get(incident_id=decision["incident_id"])
    assert revision.snapshot["title"] == changed["title"]
    assert revision.snapshot["effect"] == changed["effect"]
    assert excluded_periods(select_incidents(plant.pk, START, NOW, timezone.now()), START, NOW) == (
        (START + HOUR, START + 2 * HOUR),
    )
    assert admin.post(target, changed, content_type="application/json").status_code == 409
    assert IncidentRevision.objects.count() == 1


def test_confirm_requires_kind_but_accepts_an_open_outage_with_unknown_capacity() -> None:
    system = make_system(approved=True)
    plant = create(system)
    admin = client_for(system.member)
    record(plant, signal((START, START + HOUR)))
    candidate = OutageCandidate.objects.get(plant=plant)
    path = scoped_path(plant)
    target = f"{path}outage-candidates/{candidate.pk}/confirm/"
    start = START + HOUR / 2
    payload = {
        "expected_revision": candidate.revision,
        "title": "Verified outage",
        "starts_at": start.isoformat(),
        "effect": "unknown",
    }

    missing_kind = admin.post(target, payload, content_type="application/json")
    assert missing_kind.status_code == 400, missing_kind.json()
    error = missing_kind.json()
    assert error["code"] == "invalid_request"
    assert set(error["fields"]) == {"kind"}
    assert not IncidentRevision.objects.filter(incident__plant=plant).exists()

    accepted = admin.post(target, {**payload, "kind": "other"}, content_type="application/json")
    assert accepted.status_code == 200, accepted.json()
    decision = accepted.json()
    assert decision["review_status"] == "confirmed"

    outages = admin.get(f"{path}outages/")
    assert outages.status_code == 200, outages.json()
    [outage] = outages.json()["results"]
    assert outage["id"] == decision["incident_id"]
    assert outage["kind"] == "other"
    assert outage["status"] == "active"
    revision = IncidentRevision.objects.get(incident_id=outage["id"])
    for field in ("ends_at", "available_dc_mw"):
        assert outage[field] is None
        assert revision.snapshot[field] is None
    assert (outage["effect"], outage["stations_out"]) == ("unknown", [])
    assert (revision.snapshot["effect"], revision.snapshot["stations_out"]) == ("unknown", [])

    (selected,) = select_incidents(plant.pk, START + HOUR, START + 2 * HOUR, timezone.now())
    assert selected.revision_id == revision.pk
    assert selected.starts_at == start
    assert selected.ends_at is None


def test_link_requires_real_overlap_on_the_same_plant_and_purges_its_history() -> None:
    system = make_system(approved=True)
    plant = create(system)
    foreign_tenant = Tenant.objects.create(name="Second workspace")
    Membership.objects.create(tenant=foreign_tenant, user=system.member, role="admin")
    foreign_scope = replace(system, tenant=foreign_tenant)
    foreign_region, foreign_binding = sibling(foreign_scope)
    foreign_scope = replace(foreign_scope, region=foreign_region, binding=foreign_binding)
    foreign_plant = create(foreign_scope)
    first = (START, START + HOUR)
    last = (START + 5 * HOUR, START + 6 * HOUR)
    record(plant, signal(first, last))
    record(foreign_plant, signal(first))
    row = OutageCandidate.objects.get(plant=plant)
    other_incident = incident(foreign_scope, foreign_plant, *last)
    gap_incident = incident(system, plant, START + HOUR, START + 2 * HOUR)
    eligible = incident(system, plant, *last)

    client = client_for(system.member)
    path = f"{scoped_path(plant)}outage-candidates/{row.pk}/"
    cross_path = f"{scoped_path(foreign_plant)}outage-candidates/{row.pk}/reject/"
    assert (
        client.post(
            cross_path, {"expected_revision": 1}, content_type="application/json"
        ).status_code
        == 404
    )
    foreign_id = client.post(
        path + "link/",
        {"expected_revision": 1, "incident_id": other_incident.pk},
        content_type="application/json",
    )
    assert foreign_id.status_code == 404
    with pytest.raises(IntegrityError) as cross_plant, transaction.atomic():
        OutageCandidate.objects.filter(pk=row.pk).update(
            incident=other_incident,
            reviewed_at=NOW,
            reviewed_by=system.member,
            review_status="linked",
        )
    assert isinstance(cross_plant.value.__cause__, ForeignKeyViolation)
    assert cross_plant.value.__cause__.diag.constraint_name == "outagecandidate_incident_plant_fk"
    irrelevant = client.post(
        path + "link/",
        {"expected_revision": 1, "incident_id": gap_incident.pk},
        content_type="application/json",
    )
    assert irrelevant.status_code == 400
    assert irrelevant.json()["code"] == "outage_candidate_unrelated"
    unrelated_confirm = client.post(
        path + "confirm/",
        reviewed_incident(start=START + 3 * HOUR, end=START + 4 * HOUR),
        content_type="application/json",
    )
    assert unrelated_confirm.status_code == 400
    assert unrelated_confirm.json()["code"] == "outage_candidate_unrelated"
    assert IncidentRevision.objects.count() == 3
    linked = client.post(
        path + "link/",
        {"expected_revision": 1, "incident_id": eligible.pk},
        content_type="application/json",
    )
    assert linked.status_code == 200, linked.json()
    assert linked.json()["review_status"] == "linked"
    assert linked.json()["incident_id"] == eligible.pk
    assert IncidentRevision.objects.count() == 3

    parent = Member(system.member), system.tenant.pk, system.region.pk
    trash_region(*parent)
    assert client.get(f"{scoped_path(plant)}outage-candidates/").status_code == 404
    restore_region(*parent)
    assert (
        client.get(f"{scoped_path(plant)}outage-candidates/").json()["results"][0]["id"] == row.pk
    )
    trash_region(*parent)
    assert purge_expired(timezone.now() + RETENTION + DAY)["plants"] == 1
    assert not OutageCandidate.objects.filter(pk=row.pk).exists()
    assert not OutageCandidateEvidence.objects.filter(candidate=row).exists()
    assert OutageCandidate.objects.filter(plant=foreign_plant).exists()


def test_recovery_survives_replay_and_evidence_from_incompatible_meter_scope() -> None:
    plant = create(make_system())
    first = signal((START, START + HOUR))
    recovery = replace(first, status="recovered", ends_at=START + 2 * HOUR)
    record(plant, recovery)
    before = OutageCandidate.objects.get(plant=plant)
    record(plant, first, evaluated_at=NOW + HOUR)
    before.refresh_from_db()
    assert before.status == "recovered"
    assert before.revision == 1

    old_meter = dict(first.evidence, meter_identity_revision_id=100, configuration_id=18)
    new_meter = dict(first.evidence, meter_identity_revision_id=101, configuration_id=18)
    onset = START + 2 * DAY
    past = signal((onset, onset + HOUR), severity=0.28)
    record(
        plant,
        replace(
            past,
            evidence=old_meter | {"comparison_intervals": past.evidence["comparison_intervals"]},
        ),
    )
    record(
        plant,
        replace(
            past,
            evidence=new_meter | {"comparison_intervals": past.evidence["comparison_intervals"]},
            severity=0.85,
        ),
    )
    original, independent = OutageCandidate.objects.filter(plant=plant, starts_at=onset).order_by(
        "pk"
    )
    assert original.evidence["meter_identity_revision_id"] == 100
    assert original.priority == "yellow"
    assert independent.evidence["meter_identity_revision_id"] == 101
    assert independent.priority == "red"
    record(
        plant,
        replace(
            past,
            evidence=new_meter | {"comparison_intervals": past.evidence["comparison_intervals"]},
            severity=0.79,
        ),
    )
    independent.refresh_from_db()
    assert independent.severity == 0.79
    assert OutageCandidate.objects.count() == 3
    assert pending_intervals_as_of(
        plant.pk, first=START, last=NOW, known_by=timezone.now(), configuration_id=18
    ) == ((onset, onset + HOUR),)
    assert (
        pending_intervals_as_of(
            plant.pk, first=START, last=NOW, known_by=timezone.now(), configuration_id=19
        )
        == ()
    )


def test_a_retired_candidate_is_never_matched_again_and_keeps_its_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.incidents.candidate_retirement import retire_scan_results

    system, plant = make_plant(monkeypatch)
    configuration_id = plant.current_configuration_id
    assert configuration_id is not None
    first_span = START, START + 4 * HOUR
    later_span = START + DAY, START + DAY + 2 * HOUR
    reproduced_span = START, START + HOUR
    detected_at, retired_at, reproduced_at = NOW, NOW + HOUR, NOW + 2 * HOUR
    scope = {"configuration_id": configuration_id, "meter_sources": ["manual"]}
    original = signal(first_span, later_span, status="recovered", recovered_at=later_span[1])
    monkeypatch.setattr(timezone, "now", lambda: detected_at)
    record(plant, replace(original, evidence=original.evidence | scope), evaluated_at=detected_at)
    retired = OutageCandidate.objects.get(plant=plant)
    kept = (retired.revision, retired.status, retired.evidence, retired.tracked_support)
    with transaction.atomic():
        retire_scan_results(
            plant.pk,
            configuration_id=configuration_id,
            meter_identity_id=None,
            retired_at=retired_at,
        )
    reproduced = signal(reproduced_span)
    monkeypatch.setattr(timezone, "now", lambda: reproduced_at)
    record(
        plant,
        replace(reproduced, evidence=reproduced.evidence | scope),
        evaluated_at=reproduced_at,
    )

    retired.refresh_from_db()
    assert retired.retired_at == retired_at
    assert (retired.revision, retired.status, retired.evidence, retired.tracked_support) == kept
    assert OutageCandidateEvidence.objects.filter(candidate=retired).count() == 1
    current = OutageCandidate.objects.get(plant=plant, retired_at__isnull=True)
    assert (current.starts_at, current.tracked_from, current.revision) == (START, START, 1)
    assert pending_intervals_as_of(plant.pk, known_by=detected_at, first=START, last=NOW) == (
        first_span,
        later_span,
    )
    assert pending_intervals_as_of(plant.pk, known_by=retired_at, first=START, last=NOW) == ()
    assert pending_intervals_as_of(plant.pk, known_by=reproduced_at, first=START, last=NOW) == (
        reproduced_span,
    )
    recorded = incident(system, plant, START, START + HOUR)
    refusal = client_for(system.member).post(
        f"{scoped_path(plant)}outage-candidates/{retired.pk}/link/",
        {"expected_revision": retired.revision, "incident_id": recorded.pk},
        content_type="application/json",
    )
    assert refusal.status_code == 404
    assert refusal.json()["code"] == "not_found"


def test_an_earlier_replay_can_extend_only_the_supported_prefix() -> None:
    system = make_system()
    plant = create(system)
    client = client_for(system.member)
    path = f"{scoped_path(plant)}outage-candidates/"
    assert client.get(path).json()["data_status"] == "unsupported_configuration"
    record(plant, signal((START + HOUR, START + 3 * HOUR), severity=0.82))
    prefix = signal((START, START + 2 * HOUR), severity=0.32)
    record(plant, prefix, evaluated_at=NOW - DAY, end=NOW - DAY)
    record(plant, prefix, evaluated_at=NOW - DAY, end=NOW - DAY)

    (candidate,) = client.get(path).json()["results"]
    assert candidate["revision"] == 2
    assert candidate["priority"] == "red"
    assert datetime.fromisoformat(candidate["starts_at"]) == START
    assert pending_intervals_as_of(plant.pk, first=START, last=NOW, known_by=timezone.now()) == (
        (START, START + 3 * HOUR),
    )
    assert pending_intervals_as_of(plant.pk, first=START, last=START, known_by=NOW) == ()


@pytest.mark.parametrize(
    ("begins", "ends", "reason"),
    [
        (START.replace(tzinfo=None), START + HOUR, "must carry a UTC offset"),
        (START - HOUR, START + HOUR, "must be within the observed signal interval"),
    ],
)
def test_invalid_packet_leaves_the_transaction_unpublished(
    begins: datetime, ends: datetime, reason: str
) -> None:
    plant = create(make_system())
    valid = signal((START, START + HOUR))
    invalid = replace(
        valid,
        evidence={"comparison_intervals": [[begins.isoformat(), ends.isoformat()]]},
    )
    with pytest.raises(ValueError, match=reason):
        record(plant, valid, invalid)
    assert not OutageCandidate.objects.filter(plant=plant).exists()


def test_duplicate_delivery_serializes_two_concurrent_writers() -> None:
    plant = create(make_system())
    ready = Barrier(2)
    observed = signal((START, START + HOUR))

    def deliver() -> None:
        try:
            ready.wait(timeout=3)
            record(plant, observed)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as workers:
        jobs = [workers.submit(deliver) for _ in range(2)]
        for job in jobs:
            job.result(timeout=12)
    assert OutageCandidate.objects.filter(plant=plant).count() == 1
    assert OutageCandidateEvidence.objects.filter(candidate__plant=plant).count() == 1
