from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from threading import Barrier, Event
from typing import Any

import pytest
from django.contrib.auth.models import User
from django.db import DatabaseError, IntegrityError, close_old_connections, connection, transaction
from django.test import Client

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import Membership, WorkspaceRole
from pyracast.accounts.operations import remove_workspace_member
from pyracast.incidents.acknowledgements import (
    AcknowledgementStatus,
    ImpactEstimate,
    ImpactInputs,
    acknowledge_incident,
    outage_acknowledgement_summaries,
)
from pyracast.incidents.models import (
    IncidentAcknowledgement,
    IncidentKind,
    IncidentRevision,
    OpenLossAnswer,
    OutageEffect,
    PlantIncident,
)
from pyracast.incidents.operations import (
    create_incident,
    finish_incident,
    record_open_loss_answer,
    return_stations,
    save_incident,
)
from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts.other_figure import strict_forecast_under_outages
from pyracast.method_forecasts.outage_impact import (
    estimate_incident_impact,
    read_impact_inputs,
)
from pyracast.method_forecasts.part_out import DayWithoutLosses
from pyracast.plants.capacity import Values
from pyracast.plants.models import (
    IssueVersionReason,
    MethodIssue,
    MethodIssueVersion,
    Plant,
    PlantMethodFacts,
)
from pyracast.plants.operations import create_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.shared_correction.part_out import WholeHour, WholePlantDay
from pyracast.trash import trash_region
from tests.support.budgets import assert_scale_invariant, query_budget
from tests.support.domain import NOW, System, make_system
from tests.support.immutable_rows import replace_rows
from tests.support.method_email import HOUR, TODAY, TOMORROW, issue
from tests.support.method_issues import enroll
from tests.support.support_visits import editing_on, operator_in_visit, support_headers

pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])


def _replace_issue(row: MethodIssue, **updates: Any) -> MethodIssue:
    data = {
        field.attname: getattr(row, field.attname)
        for field in MethodIssue._meta.concrete_fields
        if field.attname != "id"
    }
    data.update(updates)
    row.delete()
    return MethodIssue.objects.create(**data)


def _make_plant_and_facts(
    monkeypatch: pytest.MonkeyPatch,
    *,
    ac_mw: float = 10.0,
    dc_mw: float = 12.0,
    stations: int | None = 4,
    at: datetime = NOW,
) -> tuple[System, Plant, PlantMethodFacts]:
    monkeypatch.setattr("django.utils.timezone.now", lambda: at)
    system = make_system(approved=True)
    first_day = date(2025, 10, 23)
    plant = create_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(production_start=first_day, name="Anatolia PV"),
        Values(
            ac_mw,
            dc_mw,
            first_day,
            mounting_type="fixed",
        ),
    )
    facts = enroll(system, plant, monkeypatch, at=at)
    if stations is not None:
        from pyracast.plants.capacity import plant_capacity

        rev, cap_rows = plant_capacity(plant)
        client = Client()
        client.force_login(system.member)
        for extra in reversed(cap_rows[1:]):
            del_resp = client.post(
                f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}"
                f"/plants/{plant.pk}/capacity/",
                {"operation": "delete", "revision": rev, "entry": extra.entry},
                content_type="application/json",
            )
            assert del_resp.status_code == 200, del_resp.content
            rev += 1
        first = cap_rows[0]
        resp = client.post(
            f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}"
            f"/plants/{plant.pk}/capacity/",
            {
                "operation": "correct",
                "revision": rev,
                "entry": first.entry,
                "first_day": first.first_day.isoformat(),
                "dc_capacity_mw": dc_mw,
                "export_limit_mw": ac_mw,
                "inverter_station_count": stations,
            },
            content_type="application/json",
        )
        assert resp.status_code == 200, resp.content
    return system, plant, facts


def _ack_url(system: System, plant: Plant, incident_id: int) -> str:
    return (
        f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}"
        f"/plants/{plant.pk}/outages/{incident_id}/acknowledge/"
    )


def _history_url(system: System, plant: Plant, incident_id: int) -> str:
    return (
        f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}"
        f"/plants/{plant.pk}/outages/{incident_id}/acknowledgements/"
    )


def _list_url(system: System, query: str = "") -> str:
    base = f"/api/tenants/{system.tenant.pk}/outage-acknowledgements/"
    return f"{base}?{query}" if query else base


def _with_quarter_payload(row: MethodIssue, *, complete: bool = True) -> MethodIssue:
    assert row.payloads is not None
    hourly = row.payloads["60"]
    quarters: list[dict[str, Any]] = []
    for interval in hourly["intervals"]:
        start = datetime.fromisoformat(interval["start"])
        energy = interval["energy_mwh"]
        q_energy = None if energy is None else energy / 4.0
        for q in range(4):
            q_start = start + timedelta(minutes=15 * q)
            q_end = q_start + timedelta(minutes=15)
            quarters.append(
                {
                    "start": q_start.isoformat(),
                    "end": q_end.isoformat(),
                    "energy_mwh": q_energy,
                    "partial_energy_mwh": q_energy,
                    "mean_power_mw": None if q_energy is None else q_energy * 4.0,
                    "coverage_fraction": 1.0 if complete else 0.0,
                    "complete": complete,
                }
            )
    payloads = {
        **row.payloads,
        "15": {
            **hourly,
            "start": quarters[0]["start"],
            "end": quarters[-1]["end"],
            "resolution_minutes": 15,
            "intervals": quarters,
        },
    }
    return _replace_issue(row, payloads=payloads)


def _with_whole_plant_stage(row: MethodIssue, cap_mw: float) -> MethodIssue:
    assert row.steps is not None
    whole_day = WholePlantDay(
        cap_mw,
        tuple(WholeHour(step["power_mw"], ()) for step in row.steps),
    )
    stages = {"whole_plant": DayWithoutLosses(whole_day, (), 0.0).as_dict()}
    return _replace_issue(row, stages=stages)


def test_desk_acknowledgement_idempotency_localization_and_immutability(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant, facts = _make_plant_and_facts(monkeypatch)
    day_start = local_day_bounds(TOMORROW, system.region.timezone)[0]
    # 5 MW across hours 09:00-13:00 (4 daylight hours -> 20.0 MWh total, 10.0 MWh for 10:00-12:00).
    issue(facts, TOMORROW, NOW - HOUR, 5.0, daylight_hours=(9, 13))

    outage = create_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        kind=IncidentKind.MAINTENANCE,
        title="Planned transformer service",
        notes="Isolation switch at substation",
        starts_at=day_start + 10 * HOUR,
        ends_at=day_start + 12 * HOUR,
        effect=OutageEffect.PLANT_STOPPED,
        stations_out=[],
        available_dc_mw=None,
    )
    assert outage.planned is True

    viewer = User.objects.create_user(
        username="desk-trader", first_name="Deniz", last_name="Kaya", email="deniz@example.com"
    )
    Membership.objects.create(tenant=system.tenant, user=viewer, role=WorkspaceRole.VIEWER)

    viewer_client = Client()
    viewer_client.force_login(viewer)
    admin_client = Client()
    admin_client.force_login(system.member)

    # Appears in pending list with localized status labels in EN and TR.
    pending_tr = viewer_client.get(_list_url(system, "scope=pending"), HTTP_ACCEPT_LANGUAGE="tr")
    assert pending_tr.status_code == 200
    assert pending_tr.json()["count"] == 1
    item = pending_tr.json()["results"][0]
    assert item["incident_id"] == outage.pk
    assert item["plant_id"] == plant.pk
    assert item["plant_name"] == "Anatolia PV"
    assert item["planned"] is True
    assert item["acknowledgement_status"] == AcknowledgementStatus.PENDING
    assert item["acknowledgement_status_label"] == "Henüz kimse \u2018Gördüm\u2019 demedi"
    assert item["acknowledgement"] is None
    assert item["last_acknowledged_revision"] is None

    pending_en = viewer_client.get(_list_url(system, "scope=pending"), HTTP_ACCEPT_LANGUAGE="en")
    assert (
        pending_en.json()["results"][0]["acknowledgement_status_label"]
        == "No one has marked this seen yet"
    )

    # Viewer (trading desk) records "Gördüm" -> 10.0 MWh impact snapshot.
    first_resp = viewer_client.post(
        _ack_url(system, plant, outage.pk),
        {"expected_revision": 1},
        content_type="application/json",
    )
    assert first_resp.status_code == 200, first_resp.content
    first_body = first_resp.json()
    assert first_body["incident_id"] == outage.pk
    assert first_body["revision_acknowledged"] == 1
    assert first_body["acknowledged_by"] == {"name": "Deniz Kaya"}
    assert first_body["estimated_impact_mwh"] == pytest.approx(10.0)
    assert IncidentAcknowledgement.objects.count() == 1

    # Idempotent repeat by same user AND by admin -> exact same first desk receipt!
    repeat_same = viewer_client.post(
        _ack_url(system, plant, outage.pk),
        {"expected_revision": 1},
        content_type="application/json",
    )
    repeat_other = admin_client.post(
        _ack_url(system, plant, outage.pk),
        {"expected_revision": 1},
        content_type="application/json",
    )
    assert repeat_same.status_code == 200
    assert repeat_other.status_code == 200
    assert repeat_same.json() == first_body
    assert repeat_other.json() == first_body
    assert IncidentAcknowledgement.objects.count() == 1

    # Disappears from scope=pending, visible in scope=all with Turkish "Görüldü".
    assert viewer_client.get(_list_url(system, "scope=pending")).json()["count"] == 0
    all_tr = viewer_client.get(_list_url(system, "scope=all"), HTTP_ACCEPT_LANGUAGE="tr")
    assert all_tr.status_code == 200
    assert all_tr.json()["count"] == 1
    row_all = all_tr.json()["results"][0]
    assert row_all["acknowledgement_status"] == AcknowledgementStatus.ACKNOWLEDGED
    assert row_all["acknowledgement_status_label"] == "Görüldü"
    assert row_all["acknowledgement"] == first_body
    assert row_all["last_acknowledged_revision"] == 1

    # Database trigger refuses UPDATE (immutable audit receipt).
    ack_row = IncidentAcknowledgement.objects.get()
    with pytest.raises(DatabaseError, match="Recorded incident acknowledgements are immutable"):
        IncidentAcknowledgement.objects.filter(pk=ack_row.pk).update(estimated_impact_mwh=99.0)

    # Database check constraint refuses negative and infinite impact values.
    rev = IncidentRevision.objects.get(incident=outage, revision=1)
    rev2_outage = save_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        incident_id=outage.pk,
        expected_revision=1,
        kind=IncidentKind.MAINTENANCE,
        title="Extended service",
        notes="",
        starts_at=day_start + 10 * HOUR,
        ends_at=day_start + 13 * HOUR,
        effect=OutageEffect.PLANT_STOPPED,
        stations_out=[],
        available_dc_mw=None,
    )
    rev2 = IncidentRevision.objects.get(incident=rev2_outage, revision=2)
    assert rev.pk != rev2.pk
    for bad_value in (-0.1, float("inf"), float("nan")):
        with pytest.raises(IntegrityError), transaction.atomic():
            IncidentAcknowledgement.objects.create(
                revision=rev2,
                acknowledged_at=NOW,
                acknowledged_by=viewer,
                estimated_impact_mwh=bad_value,
            )


def test_edit_marks_ack_stale_history_preserves_revisions_and_closed_refuses_new_ack(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant, facts = _make_plant_and_facts(monkeypatch)
    day_start = local_day_bounds(TOMORROW, system.region.timezone)[0]
    issue(facts, TOMORROW, NOW - HOUR, 4.0, daylight_hours=(9, 14))

    outage = create_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        kind=IncidentKind.MAINTENANCE,
        title="Initial window",
        notes="",
        starts_at=day_start + 10 * HOUR,
        ends_at=day_start + 11 * HOUR,
        effect=OutageEffect.PLANT_STOPPED,
        stations_out=[],
        available_dc_mw=None,
    )
    client = Client()
    client.force_login(system.member)

    ack1 = client.post(
        _ack_url(system, plant, outage.pk),
        {"expected_revision": 1},
        content_type="application/json",
    )
    assert ack1.status_code == 200
    assert ack1.json()["estimated_impact_mwh"] == pytest.approx(4.0)

    # Edit outage hours (10:00-13:00 -> 12.0 MWh). Ack automatically becomes stale!
    save_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        incident_id=outage.pk,
        expected_revision=1,
        kind=IncidentKind.MAINTENANCE,
        title="Extended window",
        notes="Extra 2 hours",
        starts_at=day_start + 10 * HOUR,
        ends_at=day_start + 13 * HOUR,
        effect=OutageEffect.PLANT_STOPPED,
        stations_out=[],
        available_dc_mw=None,
    )

    pending_tr = client.get(_list_url(system, "scope=pending"), HTTP_ACCEPT_LANGUAGE="tr")
    assert pending_tr.status_code == 200
    assert pending_tr.json()["count"] == 1
    stale_row = pending_tr.json()["results"][0]
    assert stale_row["revision"] == 2
    assert stale_row["acknowledgement_status"] == AcknowledgementStatus.STALE
    assert stale_row["acknowledgement_status_label"] == "Görüldükten sonra değişti"
    assert stale_row["acknowledgement"] is None
    assert stale_row["last_acknowledged_revision"] == 1

    # Submitting stale expected_revision=1 fails with 409 and returns current revision 2.
    stale_post = client.post(
        _ack_url(system, plant, outage.pk),
        {"expected_revision": 1},
        content_type="application/json",
    )
    assert stale_post.status_code == 409
    assert stale_post.json()["code"] == "incident_revision_changed"
    assert stale_post.json()["current"]["revision"] == 2

    # Acknowledge rev 2 -> impact updates to 12.0 MWh.
    ack2 = client.post(
        _ack_url(system, plant, outage.pk),
        {"expected_revision": 2},
        content_type="application/json",
    )
    assert ack2.status_code == 200
    assert ack2.json()["revision_acknowledged"] == 2
    assert ack2.json()["estimated_impact_mwh"] == pytest.approx(12.0)

    # History returns rev 2 then rev 1 descending with structured fields and no raw snapshot.
    hist = client.get(_history_url(system, plant, outage.pk), HTTP_ACCEPT_LANGUAGE="en")
    assert hist.status_code == 200
    body = hist.json()
    assert body["incident_id"] == outage.pk
    assert body["revision"] == 2
    assert body["acknowledgement_status"] == AcknowledgementStatus.ACKNOWLEDGED
    assert body["acknowledgement_status_label"] == "Seen"
    assert [row["revision_acknowledged"] for row in body["results"]] == [2, 1]
    assert [row["estimated_impact_mwh"] for row in body["results"]] == [
        pytest.approx(12.0),
        pytest.approx(4.0),
    ]
    assert [row["title"] for row in body["results"]] == ["Extended window", "Initial window"]
    assert all("snapshot" not in row for row in body["results"])

    # Page > 1 on history still computes status from latest revision (not page 2).
    page2 = client.get(_history_url(system, plant, outage.pk) + "?page=2")
    assert page2.status_code == 404  # Only 2 items fit on page 1.

    # Naturally elapsed outage: idempotent re-ack for already-acknowledged rev 2 still returns 200!
    monkeypatch.setattr("django.utils.timezone.now", lambda: day_start + 15 * HOUR)
    still_idempotent = client.post(
        _ack_url(system, plant, outage.pk),
        {"expected_revision": 2},
        content_type="application/json",
    )
    assert still_idempotent.status_code == 200
    assert still_idempotent.json() == ack2.json()

    # Cancel outage (rev 3): removed from list, refuses new ack with 400 incident_closed.
    monkeypatch.setattr("django.utils.timezone.now", lambda: NOW)
    finish_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        incident_id=outage.pk,
        expected_revision=2,
        cancel=True,
    )
    assert client.get(_list_url(system, "scope=all")).json()["count"] == 0
    closed_post = client.post(
        _ack_url(system, plant, outage.pk),
        {"expected_revision": 3},
        content_type="application/json",
    )
    assert closed_post.status_code == 400
    assert closed_post.json()["code"] == "incident_closed"

    # History remains readable after cancellation (rev 3 unacked, rev 2 acked -> stale).
    cancelled_hist = client.get(_history_url(system, plant, outage.pk))
    assert cancelled_hist.status_code == 200
    assert cancelled_hist.json()["revision"] == 3
    assert cancelled_hist.json()["acknowledgement_status"] == AcknowledgementStatus.STALE
    assert len(cancelled_hist.json()["results"]) == 2


def test_open_loss_answer_preserves_ack_and_partial_station_return_invalidates_ack(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    earlier = NOW - timedelta(days=2)
    system, plant, _facts = _make_plant_and_facts(monkeypatch, at=earlier)
    outage = create_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        kind=IncidentKind.INVERTER,
        title="Stations 1 and 2 offline",
        notes="",
        starts_at=earlier - HOUR,
        ends_at=None,
        effect=OutageEffect.STATIONS_OUT,
        stations_out=[1, 2],
        available_dc_mw=None,
    )
    monkeypatch.setattr("django.utils.timezone.now", lambda: NOW)
    client = Client()
    client.force_login(system.member)

    # Open-ended outage -> estimated_impact_mwh is honestly None.
    ack = client.post(
        _ack_url(system, plant, outage.pk),
        {"expected_revision": 1},
        content_type="application/json",
    )
    assert ack.status_code == 200
    assert ack.json()["estimated_impact_mwh"] is None

    # Recording an OpenLossAnswer ("still_so") does NOT bump revision -> ack stays valid!
    record_open_loss_answer(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        incident_id=outage.pk,
        expected_revision=1,
        question="still_so",
    )
    assert OpenLossAnswer.objects.count() == 1
    assert client.get(_list_url(system, "scope=pending")).json()["count"] == 0

    # Partial return of station 1 bumps revision to 2 -> ack becomes stale!
    return_stations(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        incident_id=outage.pk,
        expected_revision=1,
        ends_at=NOW - HOUR,
        stations_back=[1],
    )
    pending = client.get(_list_url(system, "scope=pending")).json()
    assert pending["count"] == 1
    assert pending["results"][0]["incident_id"] == outage.pk
    assert pending["results"][0]["revision"] == 2
    assert pending["results"][0]["acknowledgement_status"] == AcknowledgementStatus.STALE


def test_estimated_impact_mwh_honesty_across_forecast_and_outage_shapes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant, facts = _make_plant_and_facts(monkeypatch, ac_mw=10.0, dc_mw=12.0, stations=4)
    day_start = local_day_bounds(TOMORROW, system.region.timezone)[0]
    row = issue(facts, TOMORROW, NOW - HOUR, 8.0, daylight_hours=(9, 13))
    row = _with_quarter_payload(row)
    row = _with_whole_plant_stage(row, cap_mw=10.0)

    # 1. Nighttime full stop (02:00-04:00, 0 MWh forecast) -> proven 0.0 (not None).
    night_stop = create_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        kind=IncidentKind.MAINTENANCE,
        title="Night maintenance",
        notes="",
        starts_at=day_start + 2 * HOUR,
        ends_at=day_start + 4 * HOUR,
        effect=OutageEffect.PLANT_STOPPED,
        stations_out=[],
        available_dc_mw=None,
    )
    assert estimate_incident_impact(plant, night_stop, NOW).impact_mwh == 0.0

    # 2. Partial outage (1 of 4 stations out for 2 daylight hours -> 25% of 8 MW * 2h = 4.0 MWh).
    partial = create_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        kind=IncidentKind.INVERTER,
        title="Station 1 down",
        notes="",
        starts_at=day_start + 9 * HOUR,
        ends_at=day_start + 11 * HOUR,
        effect=OutageEffect.STATIONS_OUT,
        stations_out=[1],
        available_dc_mw=None,
    )
    partial_est = estimate_incident_impact(plant, partial, NOW)
    assert partial_est.impact_mwh == pytest.approx(4.0)

    # 3. Sub-hourly outage (09:00-09:30 with 15-min payload -> 0.5h * 8 MW = 4.0 MWh if full stop,
    #    or 09:00-10:00 full stop overlapping partial 09:00-11:00 -> marginal stop loss on top of
    #    partial is 6.0 MWh, NOT 8.0 MWh!).
    overlap_stop = create_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        kind=IncidentKind.GRID,
        title="Feeder trip during station work",
        notes="",
        starts_at=day_start + 9 * HOUR,
        ends_at=day_start + 10 * HOUR,
        effect=OutageEffect.PLANT_STOPPED,
        stations_out=[],
        available_dc_mw=None,
    )
    # Without overlap_stop, 09:00-10:00 produces 6.0 MWh (3/4 of 8 MW); with it, 0 MWh -> 6.0 MWh.
    assert estimate_incident_impact(plant, overlap_stop, NOW).impact_mwh == pytest.approx(6.0)
    # Marginal impact of `partial` while 09:00-10:00 is stopped is only 10:00-11:00 (2.0 MWh).
    assert estimate_incident_impact(plant, partial, NOW).impact_mwh == pytest.approx(2.0)

    # 4. Multi-day outage extending into day without forecast -> None (never partial-horizon sum!).
    day_after = TOMORROW + timedelta(days=1)
    day_after_start = local_day_bounds(day_after, system.region.timezone)[0]
    multi_day = create_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        kind=IncidentKind.MAINTENANCE,
        title="Two-day work",
        notes="",
        starts_at=day_start + 12 * HOUR,
        ends_at=day_after_start + 12 * HOUR,
        effect=OutageEffect.PLANT_STOPPED,
        stations_out=[],
        available_dc_mw=None,
    )
    assert estimate_incident_impact(plant, multi_day, NOW).impact_mwh is None

    # Once day_after also gets a forecast, multi-day impact sums cleanly across both days!
    row2 = issue(facts, day_after, NOW - HOUR, 6.0, daylight_hours=(9, 13))
    _with_whole_plant_stage(row2, cap_mw=10.0)
    # TOMORROW 12:00-13:00 (8.0 MWh) + day_after 09:00-12:00 (3 * 6.0 = 18.0 MWh) = 26.0 MWh.
    assert estimate_incident_impact(plant, multi_day, NOW).impact_mwh == pytest.approx(26.0)

    # 5. OutageEffect.UNKNOWN -> None, AND overlapping UNKNOWN makes co-occurring outage -> None.
    unknown_outage = create_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        kind=IncidentKind.OTHER,
        title="Unconfirmed breaker",
        notes="",
        starts_at=NOW - 2 * HOUR,
        ends_at=NOW - HOUR,
        effect=OutageEffect.UNKNOWN,
        stations_out=[],
        available_dc_mw=None,
    )
    assert estimate_incident_impact(plant, unknown_outage, NOW).impact_mwh is None
    assert read_impact_inputs(plant, unknown_outage, NOW).issue_versions == ()

    # 6. Partial outage without DayWithoutLosses stages -> None.
    row = _replace_issue(row, stages=None)
    assert estimate_incident_impact(plant, partial, NOW).impact_mwh is None

    # Restore stages, then test capacity mismatch after forecast issued -> None.
    row = _with_whole_plant_stage(row, cap_mw=10.0)
    from pyracast.plants.capacity import plant_capacity

    cap_rev, cap_rows = plant_capacity(plant)
    admin_client = Client()
    admin_client.force_login(system.member)
    cap_resp = admin_client.post(
        f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}/capacity/",
        {
            "operation": "correct",
            "revision": cap_rev,
            "entry": cap_rows[0].entry,
            "first_day": cap_rows[0].first_day.isoformat(),
            "dc_capacity_mw": 14.0,
            "export_limit_mw": 10.0,
            "inverter_station_count": 4,
        },
        content_type="application/json",
    )
    assert cap_resp.status_code == 200, cap_resp.content
    assert estimate_incident_impact(plant, partial, NOW).impact_mwh is None


def test_sub_hourly_and_edge_branches_of_outage_impact(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    day_start = local_day_bounds(TODAY, "Europe/Istanbul")[0]
    noon = day_start + 12 * HOUR
    system, plant, facts = _make_plant_and_facts(
        monkeypatch, ac_mw=10.0, dc_mw=12.0, stations=4, at=day_start + 4 * HOUR
    )
    monkeypatch.setattr("django.utils.timezone.now", lambda: noon)
    row = issue(facts, TODAY, day_start + 5 * HOUR, 8.0, daylight_hours=(9, 13))

    # Past sub-hourly full stop (09:15-09:45 -> 30 minutes = 4.0 MWh).
    sub_stop = create_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        kind=IncidentKind.FAULT,
        title="Half-hour trip",
        notes="",
        starts_at=day_start + 9 * HOUR + timedelta(minutes=15),
        ends_at=day_start + 9 * HOUR + timedelta(minutes=45),
        effect=OutageEffect.PLANT_STOPPED,
        stations_out=[],
        available_dc_mw=None,
    )
    # Without 15-min payload -> None!
    assert estimate_incident_impact(plant, sub_stop, noon).impact_mwh is None

    # With 15-min payload -> 4.0 MWh!
    row = _with_quarter_payload(row)
    assert estimate_incident_impact(plant, sub_stop, noon).impact_mwh == pytest.approx(4.0)

    # Payload missing "60" -> None!
    hour_stop = create_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        kind=IncidentKind.FAULT,
        title="Whole hour trip",
        notes="",
        starts_at=day_start + 10 * HOUR,
        ends_at=day_start + 11 * HOUR,
        effect=OutageEffect.PLANT_STOPPED,
        stations_out=[],
        available_dc_mw=None,
    )
    assert row.payloads is not None
    saved_60 = row.payloads["60"]
    row = _replace_issue(row, payloads={"15": row.payloads["15"]})
    assert estimate_incident_impact(plant, hour_stop, noon).impact_mwh is None

    # Incomplete 15-min intervals -> None!
    row = _replace_issue(row, payloads={"60": saved_60})
    row = _with_quarter_payload(row, complete=False)
    assert estimate_incident_impact(plant, sub_stop, noon).impact_mwh is None

    # MethodIssueVersion overrides base MethodIssue and is tracked in ImpactInputs.
    fresh = issue(facts, TOMORROW, noon - HOUR, 5.0, daylight_hours=(9, 13))
    assert fresh.payloads is not None
    ver_payloads = {
        "60": {
            **fresh.payloads["60"],
            "intervals": [
                {
                    **interval,
                    "energy_mwh": (
                        None if interval["energy_mwh"] is None else interval["energy_mwh"] * 2.0
                    ),
                    "partial_energy_mwh": (
                        None if interval["energy_mwh"] is None else interval["energy_mwh"] * 2.0
                    ),
                    "mean_power_mw": (
                        None if interval["energy_mwh"] is None else interval["energy_mwh"] * 2.0
                    ),
                }
                for interval in fresh.payloads["60"]["intervals"]
            ],
        }
    }
    ver_steps = [{**step, "power_mw": step["power_mw"] * 2.0} for step in (fresh.steps or [])]
    version = MethodIssueVersion.objects.create(
        issue=fresh,
        plant=plant,
        capacity=fresh.capacity,
        version_number=1,
        call_fingerprint="a" * 64,
        day_fingerprint="b" * 64,
        incident_revision_ids=[],
        reason=IssueVersionReason.OUTAGE_RECORD,
        calculated_at=noon - timedelta(minutes=10),
        committed_at=noon - timedelta(minutes=5),
        inputs={},
        diagnostics={},
        payloads=ver_payloads,
        steps=ver_steps,
    )
    tmr_start = local_day_bounds(TOMORROW, system.region.timezone)[0]
    tmr_stop = create_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        kind=IncidentKind.MAINTENANCE,
        title="Tomorrow maintenance",
        notes="",
        starts_at=tmr_start + 10 * HOUR,
        ends_at=tmr_start + 11 * HOUR,
        effect=OutageEffect.PLANT_STOPPED,
        stations_out=[],
        available_dc_mw=None,
    )
    est = estimate_incident_impact(plant, tmr_stop, noon)
    assert est.impact_mwh == pytest.approx(10.0)
    assert est.inputs.issue_versions == ((fresh.pk, version.pk),)
    assert read_impact_inputs(plant, tmr_stop, noon) == est.inputs

    # Target revision not yet known at earlier `as_of` -> None.
    monkeypatch.setattr("django.utils.timezone.now", lambda: noon + timedelta(minutes=10))
    later_stop = create_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        kind=IncidentKind.MAINTENANCE,
        title="Created after as_of",
        notes="",
        starts_at=tmr_start + 12 * HOUR,
        ends_at=tmr_start + 13 * HOUR,
        effect=OutageEffect.PLANT_STOPPED,
        stations_out=[],
        available_dc_mw=None,
    )
    assert (
        estimate_incident_impact(plant, later_stop, noon + timedelta(minutes=5)).impact_mwh is None
    )
    monkeypatch.setattr("django.utils.timezone.now", lambda: noon)

    # strict_forecast_under_outages returns None for unknown_impact stop scenario.
    from pyracast.incidents.evidence import incident_evidence

    unknown_inc = create_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        kind=IncidentKind.OTHER,
        title="Unknown today",
        notes="",
        starts_at=day_start + 11 * HOUR,
        ends_at=day_start + 12 * HOUR,
        effect=OutageEffect.UNKNOWN,
        stations_out=[],
        available_dc_mw=None,
    )
    unknown_evidence = incident_evidence(
        IncidentRevision.objects.get(incident=unknown_inc, revision=1)
    )
    fresh_today = issue(facts, TODAY, noon - HOUR, 5.0, daylight_hours=(9, 13))
    assert (
        strict_forecast_under_outages(
            fresh_today,
            None,
            losses=(),
            stops=(unknown_evidence,),
            resolution_minutes=60,
            now=noon,
        )
        is None
    )


def test_concurrent_double_ack_and_concurrent_edit_races_on_real_postgres(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant, facts = _make_plant_and_facts(monkeypatch)
    day_start = local_day_bounds(TOMORROW, system.region.timezone)[0]
    issue(facts, TOMORROW, NOW - HOUR, 5.0, daylight_hours=(9, 13))

    outage = create_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        kind=IncidentKind.MAINTENANCE,
        title="Concurrent test",
        notes="",
        starts_at=day_start + 10 * HOUR,
        ends_at=day_start + 12 * HOUR,
        effect=OutageEffect.PLANT_STOPPED,
        stations_out=[],
        available_dc_mw=None,
    )
    viewer = User.objects.create_user(
        username="concurrent-trader", first_name="Ece", last_name="Yilmaz"
    )
    Membership.objects.create(tenant=system.tenant, user=viewer, role=WorkspaceRole.VIEWER)

    # 1. Two workspace members click "Gördüm" simultaneously on rev 1 -> single row, both succeed.
    barrier = Barrier(2)

    def do_ack(user: User) -> tuple[int, str, float | None]:
        close_old_connections()
        try:
            barrier.wait(timeout=5)
            ack = acknowledge_incident(
                Member(user),
                system.tenant.pk,
                system.region.pk,
                plant.pk,
                incident_id=outage.pk,
                expected_revision=1,
                estimate_impact=estimate_incident_impact,
                read_impact_inputs=read_impact_inputs,
            )
            return ack.pk, ack.acknowledged_by.username, ack.estimated_impact_mwh
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(do_ack, system.member)
        f2 = pool.submit(do_ack, viewer)
        r1, r2 = f1.result(timeout=15), f2.result(timeout=15)
    assert r1 == r2
    assert r1[2] == pytest.approx(10.0)
    assert IncidentAcknowledgement.objects.filter(revision__incident=outage).count() == 1

    # 2. Concurrent edit wins before ack -> ack gets 409 StaleIncidentError.
    outage2 = create_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        kind=IncidentKind.MAINTENANCE,
        title="Race edit vs ack",
        notes="",
        starts_at=day_start + 14 * HOUR,
        ends_at=day_start + 15 * HOUR,
        effect=OutageEffect.PLANT_STOPPED,
        stations_out=[],
        available_dc_mw=None,
    )
    entered_preview = Event()
    edit_done = Event()

    def paused_estimate(p: Plant, row: PlantIncident, as_of: datetime) -> ImpactEstimate:
        est = estimate_incident_impact(p, row, as_of)
        entered_preview.set()
        assert edit_done.wait(timeout=10)
        return est

    def run_edit() -> None:
        close_old_connections()
        try:
            assert entered_preview.wait(timeout=10)
            save_incident(
                Member(system.member),
                system.tenant.pk,
                system.region.pk,
                plant.pk,
                incident_id=outage2.pk,
                expected_revision=1,
                kind=IncidentKind.MAINTENANCE,
                title="Edited before ack",
                notes="",
                starts_at=day_start + 14 * HOUR,
                ends_at=day_start + 16 * HOUR,
                effect=OutageEffect.PLANT_STOPPED,
                stations_out=[],
                available_dc_mw=None,
            )
            edit_done.set()
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=1) as pool:
        editor = pool.submit(run_edit)
        from pyracast.incidents.operations import StaleIncidentError

        with pytest.raises(StaleIncidentError) as exc_info:
            acknowledge_incident(
                Member(viewer),
                system.tenant.pk,
                system.region.pk,
                plant.pk,
                incident_id=outage2.pk,
                expected_revision=1,
                estimate_impact=paused_estimate,
                read_impact_inputs=read_impact_inputs,
            )
        editor.result(timeout=15)
    assert exc_info.value.current.revision == 2
    assert not IncidentAcknowledgement.objects.filter(revision__incident=outage2).exists()


def test_lock_free_impact_recheck_retry_and_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant, _facts = _make_plant_and_facts(monkeypatch)
    day_start = local_day_bounds(TOMORROW, system.region.timezone)[0]
    outage = create_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        kind=IncidentKind.MAINTENANCE,
        title="Retry test",
        notes="",
        starts_at=day_start + 10 * HOUR,
        ends_at=day_start + 11 * HOUR,
        effect=OutageEffect.PLANT_STOPPED,
        stations_out=[],
        available_dc_mw=None,
    )
    rev1 = IncidentRevision.objects.get(incident=outage, revision=1)
    stale_inputs = ImpactInputs(rev1.pk, plant.current_configuration_id, None, None, (), (rev1.pk,))
    fresh_inputs = ImpactInputs(
        rev1.pk, plant.current_configuration_id, None, None, ((1, None),), (rev1.pk,)
    )
    calls = 0

    def changing_estimate(_p: Plant, _r: PlantIncident, as_of: datetime) -> ImpactEstimate:
        nonlocal calls
        calls += 1
        return ImpactEstimate(
            7.5 if calls == 2 else 5.0, fresh_inputs if calls == 2 else stale_inputs, as_of
        )

    ack = acknowledge_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        incident_id=outage.pk,
        expected_revision=1,
        estimate_impact=changing_estimate,
        read_impact_inputs=lambda _p, _r, _t: fresh_inputs,
    )
    assert calls == 2
    assert ack.estimated_impact_mwh == pytest.approx(7.5)

    # If inputs keep changing on retry too -> falls back honestly to None without failing.
    outage2 = create_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        kind=IncidentKind.MAINTENANCE,
        title="Fallback test",
        notes="",
        starts_at=day_start + 12 * HOUR,
        ends_at=day_start + 13 * HOUR,
        effect=OutageEffect.PLANT_STOPPED,
        stations_out=[],
        available_dc_mw=None,
    )
    counter = 0

    def always_mismatched(_p: Plant, _r: PlantIncident, _t: datetime) -> ImpactInputs:
        nonlocal counter
        counter += 1
        return ImpactInputs(counter, None, None, None, (), ())

    ack2 = acknowledge_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        incident_id=outage2.pk,
        expected_revision=1,
        estimate_impact=lambda _p, _r, as_of: ImpactEstimate(3.0, stale_inputs, as_of),
        read_impact_inputs=always_mismatched,
    )
    assert ack2.estimated_impact_mwh is None

    # Without an estimator callback at all -> records None directly.
    outage3 = create_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        kind=IncidentKind.MAINTENANCE,
        title="No estimator test",
        notes="",
        starts_at=day_start + 14 * HOUR,
        ends_at=day_start + 15 * HOUR,
        effect=OutageEffect.PLANT_STOPPED,
        stations_out=[],
        available_dc_mw=None,
    )
    ack3 = acknowledge_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        incident_id=outage3.pk,
        expected_revision=1,
    )
    assert ack3.estimated_impact_mwh is None


def test_tenancy_support_visit_trashed_region_and_membership_removal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system_a, plant_a, _ = _make_plant_and_facts(monkeypatch)
    system_b = make_system(approved=True, label="tenant-b")
    day_start = local_day_bounds(TOMORROW, system_a.region.timezone)[0]
    outage_a = create_incident(
        Member(system_a.member),
        system_a.tenant.pk,
        system_a.region.pk,
        plant_a.pk,
        kind=IncidentKind.MAINTENANCE,
        title="Tenant A maintenance",
        notes="",
        starts_at=day_start + 10 * HOUR,
        ends_at=day_start + 12 * HOUR,
        effect=OutageEffect.PLANT_STOPPED,
        stations_out=[],
        available_dc_mw=None,
    )

    # Tenant B member cannot list, inspect history, or acknowledge Tenant A's outage.
    client_b = Client()
    client_b.force_login(system_b.member)
    assert client_b.get(_list_url(system_a)).status_code == 403
    assert client_b.get(_history_url(system_a, plant_a, outage_a.pk)).status_code == 403
    assert (
        client_b.post(
            _ack_url(system_a, plant_a, outage_a.pk),
            {"expected_revision": 1},
            content_type="application/json",
        ).status_code
        == 403
    )
    assert client_b.get(_list_url(system_b)).json()["count"] == 0

    # Support visit can read list and history, but is refused on POST acknowledge.
    support_client, visit = operator_in_visit(system_a.tenant)
    editing_on(support_client, visit)
    headers = support_headers(support_client, visit)
    assert support_client.get(_list_url(system_a), headers=headers).status_code == 200
    assert (
        support_client.get(
            _history_url(system_a, plant_a, outage_a.pk), headers=headers
        ).status_code
        == 200
    )
    refused = support_client.post(
        _ack_url(system_a, plant_a, outage_a.pk),
        {"expected_revision": 1},
        content_type="application/json",
        headers=headers,
    )
    assert refused.status_code == 403
    assert refused.json()["code"] == "permission_denied"

    # Removed member gets 403.
    removed_user = User.objects.create_user(username="former-desk")
    Membership.objects.create(tenant=system_a.tenant, user=removed_user, role=WorkspaceRole.VIEWER)
    remove_workspace_member(Member(system_a.member), system_a.tenant.pk, removed_user.pk)
    removed_client = Client()
    removed_client.force_login(removed_user)
    assert (
        removed_client.post(
            _ack_url(system_a, plant_a, outage_a.pk),
            {"expected_revision": 1},
            content_type="application/json",
        ).status_code
        == 403
    )

    # Trashed region's outages disappear from list and return 404 on ack/history.
    trash_region(Member(system_a.member), system_a.tenant.pk, system_a.region.pk)
    client_a = Client()
    client_a.force_login(system_a.member)
    assert client_a.get(_list_url(system_a, "scope=all")).json()["count"] == 0
    assert client_a.get(_history_url(system_a, plant_a, outage_a.pk)).status_code == 404
    assert (
        client_a.post(
            _ack_url(system_a, plant_a, outage_a.pk),
            {"expected_revision": 1},
            content_type="application/json",
        ).status_code
        == 404
    )


def test_list_and_history_query_budgets_are_scale_invariant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant, _ = _make_plant_and_facts(monkeypatch)
    day_start = local_day_bounds(TOMORROW, system.region.timezone)[0]
    client = Client()
    client.force_login(system.member)
    assert client.get("/api/session/").status_code == 200
    created: list[PlantIncident] = []

    def seed(count: int) -> None:
        while len(created) < count:
            idx = len(created)
            outage = create_incident(
                Member(system.member),
                system.tenant.pk,
                system.region.pk,
                plant.pk,
                kind=IncidentKind.MAINTENANCE,
                title=f"Maintenance {idx}",
                notes="",
                starts_at=day_start + (idx * 2) * HOUR,
                ends_at=day_start + (idx * 2 + 1) * HOUR,
                effect=OutageEffect.PLANT_STOPPED,
                stations_out=[],
                available_dc_mw=None,
            )
            created.append(outage)

    def read_pending() -> object:
        with query_budget(22):
            resp = client.get(_list_url(system, "scope=pending"))
        assert resp.status_code == 200
        return resp

    assert_scale_invariant(seed, read_pending, small=1, large=6)

    # Acknowledge one outage across multiple revisions and verify history query budget.
    target = created[0]
    for rev in range(1, 5):
        acknowledge_incident(
            Member(system.member),
            system.tenant.pk,
            system.region.pk,
            plant.pk,
            incident_id=target.pk,
            expected_revision=rev,
        )
        if rev < 4:
            save_incident(
                Member(system.member),
                system.tenant.pk,
                system.region.pk,
                plant.pk,
                incident_id=target.pk,
                expected_revision=rev,
                kind=IncidentKind.MAINTENANCE,
                title=f"Revision {rev + 1}",
                notes="",
                starts_at=target.starts_at,
                ends_at=target.ends_at,
                effect=OutageEffect.PLANT_STOPPED,
                stations_out=[],
                available_dc_mw=None,
            )

    with query_budget(22):
        hist_resp = client.get(_history_url(system, plant, target.pk))
    assert hist_resp.status_code == 200
    assert hist_resp.json()["count"] == 4


def test_outage_impact_defensive_honesty_guards(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from pyracast.method_forecasts import other_figure, outage_impact

    day_start = local_day_bounds(TODAY, "Europe/Istanbul")[0]
    day_end = local_day_bounds(TODAY, "Europe/Istanbul")[1]
    noon = day_start + 12 * HOUR
    system, plant, facts = _make_plant_and_facts(
        monkeypatch, ac_mw=10.0, dc_mw=12.0, stations=4, at=noon
    )
    row = issue(facts, TODAY, day_start + 5 * HOUR, 8.0, daylight_hours=(9, 13))
    row = _with_whole_plant_stage(row, cap_mw=10.0)

    # _interval_deltas rejects missing/empty tiling, shifted timestamps, bad dates,
    # incomplete intervals, and negative energy (never producing fake 0 MWh!).
    assert (
        outage_impact._interval_deltas({"intervals": []}, {"intervals": []}, day_start, day_end, 60)
        is None
    )
    valid_24 = [
        {
            "start": (day_start + i * HOUR).isoformat(),
            "end": (day_start + (i + 1) * HOUR).isoformat(),
            "complete": True,
            "energy_mwh": 5.0,
        }
        for i in range(24)
    ]
    assert (
        outage_impact._interval_deltas(
            {"intervals": valid_24[:23]}, {"intervals": valid_24[:23]}, day_start, day_end, 60
        )
        is None
    )
    bad_ts = [{**valid_24[0], "start": "not-a-timestamp"}, *valid_24[1:]]
    assert (
        outage_impact._interval_deltas(
            {"intervals": bad_ts}, {"intervals": valid_24}, day_start, day_end, 60
        )
        is None
    )
    shifted = [{**valid_24[0], "end": (day_start + 2 * HOUR).isoformat()}, *valid_24[1:]]
    assert (
        outage_impact._interval_deltas(
            {"intervals": shifted}, {"intervals": valid_24}, day_start, day_end, 60
        )
        is None
    )
    incomplete = [{**valid_24[0], "complete": False}, *valid_24[1:]]
    assert (
        outage_impact._interval_deltas(
            {"intervals": incomplete}, {"intervals": valid_24}, day_start, day_end, 60
        )
        is None
    )
    negative = [{**valid_24[0], "energy_mwh": -1.0}, *valid_24[1:]]
    assert (
        outage_impact._interval_deltas(
            {"intervals": negative}, {"intervals": valid_24}, day_start, day_end, 60
        )
        is None
    )

    # Overlapping UNKNOWN outage on the same hours makes a partial outage's impact None.
    partial = create_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        kind=IncidentKind.INVERTER,
        title="Station 1 down",
        notes="",
        starts_at=day_start + 9 * HOUR,
        ends_at=day_start + 11 * HOUR,
        effect=OutageEffect.STATIONS_OUT,
        stations_out=[1],
        available_dc_mw=None,
    )
    unknown = create_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        kind=IncidentKind.OTHER,
        title="Unknown overlapping fault",
        notes="",
        starts_at=day_start + 10 * HOUR,
        ends_at=day_start + 11 * HOUR,
        effect=OutageEffect.UNKNOWN,
        stations_out=[],
        available_dc_mw=None,
    )
    assert estimate_incident_impact(plant, partial, noon).impact_mwh is None

    # Cancel unknown so partial becomes measurable again, then test strict helper returning None,
    # corrupted stage length returning None instead of 500, and negative delta warning.
    finish_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        incident_id=unknown.pk,
        expected_revision=1,
        cancel=True,
    )
    with monkeypatch.context() as patch:
        patch.setattr(outage_impact, "strict_forecast_under_outages", lambda *_a, **_kw: None)
        assert estimate_incident_impact(plant, partial, noon).impact_mwh is None

    with monkeypatch.context() as patch:
        patch.setattr(outage_impact, "_day_impact_deltas", lambda *_a, **_kw: [-1.5])
        with caplog.at_level("WARNING"):
            assert estimate_incident_impact(plant, partial, noon).impact_mwh is None
        assert "outage_impact_negative" in caplog.text

    # Corrupted 23-element whole_plant stage returns None with warning (never 500!).
    assert row.stages is not None
    corrupted_whole = {
        **row.stages["whole_plant"],
        "whole_mw": row.stages["whole_plant"]["whole_mw"][:23],
        "uncapped_mw": row.stages["whole_plant"]["uncapped_mw"][:23],
    }
    bad_row = _replace_issue(row, stages={"whole_plant": corrupted_whole})
    assert estimate_incident_impact(plant, partial, noon).impact_mwh is None
    # Restore valid row for strict_forecast_under_outages check.
    row = _with_whole_plant_stage(bad_row, cap_mw=10.0)

    # strict_forecast_under_outages returns None when stop scenario drops daylight energy to None.
    from pyracast.incidents.evidence import incident_evidence

    stop = create_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        kind=IncidentKind.FAULT,
        title="Stop",
        notes="",
        starts_at=day_start + 9 * HOUR,
        ends_at=day_start + 10 * HOUR,
        effect=OutageEffect.PLANT_STOPPED,
        stations_out=[],
        available_dc_mw=None,
    )
    stop_ev = incident_evidence(IncidentRevision.objects.get(incident=stop, revision=1))
    with monkeypatch.context() as patch:
        patch.setattr(
            other_figure,
            "_under_outages",
            lambda *_a, **_kw: (
                {"daylight": {"energy_mwh": 10.0}},
                {"status": "estimated", "result": {"daylight": {"energy_mwh": None}}},
            ),
        )
        assert (
            strict_forecast_under_outages(
                row,
                None,
                losses=(),
                stops=(stop_ev,),
                resolution_minutes=60,
                now=noon,
            )
            is None
        )


def test_review_regressions_delivery_cutoff_full_stop_capacity_answered_and_subhourly_grid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from decimal import Decimal

    from pyracast.plants.models import (
        MeasurementBasis,
        ObservationQuality,
        PlantConfiguration,
        ProductionObservation,
    )
    from pyracast.regions.models import Region

    day_start = local_day_bounds(TODAY, "Europe/Istanbul")[0]
    noon = day_start + 12 * HOUR
    system, plant, facts = _make_plant_and_facts(
        monkeypatch, ac_mw=10.0, dc_mw=12.0, stations=4, at=day_start + 4 * HOUR
    )
    monkeypatch.setattr("django.utils.timezone.now", lambda: noon)
    # 1. Delivery cutoff hides tomorrow's forecast -> estimated_impact_mwh MUST be None!
    tmr_start = local_day_bounds(TOMORROW, system.region.timezone)[0]
    tmr_issue = issue(facts, TOMORROW, noon - HOUR, 6.0, daylight_hours=(9, 13))
    tmr_stop = create_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        kind=IncidentKind.MAINTENANCE,
        title="Tomorrow hidden stop",
        notes="",
        starts_at=tmr_start + 10 * HOUR,
        ends_at=tmr_start + 11 * HOUR,
        effect=OutageEffect.PLANT_STOPPED,
        stations_out=[],
        available_dc_mw=None,
    )
    assert estimate_incident_impact(plant, tmr_stop, noon).impact_mwh == pytest.approx(6.0)
    Region.objects.filter(pk=system.region.pk).update(delivery_ends_at=day_start)
    plant.region.refresh_from_db()
    assert estimate_incident_impact(plant, tmr_stop, noon).impact_mwh is None
    assert read_impact_inputs(plant, tmr_stop, noon).shown_through == TODAY
    # Restore delivery for subsequent checks.
    Region.objects.filter(pk=system.region.pk).update(delivery_ends_at=None)
    plant.region.refresh_from_db()

    # 2. Meter-answered planned stop: planned 10:00-12:00 today (5 MW/h), valid meter reading
    #    proves production during 10:00-11:00 -> only 11:00-12:00 (5.0 MWh, NOT 10.0 MWh) counts!
    today_issue = issue(facts, TODAY, day_start + 5 * HOUR, 5.0, daylight_hours=(9, 13))
    monkeypatch.setattr("django.utils.timezone.now", lambda: day_start + 8 * HOUR)
    planned_stop = create_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        kind=IncidentKind.MAINTENANCE,
        title="Planned 10-12",
        notes="",
        starts_at=day_start + 10 * HOUR,
        ends_at=day_start + 12 * HOUR,
        effect=OutageEffect.PLANT_STOPPED,
        stations_out=[],
        available_dc_mw=None,
    )
    assert planned_stop.planned is True
    assert plant.current_configuration is not None
    ProductionObservation.objects.create(
        plant=plant,
        configuration=plant.current_configuration,
        measurement_basis=plant.current_configuration.measurement_basis,
        starts_at=day_start + 10 * HOUR,
        ends_at=day_start + 11 * HOUR,
        energy_mwh=Decimal("4.5"),
        quality=ObservationQuality.VALID,
        source="meter",
        recorded_by=system.member,
    )
    monkeypatch.setattr(
        "django.utils.timezone.now", lambda: day_start + 11 * HOUR + timedelta(minutes=15)
    )
    check_at = day_start + 11 * HOUR + timedelta(minutes=15)
    assert estimate_incident_impact(plant, planned_stop, check_at).impact_mwh == pytest.approx(5.0)
    assert read_impact_inputs(plant, planned_stop, check_at).answered_spans

    # 3. Overlapping sub-hourly full stop + non-binding grid limit (8 MW on quarters [2,3,5,6] MW)
    #    must evaluate both scenarios at 15-min resolution -> exact 0.0 MWh (not fake 0.75 MWh!).
    monkeypatch.setattr("django.utils.timezone.now", lambda: noon)
    replace_rows(
        PlantConfiguration.objects.filter(pk=plant.current_configuration.pk),
        measurement_basis=MeasurementBasis.NET_EXPORT,
    )
    plant.current_configuration.refresh_from_db()
    MethodIssue.objects.filter(pk=today_issue.pk).delete()
    q_issue = issue(facts, TODAY, day_start + 6 * HOUR, 4.0, daylight_hours=(9, 10))
    q_issue = _with_quarter_payload(q_issue)
    # Give hour 09:00-10:00 varying quarter powers [2, 3, 5, 6] MW (sum = 4.0 MWh).
    assert q_issue.payloads is not None
    q_rows = []
    for interval in q_issue.payloads["15"]["intervals"]:
        st = datetime.fromisoformat(interval["start"])
        if day_start + 9 * HOUR <= st < day_start + 10 * HOUR:
            q_idx = int((st - (day_start + 9 * HOUR)).total_seconds() // 900)
            p_mw = [2.0, 3.0, 5.0, 6.0][q_idx]
            q_rows.append(
                {
                    **interval,
                    "energy_mwh": p_mw / 4.0,
                    "partial_energy_mwh": p_mw / 4.0,
                    "mean_power_mw": p_mw,
                }
            )
        else:
            q_rows.append(interval)
    q_issue = _replace_issue(
        q_issue,
        payloads={**q_issue.payloads, "15": {**q_issue.payloads["15"], "intervals": q_rows}},
    )
    q_issue = _with_whole_plant_stage(q_issue, cap_mw=10.0)
    create_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        kind=IncidentKind.FAULT,
        title="Half-hour stop",
        notes="",
        starts_at=day_start + 9 * HOUR + timedelta(minutes=30),
        ends_at=day_start + 10 * HOUR,
        effect=OutageEffect.PLANT_STOPPED,
        stations_out=[],
        available_dc_mw=None,
    )
    grid_limit = create_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        kind=IncidentKind.GRID,
        title="Non-binding 8 MW limit",
        notes="",
        starts_at=day_start + 9 * HOUR,
        ends_at=day_start + 10 * HOUR,
        effect=OutageEffect.GRID_LIMIT,
        stations_out=[],
        available_dc_mw=None,
        grid_limit_mw=8.0,
    )
    assert estimate_incident_impact(plant, grid_limit, noon).impact_mwh == 0.0

    # 4. Overlapping open-ended partial outage alongside bounded target outage exercises
    #    open-ended boundary handling cleanly and computes marginal impact accurately.
    create_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        kind=IncidentKind.INVERTER,
        title="Open-ended station 2 offline",
        notes="",
        starts_at=day_start + 8 * HOUR,
        ends_at=None,
        effect=OutageEffect.STATIONS_OUT,
        stations_out=[2],
        available_dc_mw=None,
    )
    assert estimate_incident_impact(plant, grid_limit, noon).impact_mwh == 0.0

    # 5. Capacity mismatch invalidates FULL-STOP impact too (not only partial losses!).
    from pyracast.plants.capacity import plant_capacity

    cap_rev, cap_rows = plant_capacity(plant)
    client = Client()
    client.force_login(system.member)
    cap_resp = client.post(
        f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}/capacity/",
        {
            "operation": "correct",
            "revision": cap_rev,
            "entry": cap_rows[0].entry,
            "first_day": cap_rows[0].first_day.isoformat(),
            "dc_capacity_mw": 6.0,
            "export_limit_mw": 5.0,
            "inverter_station_count": 4,
        },
        content_type="application/json",
    )
    assert cap_resp.status_code == 200, cap_resp.content
    assert estimate_incident_impact(plant, tmr_stop, noon).impact_mwh is None
    assert tmr_issue.pk > 0

    # 5. History API rejects unknown query parameters with 400 invalid_request.
    bad_query = client.get(_history_url(system, plant, tmr_stop.pk) + "?scope=pending")
    assert bad_query.status_code == 400
    assert bad_query.json()["code"] == "invalid_request"


def _outages_url(system: System, plant: Plant, query: str = "") -> str:
    base = f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}/outages/"
    return f"{base}?{query}" if query else base


def test_outage_rows_show_only_current_receipt(monkeypatch: pytest.MonkeyPatch) -> None:
    system, plant, _ = _make_plant_and_facts(monkeypatch)
    day_start = local_day_bounds(TOMORROW, system.region.timezone)[0]
    deniz = User.objects.create_user(username="deniz-list", first_name="Deniz", last_name="Kaya")
    ece = User.objects.create_user(username="ece-list", first_name="Ece", last_name="Yilmaz")
    Membership.objects.create(tenant=system.tenant, user=deniz, role=WorkspaceRole.VIEWER)
    Membership.objects.create(tenant=system.tenant, user=ece, role=WorkspaceRole.VIEWER)

    pending_row = create_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        kind=IncidentKind.FAULT,
        title="Pending fault",
        notes="",
        starts_at=day_start + 8 * HOUR,
        ends_at=day_start + 9 * HOUR,
        effect=OutageEffect.PLANT_STOPPED,
        stations_out=[],
        available_dc_mw=None,
    )
    stale_row = create_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        kind=IncidentKind.MAINTENANCE,
        title="Stale maintenance v1",
        notes="",
        starts_at=day_start + 10 * HOUR,
        ends_at=day_start + 11 * HOUR,
        effect=OutageEffect.PLANT_STOPPED,
        stations_out=[],
        available_dc_mw=None,
    )
    acknowledge_incident(
        Member(deniz),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        incident_id=stale_row.pk,
        expected_revision=1,
    )
    save_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        incident_id=stale_row.pk,
        expected_revision=1,
        kind=IncidentKind.MAINTENANCE,
        title="Stale maintenance v2",
        notes="",
        starts_at=day_start + 10 * HOUR,
        ends_at=day_start + 12 * HOUR,
        effect=OutageEffect.PLANT_STOPPED,
        stations_out=[],
        available_dc_mw=None,
    )
    acked_row = create_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        kind=IncidentKind.INVERTER,
        title="Acked inverter v1",
        notes="",
        starts_at=day_start + 13 * HOUR,
        ends_at=day_start + 14 * HOUR,
        effect=OutageEffect.STATIONS_OUT,
        stations_out=[1],
        available_dc_mw=None,
    )
    acknowledge_incident(
        Member(deniz),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        incident_id=acked_row.pk,
        expected_revision=1,
    )
    save_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        incident_id=acked_row.pk,
        expected_revision=1,
        kind=IncidentKind.INVERTER,
        title="Acked inverter v2",
        notes="",
        starts_at=day_start + 13 * HOUR,
        ends_at=day_start + 15 * HOUR,
        effect=OutageEffect.STATIONS_OUT,
        stations_out=[1, 2],
        available_dc_mw=None,
    )
    ack_v2 = acknowledge_incident(
        Member(ece),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        incident_id=acked_row.pk,
        expected_revision=2,
    )
    ended_now = create_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        kind=IncidentKind.FAULT,
        title="Ended exactly at now",
        notes="",
        starts_at=NOW - 2 * HOUR,
        ends_at=NOW,
        effect=OutageEffect.PLANT_STOPPED,
        stations_out=[],
        available_dc_mw=None,
    )
    cancelled = create_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        kind=IncidentKind.MAINTENANCE,
        title="Cancelled work",
        notes="",
        starts_at=day_start + 16 * HOUR,
        ends_at=day_start + 17 * HOUR,
        effect=OutageEffect.PLANT_STOPPED,
        stations_out=[],
        available_dc_mw=None,
    )
    finish_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        incident_id=cancelled.pk,
        expected_revision=1,
        cancel=True,
    )

    client = Client()
    client.force_login(deniz)
    resp = client.get(_outages_url(system, plant))
    assert resp.status_code == 200, resp.content
    by_id = {row["id"]: row for row in resp.json()["results"]}

    assert by_id[pending_row.pk]["acknowledgement_status"] == AcknowledgementStatus.PENDING
    assert by_id[pending_row.pk]["acknowledgement"] is None

    assert by_id[stale_row.pk]["acknowledgement_status"] == AcknowledgementStatus.STALE
    assert by_id[stale_row.pk]["acknowledgement"] is None
    assert "Deniz" not in str(by_id[stale_row.pk])

    assert by_id[acked_row.pk]["acknowledgement_status"] == AcknowledgementStatus.ACKNOWLEDGED
    assert by_id[acked_row.pk]["acknowledgement"] == {
        "revision_acknowledged": 2,
        "acknowledged_by": {"name": "Ece Yilmaz"},
        "acknowledged_at": ack_v2.acknowledged_at.isoformat().replace("+00:00", "Z"),
        "is_revision_author": False,
    }

    assert by_id[ended_now.pk]["acknowledgement_status"] == AcknowledgementStatus.PENDING
    assert by_id[ended_now.pk]["acknowledgement"] is None
    assert by_id[cancelled.pk]["acknowledgement_status"] == AcknowledgementStatus.PENDING
    assert by_id[cancelled.pk]["acknowledgement"] is None

    # Workspace pending queue excludes ends_at == now and cancelled outages.
    pending_ids = {
        row["incident_id"]
        for row in client.get(_list_url(system, "scope=pending")).json()["results"]
    }
    assert pending_ids == {pending_row.pk, stale_row.pk}


def test_receipt_summary_is_bounded_by_each_row_revision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant, _ = _make_plant_and_facts(monkeypatch)
    day_start = local_day_bounds(TOMORROW, system.region.timezone)[0]
    deniz = User.objects.create_user(username="deniz-race", first_name="Deniz", last_name="Kaya")
    ece = User.objects.create_user(username="ece-race", first_name="Ece", last_name="Yilmaz")
    Membership.objects.create(tenant=system.tenant, user=deniz, role=WorkspaceRole.VIEWER)
    Membership.objects.create(tenant=system.tenant, user=ece, role=WorkspaceRole.VIEWER)

    def make_outage(hour_offset: int, title: str) -> PlantIncident:
        return create_incident(
            Member(system.member),
            system.tenant.pk,
            system.region.pk,
            plant.pk,
            kind=IncidentKind.MAINTENANCE,
            title=title,
            notes="",
            starts_at=day_start + hour_offset * HOUR,
            ends_at=day_start + (hour_offset + 1) * HOUR,
            effect=OutageEffect.PLANT_STOPPED,
            stations_out=[],
            available_dc_mw=None,
        )

    def bump(row: PlantIncident, expected_rev: int, title: str) -> PlantIncident:
        return save_incident(
            Member(system.member),
            system.tenant.pk,
            system.region.pk,
            plant.pk,
            incident_id=row.pk,
            expected_revision=expected_rev,
            kind=row.kind,
            title=title,
            notes="",
            starts_at=row.starts_at,
            ends_at=row.ends_at,
            effect=row.effect,
            stations_out=list(row.stations_out),
            available_dc_mw=row.available_dc_mw,
        )

    # Case 0a: v1 read with v1 acked by Deniz, while v2 is later created and acked by Ece ->
    # Deniz's v1 ack is kept (proving mixed v1 and v2 rows on the same page stay independently
    # bounded to their own revision).
    v1_and_v2 = make_outage(6, "v1 and v2 acked v1")
    deniz_v1_ack = acknowledge_incident(
        Member(deniz),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        incident_id=v1_and_v2.pk,
        expected_revision=1,
    )
    snap_v1_and_v2 = PlantIncident.objects.get(pk=v1_and_v2.pk)
    assert snap_v1_and_v2.revision == 1
    bump(v1_and_v2, 1, "v1 and v2 acked v2")
    acknowledge_incident(
        Member(ece),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        incident_id=v1_and_v2.pk,
        expected_revision=2,
    )

    # Case 0b: v1 read with no v1 ack, while v2 is later created and acked by Ece -> pending.
    v1_only_v2 = make_outage(7, "v1 only v2 acked v1")
    snap_v1_only_v2 = PlantIncident.objects.get(pk=v1_only_v2.pk)
    assert snap_v1_only_v2.revision == 1
    bump(v1_only_v2, 1, "v1 only v2 acked v2")
    acknowledge_incident(
        Member(ece),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        incident_id=v1_only_v2.pk,
        expected_revision=2,
    )

    # Case 1: v2 read with no ack <= v2, while v3 is later created and acknowledged -> pending.
    only_v3 = make_outage(8, "Only v3 acked v1")
    bump(only_v3, 1, "Only v3 acked v2")
    snap_only_v3 = PlantIncident.objects.get(pk=only_v3.pk)
    assert snap_only_v3.revision == 2
    bump(only_v3, 2, "Only v3 acked v3")
    acknowledge_incident(
        Member(ece),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        incident_id=only_v3.pk,
        expected_revision=3,
    )

    # Case 2: v2 read with v1 acked, while v3 is later created and acknowledged -> stale at v1.
    v1_and_v3 = make_outage(10, "v1 and v3 acked v1")
    acknowledge_incident(
        Member(deniz),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        incident_id=v1_and_v3.pk,
        expected_revision=1,
    )
    bump(v1_and_v3, 1, "v1 and v3 acked v2")
    snap_v1_and_v3 = PlantIncident.objects.get(pk=v1_and_v3.pk)
    assert snap_v1_and_v3.revision == 2
    bump(v1_and_v3, 2, "v1 and v3 acked v3")
    acknowledge_incident(
        Member(ece),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        incident_id=v1_and_v3.pk,
        expected_revision=3,
    )

    # Case 3: v2 read with v2 acked by Deniz, while v3 is later created and acked by Ece ->
    # Deniz's v2 ack is kept.
    v2_and_v3 = make_outage(12, "v2 and v3 acked v1")
    bump(v2_and_v3, 1, "v2 and v3 acked v2")
    deniz_v2_ack = acknowledge_incident(
        Member(deniz),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        incident_id=v2_and_v3.pk,
        expected_revision=2,
    )
    snap_v2_and_v3 = PlantIncident.objects.get(pk=v2_and_v3.pk)
    assert snap_v2_and_v3.revision == 2
    bump(v2_and_v3, 2, "v2 and v3 acked v3")
    acknowledge_incident(
        Member(ece),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        incident_id=v2_and_v3.pk,
        expected_revision=3,
    )

    with query_budget(1):
        summaries = outage_acknowledgement_summaries(
            [snap_v1_and_v2, snap_v1_only_v2, snap_only_v3, snap_v1_and_v3, snap_v2_and_v3]
        )
    by_id = {summary.incident.pk: summary for summary in summaries}

    assert by_id[v1_and_v2.pk].status == AcknowledgementStatus.ACKNOWLEDGED
    v1_ack = by_id[v1_and_v2.pk].acknowledgement
    assert v1_ack is not None
    assert v1_ack.pk == deniz_v1_ack.pk
    assert v1_ack.acknowledged_by_id == deniz.pk
    assert by_id[v1_and_v2.pk].last_acknowledged_revision == 1

    assert by_id[v1_only_v2.pk].status == AcknowledgementStatus.PENDING
    assert by_id[v1_only_v2.pk].acknowledgement is None
    assert by_id[v1_only_v2.pk].last_acknowledged_revision is None

    assert by_id[only_v3.pk].status == AcknowledgementStatus.PENDING
    assert by_id[only_v3.pk].acknowledgement is None
    assert by_id[only_v3.pk].last_acknowledged_revision is None

    assert by_id[v1_and_v3.pk].status == AcknowledgementStatus.STALE
    assert by_id[v1_and_v3.pk].acknowledgement is None
    assert by_id[v1_and_v3.pk].last_acknowledged_revision == 1

    assert by_id[v2_and_v3.pk].status == AcknowledgementStatus.ACKNOWLEDGED
    v2_ack = by_id[v2_and_v3.pk].acknowledgement
    assert v2_ack is not None
    assert v2_ack.pk == deniz_v2_ack.pk
    assert v2_ack.acknowledged_by_id == deniz.pk
    assert by_id[v2_and_v3.pk].last_acknowledged_revision == 2


def test_receipt_summary_preserves_shared_responses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from uuid import uuid4

    two_days_ago = NOW - timedelta(days=2)
    started = two_days_ago - timedelta(hours=2)
    system, plant, _ = _make_plant_and_facts(monkeypatch, at=two_days_ago)
    viewer = User.objects.create_user(
        username="shared-viewer", first_name="Deniz", last_name="Kaya"
    )
    Membership.objects.create(tenant=system.tenant, user=viewer, role=WorkspaceRole.VIEWER)
    admin_client = Client()
    admin_client.force_login(system.member)
    viewer_client = Client()
    viewer_client.force_login(viewer)

    # Create an ongoing partial outage two days ago so open_loss still_so question applies at NOW.
    created_resp = admin_client.post(
        _outages_url(system, plant),
        {
            "kind": IncidentKind.INVERTER,
            "title": "Ongoing station outage",
            "notes": "",
            "starts_at": started.isoformat(),
            "ends_at": None,
            "effect": OutageEffect.STATIONS_OUT,
            "stations_out": [1, 2],
        },
        content_type="application/json",
    )
    assert created_resp.status_code == 201, created_resp.content
    created_body = created_resp.json()
    assert "acknowledgement_status" not in created_body
    assert "acknowledgement" not in created_body
    incident_id = created_body["id"]

    # Viewer submits a pending proposal on rev 1, then admin updates to rev 2 and viewer acks rev 2.
    prop_url = (
        f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}"
        f"/plants/{plant.pk}/change-requests/incidents/"
    )
    own_prop = viewer_client.post(
        prop_url,
        {
            "action": "update",
            "idempotency_key": str(uuid4()),
            "incident_id": incident_id,
            "expected_revision": 1,
            "values": {
                "kind": IncidentKind.INVERTER,
                "title": "Viewer proposal",
                "notes": "",
                "starts_at": started.isoformat(),
                "ends_at": None,
                "effect": OutageEffect.STATIONS_OUT,
                "stations_out": [1, 2],
            },
        },
        content_type="application/json",
    )
    assert own_prop.status_code == 201, own_prop.content

    updated_resp = admin_client.put(
        f"{_outages_url(system, plant)}{incident_id}/",
        {
            "kind": IncidentKind.INVERTER,
            "title": "Ongoing station outage v2",
            "notes": "",
            "starts_at": started.isoformat(),
            "ends_at": None,
            "effect": OutageEffect.STATIONS_OUT,
            "stations_out": [1, 2],
            "expected_revision": 1,
        },
        content_type="application/json",
    )
    assert updated_resp.status_code == 200, updated_resp.content
    assert "acknowledgement_status" not in updated_resp.json()

    monkeypatch.setattr("django.utils.timezone.now", lambda: NOW)

    ack_resp = viewer_client.post(
        _ack_url(system, plant, incident_id),
        {"expected_revision": 2},
        content_type="application/json",
    )
    assert ack_resp.status_code == 200, ack_resp.content

    admin_list_row = admin_client.get(_outages_url(system, plant)).json()["results"][0]
    viewer_list_row = viewer_client.get(_outages_url(system, plant)).json()["results"][0]
    assert admin_list_row["acknowledgement_status"] == AcknowledgementStatus.ACKNOWLEDGED
    assert admin_list_row["acknowledgement"]["acknowledged_by"] == {"name": "Deniz Kaya"}
    assert viewer_list_row["pending_request_id"] == own_prop.json()["id"]

    # Every stale 409 response matches the caller's list row identically.
    stale_calls = [
        admin_client.put(
            f"{_outages_url(system, plant)}{incident_id}/",
            {
                "kind": IncidentKind.INVERTER,
                "title": "Stale",
                "notes": "",
                "starts_at": started.isoformat(),
                "ends_at": None,
                "effect": OutageEffect.STATIONS_OUT,
                "stations_out": [1, 2],
                "expected_revision": 1,
            },
            content_type="application/json",
        ),
        admin_client.post(
            f"{_outages_url(system, plant)}{incident_id}/resolve/",
            {"ends_at": NOW.isoformat(), "expected_revision": 1},
            content_type="application/json",
        ),
        admin_client.post(
            f"{_outages_url(system, plant)}{incident_id}/cancel/",
            {"expected_revision": 1},
            content_type="application/json",
        ),
        admin_client.post(
            f"{_outages_url(system, plant)}{incident_id}/still-open/",
            {"question": "still_so", "expected_revision": 1},
            content_type="application/json",
        ),
        admin_client.post(
            _ack_url(system, plant, incident_id),
            {"expected_revision": 1},
            content_type="application/json",
        ),
    ]
    for conflict_resp in stale_calls:
        assert conflict_resp.status_code == 409, conflict_resp.content
        assert conflict_resp.json()["current"] == admin_list_row

    stale_prop = viewer_client.post(
        prop_url,
        {
            "action": "cancel",
            "idempotency_key": str(uuid4()),
            "incident_id": incident_id,
            "expected_revision": 1,
            "reason": "",
        },
        content_type="application/json",
    )
    assert stale_prop.status_code == 409, stale_prop.content
    assert stale_prop.json()["current"] == viewer_list_row

    # Open-loss scope and successful still-open preserve receipt summary & receipt fields.
    open_loss_rows = admin_client.get(_outages_url(system, plant, "scope=open_loss")).json()[
        "results"
    ]
    assert len(open_loss_rows) == 1
    assert open_loss_rows[0]["acknowledgement_status"] == AcknowledgementStatus.ACKNOWLEDGED

    still_open_ok = admin_client.post(
        f"{_outages_url(system, plant)}{incident_id}/still-open/",
        {"question": "still_so", "expected_revision": 2},
        content_type="application/json",
    )
    assert still_open_ok.status_code == 200, still_open_ok.content
    still_open_body = still_open_ok.json()
    assert still_open_body["revision"] == 2
    assert still_open_body["acknowledgement_status"] == AcknowledgementStatus.ACKNOWLEDGED
    assert still_open_body["acknowledgement"]["acknowledged_by"] == {"name": "Deniz Kaya"}
    assert "tomorrow_forecast" in still_open_body

    # Successful resolve returns IncidentOutput without list-only acknowledgement fields.
    resolved_resp = admin_client.post(
        f"{_outages_url(system, plant)}{incident_id}/resolve/",
        {"ends_at": NOW.isoformat(), "expected_revision": 2},
        content_type="application/json",
    )
    assert resolved_resp.status_code == 200, resolved_resp.content
    assert "acknowledgement_status" not in resolved_resp.json()


def test_receipt_summary_respects_access(monkeypatch: pytest.MonkeyPatch) -> None:
    system_a, plant_a, _ = _make_plant_and_facts(monkeypatch)
    system_b = make_system(approved=True, label="tenant-b")
    day_start = local_day_bounds(TOMORROW, system_a.region.timezone)[0]

    deniz = User.objects.create_user(username="deniz-access", first_name="Deniz", last_name="Kaya")
    Membership.objects.create(tenant=system_a.tenant, user=deniz, role=WorkspaceRole.VIEWER)

    outage_a = create_incident(
        Member(system_a.member),
        system_a.tenant.pk,
        system_a.region.pk,
        plant_a.pk,
        kind=IncidentKind.MAINTENANCE,
        title="Tenant A outage",
        notes="",
        starts_at=day_start + 10 * HOUR,
        ends_at=day_start + 12 * HOUR,
        effect=OutageEffect.PLANT_STOPPED,
        stations_out=[],
        available_dc_mw=None,
    )
    acknowledge_incident(
        Member(deniz),
        system_a.tenant.pk,
        system_a.region.pk,
        plant_a.pk,
        incident_id=outage_a.pk,
        expected_revision=1,
    )

    for actor in (system_a.member, deniz):
        c = Client()
        c.force_login(actor)
        resp = c.get(_outages_url(system_a, plant_a))
        assert resp.status_code == 200
        assert resp.json()["results"][0]["acknowledgement"]["acknowledged_by"] == {
            "name": "Deniz Kaya"
        }

    # Tenant B member gets 403 and no actor name leaks.
    client_b = Client()
    client_b.force_login(system_b.member)
    denied = client_b.get(_outages_url(system_a, plant_a))
    assert denied.status_code == 403
    assert b"Deniz Kaya" not in denied.content

    # Support visit (even with editing on) can read list summaries, cannot POST acknowledge.
    support_client, visit = operator_in_visit(system_a.tenant)
    editing_on(support_client, visit)
    headers = support_headers(support_client, visit)
    support_list = support_client.get(_outages_url(system_a, plant_a), headers=headers)
    assert support_list.status_code == 200
    assert support_list.json()["results"][0]["acknowledgement"]["acknowledged_by"] == {
        "name": "Deniz Kaya"
    }
    assert (
        support_client.post(
            _ack_url(system_a, plant_a, outage_a.pk),
            {"expected_revision": 1},
            content_type="application/json",
            headers=headers,
        ).status_code
        == 403
    )

    # Removed member gets 403 and no actor name leaks.
    removed = User.objects.create_user(username="removed-access")
    Membership.objects.create(tenant=system_a.tenant, user=removed, role=WorkspaceRole.VIEWER)
    remove_workspace_member(Member(system_a.member), system_a.tenant.pk, removed.pk)
    removed_client = Client()
    removed_client.force_login(removed)
    removed_resp = removed_client.get(_outages_url(system_a, plant_a))
    assert removed_resp.status_code == 403
    assert b"Deniz Kaya" not in removed_resp.content

    # Trashed region returns 404.
    trash_region(Member(system_a.member), system_a.tenant.pk, system_a.region.pk)
    admin_a = Client()
    admin_a.force_login(system_a.member)
    assert admin_a.get(_outages_url(system_a, plant_a)).status_code == 404


def test_receipt_summary_query_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    system, plant, _ = _make_plant_and_facts(monkeypatch)
    day_start = local_day_bounds(TOMORROW, system.region.timezone)[0]
    client = Client()
    client.force_login(system.member)
    assert client.get("/api/session/").status_code == 200

    # Empty page executes zero acknowledgement queries.
    with query_budget(0):
        assert outage_acknowledgement_summaries([]) == []
    with query_budget(25) as empty_sql:
        empty_resp = client.get(_outages_url(system, plant))
    assert empty_resp.status_code == 200
    assert empty_resp.json()["results"] == []
    assert not any("incidentacknowledgement" in stmt.lower() for stmt in empty_sql)

    created: list[PlantIncident] = []

    def seed(count: int) -> None:
        while len(created) < count:
            idx = len(created)
            outage = create_incident(
                Member(system.member),
                system.tenant.pk,
                system.region.pk,
                plant.pk,
                kind=IncidentKind.MAINTENANCE,
                title=f"Budget outage {idx}",
                notes="",
                starts_at=day_start + (idx * 2) * HOUR,
                ends_at=day_start + (idx * 2 + 1) * HOUR,
                effect=OutageEffect.PLANT_STOPPED,
                stations_out=[],
                available_dc_mw=None,
            )
            if idx % 3 == 0:
                acknowledge_incident(
                    Member(system.member),
                    system.tenant.pk,
                    system.region.pk,
                    plant.pk,
                    incident_id=outage.pk,
                    expected_revision=1,
                )
            elif idx % 3 == 1:
                acknowledge_incident(
                    Member(system.member),
                    system.tenant.pk,
                    system.region.pk,
                    plant.pk,
                    incident_id=outage.pk,
                    expected_revision=1,
                )
                outage = save_incident(
                    Member(system.member),
                    system.tenant.pk,
                    system.region.pk,
                    plant.pk,
                    incident_id=outage.pk,
                    expected_revision=1,
                    kind=IncidentKind.MAINTENANCE,
                    title=f"Budget outage {idx} v2",
                    notes="",
                    starts_at=outage.starts_at,
                    ends_at=outage.ends_at,
                    effect=OutageEffect.PLANT_STOPPED,
                    stations_out=[],
                    available_dc_mw=None,
                )
            created.append(outage)

    counts: dict[int, int] = {}
    for size in (1, 10, 50):
        seed(size)
        with query_budget(1):
            summaries = outage_acknowledgement_summaries(created[:size])
        assert len(summaries) == size
        with query_budget(35) as captured:
            resp = client.get(_outages_url(system, plant))
        assert resp.status_code == 200
        assert len(resp.json()["results"]) == size
        counts[size] = sum("incidentacknowledgement" in stmt.lower() for stmt in captured)

    assert counts == {1: 1, 10: 1, 50: 1}


def test_is_revision_author_tracks_revision_writer_and_pending_labels_match_explicit_receipt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from uuid import uuid4

    from pyracast.change_requests.models import IncidentChangeAction
    from pyracast.change_requests.operations import approve_request, submit_incident
    from pyracast.incidents.operations import move_end_from_production

    system, plant, _ = _make_plant_and_facts(monkeypatch)
    system.member.first_name = "Deniz"
    system.member.last_name = "Kaya"
    system.member.save(update_fields=["first_name", "last_name"])

    same_name_viewer = User.objects.create_user(
        username="same-name-viewer",
        first_name="Deniz",
        last_name="Kaya",
        email="deniz2@example.com",
    )
    Membership.objects.create(
        tenant=system.tenant, user=same_name_viewer, role=WorkspaceRole.VIEWER
    )

    author_client = Client()
    author_client.force_login(system.member)
    same_name_client = Client()
    same_name_client.force_login(same_name_viewer)

    day_start = local_day_bounds(TOMORROW, system.region.timezone)[0]

    # 1. Pending labels use explicit receipt wording in TR and EN.
    outage_self = create_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        kind=IncidentKind.INVERTER,
        title="Self-acked outage",
        notes="",
        starts_at=day_start + 9 * HOUR,
        ends_at=day_start + 10 * HOUR,
        effect=OutageEffect.PLANT_STOPPED,
        stations_out=[],
        available_dc_mw=None,
    )
    pending_tr = author_client.get(_list_url(system, "scope=pending"), HTTP_ACCEPT_LANGUAGE="tr")
    assert pending_tr.json()["results"][0]["acknowledgement_status_label"] == (
        "Henüz kimse \u2018Gördüm\u2019 demedi"
    )
    pending_en = author_client.get(_list_url(system, "scope=pending"), HTTP_ACCEPT_LANGUAGE="en")
    assert pending_en.json()["results"][0]["acknowledgement_status_label"] == (
        "No one has marked this seen yet"
    )

    # Author acknowledges rev 1 -> is_revision_author=True, clears pending, idempotent for viewer.
    ack_self = author_client.post(
        _ack_url(system, plant, outage_self.pk),
        {"expected_revision": 1},
        content_type="application/json",
    )
    assert ack_self.status_code == 200
    assert ack_self.json()["is_revision_author"] is True
    assert author_client.get(_list_url(system, "scope=pending")).json()["count"] == 0

    retry_by_viewer = same_name_client.post(
        _ack_url(system, plant, outage_self.pk),
        {"expected_revision": 1},
        content_type="application/json",
    )
    assert retry_by_viewer.status_code == 200
    assert retry_by_viewer.json()["is_revision_author"] is True

    # Outage list, workspace summary (scope=all), and history all expose is_revision_author=True.
    list_row = next(
        row
        for row in author_client.get(_outages_url(system, plant)).json()["results"]
        if row["id"] == outage_self.pk
    )
    assert list_row["acknowledgement"]["is_revision_author"] is True
    summary_row = next(
        row
        for row in author_client.get(_list_url(system, "scope=all")).json()["results"]
        if row["incident_id"] == outage_self.pk
    )
    assert summary_row["acknowledgement"]["is_revision_author"] is True
    hist_self = author_client.get(_history_url(system, plant, outage_self.pk)).json()
    assert hist_self["results"][0]["is_revision_author"] is True

    # 2. Direct edit by another human actor (support editing visit):
    # original creator acking rev 2 is NOT the revision author.
    support_client, visit = operator_in_visit(system.tenant)
    editing_on(support_client, visit)
    headers = support_headers(support_client, visit)
    edit_resp = support_client.put(
        f"{_outages_url(system, plant)}{outage_self.pk}/",
        {
            "expected_revision": 1,
            "kind": IncidentKind.INVERTER,
            "title": "Edited by support operator",
            "notes": "",
            "starts_at": (day_start + 9 * HOUR).isoformat(),
            "ends_at": (day_start + 11 * HOUR).isoformat(),
            "effect": OutageEffect.PLANT_STOPPED,
            "stations_out": [],
            "available_dc_mw": None,
        },
        content_type="application/json",
        headers=headers,
    )
    assert edit_resp.status_code == 200, edit_resp.content
    ack_v2 = author_client.post(
        _ack_url(system, plant, outage_self.pk),
        {"expected_revision": 2},
        content_type="application/json",
    )
    assert ack_v2.status_code == 200
    assert ack_v2.json()["is_revision_author"] is False
    hist_after_edit = author_client.get(_history_url(system, plant, outage_self.pk)).json()
    assert [
        (r["revision_acknowledged"], r["is_revision_author"]) for r in hist_after_edit["results"]
    ] == [
        (2, False),
        (1, True),
    ]

    # 3. Different person with the exact same display name is NOT revision author.
    outage_same_name = create_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        kind=IncidentKind.INVERTER,
        title="Same-name check",
        notes="",
        starts_at=day_start + 12 * HOUR,
        ends_at=day_start + 13 * HOUR,
        effect=OutageEffect.PLANT_STOPPED,
        stations_out=[],
        available_dc_mw=None,
    )
    ack_same_name = same_name_client.post(
        _ack_url(system, plant, outage_same_name.pk),
        {"expected_revision": 1},
        content_type="application/json",
    )
    assert ack_same_name.status_code == 200
    assert ack_same_name.json()["acknowledged_by"] == {"name": "Deniz Kaya"}
    assert ack_same_name.json()["is_revision_author"] is False

    # 4. Approved proposal: approving admin saved the revision, not the viewer who proposed it.
    proposal_a = submit_incident(
        Member(same_name_viewer),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        action=IncidentChangeAction.CREATE,
        idempotency_key=uuid4(),
        values={
            "kind": IncidentKind.MAINTENANCE,
            "title": "Proposed outage A",
            "notes": "",
            "starts_at": day_start + 14 * HOUR,
            "ends_at": day_start + 15 * HOUR,
            "effect": OutageEffect.PLANT_STOPPED,
            "stations_out": [],
            "available_dc_mw": None,
            "grid_limit_mw": None,
        },
    )
    detail_a = author_client.get(
        f"/api/tenants/{system.tenant.pk}/change-requests/{proposal_a.pk}/"
    ).json()
    approved_a = approve_request(
        Member(system.member),
        system.tenant.pk,
        proposal_a.pk,
        review_fingerprint=detail_a["review_fingerprint"],
    )
    assert approved_a.incident_change.applied_revision is not None
    proposed_id_a = approved_a.incident_change.applied_revision.incident_id
    ack_by_proposer = same_name_client.post(
        _ack_url(system, plant, proposed_id_a),
        {"expected_revision": 1},
        content_type="application/json",
    )
    assert ack_by_proposer.status_code == 200
    assert ack_by_proposer.json()["is_revision_author"] is False

    proposal_b = submit_incident(
        Member(same_name_viewer),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        action=IncidentChangeAction.CREATE,
        idempotency_key=uuid4(),
        values={
            "kind": IncidentKind.MAINTENANCE,
            "title": "Proposed outage B",
            "notes": "",
            "starts_at": day_start + 15 * HOUR,
            "ends_at": day_start + 16 * HOUR,
            "effect": OutageEffect.PLANT_STOPPED,
            "stations_out": [],
            "available_dc_mw": None,
            "grid_limit_mw": None,
        },
    )
    detail_b = author_client.get(
        f"/api/tenants/{system.tenant.pk}/change-requests/{proposal_b.pk}/"
    ).json()
    approved_b = approve_request(
        Member(system.member),
        system.tenant.pk,
        proposal_b.pk,
        review_fingerprint=detail_b["review_fingerprint"],
    )
    assert approved_b.incident_change.applied_revision is not None
    proposed_id_b = approved_b.incident_change.applied_revision.incident_id
    ack_by_approver = author_client.post(
        _ack_url(system, plant, proposed_id_b),
        {"expected_revision": 1},
        content_type="application/json",
    )
    assert ack_by_approver.status_code == 200
    assert ack_by_approver.json()["is_revision_author"] is True

    # 5. Automatic/system revision has no human actor -> is_revision_author is always False.
    outage_sys = create_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        kind=IncidentKind.INVERTER,
        title="System updated outage",
        notes="",
        starts_at=NOW - 2 * HOUR,
        ends_at=NOW + 2 * HOUR,
        effect=OutageEffect.PLANT_STOPPED,
        stations_out=[],
        available_dc_mw=None,
    )
    with transaction.atomic():
        locked = PlantIncident.objects.select_for_update().get(pk=outage_sys.pk)
        move_end_from_production(plant, locked, None)
    ack_sys = author_client.post(
        _ack_url(system, plant, outage_sys.pk),
        {"expected_revision": 2},
        content_type="application/json",
    )
    assert ack_sys.status_code == 200
    assert ack_sys.json()["is_revision_author"] is False

    # 6. Support visit can read is_revision_author but cannot acknowledge.
    support_list = support_client.get(_outages_url(system, plant), headers=headers)
    assert support_list.status_code == 200
    support_row = next(row for row in support_list.json()["results"] if row["id"] == proposed_id_b)
    assert support_row["acknowledgement"]["is_revision_author"] is True
    assert (
        support_client.post(
            _ack_url(system, plant, outage_sys.pk),
            {"expected_revision": 2},
            content_type="application/json",
            headers=headers,
        ).status_code
        == 403
    )
