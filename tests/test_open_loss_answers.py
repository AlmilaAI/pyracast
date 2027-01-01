from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from threading import Barrier
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from django.contrib.auth.models import User
from django.db import IntegrityError, connections, transaction
from django.test import Client
from django.utils import timezone

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import Membership, WorkspaceRole
from pyracast.change_requests.operations import (
    reject_request,
    submit_incident,
    withdraw_request,
)
from pyracast.errors import DomainError, ErrorCode
from pyracast.incidents.capacity_in_service import dated_facts_in_service
from pyracast.incidents.evidence import (
    partial_outages,
    pinned_incidents,
    select_incidents,
)
from pyracast.incidents.models import IncidentRevision, OpenLossAnswer, PlantIncident
from pyracast.incidents.open_losses import (
    OpenLossQuestionKind,
    evaluate_open_loss_question,
    latest_answer,
    loss_state_key,
    open_loss_states_for_incidents,
    unchanged_loss_state_revisions,
)
from pyracast.incidents.operations import finish_incident, record_open_loss_answer, save_incident
from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts.assemble import facts_digest
from pyracast.method_forecasts.assumed_state import assumed_state_for_issue
from pyracast.plants.capacity import Row, Values, capacity_rows
from pyracast.plants.models import MeasurementBasis, Plant
from pyracast.plants.operations import activate_configuration, create_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.trash import restore_region, trash_region
from tests.support.change_request_boundaries import approve, make_request_case
from tests.support.domain import NOW, System, make_system
from tests.support.invariants import stored_again
from tests.support.method_issues import HISTORY_FROM, enrol_capacity
from tests.support.series_reads import SeriesReads
from tests.support.series_reads import series_reads_fixture as series_reads_fixture
from tests.support.support_visits import changes, editing_on, operator_in_visit, support_headers

pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])

ISTANBUL = "Europe/Istanbul"
BERLIN = "Europe/Berlin"


def local_dt(day: date, hour: int, minute: int, tz: str) -> datetime:
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=ZoneInfo(tz))


def midnight(day: date, tz: str) -> datetime:
    return local_day_bounds(day, tz)[0]


def make_plant(
    system: System,
    *,
    tz: str = ISTANBUL,
    stations: int = 28,
    dc_mw: float = 130.48,
    at: datetime | None = None,
) -> Plant:
    if system.region.timezone != tz:
        system.region.timezone = tz
        system.region.save(update_fields=["timezone"])
    plant = create_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(production_start=date(2026, 1, 1), name="Solar Plant"),
        Values(100, dc_mw),
    )
    enrol_capacity(
        plant,
        system.admin,
        at or local_dt(date(2026, 1, 1), 0, 0, tz),
        (Row(1, HISTORY_FROM, 100, dc_mw, stations),),
    )
    return plant


def outages_url(system: System, plant: Plant) -> str:
    return f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}/outages/"


def still_open_url(system: System, plant: Plant, incident_id: int) -> str:
    return f"{outages_url(system, plant)}{incident_id}/still-open/"


def create_partial(
    system: System,
    plant: Plant,
    start_day: date,
    *,
    tz: str = ISTANBUL,
    effect: str = "reduced_capacity",
    available_dc_mw: float | None = 122.0,
    stations_out: list[int] | None = None,
    title: str = "Panel repair",
    notes: str = "",
) -> PlantIncident:
    return save_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        kind="panels" if effect == "reduced_capacity" else "inverter",
        title=title,
        notes=notes,
        starts_at=midnight(start_day, tz),
        ends_at=None,
        effect=effect,
        stations_out=stations_out or [],
        available_dc_mw=available_dc_mw if effect == "reduced_capacity" else None,
    )


def set_clock(monkeypatch: pytest.MonkeyPatch, moment: datetime) -> None:
    monkeypatch.setattr(timezone, "now", lambda: moment)


def test_admin_still_so_persists_rests_seven_plant_days_returns_on_day_eight_and_crosses_dst(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system = make_system(approved=True)
    plant = make_plant(system, tz=ISTANBUL)
    day_d = date(2026, 12, 14)
    set_clock(monkeypatch, local_dt(day_d - timedelta(days=1), 10, 0, ISTANBUL))
    incident = create_partial(system, plant, date(2026, 12, 7))
    set_clock(monkeypatch, local_dt(day_d, 10, 0, ISTANBUL))

    client = Client()
    client.force_login(system.member)

    before = client.get(outages_url(system, plant)).json()["results"][0]
    assert before["open_loss_question"] == "still_so"
    assert before["open_loss_next_ask_on"] is None
    assert before["open_loss_answer_id"] is None

    answered = client.post(
        still_open_url(system, plant, incident.pk),
        {"expected_revision": 1, "question": "still_so", "previous_answer_id": None},
        content_type="application/json",
    )
    assert answered.status_code == 200, answered.content
    body = answered.json()
    assert body["open_loss_question"] is None
    assert body["open_loss_next_ask_on"] == "2026-12-21"
    first_answer_id = body["open_loss_answer_id"]
    assert isinstance(first_answer_id, int)
    stored = OpenLossAnswer.objects.get(pk=first_answer_id)
    assert stored.revision == IncidentRevision.objects.get(incident=incident, revision=1)
    assert stored.actor == system.member
    assert stored.answered_at == local_dt(day_d, 10, 0, ISTANBUL)
    assert stored.answered_on == day_d
    with pytest.raises(IntegrityError), transaction.atomic():
        OpenLossAnswer.objects.create(
            revision=stored.revision,
            actor=system.member,
            answered_at=local_dt(day_d, 11, 0, ISTANBUL),
            answered_on=day_d,
        )

    for scope_query in ("", "?scope=open_loss"):
        for moment in (
            local_dt(day_d, 10, 1, ISTANBUL),
            local_dt(date(2026, 12, 20), 23, 59, ISTANBUL),
        ):
            set_clock(monkeypatch, moment)
            row = client.get(outages_url(system, plant) + scope_query).json()["results"][0]
            assert row["open_loss_question"] is None
            assert row["open_loss_next_ask_on"] == "2026-12-21"
            assert row["open_loss_answer_id"] == first_answer_id

    set_clock(monkeypatch, local_dt(date(2026, 12, 21), 0, 0, ISTANBUL))
    for scope_query in ("", "?scope=open_loss"):
        row = client.get(outages_url(system, plant) + scope_query).json()["results"][0]
        assert row["open_loss_question"] == "still_so"
        assert row["open_loss_next_ask_on"] is None
        assert row["open_loss_answer_id"] == first_answer_id

    week2 = client.post(
        still_open_url(system, plant, incident.pk),
        {
            "expected_revision": 1,
            "question": "still_so",
            "previous_answer_id": first_answer_id,
        },
        content_type="application/json",
    )
    assert week2.status_code == 200, week2.content
    assert week2.json()["open_loss_next_ask_on"] == "2026-12-28"
    assert week2.json()["open_loss_answer_id"] != first_answer_id
    assert OpenLossAnswer.objects.filter(revision__incident=incident).count() == 2

    # DST transitions in Europe/Berlin: spring-forward (23 h) and fall-back (25 h)
    for label, answer_day, last_quiet_day, return_day in (
        ("spring", date(2026, 3, 25), date(2026, 3, 31), date(2026, 4, 1)),
        ("fall", date(2026, 10, 21), date(2026, 10, 27), date(2026, 10, 28)),
    ):
        dst_system = make_system(approved=True, label=label)
        dst_plant = make_plant(dst_system, tz=BERLIN)
        set_clock(monkeypatch, local_dt(answer_day - timedelta(days=1), 9, 0, BERLIN))
        dst_incident = create_partial(
            dst_system, dst_plant, answer_day - timedelta(days=2), tz=BERLIN
        )
        set_clock(monkeypatch, local_dt(answer_day, 9, 0, BERLIN))
        dst_client = Client()
        dst_client.force_login(dst_system.member)
        res = dst_client.post(
            still_open_url(dst_system, dst_plant, dst_incident.pk),
            {"expected_revision": 1, "question": "still_so", "previous_answer_id": None},
            content_type="application/json",
        )
        assert res.status_code == 200, res.content
        assert res.json()["open_loss_next_ask_on"] == return_day.isoformat()

        set_clock(monkeypatch, local_dt(last_quiet_day, 23, 59, BERLIN))
        quiet = dst_client.get(outages_url(dst_system, dst_plant)).json()["results"][0]
        assert quiet["open_loss_question"] is None

        set_clock(monkeypatch, local_dt(return_day, 0, 0, BERLIN))
        awake = dst_client.get(outages_url(dst_system, dst_plant)).json()["results"][0]
        assert awake["open_loss_question"] == "still_so"


def test_concurrent_admins_edits_delayed_retries_and_role_boundaries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system = make_system(approved=True)
    plant = make_plant(system, tz=ISTANBUL)
    day_d = date(2026, 12, 14)
    set_clock(monkeypatch, local_dt(day_d - timedelta(days=1), 10, 0, ISTANBUL))
    incident = create_partial(system, plant, date(2026, 12, 7))
    set_clock(monkeypatch, local_dt(day_d, 10, 0, ISTANBUL))

    # (a) Concurrent workspace admin and editing support visit
    support_client, visit = operator_in_visit(system.tenant)
    editing_on(support_client, visit)
    headers = support_headers(support_client, visit)
    changes_before = changes().objects.filter(visit=visit).count()

    barrier = Barrier(2)

    def post_as_admin() -> tuple[str, int, dict[str, Any]]:
        connections.close_all()
        c = Client()
        c.force_login(system.member)
        barrier.wait(timeout=5)
        try:
            r = c.post(
                still_open_url(system, plant, incident.pk),
                {"expected_revision": 1, "question": "still_so", "previous_answer_id": None},
                content_type="application/json",
            )
            return ("admin", r.status_code, r.json())
        finally:
            connections.close_all()

    def post_as_support() -> tuple[str, int, dict[str, Any]]:
        connections.close_all()
        barrier.wait(timeout=5)
        try:
            r = support_client.post(
                still_open_url(system, plant, incident.pk),
                {"expected_revision": 1, "question": "still_so", "previous_answer_id": None},
                content_type="application/json",
                headers=headers,
            )
            return ("support", r.status_code, r.json())
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_admin = pool.submit(post_as_admin)
        f_support = pool.submit(post_as_support)
        results = [f_admin.result(timeout=15), f_support.result(timeout=15)]

    by_role = {role: (status, body) for role, status, body in results}
    statuses = sorted(status for _, status, _ in results)
    assert statuses == [200, 409], results
    winner_role = next(role for role, status, _ in results if status == 200)
    loser_role = "support" if winner_role == "admin" else "admin"
    loser_body = by_role[loser_role][1]
    assert loser_body["code"] == "incident_revision_changed"
    assert loser_body["current"]["open_loss_question"] is None
    assert loser_body["current"]["open_loss_next_ask_on"] == "2026-12-21"
    changes_after = changes().objects.filter(visit=visit).count()
    assert changes_after - changes_before == (1 if winner_role == "support" else 0)
    assert OpenLossAnswer.objects.filter(revision__incident=incident).count() == 1

    # (c) Delayed week-1 retry with previous_answer_id=None on day 8 gets 409
    set_clock(monkeypatch, local_dt(date(2026, 12, 21), 10, 0, ISTANBUL))
    admin_client = Client()
    admin_client.force_login(system.member)
    delayed = admin_client.post(
        still_open_url(system, plant, incident.pk),
        {"expected_revision": 1, "question": "still_so", "previous_answer_id": None},
        content_type="application/json",
    )
    assert delayed.status_code == 409
    assert delayed.json()["code"] == "incident_revision_changed"
    assert delayed.json()["current"]["open_loss_question"] == "still_so"

    # (b) Concurrent PUT loss-state edit vs still-open/
    set_clock(monkeypatch, local_dt(date(2026, 12, 20), 10, 0, ISTANBUL))
    incident2 = create_partial(system, plant, date(2026, 12, 8), available_dc_mw=120.0)
    set_clock(monkeypatch, local_dt(date(2026, 12, 21), 10, 0, ISTANBUL))
    barrier2 = Barrier(2)

    def do_edit() -> tuple[str, int, dict[str, Any]]:
        connections.close_all()
        c = Client()
        c.force_login(system.member)
        barrier2.wait(timeout=5)
        try:
            r = c.put(
                f"{outages_url(system, plant)}{incident2.pk}/",
                {
                    "expected_revision": 1,
                    "kind": "panels",
                    "title": "Panel repair",
                    "notes": "",
                    "starts_at": midnight(date(2026, 12, 8), ISTANBUL).isoformat(),
                    "ends_at": None,
                    "effect": "reduced_capacity",
                    "stations_out": [],
                    "available_dc_mw": 115.0,
                },
                content_type="application/json",
            )
            return ("edit", r.status_code, r.json())
        finally:
            connections.close_all()

    def do_answer() -> tuple[str, int, dict[str, Any]]:
        connections.close_all()
        c = Client()
        c.force_login(system.member)
        barrier2.wait(timeout=5)
        try:
            r = c.post(
                still_open_url(system, plant, incident2.pk),
                {"expected_revision": 1, "question": "still_so", "previous_answer_id": None},
                content_type="application/json",
            )
            return ("answer", r.status_code, r.json())
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_edit = pool.submit(do_edit)
        f_ans = pool.submit(do_answer)
        edit_res = f_edit.result(timeout=15)
        ans_res = f_ans.result(timeout=15)
    assert edit_res[1] == 200
    if ans_res[1] == 409:
        assert ans_res[2]["code"] == "incident_revision_changed"
        assert ans_res[2]["current"]["revision"] == 2
    else:
        assert ans_res[1] == 200
        assert ans_res[2]["revision"] == 1
        assert ans_res[2]["open_loss_question"] is None
        assert ans_res[2]["open_loss_next_ask_on"] == "2026-12-28"
        assert ans_res[2]["open_loss_answer_id"] is not None
        latest_row = admin_client.get(outages_url(system, plant)).json()["results"]
        row2 = next(item for item in latest_row if item["id"] == incident2.pk)
        assert row2["revision"] == 2
        assert row2["open_loss_question"] is None
        assert row2["open_loss_next_ask_on"] == "2026-12-22"
        set_clock(monkeypatch, local_dt(date(2026, 12, 22), 10, 0, ISTANBUL))
        latest_next = admin_client.get(outages_url(system, plant)).json()["results"]
        row2_next = next(item for item in latest_next if item["id"] == incident2.pk)
        assert row2_next["open_loss_question"] == "still_so"

    # Deterministic stale expected_revision -> 409 with rev 2 current
    stale_rev = admin_client.post(
        still_open_url(system, plant, incident2.pk),
        {"expected_revision": 1, "question": "still_so", "previous_answer_id": None},
        content_type="application/json",
    )
    assert stale_rev.status_code == 409
    assert stale_rev.json()["code"] == "incident_revision_changed"
    assert stale_rev.json()["current"]["revision"] == 2

    # (d) Role, tenant and non-partial/closed boundaries
    viewer = User.objects.create_user(username="viewer-ol1")
    Membership.objects.create(tenant=system.tenant, user=viewer, role=WorkspaceRole.VIEWER)
    viewer_client = Client()
    viewer_client.force_login(viewer)
    inc3 = create_partial(system, plant, date(2026, 12, 9), available_dc_mw=118.0)

    r_viewer = viewer_client.post(
        still_open_url(system, plant, inc3.pk),
        {"expected_revision": 1, "question": "still_so", "previous_answer_id": None},
        content_type="application/json",
    )
    assert r_viewer.status_code == 403
    assert r_viewer.json()["code"] == "workspace_admin_required"

    ro_client, ro_visit = operator_in_visit(system.tenant)
    r_ro = ro_client.post(
        still_open_url(system, plant, inc3.pk),
        {"expected_revision": 1, "question": "still_so", "previous_answer_id": None},
        content_type="application/json",
        headers=support_headers(ro_client, ro_visit),
    )
    assert r_ro.status_code == 403
    assert r_ro.json()["code"] == "support_read_only"

    other_system = make_system(approved=True, label="other")
    other_client = Client()
    other_client.force_login(other_system.member)
    r_other = other_client.post(
        still_open_url(system, plant, inc3.pk),
        {"expected_revision": 1, "question": "still_so", "previous_answer_id": None},
        content_type="application/json",
    )
    assert r_other.status_code == 403

    unknown_outage = save_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        kind="other",
        title="Unknown",
        notes="",
        starts_at=local_dt(date(2026, 12, 11), 8, 0, ISTANBUL),
        ends_at=None,
        effect="unknown",
        stations_out=[],
        available_dc_mw=None,
    )
    closed_outage = create_partial(system, plant, date(2026, 12, 1), available_dc_mw=110.0)
    finish_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        incident_id=closed_outage.pk,
        expected_revision=1,
        ends_at=midnight(date(2026, 12, 2), ISTANBUL),
    )
    cancelled_outage = create_partial(system, plant, date(2026, 12, 3), available_dc_mw=111.0)
    finish_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        incident_id=cancelled_outage.pk,
        expected_revision=1,
        cancel=True,
    )
    for bad, rev in (
        (unknown_outage, 1),
        (closed_outage, 2),
        (cancelled_outage, 2),
    ):
        resp = admin_client.post(
            still_open_url(system, plant, bad.pk),
            {"expected_revision": rev, "question": "still_so", "previous_answer_id": None},
            content_type="application/json",
        )
        assert resp.status_code == 400
        assert resp.json()["code"] == "incident_closed"
    assert OpenLossAnswer.objects.filter(revision__incident=inc3).count() == 0
    for bad in (unknown_outage, closed_outage, cancelled_outage):
        assert OpenLossAnswer.objects.filter(revision__incident=bad).count() == 0


def test_lifecycle_transitions_preserve_or_clear_hold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = make_request_case(monkeypatch)
    system = case.system
    plant = case.plant
    day_d = date(2026, 12, 14)
    set_clock(monkeypatch, local_dt(day_d - timedelta(days=1), 10, 0, ISTANBUL))
    enrol_capacity(
        plant,
        system.admin,
        local_dt(date(2026, 1, 1), 0, 0, ISTANBUL),
        (Row(1, HISTORY_FROM, 100, 130.48, 28),),
    )
    incident = create_partial(
        system, plant, date(2026, 12, 7), effect="stations_out", stations_out=[2]
    )
    set_clock(monkeypatch, local_dt(day_d, 10, 0, ISTANBUL))
    client = Client()
    client.force_login(system.member)

    rev_count_before = IncidentRevision.objects.filter(incident=incident).count()
    incident.refresh_from_db()
    updated_before = incident.updated_at

    # Answer "Still so" on day D -> writes zero IncidentRevision and leaves updated_at unchanged
    res = client.post(
        still_open_url(system, plant, incident.pk),
        {"expected_revision": 1, "question": "still_so", "previous_answer_id": None},
        content_type="application/json",
    )
    assert res.status_code == 200, res.content
    assert IncidentRevision.objects.filter(incident=incident).count() == rev_count_before
    incident.refresh_from_db()
    assert incident.revision == 1
    assert incident.updated_at == updated_before

    # (a) Note/title/kind edit on D+2 keeps hold through D+6 (NOT extended to D+9), wakes on D+7
    set_clock(monkeypatch, local_dt(date(2026, 12, 16), 11, 0, ISTANBUL))
    save_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        incident_id=incident.pk,
        expected_revision=1,
        kind="other",
        title="Updated note title",
        notes="Waiting for spare part",
        starts_at=midnight(date(2026, 12, 7), ISTANBUL),
        ends_at=None,
        effect="stations_out",
        stations_out=[2],
        available_dc_mw=None,
    )
    set_clock(monkeypatch, local_dt(date(2026, 12, 20), 23, 59, ISTANBUL))
    row = client.get(outages_url(system, plant)).json()["results"][0]
    assert row["revision"] == 2
    assert row["open_loss_question"] is None
    assert row["open_loss_next_ask_on"] == "2026-12-21"

    # Approved member UPDATE proposal changing only notes also preserves hold
    set_clock(monkeypatch, local_dt(date(2026, 12, 17), 9, 0, ISTANBUL))
    proposal = submit_incident(
        Member(case.proposer),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        action="update",
        incident_id=incident.pk,
        expected_revision=2,
        idempotency_key=uuid4(),
        values={
            "kind": "other",
            "title": "Updated note title",
            "notes": "Member clarified note",
            "starts_at": midnight(date(2026, 12, 7), ISTANBUL),
            "ends_at": None,
            "effect": "stations_out",
            "stations_out": [2],
            "available_dc_mw": None,
        },
        reason="Clarified note",
    )
    approve(case, proposal)
    row = client.get(outages_url(system, plant)).json()["results"][0]
    assert row["revision"] == 3
    assert row["open_loss_question"] is None
    assert row["open_loss_next_ask_on"] == "2026-12-21"
    assert OpenLossAnswer.objects.filter(revision__incident=incident).count() == 1

    # Pending, rejected and withdrawn proposals leave the hold intact
    for disposition in ("pending", "reject", "withdraw"):
        p = submit_incident(
            Member(case.proposer),
            system.tenant.pk,
            system.region.pk,
            plant.pk,
            action="resolve",
            incident_id=incident.pk,
            expected_revision=3,
            idempotency_key=uuid4(),
            ends_at=midnight(date(2026, 12, 17), ISTANBUL),
            reason="Checking return",
        )
        if disposition == "reject":
            reject_request(Member(system.member), system.tenant.pk, p.pk, reason="Still out")
        elif disposition == "withdraw":
            withdraw_request(Member(case.proposer), system.tenant.pk, p.pk)
        row = client.get(outages_url(system, plant)).json()["results"][0]
        assert row["open_loss_question"] is None
        if disposition == "pending":
            withdraw_request(Member(case.proposer), system.tenant.pk, p.pk)

    # Basis switch (activate_configuration) preserves the hold
    activate_configuration(
        system.member,
        plant,
        system.region,
        PlantParameters(
            production_start=date(2026, 1, 1),
            name=plant.name,
            measurement_basis=MeasurementBasis.AC_GENERATION,
        ),
    )
    row = client.get(outages_url(system, plant)).json()["results"][0]
    assert row["open_loss_question"] is None
    assert row["open_loss_next_ask_on"] == "2026-12-21"

    # Trash + restore preserves hold within 7 days and resumes asking on day 8+
    trash_region(Member(system.member), system.tenant.pk, system.region.pk)
    set_clock(monkeypatch, local_dt(date(2026, 12, 18), 10, 0, ISTANBUL))
    restore_region(Member(system.member), system.tenant.pk, system.region.pk)
    row = client.get(outages_url(system, plant)).json()["results"][0]
    assert row["open_loss_question"] is None
    set_clock(monkeypatch, local_dt(date(2026, 12, 21), 0, 0, ISTANBUL))
    row = client.get(outages_url(system, plant)).json()["results"][0]
    assert row["open_loss_question"] == "still_so"

    # Staying in trash past the hold's end and restoring on day 8+ asks at once, history unchanged
    set_clock(monkeypatch, local_dt(date(2026, 12, 22), 10, 0, ISTANBUL))
    res = client.post(
        still_open_url(system, plant, incident.pk),
        {
            "expected_revision": 3,
            "question": "still_so",
            "previous_answer_id": row["open_loss_answer_id"],
        },
        content_type="application/json",
    )
    assert res.status_code == 200
    assert res.json()["open_loss_question"] is None
    assert res.json()["open_loss_next_ask_on"] == "2026-12-29"
    dec22_answer_id = res.json()["open_loss_answer_id"]
    history_before_trash = list(
        OpenLossAnswer.objects.filter(revision__incident=incident)
        .order_by("pk")
        .values_list("pk", "revision_id", "answered_on", "answered_at")
    )
    trash_region(Member(system.member), system.tenant.pk, system.region.pk)
    set_clock(monkeypatch, local_dt(date(2026, 12, 30), 10, 0, ISTANBUL))
    restore_region(Member(system.member), system.tenant.pk, system.region.pk)
    restored_row = client.get(outages_url(system, plant)).json()["results"][0]
    assert restored_row["open_loss_question"] == "still_so"
    assert restored_row["open_loss_next_ask_on"] is None
    assert restored_row["open_loss_answer_id"] == dec22_answer_id
    assert (
        list(
            OpenLossAnswer.objects.filter(revision__incident=incident)
            .order_by("pk")
            .values_list("pk", "revision_id", "answered_on", "answered_at")
        )
        == history_before_trash
    )

    # (b) Loss-state changes break hold immediately and reverting does NOT resurrect it
    res = client.post(
        still_open_url(system, plant, incident.pk),
        {
            "expected_revision": 3,
            "question": "still_so",
            "previous_answer_id": dec22_answer_id,
        },
        content_type="application/json",
    )
    assert res.status_code == 200
    assert res.json()["open_loss_question"] is None

    # Change stations_out -> breaks 7-day hold (asks next day); revert back to [2] -> still broken!
    save_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        incident_id=incident.pk,
        expected_revision=3,
        kind="other",
        title="Updated note title",
        notes="Member clarified note",
        starts_at=midnight(date(2026, 12, 7), ISTANBUL),
        ends_at=None,
        effect="stations_out",
        stations_out=[2, 3],
        available_dc_mw=None,
    )
    row = client.get(outages_url(system, plant)).json()["results"][0]
    assert row["open_loss_question"] is None
    assert row["open_loss_next_ask_on"] == "2026-12-31"
    set_clock(monkeypatch, local_dt(date(2026, 12, 31), 10, 0, ISTANBUL))
    row = client.get(outages_url(system, plant)).json()["results"][0]
    assert row["open_loss_question"] == "still_so"
    save_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        incident_id=incident.pk,
        expected_revision=4,
        kind="other",
        title="Updated note title",
        notes="Member clarified note",
        starts_at=midnight(date(2026, 12, 7), ISTANBUL),
        ends_at=None,
        effect="stations_out",
        stations_out=[2],
        available_dc_mw=None,
    )
    row = client.get(outages_url(system, plant)).json()["results"][0]
    assert row["open_loss_question"] is None
    assert row["open_loss_next_ask_on"] == "2027-01-01"
    set_clock(monkeypatch, local_dt(date(2027, 1, 1), 10, 0, ISTANBUL))
    row = client.get(outages_url(system, plant)).json()["results"][0]
    assert row["open_loss_question"] == "still_so"

    # Resolve then reopen -> breaks 7-day hold (asks next day)
    res = client.post(
        still_open_url(system, plant, incident.pk),
        {"expected_revision": 5, "question": "still_so", "previous_answer_id": None},
        content_type="application/json",
    )
    assert res.status_code == 200
    finish_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        incident_id=incident.pk,
        expected_revision=5,
        ends_at=midnight(date(2026, 12, 22), ISTANBUL),
    )
    save_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        incident_id=incident.pk,
        expected_revision=6,
        kind="other",
        title="Updated note title",
        notes="Reopened",
        starts_at=midnight(date(2026, 12, 7), ISTANBUL),
        ends_at=None,
        effect="stations_out",
        stations_out=[2],
        available_dc_mw=None,
    )
    row = client.get(outages_url(system, plant)).json()["results"][0]
    assert row["open_loss_question"] is None
    assert row["open_loss_next_ask_on"] == "2027-01-02"
    set_clock(monkeypatch, local_dt(date(2027, 1, 2), 10, 0, ISTANBUL))
    row = client.get(outages_url(system, plant)).json()["results"][0]
    assert row["open_loss_question"] == "still_so"

    # Answer rev 7, then change effect to reduced_capacity -> breaks hold (asks next day);
    # then answer and change available_dc_mw, then starts_at, then cancel
    assert (
        client.post(
            still_open_url(system, plant, incident.pk),
            {"expected_revision": 7, "question": "still_so", "previous_answer_id": None},
            content_type="application/json",
        ).status_code
        == 200
    )
    save_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        incident_id=incident.pk,
        expected_revision=7,
        kind="panels",
        title="Panels",
        notes="",
        starts_at=midnight(date(2026, 12, 7), ISTANBUL),
        ends_at=None,
        effect="reduced_capacity",
        stations_out=[],
        available_dc_mw=122.0,
    )
    row = client.get(outages_url(system, plant)).json()["results"][0]
    assert row["open_loss_question"] is None
    assert row["open_loss_next_ask_on"] == "2027-01-03"
    set_clock(monkeypatch, local_dt(date(2027, 1, 3), 10, 0, ISTANBUL))
    assert (
        client.get(outages_url(system, plant)).json()["results"][0]["open_loss_question"]
        == "still_so"
    )
    assert (
        client.post(
            still_open_url(system, plant, incident.pk),
            {"expected_revision": 8, "question": "still_so", "previous_answer_id": None},
            content_type="application/json",
        ).status_code
        == 200
    )
    save_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        incident_id=incident.pk,
        expected_revision=8,
        kind="panels",
        title="Panels",
        notes="",
        starts_at=midnight(date(2026, 12, 7), ISTANBUL),
        ends_at=None,
        effect="reduced_capacity",
        stations_out=[],
        available_dc_mw=118.0,
    )
    row = client.get(outages_url(system, plant)).json()["results"][0]
    assert row["open_loss_question"] is None
    assert row["open_loss_next_ask_on"] == "2027-01-04"
    set_clock(monkeypatch, local_dt(date(2027, 1, 4), 10, 0, ISTANBUL))
    assert (
        client.get(outages_url(system, plant)).json()["results"][0]["open_loss_question"]
        == "still_so"
    )
    assert (
        client.post(
            still_open_url(system, plant, incident.pk),
            {"expected_revision": 9, "question": "still_so", "previous_answer_id": None},
            content_type="application/json",
        ).status_code
        == 200
    )
    save_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        incident_id=incident.pk,
        expected_revision=9,
        kind="panels",
        title="Panels",
        notes="",
        starts_at=midnight(date(2026, 12, 8), ISTANBUL),
        ends_at=None,
        effect="reduced_capacity",
        stations_out=[],
        available_dc_mw=118.0,
    )
    row = client.get(outages_url(system, plant)).json()["results"][0]
    assert row["open_loss_question"] is None
    assert row["open_loss_next_ask_on"] == "2027-01-05"
    set_clock(monkeypatch, local_dt(date(2027, 1, 5), 10, 0, ISTANBUL))
    assert (
        client.get(outages_url(system, plant)).json()["results"][0]["open_loss_question"]
        == "still_so"
    )
    assert (
        client.post(
            still_open_url(system, plant, incident.pk),
            {"expected_revision": 10, "question": "still_so", "previous_answer_id": None},
            content_type="application/json",
        ).status_code
        == 200
    )
    finish_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        incident_id=incident.pk,
        expected_revision=10,
        cancel=True,
    )
    cancelled_row = client.get(outages_url(system, plant)).json()["results"][0]
    assert cancelled_row["open_loss_question"] is None
    assert cancelled_row["open_loss_next_ask_on"] is None
    assert cancelled_row["open_loss_answer_id"] is None


def test_answering_still_so_writes_no_revision_and_leaves_forecasts_unchanged(
    series_reads: SeriesReads,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # (e) Zero forecast side effect: select_incidents,
    # dated_facts_in_service, assumed_state_for_issue and incident_scenario are identical
    read = series_reads
    at = NOW
    set_clock(monkeypatch, at - timedelta(days=1))
    enrol_capacity(
        read.plant,
        read.system.admin,
        at - timedelta(days=2),
        (Row(1, HISTORY_FROM, 100, 130.48, 28),),
    )
    loss_inc = create_partial(read.system, read.plant, NOW.date() - timedelta(days=1))
    set_clock(monkeypatch, at)
    issue = read.issue(1, issued_at=at)
    evidence_before = select_incidents(
        read.plant.pk, at - timedelta(days=2), at + timedelta(days=2), at
    )
    rev_ids_before = [row.revision_id for row in evidence_before]
    config = issue.configuration
    assert config is not None
    rows_cap = capacity_rows(issue.capacity)
    facts_before = dated_facts_in_service(
        rows_cap,
        partial_outages(evidence_before),
        read.system.region.timezone,
        config.measurement_basis,
    )
    issue = stored_again(
        issue,
        inputs={
            "site": {"timezone": read.system.region.timezone},
            "incident_revision_ids": rev_ids_before,
            "facts_sha256": facts_digest(facts_before),
        },
    )
    assumed_before = assumed_state_for_issue(issue)
    assert assumed_before is not None
    forecast_before = read.forecast(1)

    read_client = Client()
    read_client.force_login(read.system.member)
    ans = read_client.post(
        still_open_url(read.system, read.plant, loss_inc.pk),
        {"expected_revision": 1, "question": "still_so", "previous_answer_id": None},
        content_type="application/json",
    )
    assert ans.status_code == 200, ans.content

    after_at = at + timedelta(minutes=1)
    evidence_after = select_incidents(
        read.plant.pk, at - timedelta(days=2), at + timedelta(days=2), after_at
    )
    assert evidence_after == evidence_before
    assert (
        dated_facts_in_service(
            rows_cap,
            partial_outages(evidence_after),
            read.system.region.timezone,
            config.measurement_basis,
        )
        == facts_before
    )
    assert assumed_state_for_issue(issue) == assumed_before
    assert pinned_incidents(read.plant.pk, rev_ids_before) == evidence_before
    assert read.forecast(1) == forecast_before
    set_clock(monkeypatch, after_at)
    forecast_after = read.forecast(1)
    moments = {"as_of", "answered_at"}
    assert {k: v for k, v in forecast_after.items() if k not in moments} == {
        k: v for k, v in forecast_before.items() if k not in moments
    }


def test_open_loss_decision_helpers_and_constant_query_budget(
    django_assert_num_queries: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert unchanged_loss_state_revisions([]) == ()
    assert latest_answer([]) is None
    today = date(2026, 12, 14)
    assert evaluate_open_loss_question(None, today).kind is OpenLossQuestionKind.STILL_SO
    # Pre-effects available_dc_mw figure on a stations_out snapshot is ignored in loss_state_key
    base_snapshot = {
        "effect": "stations_out",
        "starts_at": "2026-12-07T00:00:00+03:00",
        "ends_at": None,
        "cancelled_at": None,
        "stations_out": [1, 2],
        "available_dc_mw": 100.0,
    }
    assert loss_state_key(base_snapshot) == loss_state_key(
        {**base_snapshot, "available_dc_mw": None}
    )

    system = make_system(approved=True)
    plant = make_plant(system, tz=ISTANBUL)
    now = local_dt(today, 10, 0, ISTANBUL)
    set_clock(monkeypatch, now)

    with pytest.raises(DomainError) as bad_question:
        record_open_loss_answer(
            Member(system.member),
            system.tenant.pk,
            system.region.pk,
            plant.pk,
            incident_id=1,
            expected_revision=1,
            question="not_a_question",
        )
    assert bad_question.value.code == ErrorCode.INVALID_REQUEST

    # Zero queries when no active partial rows are passed
    with django_assert_num_queries(0):
        assert open_loss_states_for_incidents(plant, [], now) == {}

    # Constant 3 queries (revisions, answers, contradictions) regardless of open partial loss count
    one = create_partial(system, plant, date(2026, 12, 1), available_dc_mw=125.0)
    with django_assert_num_queries(3):
        states_one = open_loss_states_for_incidents(plant, [one], now)
    assert set(states_one) == {one.pk}

    many = [one] + [
        create_partial(
            system,
            plant,
            date(2026, 12, 2 + i),
            available_dc_mw=120.0 - i,
            title=f"Loss {i}",
        )
        for i in range(6)
    ]
    with django_assert_num_queries(3):
        states_many = open_loss_states_for_incidents(plant, many, now)
    assert set(states_many) == {row.pk for row in many}


@pytest.mark.django_db(transaction=True)
def test_still_open_response_and_list_rows_stay_on_their_own_revision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from threading import Event

    from pyracast.incidents import operations as incident_operations

    system = make_system(approved=True)
    plant = make_plant(system, tz=ISTANBUL)
    now = local_dt(date(2026, 12, 14), 10, 0, ISTANBUL)
    set_clock(monkeypatch, now - timedelta(days=1))
    incident = create_partial(system, plant, date(2026, 12, 8), available_dc_mw=120.0)
    set_clock(monkeypatch, now)
    rev1_snapshot = PlantIncident.objects.get(pk=incident.pk)

    answered = Event()
    edited = Event()
    original_record = incident_operations.record_open_loss_answer

    def record_then_pause(*args: Any, **kwargs: Any) -> Any:
        result = original_record(*args, **kwargs)
        answered.set()
        assert edited.wait(timeout=10)
        return result

    monkeypatch.setattr(incident_operations, "record_open_loss_answer", record_then_pause)

    def run_capacity_edit() -> tuple[int, dict[str, Any]]:
        connections.close_all()
        try:
            assert answered.wait(timeout=10)
            c = Client()
            c.force_login(system.member)
            res = c.put(
                f"{outages_url(system, plant)}{incident.pk}/",
                {
                    "expected_revision": 1,
                    "kind": "panels",
                    "title": "Panel repair",
                    "notes": "",
                    "starts_at": midnight(date(2026, 12, 8), ISTANBUL).isoformat(),
                    "ends_at": None,
                    "effect": "reduced_capacity",
                    "stations_out": [],
                    "available_dc_mw": 115.0,
                },
                content_type="application/json",
            )
            return res.status_code, res.json()
        finally:
            edited.set()
            connections.close_all()

    admin_client = Client()
    admin_client.force_login(system.member)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future_edit = pool.submit(run_capacity_edit)
        answer_response = admin_client.post(
            still_open_url(system, plant, incident.pk),
            {"expected_revision": 1, "question": "still_so", "previous_answer_id": None},
            content_type="application/json",
        )
        edit_status, edit_body = future_edit.result(timeout=15)

    assert edit_status == 200
    assert edit_body["revision"] == 2
    assert answer_response.status_code == 200
    body = answer_response.json()
    stored_answer = OpenLossAnswer.objects.get(revision__incident=incident)
    assert body["revision"] == 1
    assert body["available_dc_mw"] == 120.0
    assert body["open_loss_question"] is None
    assert body["open_loss_next_ask_on"] == "2026-12-21"
    assert body["open_loss_answer_id"] == stored_answer.pk

    live_rows = admin_client.get(outages_url(system, plant)).json()["results"]
    live = next(item for item in live_rows if item["id"] == incident.pk)
    assert live["revision"] == 2
    assert live["available_dc_mw"] == 115.0
    assert live["open_loss_question"] is None
    assert live["open_loss_next_ask_on"] == "2026-12-15"
    assert live["open_loss_answer_id"] is None
    set_clock(monkeypatch, now + timedelta(days=1))
    next_day = next(
        item
        for item in admin_client.get(outages_url(system, plant)).json()["results"]
        if item["id"] == incident.pk
    )
    assert next_day["open_loss_question"] == "still_so"
    set_clock(monkeypatch, now)

    # List and conflict serialization also bound evaluation to the supplied row's revision.
    rev1_states = open_loss_states_for_incidents(plant, [rev1_snapshot], now)
    assert rev1_states[incident.pk].kind is None
    assert rev1_states[incident.pk].next_ask_on == date(2026, 12, 21)
    assert rev1_states[incident.pk].latest_answer_id == stored_answer.pk


def test_the_page_names_who_recorded_an_open_loss_and_its_last_confirmation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system = make_system(approved=True)
    plant = make_plant(system)
    User.objects.filter(pk=system.member.pk).update(first_name="Ay\u015fe", last_name="Kaya")
    client = Client()
    client.force_login(system.member)
    set_clock(monkeypatch, local_dt(date(2026, 12, 13), 10, 0, ISTANBUL))
    recorded = create_partial(system, plant, date(2026, 12, 7))
    set_clock(monkeypatch, local_dt(date(2026, 12, 14), 10, 0, ISTANBUL))

    def shown() -> tuple[str | None, str | None]:
        row = client.get(outages_url(system, plant)).json()["results"][0]
        return row["open_loss_recorded_by"], row["open_loss_confirmed_on"]

    assert shown() == ("Ay\u015fe Kaya", None)
    client.post(
        still_open_url(system, plant, recorded.pk),
        {"expected_revision": 1, "question": "still_so", "previous_answer_id": None},
        content_type="application/json",
    )
    assert shown() == ("Ay\u015fe Kaya", "2026-12-14")
    client.post(
        f"{outages_url(system, plant)}{recorded.pk}/resolve/",
        {"expected_revision": 1, "ends_at": midnight(date(2026, 12, 14), ISTANBUL).isoformat()},
        content_type="application/json",
    )
    assert shown() == (None, None)
