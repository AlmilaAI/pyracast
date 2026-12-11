import logging
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from io import StringIO
from itertools import count
from typing import Any, cast
from uuid import uuid4

import pytest
from django.contrib.auth.models import User
from django.core.management import CommandError, call_command
from django.forms.models import model_to_dict
from django.test import Client
from django.utils import timezone

from pyracast.accounts.authorization import Member, Platform
from pyracast.accounts.models import Membership
from pyracast.background.deadlines import LEASE
from pyracast.change_requests.models import ChangeRequest
from pyracast.change_requests.operations import approve_request, submit_incident
from pyracast.change_requests.queries import request_detail
from pyracast.connections.models import SiteBinding
from pyracast.errors import ForbiddenError
from pyracast.incidents.candidates import (
    ConfirmCandidate,
    RejectCandidate,
    pending_intervals_as_of,
    review_candidate,
)
from pyracast.incidents.detection_state import (
    OutageDetectionScan,
    OutageReferenceDecision,
    OutageReferenceSource,
)
from pyracast.incidents.models import OutageCandidate, OutageCandidateEvidence, PlantIncident
from pyracast.incidents.operations import save_incident
from pyracast.metering.models import EpiasConnectionRevision
from pyracast.method_forecasts import outage_runtime
from pyracast.method_forecasts.outage_runtime import (
    RECHECK,
    _claim,
    _publish,
    deliver_outage_detection,
    evaluate_claim,
    request_outage_rescan,
)
from pyracast.method_forecasts.outage_sources import PowerEvidence
from pyracast.openmeteo.client import OpenMeteoError
from pyracast.openmeteo.satellite import SatelliteRequest, SatelliteSeries
from pyracast.plants.models import PlantConfiguration, PlantEvent
from pyracast.plants.outage_signals import initial_checkpoint
from pyracast.update_clock import update_windows
from tests.support.concurrency import (
    FirstRead,
    behind_open_transaction,
    delivered_again_while_first_reads,
)
from tests.support.historical_production_identity import record_identity
from tests.support.metering import PROVIDER_PLANT, FixtureClient, connect, disconnect
from tests.support.outage_scan import (
    J1_STOP_AT_END,
    J1_WEAK_THEN_STOP,
    STOP_AT_END,
    STOP_AT_START,
    STOP_THEN_RECOVERY,
    Hours,
    candidates_page,
    configuration_of,
    decision_evidence,
    earlier_configuration,
    edit_outage,
    finish_outage,
    fresh_scan,
    history_limit,
    listed,
    listed_ids,
    new_scan,
    outcome,
    readings,
    reference_series,
    restart,
    scan_again,
    scan_days,
    scan_through,
    serve_ghi,
    site_midnight,
    stale_card_of,
    stations_record,
    viewer_client,
    write_outage,
)
from tests.support.plant_capacity import (
    FIRST,
    MORNING,
    SECOND,
    TODAY,
    CapacitySite,
    make_capacity_site,
    period,
)
from tests.support.plant_capacity import (
    capacity_site as capacity_site,
)

pytestmark = pytest.mark.django_db(transaction=True)

HOUR = timedelta(hours=1)
DAY = timedelta(days=1)
KINDS = ["capacity", "rescan", "reference"]
K1_DAY = date(2025, 11, 26)
DAY_ONE_CHANGE = FIRST | {"dc_capacity_mw": 122}


def at(day: date, hour: int) -> datetime:
    return datetime.combine(day, time(hour), UTC)


def clock(monkeypatch: pytest.MonkeyPatch, moment: datetime) -> None:
    monkeypatch.setattr(timezone, "now", lambda: moment)


def k1_site(monkeypatch: pytest.MonkeyPatch) -> tuple[CapacitySite, dict[date, Hours]]:
    site = make_capacity_site(monkeypatch, [FIRST, period(K1_DAY, 93.01, 121.08), SECOND])
    days = {
        K1_DAY: [(60.0, 60.0), (60.0, 15.0), (60.0, 0.0), (60.0, 0.0)],
        K1_DAY + DAY: [(60.0, 35.0)],
    }
    scan_days(monkeypatch, days)
    return site, days


def restart_k1(kind: str, site: CapacitySite, days: dict[date, Hours]) -> None:
    if kind == "rescan":
        days[K1_DAY][1] = (60.0, 20.0)
    restart(kind, site, row=period(K1_DAY, 35, 121.08))


def spans(site: CapacitySite) -> list[tuple[datetime, datetime | None, float]]:
    return [
        (
            datetime.fromisoformat(row["starts_at"]),
            row["ends_at"] and datetime.fromisoformat(row["ends_at"]),
            row["expected_mwh"],
        )
        for row in listed(site)
    ]


def caught_up(scan: OutageDetectionScan) -> None:
    OutageDetectionScan.objects.filter(pk=scan.pk).update(data_status="available")


def candidate_path(site: CapacitySite, candidate: OutageCandidate, action: str) -> str:
    return f"{site.plant_url}outage-candidates/{candidate.pk}/{action}/"


def verified_outage(candidate: OutageCandidate, revision: int) -> dict[str, Any]:
    return {
        "expected_revision": revision,
        "kind": "inverter",
        "title": "Verified loss",
        "notes": "",
        "starts_at": (candidate.starts_at + HOUR / 2).isoformat(),
        "ends_at": (candidate.starts_at + HOUR).isoformat(),
        "effect": "plant_stopped",
    }


K1_EXPECTED = {
    "capacity": [(at(K1_DAY, 11), at(K1_DAY + DAY, 9), 70.0)],
    "rescan": [(at(K1_DAY, 11), at(K1_DAY + DAY, 9), 90.0)],
}


@pytest.mark.parametrize("kind", KINDS)
def test_a_restart_after_a_recovered_stop_lists_what_a_fresh_scan_lists(
    monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    site, days = k1_site(monkeypatch)
    scan = new_scan(site)
    scan_through(scan, K1_DAY)
    scan_through(scan, K1_DAY + DAY)
    restart_k1(kind, site, days)
    scan_through(scan, K1_DAY)
    scan_through(scan, K1_DAY + DAY)
    if kind in K1_EXPECTED:
        assert spans(site) == K1_EXPECTED[kind]
    else:
        assert len(listed(site)) == 1
    restarted = outcome(site)
    assert restarted == fresh_scan(site, K1_DAY, K1_DAY + DAY)


@pytest.mark.parametrize("kind", KINDS)
def test_a_restart_with_a_stop_still_open_lists_what_a_fresh_scan_lists(
    monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    site, days = k1_site(monkeypatch)
    scan = new_scan(site)
    scan_through(scan, K1_DAY)
    restart_k1(kind, site, days)
    scan_through(scan, K1_DAY)
    scan_through(scan, K1_DAY + DAY)
    restarted = outcome(site)
    assert restarted == fresh_scan(site, K1_DAY, K1_DAY + DAY)


def j1_site(monkeypatch: pytest.MonkeyPatch, day: date) -> tuple[CapacitySite, dict[date, Hours]]:
    site = make_capacity_site(monkeypatch, [FIRST, period(day + DAY, 93.01, 121.08), SECOND])
    days = {day: list(J1_STOP_AT_END), day + DAY: list(J1_WEAK_THEN_STOP)}
    scan_days(monkeypatch, days)
    return site, days


@pytest.mark.parametrize("kind", ["rescan", "reference"])
def test_a_restart_splits_a_joined_stop_like_a_fresh_scan(
    monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    day = K1_DAY
    site, days = j1_site(monkeypatch, day)
    scan = new_scan(site)
    scan_through(scan, day)
    scan_through(scan, day + DAY)
    if kind == "rescan":
        days[day + DAY][0] = (60.0, 20.0)
    restart(kind, site)
    scan_through(scan, day)
    scan_through(scan, day + DAY)
    restarted = outcome(site)
    assert len(restarted.candidates) == (2 if kind == "rescan" else 1)
    assert restarted == fresh_scan(site, day, day + DAY)


def test_a_rescan_keeps_a_stop_continued_across_two_batches(
    capacity_site: CapacitySite, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = capacity_site
    day = date(2025, 12, 1)
    scan_days(monkeypatch, {day - DAY: STOP_AT_END, day: STOP_AT_START})
    scan = new_scan(site)
    scan_through(scan, day - DAY)
    scan_through(scan, day)
    restart("rescan", site)
    scan_through(scan, day - DAY)
    scan_through(scan, day)
    restarted = outcome(site)
    assert spans(site) == [(at(day - DAY, 11), at(day, 11), 180.0)]
    assert restarted == fresh_scan(site, day - DAY, day)


def decide(site: CapacitySite, candidate: OutageCandidate, decision: str) -> OutageCandidate:
    system = site.system
    return review_candidate(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        site.plant.pk,
        candidate_id=candidate.pk,
        expected_revision=candidate.revision,
        decision=(
            RejectCandidate("Known meter test")
            if decision == "reject"
            else ConfirmCandidate(
                {
                    "kind": "inverter",
                    "title": "Verified loss",
                    "notes": "",
                    "starts_at": candidate.starts_at,
                    "ends_at": candidate.starts_at + HOUR,
                    "effect": "plant_stopped",
                    "stations_out": [],
                    "available_dc_mw": None,
                }
            )
        ),
    )


def recorded_outage(site: CapacitySite, day: date) -> tuple[PlantIncident, ChangeRequest]:
    system = site.system
    scope = (system.tenant.pk, system.region.pk, site.plant.pk)
    outage = save_incident(
        Member(system.member),
        *scope,
        kind="panels",
        title="Unavailable panels",
        notes="",
        starts_at=at(day, 7),
        ends_at=at(day, 10),
        effect="plant_stopped",
        stations_out=[],
        available_dc_mw=None,
    )
    viewer = User.objects.create(username="viewer")
    Membership.objects.create(tenant=system.tenant, user=viewer)
    request = submit_incident(
        Member(viewer),
        *scope,
        action="cancel",
        idempotency_key=uuid4(),
        reason="Recorded twice",
        incident_id=outage.pk,
        expected_revision=outage.revision,
    )
    return outage, request


def pending_starts(site: CapacitySite) -> list[datetime]:
    return [
        datetime.fromisoformat(row["starts_at"])
        for row in listed(site)
        if row["review_status"] == "pending"
    ]


def evidence_of(candidate: OutageCandidate) -> list[dict[str, Any]]:
    rows = OutageCandidateEvidence.objects.filter(candidate=candidate).order_by("revision")
    return [dict(row) for row in rows.values()]


REVIEW_FIELDS = (
    "review_status",
    "decision_reason",
    "reviewed_by",
    "reviewed_at",
    "revision",
    "incident",
    "starts_at",
    "ends_at",
    "observed_through",
    "actual_mwh",
    "expected_mwh",
    "severity",
    "status",
    "evidence",
)


@pytest.mark.parametrize("decision", ["reject", "confirm"])
def test_a_restart_keeps_a_decision_and_lists_the_stop_it_no_longer_tracks(
    monkeypatch: pytest.MonkeyPatch, decision: str
) -> None:
    day = K1_DAY
    second = period(day + DAY, 93.01, 121.08)
    site = make_capacity_site(monkeypatch, [FIRST, second, SECOND])
    scan_days(monkeypatch, {day: J1_STOP_AT_END, day + DAY: J1_WEAK_THEN_STOP})
    detected, decided = MORNING - 4 * HOUR, MORNING - 3 * HOUR
    clock(monkeypatch, detected)
    scan = new_scan(site)
    scan_through(scan, day)
    outage, request = recorded_outage(site, day)
    outage_before = model_to_dict(outage)
    caught_up(scan)
    stop = OutageCandidate.objects.get(plant=site.plant)
    clock(monkeypatch, decided)
    stop = decide(site, stop, decision)
    reviewed = model_to_dict(stop, fields=REVIEW_FIELDS)
    reviewed_evidence = evidence_of(stop)
    incidents = list(PlantIncident.objects.filter(plant=site.plant).order_by("pk").values())
    scan_through(scan, day + DAY)
    assert pending_starts(site) == [at(day + DAY, 9)]

    clock(monkeypatch, MORNING - 2 * HOUR)
    restart("rescan", site)
    scan_through(scan, day - DAY)
    scan_through(scan, day + DAY)
    stop.refresh_from_db()
    assert stop.tracked_through > at(day + DAY, 9)
    assert pending_starts(site) == []

    clock(monkeypatch, MORNING - HOUR)
    restart("capacity", site, row=second | {"export_limit_mw": 35})
    scan_through(scan, day)
    scan_through(scan, day + DAY)
    restarted = outcome(site)
    stop.refresh_from_db()
    assert model_to_dict(stop, fields=REVIEW_FIELDS) == reviewed
    assert evidence_of(stop) == reviewed_evidence
    assert list(PlantIncident.objects.filter(plant=site.plant).order_by("pk").values()) == incidents
    assert model_to_dict(PlantIncident.objects.get(pk=outage.pk)) == outage_before
    request.refresh_from_db()
    assert request.status == "pending"
    assert (stop.tracked_from, stop.tracked_through) == (stop.starts_at, stop.observed_through)
    assert stop.tracked_support == reviewed_evidence[-1]["support"]
    assert pending_starts(site) == [at(day + DAY, 10)]
    assert pending_intervals_as_of(
        site.plant.pk, known_by=detected, first=at(day, 0), last=at(day + DAY, 0)
    ) == ((at(day, 11), at(day, 13)),)
    assert restarted == fresh_scan(site, day, day + DAY)


def stop_site(site: CapacitySite, monkeypatch: pytest.MonkeyPatch) -> tuple[date, OutageCandidate]:
    day = date(2025, 12, 1)
    scan_days(monkeypatch, {day: STOP_THEN_RECOVERY})
    scan_through(new_scan(site), day)
    return day, OutageCandidate.objects.get(plant=site.plant)


def ids(client: Client, site: CapacitySite) -> list[int]:
    response = client.get(f"{site.plant_url}outage-candidates/")
    assert response.status_code == 200, response.content
    return [row["id"] for row in response.json()["results"]]


def test_a_retired_candidate_is_gone_for_people_and_kept_for_history(
    capacity_site: CapacitySite, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = capacity_site
    detected, restarted, replayed = MORNING - 2 * HOUR, MORNING - HOUR, MORNING
    clock(monkeypatch, detected)
    day, retired = stop_site(site, monkeypatch)
    outage = save_incident(
        Member(site.system.member),
        site.system.tenant.pk,
        site.system.region.pk,
        site.plant.pk,
        kind="inverter",
        title="Inverter fault",
        notes="",
        starts_at=at(day, 9),
        ends_at=at(day, 11),
        effect="plant_stopped",
        stations_out=[],
        available_dc_mw=None,
    )
    clock(monkeypatch, restarted)
    restart("capacity", site, entry=1, row=DAY_ONE_CHANGE)
    retired.refresh_from_db()
    kept = model_to_dict(retired)
    viewer = User.objects.create(username="viewer")
    Membership.objects.create(tenant=site.system.tenant, user=viewer)
    member = Client()
    member.force_login(viewer)
    assert retired.pk not in ids(site.client, site)
    assert retired.pk not in ids(member, site)
    for action, body in (
        ("confirm", verified_outage(retired, retired.revision)),
        ("link", {"expected_revision": retired.revision, "incident_id": outage.pk}),
        ("reject", {"expected_revision": retired.revision, "reason": "Known"}),
    ):
        response = site.client.post(
            candidate_path(site, retired, action), body, content_type="application/json"
        )
        assert response.status_code == 404, response.content
        assert response.json()["code"] == "not_found"
    assert list(PlantIncident.objects.filter(plant=site.plant)) == [outage]
    retired.refresh_from_db()
    assert model_to_dict(retired) == kept

    def known_by(moment: datetime) -> tuple[tuple[datetime, datetime], ...]:
        return pending_intervals_as_of(
            site.plant.pk, known_by=moment, first=at(day, 0), last=at(day + DAY, 0)
        )

    stop = ((at(day, 9), at(day, 11)),)
    assert known_by(detected) == stop
    assert known_by(restarted) == ()
    clock(monkeypatch, replayed)
    scan_through(OutageDetectionScan.objects.get(plant=site.plant), day)
    assert known_by(replayed) == stop


def test_a_decision_committed_before_a_restart_keeps_it(
    capacity_site: CapacitySite, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = capacity_site
    _, candidate = stop_site(site, monkeypatch)
    caught_up(OutageDetectionScan.objects.get(plant=site.plant))
    behind_open_transaction(
        lambda: decide(site, candidate, "reject"), lambda: restart("rescan", site)
    )
    candidate.refresh_from_db()
    assert (candidate.review_status, candidate.retired_at) == ("rejected", None)


def test_a_decision_waiting_behind_a_restart_finds_nothing_to_decide(
    capacity_site: CapacitySite, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = capacity_site
    _, candidate = stop_site(site, monkeypatch)
    caught_up(OutageDetectionScan.objects.get(plant=site.plant))
    _, response = behind_open_transaction(
        lambda: restart("rescan", site),
        lambda: site.client.post(
            candidate_path(site, candidate, "confirm"),
            verified_outage(candidate, candidate.revision),
            content_type="application/json",
        ),
    )
    assert response.status_code == 404, response.content
    assert not PlantIncident.objects.filter(plant=site.plant).exists()
    candidate.refresh_from_db()
    assert (candidate.review_status, candidate.retired_at) == ("pending", MORNING)


@pytest.mark.parametrize("kind", KINDS)
def test_a_restart_starts_the_scan_like_a_fresh_one(capacity_site: CapacitySite, kind: str) -> None:
    site = capacity_site
    scan = new_scan(site)
    detector = initial_checkpoint() | {
        **reference_series(configuration_of(site), OutageReferenceSource.SOLCAST),
        "baseline": {
            "factor": 0.9,
            "windows": [{"day": "2025-11-01", "ends": at(date(2025, 11, 1), 15).isoformat()}],
        },
        "active": {"start": at(date(2026, 3, 6), 9).isoformat(), "windows": []},
    }
    claim = _claim(scan.pk, MORNING)
    assert claim is not None
    result = evaluate_claim(claim, MORNING)
    OutageDetectionScan.objects.filter(pk=scan.pk).update(
        processed_through=TODAY - DAY,
        last_usable_at=MORNING - DAY,
        evaluated_at=MORNING - DAY,
        data_status="available",
        checkpoint={"detector": detector, "meter_identity": None, "generation": "before"},
    )
    restart(kind, site, entry=1, row=DAY_ONE_CHANGE)
    scan.refresh_from_db()
    source = OutageReferenceDecision.objects.filter(configuration=scan.configuration).latest("pk")
    assert scan.processed_through == history_limit(site) - DAY
    assert scan.checkpoint == {
        "detector": initial_checkpoint() | reference_series(scan.configuration, source.source),
        "meter_identity": None,
        "generation": scan.checkpoint["generation"],
        "requested_by_id": site.system.admin.pk if kind == "rescan" else None,
    }
    assert scan.checkpoint["generation"] not in (None, "before")
    assert (scan.evaluated_at, scan.last_usable_at, scan.claimed_until) == (None, None, None)
    assert scan.data_status == "pending"
    restarted = model_to_dict(scan)
    _publish(claim, result, MORNING)
    scan.refresh_from_db()
    assert model_to_dict(scan) == restarted


def test_a_reference_restart_before_the_first_day_has_no_cursor(
    capacity_site: CapacitySite,
) -> None:
    site = capacity_site
    scan = new_scan(site)
    SiteBinding.objects.filter(pk=site.system.binding.pk).update(installation_date=TODAY + DAY)
    restart("reference", site)
    scan.refresh_from_db()
    assert scan.processed_through is None
    assert scan.checkpoint["detector"]["reference_source"] == OutageReferenceSource.SATELLITE


def test_a_rescan_retires_what_a_publication_committed_while_it_waited(
    capacity_site: CapacitySite, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = capacity_site
    day = history_limit(site) + DAY
    scan_days(monkeypatch, {day: STOP_THEN_RECOVERY})
    ticks = count()
    monkeypatch.setattr(timezone, "now", lambda: MORNING + next(ticks) * timedelta(seconds=1))
    scan = new_scan(site)
    claim = _claim(scan.pk, MORNING)
    assert claim is not None
    assert claim.start_day <= day <= claim.end_day
    result = evaluate_claim(claim, MORNING)
    requested = timezone.now()
    behind_open_transaction(
        lambda: _publish(claim, result, MORNING), lambda: restart("rescan", site, now=requested)
    )
    published = OutageCandidate.objects.get(plant=site.plant)
    recorded = max(row["recorded_at"] for row in evidence_of(published))
    assert published.retired_at is not None
    assert published.retired_at > recorded > requested


def rescan_command(username: str, plant_id: int, reason: str) -> str:
    output = StringIO()
    call_command(
        "rescan_outages", username=username, plant_id=plant_id, reason=reason, stdout=output
    )
    return output.getvalue().strip()


def test_the_rescan_command_records_who_rechecked_which_days_and_why(
    capacity_site: CapacitySite,
) -> None:
    site = capacity_site
    plant_id = site.plant.pk
    admin = site.system.admin.username
    new_scan(site)
    with pytest.raises(CommandError, match="platform administrator"):
        rescan_command(site.system.member.username, plant_id, "Corrected meter readings")
    with pytest.raises(CommandError, match="No active approved plant"):
        rescan_command(admin, plant_id + 170000, "Corrected meter readings")
    with pytest.raises(CommandError, match="reason"):
        rescan_command(admin, plant_id, "  ")
    limit = history_limit(site)
    assert rescan_command(admin, plant_id, "Corrected meter readings") == (
        f"Queued outage history for plant {plant_id} from {limit}."
    )
    events = PlantEvent.objects.filter(plant=site.plant, action="outage_history_rechecked")
    [event] = events
    assert (event.actor, event.details) == (
        site.system.admin,
        {"first_day": limit.isoformat(), "reason": "Corrected meter readings"},
    )
    SiteBinding.objects.filter(pk=site.system.binding.pk).update(installation_date=TODAY)
    with pytest.raises(CommandError, match=r"^No completed day to check for this plant\.$"):
        rescan_command(admin, plant_id, "Corrected meter readings")
    assert events.count() == 1


def test_a_rescan_by_an_operator_whose_rights_were_withdrawn_changes_nothing(
    capacity_site: CapacitySite, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = capacity_site
    _, candidate = stop_site(site, monkeypatch)
    scan = OutageDetectionScan.objects.get(plant=site.plant)
    operator = User.objects.get(pk=site.system.admin.pk)
    User.objects.filter(pk=operator.pk).update(is_staff=False, is_superuser=False)
    with pytest.raises(ForbiddenError):
        request_outage_rescan(
            Platform(operator), site.plant.pk, reason="Corrected meter readings", now=MORNING
        )
    candidate.refresh_from_db()
    assert candidate.retired_at is None
    assert OutageDetectionScan.objects.get(pk=scan.pk).checkpoint == scan.checkpoint
    assert not PlantEvent.objects.filter(plant=site.plant, action="outage_history_rechecked")


@pytest.mark.parametrize("scanned_through", [-1, 0])
def test_a_rescan_retires_stops_at_its_history_limit(
    capacity_site: CapacitySite, monkeypatch: pytest.MonkeyPatch, scanned_through: int
) -> None:
    site = capacity_site
    later = MORNING + 10 * DAY
    limit = history_limit(site, now=later)
    assert limit > history_limit(site)
    scan_days(monkeypatch, {limit - DAY: STOP_AT_END, limit: STOP_AT_START})
    scan = new_scan(site)
    scan_through(scan, limit + scanned_through * DAY)
    restart("rescan", site, now=later)
    scan_through(scan, limit, now=later)
    restarted = outcome(site)
    assert spans(site) == [(at(limit, 9), at(limit, 11), 90.0)]
    assert restarted == fresh_scan(site, limit, now=later)


@pytest.mark.parametrize(
    "change", ["connect", "replace", "disconnect", "reconnect", "start_date", "same_meter"]
)
def test_outage_publication_requires_the_meter_and_configuration_used_by_the_scan(
    capacity_site: CapacitySite,
    monkeypatch: pytest.MonkeyPatch,
    change: str,
) -> None:
    site = capacity_site
    if change != "connect":
        connect(site.plant, site.system.admin)
    if change == "reconnect":
        assert disconnect(site.plant, site.system.admin)
    scan = new_scan(site)
    claim = _claim(scan.pk, MORNING)
    assert claim is not None
    scan_days(monkeypatch, {claim.start_day + DAY: STOP_THEN_RECOVERY})
    result = evaluate_claim(claim, MORNING)
    assert len(result.signals) == 1

    if change == "disconnect":
        assert disconnect(site.plant, site.system.admin)
    elif change == "start_date":
        configuration = configuration_of(site)
        response = site.client.put(
            site.plant_url,
            {
                "name": site.plant.name,
                "mounting_type": configuration.mounting_type,
                "production_start": (configuration.production_start - DAY).isoformat(),
                "expected_revision": site.plant.parameters_revision,
            },
            content_type="application/json",
        )
        assert response.status_code == 200, response.content
        site.plant.refresh_from_db()
        assert site.plant.current_configuration_id != configuration.pk
    elif change == "replace":
        replacement = replace(PROVIDER_PLANT, id=PROVIDER_PLANT.id + 1)
        provider = FixtureClient()
        monkeypatch.setattr(provider, "list_plants", lambda: (replacement,))
        connect(site.plant, site.system.admin, provider, identity=replacement)
    else:
        connect(site.plant, site.system.admin)

    _publish(claim, result, MORNING)
    _publish(claim, result, MORNING)
    scan.refresh_from_db()
    pending = OutageCandidate.objects.filter(
        plant=site.plant, review_status="pending", retired_at__isnull=True
    )
    if change == "same_meter":
        assert pending.count() == 1
        assert scan.processed_through == result.processed_through
    elif change == "disconnect":
        assert not pending.exists()
        assert _claim(scan.pk, MORNING) is None
        scan.refresh_from_db()
        assert scan.checkpoint["meter_identity"] == claim.measured_identity
    else:
        assert not pending.exists()
        next_claim = _claim(scan.pk, MORNING)
        assert next_claim is not None
        assert (next_claim.configuration.pk, next_claim.measured_identity) != (
            claim.configuration.pk,
            claim.measured_identity,
        )
        assert next_claim.previous is None
        assert next_claim.reference_source is None


def test_a_rescan_leaves_an_earlier_meters_candidates_alone(
    capacity_site: CapacitySite, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = capacity_site
    connection = connect(site.plant, site.system.admin)
    clock(monkeypatch, MORNING)
    replaced, earlier, later = date(2025, 12, 4), date(2025, 12, 8), date(2025, 12, 9)
    days = {earlier: STOP_THEN_RECOVERY}
    scan_days(monkeypatch, days)
    scan = new_scan(site)
    scan_through(scan, earlier)
    earlier_meter = OutageCandidate.objects.get(plant=site.plant)
    kept = model_to_dict(earlier_meter)
    connection.revision += 1
    connection.provider_plant_id += 1
    connection.eic = "40X000000000002P"
    record_identity(monkeypatch, connection, at(replaced, 12))
    clock(monkeypatch, MORNING)
    OutageReferenceDecision.objects.create(
        configuration=configuration_of(site),
        meter_identity=EpiasConnectionRevision.objects.get(
            connection=connection, revision=connection.revision
        ),
        source=OutageReferenceSource.SOLCAST,
        evidence=decision_evidence(configuration_of(site)),
    )
    del days[earlier]
    days[later] = STOP_THEN_RECOVERY
    scan_through(scan, later)
    restart("rescan", site)
    scan_through(scan, later)
    earlier_meter.refresh_from_db()
    assert model_to_dict(earlier_meter) == kept
    assert earlier_meter.retired_at is None
    restarted = outcome(site)
    assert [datetime.fromisoformat(row["starts_at"]) for row in restarted.candidates] == [
        at(later, 9),
        at(earlier, 9),
    ]
    fresh = fresh_scan(site, later)
    assert (restarted.candidates[:1], restarted.processed_through, restarted.detector) == (
        fresh.candidates,
        fresh.processed_through,
        fresh.detector,
    )


def satellite_reads(
    monkeypatch: pytest.MonkeyPatch, settings: Any, day: date
) -> list[OpenMeteoError]:
    settings.PYRACAST_OPENMETEO_API_KEY = "fake-paid-key"
    failures: list[OpenMeteoError] = []

    def fetch(request: SatelliteRequest, *_: object, **__: object) -> SatelliteSeries:
        if failures:
            raise failures.pop(0)
        return SatelliteSeries({}, 39.0, 35.0, MORNING)

    monkeypatch.setattr(outage_runtime, "fetch_satellite", fetch)
    monkeypatch.setattr(
        outage_runtime, "measured_hours", lambda rows: {at(day, 9): PowerEvidence(1.0)}
    )
    return failures


def satellite_site(
    monkeypatch: pytest.MonkeyPatch, *, label: str = ""
) -> tuple[CapacitySite, date]:
    day = date(2026, 11, 26)
    site = make_capacity_site(monkeypatch, [period(day - 6 * DAY, 93.01, 121.08)], label=label)
    scan_days(monkeypatch, {day: STOP_THEN_RECOVERY})
    return site, day


def publish_once(scan: OutageDetectionScan) -> None:
    OutageDetectionScan.objects.filter(pk=scan.pk).update(next_scan_at=MORNING)
    claim = _claim(scan.pk, MORNING)
    assert claim is not None
    _publish(claim, evaluate_claim(claim, MORNING), MORNING)
    scan.refresh_from_db()


def test_a_failed_reference_read_is_retried_not_passed_over(
    monkeypatch: pytest.MonkeyPatch, settings: Any
) -> None:
    site, day = satellite_site(monkeypatch)
    failures = satellite_reads(monkeypatch, settings, day)
    scan = new_scan(site)
    restart("reference", site)
    scan.refresh_from_db()
    before = (scan.processed_through, scan.last_usable_at, scan.checkpoint)
    failures.append(OpenMeteoError("timeout", retryable=True))
    publish_once(scan)
    assert (scan.processed_through, scan.last_usable_at, scan.checkpoint) == before
    assert (scan.next_scan_at, scan.data_status) == (MORNING + RECHECK, "pending")
    assert listed(site) == []
    scan_through(scan, day)
    restarted = outcome(site)
    assert len(restarted.candidates) == 1
    assert restarted == fresh_scan(site, day)


def test_a_refused_reference_read_passes_the_batch(
    monkeypatch: pytest.MonkeyPatch, settings: Any
) -> None:
    site, day = satellite_site(monkeypatch)
    failures = satellite_reads(monkeypatch, settings, day)
    scan = new_scan(site)
    restart("reference", site)
    failures.append(OpenMeteoError("forbidden", retryable=False))
    publish_once(scan)
    assert scan.processed_through is not None
    assert scan.processed_through >= day


CLAIM_AT = datetime(2026, 12, 10, 12, tzinfo=UTC)


def satellite_scan(
    monkeypatch: pytest.MonkeyPatch, settings: Any, *, label: str = ""
) -> tuple[CapacitySite, OutageDetectionScan]:
    site, day = satellite_site(monkeypatch, label=label)
    satellite_reads(monkeypatch, settings, day)
    scan = new_scan(site)
    restart("reference", site)
    scan.refresh_from_db()
    return site, scan


def read_satellite(on_read: Callable[[], None]) -> Callable[..., SatelliteSeries]:
    def fetch(request: SatelliteRequest, *_: object, **__: object) -> SatelliteSeries:
        on_read()
        return SatelliteSeries({}, 39.0, 35.0, MORNING)

    return fetch


def own_candidate(site: CapacitySite, row: OutageCandidate) -> dict[str, Any]:
    # The evidence names the plant's own configuration, whose id differs between two sites.
    fields = model_to_dict(row, exclude=("id", "plant"))
    named = fields["evidence"].pop("configuration_id")
    assert named == configuration_of(site).pk
    return fields


def published(site: CapacitySite) -> tuple[Any, ...]:
    scan = OutageDetectionScan.objects.get(plant=site.plant)
    candidates = OutageCandidate.objects.filter(plant=site.plant)
    return (
        [own_candidate(site, row) for row in candidates.order_by("starts_at")],
        [
            model_to_dict(row, exclude=("id", "candidate"))
            for row in OutageCandidateEvidence.objects.filter(candidate__in=candidates).order_by(
                "candidate__starts_at", "revision"
            )
        ],
        scan.processed_through,
        scan.evaluated_at,
        scan.claimed_until,
    )


def test_a_second_delivery_of_a_scan_in_flight_reads_and_changes_nothing(
    monkeypatch: pytest.MonkeyPatch, settings: Any, pyracast_logs: pytest.LogCaptureFixture
) -> None:
    expected_site, expected_scan = satellite_scan(monkeypatch, settings, label="expected")
    site, scan = satellite_scan(monkeypatch, settings)
    clock(monkeypatch, CLAIM_AT)
    assert update_windows(CLAIM_AT, LEASE) == ()
    expected_reads: list[None] = []
    monkeypatch.setattr(
        outage_runtime, "fetch_satellite", read_satellite(lambda: expected_reads.append(None))
    )
    deliver_outage_detection(expected_scan.pk)
    expected = published(expected_site)
    assert len(expected_reads) == 1
    assert len(expected[0]) == len(expected[1]) == 1
    assert expected[3:] == (CLAIM_AT, None)
    before = published(site)
    first_read = FirstRead()
    monkeypatch.setattr(outage_runtime, "fetch_satellite", read_satellite(first_read.wait_if_first))

    reads, *held, _scan = delivered_again_while_first_reads(
        first_read,
        lambda: deliver_outage_detection(scan.pk),
        lambda: (
            first_read.count,
            *published(site),
            OutageDetectionScan.objects.values().get(pk=scan.pk),
        ),
    )

    assert reads == 1
    assert held[:-1] == list(before[:-1])
    assert before[-1] is None
    assert held[-1] == CLAIM_AT + LEASE
    assert first_read.count == 1
    assert published(site) == expected
    assert not [record for record in pyracast_logs.records if record.levelno >= logging.ERROR]


def test_two_simultaneous_claims_of_a_scan_admit_one(
    monkeypatch: pytest.MonkeyPatch, settings: Any
) -> None:
    _, scan = satellite_scan(monkeypatch, settings)
    clock(monkeypatch, CLAIM_AT)

    winner, loser = behind_open_transaction(
        lambda: _claim(scan.pk, CLAIM_AT),
        lambda: _claim(scan.pk, CLAIM_AT),
        expect_waiter="blocks",
    )

    assert winner is not None
    assert loser is None
    scan.refresh_from_db()
    assert scan.claimed_until == winner.lease_end == CLAIM_AT + LEASE


def test_the_scan_stays_pending_and_takes_no_decision_until_it_reaches_yesterday(
    capacity_site: CapacitySite, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = capacity_site
    day, _ = stop_site(site, monkeypatch)
    scan = OutageDetectionScan.objects.get(plant=site.plant)
    caught_up(scan)
    restart("capacity", site, entry=1, row=DAY_ONE_CHANGE)
    scan_through(scan, day)
    scan.refresh_from_db()
    assert scan.data_status == "pending"
    response = site.client.get(f"{site.plant_url}outage-candidates/")
    [row] = [row for row in response.json()["results"] if row["review_status"] == "pending"]
    reproduced = OutageCandidate.objects.get(pk=row["id"])
    refused = site.client.post(
        candidate_path(site, reproduced, "confirm"),
        verified_outage(reproduced, reproduced.revision),
        content_type="application/json",
    )
    assert refused.status_code == 409, refused.content
    assert refused.json()["current"] == row
    assert not PlantIncident.objects.filter(plant=site.plant).exists()
    scan_through(scan, TODAY - DAY)
    scan.refresh_from_db()
    assert scan.data_status == "insufficient_support"


DEBT_DAY = date(2026, 11, 26)
CARD_FIELDS = ("expected_mwh", "actual_mwh", "severity")


def approved_proposal(site: CapacitySite, first: date) -> None:
    proposer = User.objects.create(username="proposer")
    Membership.objects.create(tenant=site.system.tenant, user=proposer)
    scope = (site.system.tenant.pk, site.system.region.pk, site.plant.pk)
    request = submit_incident(
        Member(proposer),
        *scope,
        action="create",
        idempotency_key=uuid4(),
        reason="Two stations tripped",
        values={
            "kind": "inverter",
            "title": "Stations out",
            "notes": "",
            "starts_at": site_midnight(site, first),
            "ends_at": None,
            "effect": "stations_out",
            "stations_out": [3, 7],
            "available_dc_mw": None,
        },
    )
    detail = request_detail(Member(site.system.member), site.system.tenant.pk, request.pk)
    approve_request(
        Member(site.system.member),
        site.system.tenant.pk,
        request.pk,
        review_fingerprint=detail["review_fingerprint"],
    )


PARTIAL_WRITES = ["create", "backdate", "edit", "end", "cancel", "proposal", "confirm"]


def before_scan(site: CapacitySite, write: str) -> PlantIncident | None:
    if write in ("edit", "end", "cancel"):
        return stations_record(site, DEBT_DAY, [3] if write == "edit" else [3, 7])
    return None


def before_write(site: CapacitySite, write: str) -> PlantIncident | None:
    if write == "backdate":
        return stations_record(site, DEBT_DAY + 2 * DAY, [3, 7])
    return None


def partial_write(
    site: CapacitySite, write: str, record: PlantIncident | None, reviewed: OutageCandidate
) -> date:
    """Writes the record and answers the first day whose detection inputs it changes."""
    if write == "create":
        stations_record(site, DEBT_DAY, [3, 7])
    elif write == "backdate":
        assert record is not None
        edit_outage(site, record, starts_at=site_midnight(site, DEBT_DAY))
    elif write == "edit":
        assert record is not None
        edit_outage(site, record, stations_out=[3, 7])
    elif write == "end":
        assert record is not None
        finish_outage(site, record, ends_at=site_midnight(site, DEBT_DAY + DAY))
        return DEBT_DAY + DAY
    elif write == "cancel":
        assert record is not None
        finish_outage(site, record, cancel=True)
    elif write == "proposal":
        approved_proposal(site, DEBT_DAY)
    else:
        response = site.client.post(
            candidate_path(site, reviewed, "confirm"),
            {
                "expected_revision": reviewed.revision,
                "kind": "inverter",
                "title": "Stations out",
                "notes": "",
                "starts_at": site_midnight(site, DEBT_DAY + DAY).isoformat(),
                "ends_at": site_midnight(site, DEBT_DAY + 2 * DAY).isoformat(),
                "effect": "stations_out",
                "stations_out": [3, 7],
            },
            content_type="application/json",
        )
        assert response.status_code == 200, response.content
        return DEBT_DAY + DAY
    return DEBT_DAY


CARD = (
    "kind",
    "status",
    "starts_at",
    "ends_at",
    "observed_through",
    "actual_mwh",
    "expected_mwh",
    "severity",
    "evidence",
)


def pending_cards(site: CapacitySite) -> list[dict[str, Any]]:
    """The current configuration's pending cards, without their ids."""
    return [
        model_to_dict(row, fields=CARD)
        for row in OutageCandidate.objects.filter(
            plant=site.plant,
            review_status="pending",
            retired_at__isnull=True,
            evidence__configuration_id=configuration_of(site).pk,
        ).order_by("starts_at", "kind")
    ]


@pytest.mark.parametrize("write", PARTIAL_WRITES)
def test_a_partial_write_over_scanned_days_restarts_the_scan_like_a_fresh_one(
    monkeypatch: pytest.MonkeyPatch, write: str
) -> None:
    site = make_capacity_site(monkeypatch, [period(DEBT_DAY - 6 * DAY, 100, 130, 28)])
    earlier = earlier_configuration(site, monkeypatch, at(DEBT_DAY - 8 * DAY, 12))
    scan_days(monkeypatch, {DEBT_DAY: STOP_THEN_RECOVERY, DEBT_DAY + DAY: STOP_THEN_RECOVERY})
    covering = save_incident(
        Member(site.system.member),
        site.system.tenant.pk,
        site.system.region.pk,
        site.plant.pk,
        kind="inverter",
        title="Earlier stop",
        notes="",
        starts_at=at(DEBT_DAY - 2 * DAY, 9),
        ends_at=at(DEBT_DAY - 2 * DAY, 11),
        effect="plant_stopped",
        stations_out=[],
        available_dc_mw=None,
    )
    record = before_scan(site, write)
    scan = new_scan(site)
    scan_through(scan, DEBT_DAY + DAY)
    stop, reviewed = OutageCandidate.objects.filter(plant=site.plant).order_by("starts_at")
    card_9 = stale_card_of(stop, earlier, -2 * DAY)
    kept_card_9 = model_to_dict(card_9)
    caught_up(scan)
    if write != "confirm":
        reviewed = decide(site, reviewed, "reject")
    record = before_write(site, write) or record
    scan.refresh_from_db()
    generation = scan.checkpoint["generation"]

    changed = partial_write(site, write, record, reviewed)

    viewer = viewer_client(site)
    for client in (site.client, viewer):
        listed_page = candidates_page(client, site)
        ids = [row["id"] for row in listed_page["results"]]
        assert stop.pk not in ids
        assert {reviewed.pk, card_9.pk} <= set(ids)
        assert all(
            (datetime.fromisoformat(row["starts_at"]), row["expected_mwh"])
            != (stop.starts_at, stop.expected_mwh)
            for row in listed_page["results"]
        )
        assert listed_page["data_status"] == "pending"
    for action, body in (
        ("confirm", verified_outage(stop, stop.revision)),
        ("link", {"expected_revision": stop.revision, "incident_id": covering.pk}),
        ("reject", {"expected_revision": stop.revision, "reason": "Known"}),
    ):
        response = site.client.post(
            candidate_path(site, stop, action), body, content_type="application/json"
        )
        assert response.status_code == 404, response.content
        answer = response.json()
        assert answer["code"] == "not_found"
        assert "current" not in answer
        assert not set(CARD_FIELDS) & set(answer)
    stop.refresh_from_db()
    assert (stop.review_status, stop.retired_at) == ("pending", None)
    scan.refresh_from_db()
    assert scan.restart_owed_from == changed
    assert (scan.restart_owed_configuration_id, scan.restart_owed_meter_id) == (
        scan.configuration_id,
        scan.checkpoint["meter_identity"],
    )

    claim = _claim(scan.pk, MORNING)

    assert claim is not None
    paid = OutageDetectionScan.objects.get(pk=scan.pk)
    assert paid.processed_through == history_limit(site) - DAY
    assert paid.checkpoint["generation"] not in (None, generation)
    assert paid.restart_owed_from is None
    assert (paid.restart_owed_configuration_id, paid.restart_owed_meter_id) == (None, None)
    assert paid.scanned_from == history_limit(site)
    stop.refresh_from_db()
    assert stop.retired_at is not None
    reviewed.refresh_from_db()
    assert reviewed.retired_at is None
    assert (reviewed.tracked_from, reviewed.tracked_through) == (
        reviewed.starts_at,
        reviewed.observed_through,
    )
    assert model_to_dict(OutageCandidate.objects.get(pk=card_9.pk)) == kept_card_9

    _publish(claim, evaluate_claim(claim, MORNING), MORNING)
    scan_through(scan, TODAY - DAY)
    replayed = OutageDetectionScan.objects.get(pk=scan.pk)
    assert replayed.restart_owed_from is None
    assert replayed.data_status != "pending"
    restarted = pending_cards(site)
    linked = site.client.post(
        candidate_path(site, card_9, "link"),
        {"expected_revision": card_9.revision, "incident_id": covering.pk},
        content_type="application/json",
    )
    assert linked.status_code == 200, linked.content
    assert restarted == fresh_cards(site)


def fresh_cards(site: CapacitySite) -> list[dict[str, Any]]:
    fresh_scan(site, DEBT_DAY + DAY, TODAY - DAY)
    return pending_cards(site)


YESTERDAY = TODAY - DAY
REVIEWED = ("revision", "review_status", "incident", "evidence", "decision_reason")


def derating_site(
    monkeypatch: pytest.MonkeyPatch,
    settings: Any,
    share: Callable[[date], float],
    *,
    label: str = "",
    through: date = YESTERDAY + 2 * DAY,
) -> CapacitySite:
    """Fixed 130 MWp under GHI 600 W/m² from YESTERDAY - 60, producing `share` of 78 MWh an
    hour: on horizontal radiation its expected energy has no season to drift with."""
    first = YESTERDAY - 60 * DAY
    site = make_capacity_site(monkeypatch, [period(first, 100, 130, 28)], label=label)
    PlantConfiguration.objects.filter(pk=configuration_of(site).pk).update(mounting_type="fixed")
    for offset in range((through - first).days + 1):
        day = first + offset * DAY
        readings(site.system, site.plant, day, set(), healthy_mwh=78 * share(day))
    serve_ghi(monkeypatch, settings)
    configuration = configuration_of(site)
    OutageReferenceDecision.objects.create(
        configuration=configuration,
        meter_identity=None,
        source=OutageReferenceSource.SATELLITE,
        evidence=decision_evidence(configuration),
    )
    return site


def lower_then_lower(day: date) -> float:
    if day < YESTERDAY - 30 * DAY:
        return 1.0
    return 0.8 if day < YESTERDAY - 15 * DAY else 0.65


def confirm_as_panels(
    site: CapacitySite, card: OutageCandidate, first: date, panels_mw: float
) -> PlantIncident:
    card.refresh_from_db()
    response = site.client.post(
        candidate_path(site, card, "confirm"),
        {
            "expected_revision": card.revision,
            "kind": "panels",
            "title": "Panels out",
            "notes": "",
            "starts_at": site_midnight(site, first).isoformat(),
            "ends_at": None,
            "effect": "reduced_capacity",
            "available_dc_mw": panels_mw,
        },
        content_type="application/json",
    )
    assert response.status_code == 200, response.content
    return PlantIncident.objects.get(pk=response.json()["incident_id"])


def deratings(site: CapacitySite, review_status: str = "pending") -> list[OutageCandidate]:
    return list(
        OutageCandidate.objects.filter(
            plant=site.plant,
            kind="persistent_derating",
            review_status=review_status,
            retired_at__isnull=True,
        ).order_by("pk")
    )


def expected_at(card: OutageCandidate, in_service_mw: float) -> float:
    # The baseline froze at a factor of 1: 0.6 MWh per MWp in service in each compared hour.
    return cast(int, card.evidence["compared_hours"]) * in_service_mw * 0.6


def residual_after_confirmation(
    monkeypatch: pytest.MonkeyPatch, settings: Any
) -> tuple[CapacitySite, OutageDetectionScan, OutageCandidate, PlantIncident]:
    site = derating_site(monkeypatch, settings, lower_then_lower)
    scan = new_scan(site)
    scan_through(scan, YESTERDAY)
    [confirmed] = deratings(site)
    record = confirm_as_panels(site, confirmed, YESTERDAY - 30 * DAY, 104)
    confirmed.refresh_from_db()
    return site, scan, confirmed, record


def test_a_further_loss_under_a_record_confirmed_from_its_card_gets_its_own_card(
    monkeypatch: pytest.MonkeyPatch, settings: Any
) -> None:
    site, scan, confirmed, record = residual_after_confirmation(monkeypatch, settings)
    kept = model_to_dict(confirmed, fields=REVIEWED)

    scan_again(scan, YESTERDAY)

    assert model_to_dict(OutageCandidate.objects.get(pk=confirmed.pk), fields=REVIEWED) == kept
    assert kept["incident"] == record.pk
    [residual] = deratings(site)
    assert set(listed_ids(site)) == {confirmed.pk, residual.pk}
    assert residual.starts_at >= site_midnight(site, YESTERDAY - 15 * DAY)
    assert residual.severity == pytest.approx(1 - 0.65 / 0.8)
    assert residual.expected_mwh == pytest.approx(expected_at(residual, 104))
    for later in (1, 2):
        scan_through(scan, YESTERDAY + later * DAY, now=MORNING + later * DAY)
        [updated] = deratings(site)
        assert updated.pk == residual.pk
        assert updated.observed_through > residual.observed_through
        residual = updated


def test_a_loss_the_confirmed_record_explains_raises_no_further_card(
    monkeypatch: pytest.MonkeyPatch, settings: Any
) -> None:
    site = derating_site(
        monkeypatch, settings, lambda day: 1.0 if day < YESTERDAY - 30 * DAY else 0.8
    )
    scan = new_scan(site)
    scan_through(scan, YESTERDAY)
    [confirmed] = deratings(site)
    confirm_as_panels(site, confirmed, YESTERDAY - 30 * DAY, 104)

    scan_again(scan, YESTERDAY)
    for later in (1, 2):
        scan_through(scan, YESTERDAY + later * DAY, now=MORNING + later * DAY)

    assert deratings(site) == []
    assert listed_ids(site) == [confirmed.pk]


def test_a_rejected_further_loss_keeps_absorbing_its_event(
    monkeypatch: pytest.MonkeyPatch, settings: Any
) -> None:
    site, scan, _confirmed, _record = residual_after_confirmation(monkeypatch, settings)
    scan_again(scan, YESTERDAY)
    [residual] = deratings(site)
    decide(site, residual, "reject")

    for later in (1, 2):
        scan_through(scan, YESTERDAY + later * DAY, now=MORNING + later * DAY)

    assert deratings(site) == []
    assert [row.pk for row in deratings(site, "rejected")] == [residual.pk]


def test_a_stop_confirmed_as_a_stop_record_keeps_absorbing_its_event(
    capacity_site: CapacitySite, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = capacity_site
    _, stop = stop_site(site, monkeypatch)
    caught_up(OutageDetectionScan.objects.get(plant=site.plant))
    stop = decide(site, stop, "confirm")

    restart("rescan", site)
    scan_through(OutageDetectionScan.objects.get(plant=site.plant), TODAY - DAY)

    assert pending_starts(site) == []
    assert listed_ids(site) == [stop.pk]


def test_a_further_loss_card_follows_its_event_to_recovery_after_its_record_ends(
    monkeypatch: pytest.MonkeyPatch, settings: Any
) -> None:
    def low_until_recovery(day: date) -> float:
        return 0.7 if YESTERDAY - 30 * DAY <= day < YESTERDAY + 10 * DAY else 1.0

    site = derating_site(monkeypatch, settings, low_until_recovery, through=YESTERDAY + 12 * DAY)
    scan = new_scan(site)
    scan_through(scan, YESTERDAY)
    [confirmed] = deratings(site)
    record = confirm_as_panels(site, confirmed, YESTERDAY - 30 * DAY, 117)
    scan_again(scan, YESTERDAY)
    [residual] = deratings(site)
    confirmed.refresh_from_db()
    assert residual.starts_at == confirmed.starts_at
    assert residual.severity == pytest.approx(1 - 0.7 / 0.9)
    kept = model_to_dict(confirmed, fields=REVIEWED)
    finish_outage(site, record, ends_at=site_midnight(site, YESTERDAY + DAY))

    scan_through(scan, YESTERDAY + 12 * DAY, now=MORNING + 12 * DAY)

    [recovered] = deratings(site)
    assert recovered.pk == residual.pk
    assert recovered.status == "recovered"
    assert (
        site_midnight(site, YESTERDAY + 10 * DAY)
        <= cast(datetime, recovered.ends_at)
        < site_midnight(site, YESTERDAY + 11 * DAY)
    )
    assert recovered.severity == pytest.approx(0.3)
    assert model_to_dict(OutageCandidate.objects.get(pk=confirmed.pk), fields=REVIEWED) == kept


def test_a_further_loss_linked_to_its_record_is_judged_again_after_the_record_is_edited(
    monkeypatch: pytest.MonkeyPatch, settings: Any
) -> None:
    site, scan, confirmed, record = residual_after_confirmation(monkeypatch, settings)
    scan_again(scan, YESTERDAY)
    [residual] = deratings(site)
    linked = site.client.post(
        candidate_path(site, residual, "link"),
        {"expected_revision": residual.revision, "incident_id": record.pk},
        content_type="application/json",
    )
    assert linked.status_code == 200, linked.content
    scan_through(scan, YESTERDAY + DAY, now=MORNING + DAY)
    [still_found] = deratings(site)
    assert still_found.pk not in (confirmed.pk, residual.pk)
    reviewed = {
        row.pk: model_to_dict(row, fields=REVIEWED)
        for row in OutageCandidate.objects.filter(pk__in=(confirmed.pk, residual.pk))
    }

    clock(monkeypatch, MORNING + DAY)
    edit_outage(site, record, available_dc_mw=110)
    scan_again(scan, YESTERDAY + DAY, now=MORNING + DAY)

    assert {
        row.pk: model_to_dict(row, fields=REVIEWED)
        for row in OutageCandidate.objects.filter(pk__in=(confirmed.pk, residual.pk))
    } == reviewed
    [judged_again] = deratings(site)
    assert judged_again.pk != still_found.pk
    assert set(listed_ids(site)) == {confirmed.pk, residual.pk, judged_again.pk}
    assert judged_again.severity == pytest.approx(1 - 0.65 * 130 / 110)
    assert judged_again.expected_mwh == pytest.approx(expected_at(judged_again, 110))


def test_a_further_loss_is_judged_against_the_lowest_panel_ceiling_in_force(
    monkeypatch: pytest.MonkeyPatch, settings: Any
) -> None:
    site = derating_site(monkeypatch, settings, lower_then_lower)
    lower_ceiling = save_incident(
        Member(site.system.member),
        site.system.tenant.pk,
        site.system.region.pk,
        site.plant.pk,
        kind="panels",
        title="Panels out",
        notes="",
        starts_at=site_midnight(site, YESTERDAY - 30 * DAY),
        ends_at=None,
        effect="reduced_capacity",
        stations_out=[],
        available_dc_mw=110,
    )
    scan = new_scan(site)
    scan_through(scan, YESTERDAY)
    [found] = deratings(site)
    assert found.severity == pytest.approx(1 - 0.65 * 130 / 110)

    higher_ceiling = confirm_as_panels(site, found, YESTERDAY - 15 * DAY, 120)
    assert higher_ceiling.pk != lower_ceiling.pk
    scan.refresh_from_db()
    assert scan.restart_owed_from is None

    scan_through(scan, YESTERDAY + DAY, now=MORNING + DAY)
    [further] = deratings(site)
    assert further.pk != found.pk
    assert further.expected_mwh == pytest.approx(expected_at(further, 110))
    scan_through(scan, YESTERDAY + 2 * DAY, now=MORNING + 2 * DAY)
    [updated] = deratings(site)
    assert updated.pk == further.pk


MINUTE = timedelta(minutes=1)


def claimed_over_debt_day(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[CapacitySite, OutageDetectionScan, Any, Any]:
    site = make_capacity_site(monkeypatch, [period(DEBT_DAY - 6 * DAY, 100, 130, 28)])
    scan_days(monkeypatch, {DEBT_DAY: STOP_THEN_RECOVERY})
    scan = new_scan(site)
    claim = _claim(scan.pk, MORNING)
    assert claim is not None
    assert claim.start_day <= DEBT_DAY <= claim.end_day
    result = evaluate_claim(claim, MORNING)
    assert result.signals
    return site, scan, claim, result


def refused(scan: OutageDetectionScan, before: dict[str, Any], published_at: datetime) -> None:
    scan.refresh_from_db()
    assert (scan.processed_through, scan.checkpoint) == (
        before["processed_through"],
        before["checkpoint"],
    )
    assert not OutageCandidate.objects.filter(plant=scan.plant).exists()
    assert (scan.claimed_until, scan.next_scan_at) == (None, published_at)


@pytest.mark.parametrize("effect", ["stations_out", "reduced_capacity", "plant_stopped", "unknown"])
def test_no_claim_publishes_across_an_outage_write_over_its_days(
    monkeypatch: pytest.MonkeyPatch, effect: str
) -> None:
    site, scan, claim, result = claimed_over_debt_day(monkeypatch)
    before = model_to_dict(OutageDetectionScan.objects.get(pk=scan.pk))

    write_outage(site, effect, DEBT_DAY)

    assert _claim(scan.pk, MORNING) is None
    _publish(claim, result, MORNING + MINUTE)
    refused(scan, before, MORNING + MINUTE)
    again = _claim(scan.pk, MORNING + MINUTE)
    assert again is not None
    _publish(again, evaluate_claim(again, MORNING + MINUTE), MORNING + MINUTE)
    scan.refresh_from_db()
    assert scan.processed_through == again.end_day


def test_no_claim_publishes_while_an_earlier_partial_write_owes_a_restart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    site = make_capacity_site(monkeypatch, [period(DEBT_DAY - 6 * DAY, 100, 130, 28)])
    scan_days(monkeypatch, {DEBT_DAY: STOP_THEN_RECOVERY, DEBT_DAY + DAY: STOP_THEN_RECOVERY})
    scan = new_scan(site)
    scan_through(scan, DEBT_DAY)
    OutageDetectionScan.objects.filter(pk=scan.pk).update(next_scan_at=MORNING)
    claim = _claim(scan.pk, MORNING)
    assert claim is not None
    assert claim.start_day == DEBT_DAY + DAY
    result = evaluate_claim(claim, MORNING)
    before = model_to_dict(OutageDetectionScan.objects.get(pk=scan.pk))
    found = list(OutageCandidate.objects.filter(plant=site.plant).values())
    save_incident(
        Member(site.system.member),
        site.system.tenant.pk,
        site.system.region.pk,
        site.plant.pk,
        kind="inverter",
        title="Stations out",
        notes="",
        starts_at=site_midnight(site, DEBT_DAY - 2 * DAY),
        ends_at=site_midnight(site, DEBT_DAY - DAY),
        effect="stations_out",
        stations_out=[3, 7],
        available_dc_mw=None,
    )

    _publish(claim, result, MORNING + MINUTE)

    scan.refresh_from_db()
    assert (scan.processed_through, scan.checkpoint) == (
        before["processed_through"],
        before["checkpoint"],
    )
    assert list(OutageCandidate.objects.filter(plant=site.plant).values()) == found
    assert (scan.claimed_until, scan.next_scan_at) == (None, MORNING + MINUTE)


def test_a_publication_waiting_behind_an_outage_write_sees_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    site, scan, claim, result = claimed_over_debt_day(monkeypatch)
    before = model_to_dict(OutageDetectionScan.objects.get(pk=scan.pk))
    # The revision is created after the instant the publisher sampled before its lock wait.
    clock(monkeypatch, MORNING + MINUTE)

    behind_open_transaction(
        lambda: write_outage(site, "plant_stopped", DEBT_DAY),
        lambda: _publish(claim, result, MORNING),
        expect_waiter="blocks",
    )

    refused(scan, before, MORNING)


def test_a_write_committed_before_a_claim_is_read_by_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    site = make_capacity_site(monkeypatch, [period(DEBT_DAY - 6 * DAY, 100, 130, 28)])
    scan_days(monkeypatch, {DEBT_DAY: STOP_THEN_RECOVERY})
    scan = new_scan(site)

    _, claim = behind_open_transaction(
        lambda: write_outage(site, "plant_stopped", DEBT_DAY),
        lambda: _claim(scan.pk, MORNING),
        expect_waiter="blocks",
    )

    assert claim is not None
    _publish(claim, evaluate_claim(claim, MORNING), MORNING)
    scan.refresh_from_db()
    assert scan.processed_through == claim.end_day
    [record] = PlantIncident.objects.filter(plant=site.plant)
    assert claim.incident_revision_ids == (record.revisions.get().pk,)


def test_a_stop_written_after_the_claims_days_lets_its_publication_through(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    site, scan, claim, result = claimed_over_debt_day(monkeypatch)

    write_outage(site, "plant_stopped", claim.end_day + 2 * DAY)

    _publish(claim, result, MORNING)
    scan.refresh_from_db()
    assert scan.processed_through == claim.end_day
    assert OutageCandidate.objects.filter(plant=site.plant).count() == 1
