from dataclasses import replace
from datetime import date, datetime, timedelta
from typing import Any

import pytest
from django.contrib.auth.models import User
from django.db import IntegrityError, transaction
from django.test import Client
from django.utils import timezone
from psycopg.errors import ForeignKeyViolation

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import Membership, Tenant
from pyracast.incidents.evidence import select_incidents
from pyracast.incidents.models import IncidentRevision, OutageCandidate, OutageCandidateEvidence
from pyracast.plants.capacity import Values
from pyracast.plants.incident_policy import excluded_periods
from pyracast.plants.models import Plant
from pyracast.plants.operations import create_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.trash import RETENTION, purge_expired, restore_region, trash_region
from tests.support.domain import NOW, System, make_system, plant_today
from tests.support.incident_calibration import incident
from tests.support.outage_cards import outage_card
from tests.support.trash_operations import sibling

pytestmark = pytest.mark.django_db(transaction=True)

DAY = timedelta(days=1)
HOUR = timedelta(hours=1)
START = NOW - 120 * DAY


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
    seen = (START, START + 3 * HOUR)
    outage_card(
        plant,
        seen,
        status="stale",
        actual_mwh=2.2,
        severity=0.78,
        evidence={"meter_sources": ["realtime_generation"], "compared_hours": 2},
    )
    outage_card(
        plant, (START + DAY, START + DAY + HOUR), kind="persistent_derating", priority="yellow"
    )
    result = member.get(path)
    assert result.status_code == 200
    page = result.json()
    assert set(page) == {"count", "next", "previous", "results"}
    listed, yellow = page["results"]
    assert [listed["priority"], yellow["priority"]] == ["red", "yellow"]
    assert "reference_source" not in listed
    assert "algorithm_version" not in listed
    assert listed["actual_mwh"] == pytest.approx(2.2)
    assert listed["expected_mwh"] == 10
    assert datetime.fromisoformat(listed["observed_through"]) == START + 3 * HOUR
    for hidden in ("evaluated_at", "meter_sources", "compared_hours"):
        assert hidden not in listed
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
    candidate = outage_card(plant, (START, START + HOUR))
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
    row = outage_card(plant, first, last)
    outage_card(foreign_plant, first)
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


def test_a_card_that_was_taken_away_is_neither_listed_nor_answered() -> None:
    system = make_system(approved=True)
    plant = create(system)
    card = outage_card(plant, (START, START + HOUR), retired_at=NOW)
    recorded = incident(system, plant, START, START + HOUR)
    client = client_for(system.member)
    path = f"{scoped_path(plant)}outage-candidates/"
    assert client.get(path).json()["results"] == []
    refusal = client.post(
        f"{path}{card.pk}/link/",
        {"expected_revision": card.revision, "incident_id": recorded.pk},
        content_type="application/json",
    )
    assert (refusal.status_code, refusal.json()["code"]) == (404, "not_found")
