from __future__ import annotations

import copy
import hashlib
import logging
import math
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from html import unescape
from typing import Any, cast
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from django.contrib.auth.models import User
from django.core import mail
from django.core.mail import EmailMultiAlternatives
from django.db import IntegrityError, transaction
from django.test import Client
from django.utils import timezone, translation
from psycopg.errors import CheckViolation

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import Membership, WorkspaceRole
from pyracast.change_requests.models import IncidentChange
from pyracast.change_requests.operations import approve_request, submit_incident
from pyracast.change_requests.queries import request_detail
from pyracast.errors import ConflictError, DomainError, ErrorCode
from pyracast.forecast_method.contract import Member as ForecastMember
from pyracast.hosted_weather.models import HostedRun
from pyracast.hosted_weather.points import coordinate_decimal
from pyracast.incidents.capacity_in_service import dated_facts_in_service, partial_outages
from pyracast.incidents.evidence import pinned_incidents
from pyracast.incidents.models import (
    IncidentRevision,
    OpenLossAnswer,
    PlantIncident,
)
from pyracast.incidents.open_losses import (
    OpenLossQuestionKind,
    open_loss_prompts_known_at,
    open_loss_states_for_incidents,
)
from pyracast.incidents.operations import (
    create_incident,
    finish_incident,
    record_open_loss_answer,
    save_incident,
)
from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts.assemble import facts_digest
from pyracast.method_forecasts.assumed_state import (
    AssumedState,
    CountedLoss,
    assumed_state_for_issue,
)
from pyracast.method_forecasts.gate import gate_run
from pyracast.method_forecasts.models import SlotStatus
from pyracast.method_forecasts.runtime import deliver_method_issue
from pyracast.notifications.formats import assumed_day
from pyracast.notifications.jobs import process_notification
from pyracast.notifications.mail import render_message
from pyracast.notifications.models import NotificationDelivery, RecipientRole
from pyracast.notifications.operations import AddressChoice
from pyracast.notifications.preparation import compose, prepare_delivery
from pyracast.openmeteo.series import Model
from pyracast.plants.capacity import Row, Values, capacity_rows
from pyracast.plants.display_units import display_units_for
from pyracast.plants.models import (
    MethodIssue,
    Plant,
    PlantMethodFacts,
    ProductionObservation,
)
from pyracast.plants.operations import create_plant
from pyracast.plants.parameters import PlantParameters
from tests.support.domain import System, make_system
from tests.support.forecast_replay import prepare_recorded_issue
from tests.support.hosted_weather import seed_hosted_runs
from tests.support.invariants import stored_again
from tests.support.method_email import MORNING, TODAY, TOMORROW, finished_morning, issue
from tests.support.method_email import local_mail as local_mail
from tests.support.method_email import method_email as method_email
from tests.support.method_issues import (
    HISTORY_FROM,
    enrol_capacity,
    enroll,
    neutral_plant,
    pending_slot,
)
from tests.support.morning import (
    DAY as MORNING_DAY,
)
from tests.support.morning import (
    DAYS as MORNING_DAYS,
)
from tests.support.morning import (
    HOUR as MORNING_HOUR,
)
from tests.support.morning import (
    MINUTE as MORNING_MINUTE,
)
from tests.support.morning import (
    REFERENCE as MORNING_REFERENCE,
)
from tests.support.morning import (
    TICK as MORNING_TICK,
)
from tests.support.morning import (
    TODAY as MORNING_TODAY,
)
from tests.support.morning import (
    Morning,
    collect_point,
    hold_run,
)
from tests.support.morning import morning as morning
from tests.support.notification_transmission import replying
from tests.support.notifications import (
    SLOT,
    delivery_at,
    queue_forecast_slot,
    save_forecast_schedule,
)
from tests.support.outage_cards import outage_card

pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])

ISTANBUL = "Europe/Istanbul"


def local_dt(day: date, hour: int, minute: int, tz: str = ISTANBUL) -> datetime:
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=ZoneInfo(tz))


def midnight(day: date, tz: str = ISTANBUL) -> datetime:
    return local_day_bounds(day, tz)[0]


def set_clock(monkeypatch: pytest.MonkeyPatch, moment: datetime) -> None:
    monkeypatch.setattr(timezone, "now", lambda: moment)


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


def plant_url(system: System, plant: Plant) -> str:
    return f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}/"


def outages_url(system: System, plant: Plant) -> str:
    return plant_url(system, plant) + "outages/"


def still_open_url(system: System, plant: Plant, incident_id: int) -> str:
    return f"{outages_url(system, plant)}{incident_id}/still-open/"


def partial_payload(
    start_day: date,
    *,
    effect: str = "reduced_capacity",
    available_dc_mw: float | None = 122.0,
    stations_out: list[int] | None = None,
    title: str = "Panel repair",
    notes: str = "",
    ends_at: str | None = None,
    expected_return_on: str | None = None,
    tz: str = ISTANBUL,
) -> dict[str, Any]:
    return {
        "kind": "panels" if effect == "reduced_capacity" else "inverter",
        "title": title,
        "notes": notes,
        "starts_at": midnight(start_day, tz).isoformat(),
        "ends_at": ends_at,
        "effect": effect,
        "stations_out": stations_out if stations_out is not None else [],
        "available_dc_mw": available_dc_mw if effect == "reduced_capacity" else None,
        "expected_return_on": expected_return_on,
    }


def add_viewer(system: System, username: str = "viewer") -> User:
    viewer = User.objects.create_user(username=username, email=f"{username}@example.test")
    Membership.objects.create(tenant=system.tenant, user=viewer, role=WorkspaceRole.VIEWER)
    return viewer


def _pin_issue_with_losses(
    built: MethodIssue,
    zone: str,
    *incidents: PlantIncident,
) -> MethodIssue:
    ids = [
        IncidentRevision.objects.get(incident=row, revision=row.revision).pk for row in incidents
    ]
    partial = partial_outages(pinned_incidents(built.plant_id, ids))
    assert built.configuration is not None
    facts = dated_facts_in_service(
        capacity_rows(built.capacity), partial, zone, built.configuration.measurement_basis
    )
    existing_inputs = dict(built.inputs) if isinstance(built.inputs, dict) else {}
    existing_site = (
        dict(existing_inputs["site"]) if isinstance(existing_inputs.get("site"), dict) else {}
    )
    existing_site["timezone"] = zone
    return stored_again(
        built,
        inputs={
            **existing_inputs,
            "site": existing_site,
            "incident_revision_ids": ids,
            "facts_sha256": facts_digest(facts),
        },
    )


def test_expected_return_day_validation_entry_paths_and_db_checks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system = make_system(approved=True)
    plant = make_plant(system)
    viewer = add_viewer(system)
    day_d = date(2026, 12, 14)
    first_day = date(2026, 12, 7)
    set_clock(monkeypatch, local_dt(day_d, 10, 0))

    admin_client = Client()
    admin_client.force_login(system.member)
    viewer_client = Client()
    viewer_client.force_login(viewer)

    # Rejects expected_return_on <= first_day in EN and TR.
    for bad_day in ("2026-12-07", "2026-12-06"):
        for lang, expected_msg in (
            ("en", "Choose a day after the day it started."),
            ("tr", "Başlad\u0131ğ\u0131 günden sonraki bir gün seçin."),
        ):
            with translation.override(lang):
                res = admin_client.post(
                    outages_url(system, plant),
                    partial_payload(first_day, expected_return_on=bad_day),
                    content_type="application/json",
                    headers={"Accept-Language": lang},
                )
            assert res.status_code == 400, (bad_day, lang, res.content)
            assert res.json()["fields"]["expected_return_on"] == expected_msg

    # Rejects non-partial effects and closed partial outages with expected_return_on.
    for effect in ("plant_stopped", "unknown"):
        res = admin_client.post(
            outages_url(system, plant),
            {
                "kind": "inverter",
                "title": "Whole outage",
                "notes": "",
                "starts_at": local_dt(first_day, 8, 0).isoformat(),
                "ends_at": None,
                "effect": effect,
                "stations_out": [],
                "available_dc_mw": None,
                "expected_return_on": "2026-12-16",
            },
            content_type="application/json",
        )
        assert res.status_code == 400, (effect, res.content)
        assert "expected_return_on" in res.json()["fields"]

    closed_res = admin_client.post(
        outages_url(system, plant),
        partial_payload(
            first_day,
            ends_at=midnight(date(2026, 12, 10)).isoformat(),
            expected_return_on="2026-12-16",
        ),
        content_type="application/json",
    )
    assert closed_res.status_code == 400, closed_res.content
    assert "expected_return_on" in closed_res.json()["fields"]

    # Rejects non-ISO date strings and datetimes at HTTP and Python operation boundaries.
    for bad_input in ("16/12/2026", "not-a-date", "2026-12-16T00:00:00Z"):
        res = admin_client.post(
            outages_url(system, plant),
            partial_payload(first_day, expected_return_on=bad_input),
            content_type="application/json",
        )
        assert res.status_code == 400, (bad_input, res.content)
        assert "expected_return_on" in res.json()["fields"]

    with pytest.raises(DomainError) as exc_info:
        save_incident(
            Member(system.member),
            system.tenant.pk,
            system.region.pk,
            plant.pk,
            kind="panels",
            title="Datetime rejected",
            notes="",
            starts_at=midnight(first_day),
            ends_at=None,
            effect="reduced_capacity",
            stations_out=[],
            available_dc_mw=122.0,
            expected_return_on=datetime(2026, 12, 16, 12, 0, tzinfo=UTC),
        )
    assert exc_info.value.field == "expected_return_on"

    # Accepts future expected_return_on via direct create, and past (> first_day) via direct edit.
    set_clock(monkeypatch, local_dt(day_d - timedelta(days=1), 10, 0))
    created = admin_client.post(
        outages_url(system, plant),
        partial_payload(first_day, expected_return_on="2026-12-16"),
        content_type="application/json",
    )
    set_clock(monkeypatch, local_dt(day_d, 10, 0))
    assert created.status_code == 201, created.content
    created_body = created.json()
    assert created_body["expected_return_on"] == "2026-12-16"

    edited = admin_client.put(
        f"{outages_url(system, plant)}{created_body['id']}/",
        {
            **partial_payload(first_day, expected_return_on="2026-12-12"),
            "expected_revision": 1,
        },
        content_type="application/json",
    )
    assert edited.status_code == 200, edited.content
    assert edited.json()["expected_return_on"] == "2026-12-12"
    listed = admin_client.get(outages_url(system, plant)).json()["results"][0]
    assert listed["open_loss_question"] == "expected_return"
    assert listed["expected_return_on"] == "2026-12-12"

    # DB CheckConstraint refuses invalid expected_return_on on closed / non-partial rows.
    with pytest.raises(IntegrityError) as db_err, transaction.atomic():
        PlantIncident.objects.filter(pk=created_body["id"]).update(ends_at=midnight(day_d))
    assert isinstance(db_err.value.__cause__, CheckViolation)

    # Candidate confirm accepts expected_return_on on an open partial outage.
    support_start = local_dt(first_day, 10, 0)
    support_end = local_dt(first_day, 12, 0)
    candidate = outage_card(plant, (support_start, support_end))
    confirmed = admin_client.post(
        f"{plant_url(system, plant)}outage-candidates/{candidate.pk}/confirm/",
        {
            **partial_payload(
                first_day,
                effect="stations_out",
                stations_out=[4],
                available_dc_mw=None,
                title="Confirmed candidate",
                expected_return_on="2026-12-20",
            ),
            "expected_revision": candidate.revision,
        },
        content_type="application/json",
    )
    assert confirmed.status_code == 200, confirmed.content
    confirmed_incident = PlantIncident.objects.get(pk=confirmed.json()["incident_id"])
    assert confirmed_incident.expected_return_on == date(2026, 12, 20)

    # Viewer create proposal carrying expected_return_on approved AFTER expected_return_on passed.
    req_res = viewer_client.post(
        f"{plant_url(system, plant)}change-requests/incidents/",
        {
            "action": "create",
            "idempotency_key": str(uuid4()),
            "reason": "Observed string fault",
            "values": partial_payload(
                first_day,
                effect="stations_out",
                stations_out=[9],
                available_dc_mw=None,
                title="Proposed station fault",
                expected_return_on="2026-12-16",
            ),
        },
        content_type="application/json",
    )
    assert req_res.status_code == 201, req_res.content
    req_id = req_res.json()["id"]

    # DB CheckConstraint on IncidentChange refuses expected_return_on on closed proposal.
    with pytest.raises(IntegrityError) as cr_err, transaction.atomic():
        IncidentChange.objects.filter(request_id=req_id).update(ends_at=midnight(day_d))
    assert isinstance(cr_err.value.__cause__, CheckViolation)

    # Approve on 18 Dec (after 16 Dec passed): succeeds, rests on the day of recording, and asks
    # expected_return the next day.
    set_clock(monkeypatch, local_dt(date(2026, 12, 18), 9, 0))
    detail = request_detail(Member(system.member), system.tenant.pk, req_id)
    assert detail["incident"]["values"]["expected_return_on"] == date(2026, 12, 16)
    approve_request(
        Member(system.member),
        system.tenant.pk,
        req_id,
        review_fingerprint=cast(str, detail["review_fingerprint"]),
    )
    approved_rows = admin_client.get(outages_url(system, plant)).json()["results"]
    proposed_row = next(r for r in approved_rows if r["title"] == "Proposed station fault")
    assert proposed_row["expected_return_on"] == "2026-12-16"
    assert proposed_row["open_loss_question"] is None
    assert proposed_row["open_loss_next_ask_on"] == "2026-12-19"
    set_clock(monkeypatch, local_dt(date(2026, 12, 19), 9, 0))
    next_day_rows = admin_client.get(outages_url(system, plant)).json()["results"]
    proposed_next = next(r for r in next_day_rows if r["title"] == "Proposed station fault")
    assert proposed_next["expected_return_on"] == "2026-12-16"
    assert proposed_next["open_loss_question"] == "expected_return"


def test_create_idempotency_replay_and_finish_clear_expected_return_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system = make_system(approved=True)
    plant = make_plant(system)
    viewer = add_viewer(system)
    first_day = date(2026, 12, 7)
    set_clock(monkeypatch, local_dt(date(2026, 12, 14), 10, 0))
    scope = (Member(system.member), system.tenant.pk, system.region.pk, plant.pk)

    # Legacy rev-1 snapshot without expected_return_on replays when omitted/None,
    # and conflicts with a date.
    key_legacy = uuid4()
    legacy_row = create_incident(
        *scope,
        idempotency_key=key_legacy,
        kind="panels",
        title="Legacy panel loss",
        notes="",
        starts_at=midnight(first_day),
        ends_at=None,
        effect="reduced_capacity",
        stations_out=[],
        available_dc_mw=122.0,
    )
    rev1 = IncidentRevision.objects.get(incident=legacy_row, revision=1)
    rev1.snapshot.pop("expected_return_on", None)
    rev1.save(update_fields=("snapshot",))

    replayed = create_incident(
        *scope,
        idempotency_key=key_legacy,
        kind="panels",
        title="Legacy panel loss",
        notes="",
        starts_at=midnight(first_day),
        ends_at=None,
        effect="reduced_capacity",
        stations_out=[],
        available_dc_mw=122.0,
        expected_return_on=None,
    )
    assert replayed.pk == legacy_row.pk

    with pytest.raises(ConflictError) as conflict:
        create_incident(
            *scope,
            idempotency_key=key_legacy,
            kind="panels",
            title="Legacy panel loss",
            notes="",
            starts_at=midnight(first_day),
            ends_at=None,
            effect="reduced_capacity",
            stations_out=[],
            available_dc_mw=122.0,
            expected_return_on=date(2026, 12, 16),
        )
    assert conflict.value.code == ErrorCode.IDEMPOTENCY_KEY_REUSED

    with pytest.raises(DomainError) as bad_replay_err:
        create_incident(
            *scope,
            idempotency_key=uuid4(),
            kind="panels",
            title="Invalid replay date",
            notes="",
            starts_at=midnight(first_day),
            ends_at=None,
            effect="reduced_capacity",
            stations_out=[],
            available_dc_mw=122.0,
            expected_return_on=datetime(2026, 12, 16, 12, 0, tzinfo=UTC),
        )
    assert bad_replay_err.value.field == "expected_return_on"

    with pytest.raises(DomainError) as missing_key_replay:
        create_incident(
            *scope,
            idempotency_key=uuid4(),
            kind="panels",
            title="Incomplete replay payload",
        )
    assert missing_key_replay.value.code == ErrorCode.INVALID_REQUEST

    # Viewer proposal idempotency treats omitted expected_return_on as None.
    req_key = uuid4()
    base_values = {
        "kind": "panels",
        "title": "Viewer proposal",
        "notes": "",
        "starts_at": midnight(first_day),
        "ends_at": None,
        "effect": "reduced_capacity",
        "stations_out": [],
        "available_dc_mw": 122.0,
    }
    first_req = submit_incident(
        Member(viewer),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        action="create",
        idempotency_key=req_key,
        values=base_values,
    )
    second_req = submit_incident(
        Member(viewer),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        action="create",
        idempotency_key=req_key,
        values={**base_values, "expected_return_on": None},
    )
    assert second_req.pk == first_req.pk

    # Resolve and cancel clear expected_return_on to None.
    for mode in ("resolve", "cancel"):
        row = create_incident(
            *scope,
            kind="inverter",
            title=f"Loss to {mode}",
            notes="",
            starts_at=midnight(first_day),
            ends_at=None,
            effect="stations_out",
            stations_out=[1 if mode == "resolve" else 2],
            available_dc_mw=None,
            expected_return_on=date(2026, 12, 16),
        )
        finished = finish_incident(
            *scope,
            incident_id=row.pk,
            expected_revision=1,
            ends_at=midnight(date(2026, 12, 14)) if mode == "resolve" else None,
            cancel=mode == "cancel",
        )
        finished.refresh_from_db()
        assert finished.expected_return_on is None
        rev2 = IncidentRevision.objects.get(incident=finished, revision=2)
        assert rev2.snapshot["expected_return_on"] is None


def test_expected_return_lifecycle_not_yet_carry_forward_and_stale_guards(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system = make_system(approved=True)
    plant = make_plant(system)
    viewer = add_viewer(system)
    first_day = date(2026, 12, 7)
    set_clock(monkeypatch, local_dt(first_day, 10, 0))
    scope = (Member(system.member), system.tenant.pk, system.region.pk, plant.pk)

    admin_client = Client()
    admin_client.force_login(system.member)

    loss = save_incident(
        *scope,
        kind="panels",
        title="Panel repair",
        notes="",
        starts_at=midnight(first_day),
        ends_at=None,
        effect="reduced_capacity",
        stations_out=[],
        available_dc_mw=122.0,
        expected_return_on=date(2026, 12, 16),
    )

    # A week after the day was given, "Still so" caps the next ask at 16 Dec (not 21 Dec).
    set_clock(monkeypatch, local_dt(date(2026, 12, 14), 10, 0))
    still_so = admin_client.post(
        still_open_url(system, plant, loss.pk),
        {"expected_revision": 1, "question": "still_so", "previous_answer_id": None},
        content_type="application/json",
    )
    assert still_so.status_code == 200, still_so.content
    ans1_id = still_so.json()["open_loss_answer_id"]
    assert still_so.json()["open_loss_question"] is None
    assert still_so.json()["open_loss_next_ask_on"] == "2026-12-16"
    assert still_so.json()["expected_return_on"] == "2026-12-16"

    # Rests through 15 Dec 23:59.
    set_clock(monkeypatch, local_dt(date(2026, 12, 15), 23, 59))
    row = admin_client.get(outages_url(system, plant)).json()["results"][0]
    assert row["open_loss_question"] is None
    assert row["open_loss_next_ask_on"] == "2026-12-16"

    # Wakes as expected_return at 16 Dec 00:00 (and stays expected_return on 17 Dec if missed).
    for moment in (local_dt(date(2026, 12, 16), 0, 0), local_dt(date(2026, 12, 17), 8, 0)):
        set_clock(monkeypatch, moment)
        row = admin_client.get(outages_url(system, plant)).json()["results"][0]
        assert row["open_loss_question"] == "expected_return"
        assert row["expected_return_on"] == "2026-12-16"
        assert row["open_loss_next_ask_on"] is None

    # Back to 16 Dec 09:00: stale Still so click gets 409 and does NOT consume expected_return_on.
    set_clock(monkeypatch, local_dt(date(2026, 12, 16), 9, 0))
    stale_still = admin_client.post(
        still_open_url(system, plant, loss.pk),
        {"expected_revision": 1, "question": "still_so", "previous_answer_id": ans1_id},
        content_type="application/json",
    )
    assert stale_still.status_code == 409
    assert stale_still.json()["code"] == "incident_revision_changed"
    assert stale_still.json()["current"]["open_loss_question"] == "expected_return"
    assert stale_still.json()["current"]["expected_return_on"] == "2026-12-16"
    assert OpenLossAnswer.objects.filter(revision__incident=loss).count() == 1

    # Viewer submits an UPDATE proposal BEFORE "Not yet" carrying 2026-12-16; admin opens Inbox.
    pre_not_yet_proposal = submit_incident(
        Member(viewer),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        action="update",
        idempotency_key=uuid4(),
        incident_id=loss.pk,
        expected_revision=1,
        values={
            "kind": "panels",
            "title": "Panel repair",
            "notes": "Parts arriving",
            "starts_at": midnight(first_day),
            "ends_at": None,
            "effect": "reduced_capacity",
            "stations_out": [],
            "available_dc_mw": 122.0,
            "expected_return_on": date(2026, 12, 16),
        },
    )
    inbox_before = request_detail(Member(system.member), system.tenant.pk, pre_not_yet_proposal.pk)
    fp_before = cast(str, inbox_before["review_fingerprint"])
    assert inbox_before["incident"]["before"]["expected_return_on"] == "2026-12-16"
    assert inbox_before["conflict"] is None

    # Admin clicks "Not yet" on 16 Dec 10:00.
    set_clock(monkeypatch, local_dt(date(2026, 12, 16), 10, 0))
    rev_count_before = IncidentRevision.objects.filter(incident=loss).count()
    updated_at_before = PlantIncident.objects.get(pk=loss.pk).updated_at

    not_yet = admin_client.post(
        still_open_url(system, plant, loss.pk),
        {"expected_revision": 1, "question": "expected_return", "previous_answer_id": ans1_id},
        content_type="application/json",
    )
    assert not_yet.status_code == 200, not_yet.content
    ny_body = not_yet.json()
    assert ny_body["open_loss_question"] is None
    assert ny_body["expected_return_on"] is None
    assert ny_body["open_loss_next_ask_on"] == "2026-12-23"
    assert IncidentRevision.objects.filter(incident=loss).count() == rev_count_before
    assert PlantIncident.objects.get(pk=loss.pk).updated_at == updated_at_before
    assert OpenLossAnswer.objects.filter(revision__incident=loss).count() == 2

    # Stale PUT resurrecting consumed 2026-12-16 (or earlier) is refused in EN and TR.
    for lang, expected_msg in (
        ("en", "Choose a day after 16 December 2026, or leave this blank."),
        ("tr", "16 Aral\u0131k 2026 tarihinden sonraki bir gün seçin veya boş b\u0131rak\u0131n."),
    ):
        with translation.override(lang):
            resurrect = admin_client.put(
                f"{outages_url(system, plant)}{loss.pk}/",
                {
                    **partial_payload(first_day, expected_return_on="2026-12-16"),
                    "expected_revision": 1,
                },
                content_type="application/json",
                headers={"Accept-Language": lang},
            )
        assert resurrect.status_code == 400, (lang, resurrect.content)
        assert resurrect.json()["fields"]["expected_return_on"] == expected_msg

    # Open Inbox review_fingerprint changed (409 review_context_changed); refreshed detail shows
    # historical before="2026-12-16" AND conflict, and approving with refreshed fp raises conflict.
    with pytest.raises(ConflictError) as fp_err:
        approve_request(
            Member(system.member),
            system.tenant.pk,
            pre_not_yet_proposal.pk,
            review_fingerprint=fp_before,
        )
    assert fp_err.value.code == ErrorCode.REVIEW_CONTEXT_CHANGED

    inbox_after = request_detail(Member(system.member), system.tenant.pk, pre_not_yet_proposal.pk)
    assert inbox_after["review_fingerprint"] != fp_before
    assert inbox_after["incident"]["before"]["expected_return_on"] == "2026-12-16"
    assert inbox_after["conflict"] is not None
    assert inbox_after["conflict"]["code"] == ErrorCode.REQUEST_CONFLICT.value
    with pytest.raises(ConflictError) as req_conflict:
        approve_request(
            Member(system.member),
            system.tenant.pk,
            pre_not_yet_proposal.pk,
            review_fingerprint=cast(str, inbox_after["review_fingerprint"]),
        )
    assert req_conflict.value.code == ErrorCode.REQUEST_CONFLICT

    # A proposal submitted AFTER "Not yet" sees before.expected_return_on == None.
    set_clock(monkeypatch, local_dt(date(2026, 12, 16), 10, 5))
    post_not_yet_proposal = submit_incident(
        Member(viewer),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        action="update",
        idempotency_key=uuid4(),
        incident_id=loss.pk,
        expected_revision=1,
        values={
            "kind": "panels",
            "title": "Panel repair",
            "notes": "Updated note after not yet",
            "starts_at": midnight(first_day),
            "ends_at": None,
            "effect": "reduced_capacity",
            "stations_out": [],
            "available_dc_mw": 122.0,
            "expected_return_on": None,
        },
    )
    post_detail = request_detail(Member(system.member), system.tenant.pk, post_not_yet_proposal.pk)
    assert post_detail["incident"]["before"]["expected_return_on"] is None
    assert post_detail["conflict"] is None

    # Setting a new expected day (2026-12-20) on 16 Dec after "Not yet" (unchanged loss state, D3):
    # creates rev 2, writes ZERO extra OpenLossAnswer, keeps resting through 19 Dec, wakes 20 Dec.
    answers_before_edit = OpenLossAnswer.objects.filter(revision__incident=loss).count()
    new_day_edit = admin_client.put(
        f"{outages_url(system, plant)}{loss.pk}/",
        {
            **partial_payload(first_day, expected_return_on="2026-12-20"),
            "expected_revision": 1,
        },
        content_type="application/json",
    )
    assert new_day_edit.status_code == 200, new_day_edit.content
    assert new_day_edit.json()["revision"] == 2
    assert new_day_edit.json()["expected_return_on"] == "2026-12-20"
    assert OpenLossAnswer.objects.filter(revision__incident=loss).count() == answers_before_edit

    for moment in (local_dt(date(2026, 12, 16), 11, 0), local_dt(date(2026, 12, 19), 23, 59)):
        set_clock(monkeypatch, moment)
        row = admin_client.get(outages_url(system, plant)).json()["results"][0]
        assert row["open_loss_question"] is None
        assert row["expected_return_on"] == "2026-12-20"
        assert row["open_loss_next_ask_on"] == "2026-12-20"

    set_clock(monkeypatch, local_dt(date(2026, 12, 20), 0, 0))
    awake_20 = admin_client.get(outages_url(system, plant)).json()["results"][0]
    assert awake_20["open_loss_question"] == "expected_return"
    assert awake_20["expected_return_on"] == "2026-12-20"

    # A changed loss that is saved with its expected day is a new word on it, and rests as well.
    set_clock(monkeypatch, local_dt(date(2026, 12, 16), 12, 0))
    changed_state = admin_client.put(
        f"{outages_url(system, plant)}{loss.pk}/",
        {
            **partial_payload(first_day, available_dc_mw=118.0, expected_return_on="2026-12-20"),
            "expected_revision": 2,
        },
        content_type="application/json",
    )
    assert changed_state.status_code == 200, changed_state.content
    row_after_state_change = admin_client.get(outages_url(system, plant)).json()["results"][0]
    assert row_after_state_change["open_loss_question"] is None
    assert row_after_state_change["open_loss_next_ask_on"] == "2026-12-20"
    assert row_after_state_change["expected_return_on"] == "2026-12-20"

    # Setting a past/today expected_return_on (2026-12-15) after a 16 Dec Still so (on a loss with
    # no consumed day) wakes expected_return immediately instead of being swallowed.
    set_clock(monkeypatch, local_dt(date(2026, 12, 15), 12, 0))
    plain_loss = save_incident(
        *scope,
        kind="inverter",
        title="Station 3",
        notes="",
        starts_at=midnight(first_day),
        ends_at=None,
        effect="stations_out",
        stations_out=[3],
        available_dc_mw=None,
    )
    set_clock(monkeypatch, local_dt(date(2026, 12, 16), 12, 0))
    record_open_loss_answer(
        *scope,
        incident_id=plain_loss.pk,
        expected_revision=1,
        question=OpenLossQuestionKind.STILL_SO,
        previous_answer_id=None,
    )
    save_incident(
        *scope,
        incident_id=plain_loss.pk,
        expected_revision=1,
        kind="inverter",
        title="Station 3",
        notes="",
        starts_at=midnight(first_day),
        ends_at=None,
        effect="stations_out",
        stations_out=[3],
        available_dc_mw=None,
        expected_return_on=date(2026, 12, 15),
    )
    plain_state = open_loss_states_for_incidents(
        plant, [PlantIncident.objects.get(pk=plain_loss.pk)], local_dt(date(2026, 12, 16), 12, 5)
    )[plain_loss.pk]
    assert plain_state.kind == OpenLossQuestionKind.EXPECTED_RETURN
    assert plain_state.expected_return_on == date(2026, 12, 15)


@pytest.mark.parametrize("language", ["en", "tr"])
def test_mail_expected_return_wording_privacy_byte_identity_and_not_yet_rest(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    monkeypatch: pytest.MonkeyPatch,
    language: str,
) -> None:
    system, plant, fixture_delivery, facts = method_email
    zone = system.region.timezone
    fixture_delivery.delete()

    day_14 = date(2026, 12, 14)
    day_16 = date(2026, 12, 16)
    send_at = local_dt(day_16, 9, 0, zone)
    finished_morning(plant, send_at)
    issue_14_at = local_dt(date(2026, 12, 13), 8, 40, zone)
    issue_15_at = local_dt(day_14, 8, 40, zone)
    issue_today_at = local_dt(date(2026, 12, 15), 8, 40, zone)
    issue_tomorrow_at = local_dt(day_16, 8, 40, zone)
    enrol_capacity(
        plant,
        system.admin,
        local_dt(date(2026, 11, 1), 0, 0, zone),
        (Row(1, HISTORY_FROM, 100, 130.48, 28),),
    )
    scope = (Member(system.member), system.tenant.pk, system.region.pk, plant.pk)
    # Record both losses strictly before the earliest issue that pins them (13 Dec 08:40).
    set_clock(monkeypatch, local_dt(date(2026, 12, 12), 9, 0, zone))

    # Station loss with no expected day (still_so) beside panel loss due 16 Dec (expected_return).
    station_loss = save_incident(
        *scope,
        kind="inverter",
        title="Secret station title",
        notes="Secret station note 4",
        starts_at=midnight(date(2026, 12, 1), zone),
        ends_at=None,
        effect="stations_out",
        stations_out=[4],
        available_dc_mw=None,
    )
    panel_loss = save_incident(
        *scope,
        kind="panels",
        title="Secret panel title",
        notes="Secret panel note",
        starts_at=midnight(date(2026, 12, 7), zone),
        ends_at=None,
        effect="reduced_capacity",
        stations_out=[],
        available_dc_mw=122.0,
        expected_return_on=None,
    )
    pinned_issues = [
        _pin_issue_with_losses(
            issue(facts, day_14, issue_14_at, 50), zone, station_loss, panel_loss
        ),
        _pin_issue_with_losses(
            issue(facts, date(2026, 12, 15), issue_15_at, 52), zone, station_loss, panel_loss
        ),
        _pin_issue_with_losses(
            issue(facts, day_16, issue_today_at, 55), zone, station_loss, panel_loss
        ),
        _pin_issue_with_losses(
            issue(facts, date(2026, 12, 17), issue_tomorrow_at, 70), zone, station_loss, panel_loss
        ),
    ]
    for pinned_issue in pinned_issues:
        assumed = assumed_state_for_issue(pinned_issue)
        assert assumed == AssumedState(
            stations_in_service=27,
            station_count=28,
            panels_mwp=122.0,
            whole_plant=False,
            since=None,
            losses=(
                CountedLoss(date(2026, 12, 1), 1, None, (4,)),
                CountedLoss(date(2026, 12, 7), None, 122.0),
            ),
        )
    schedule = save_forecast_schedule(
        system,
        ["ext-to@example.test", "ext-cc@example.test", "ext-bcc@example.test"],
        include=False,
        hidden=False,
        address_roles=(
            AddressChoice("ext-to@example.test", RecipientRole.TO, frozenset()),
            AddressChoice("ext-cc@example.test", RecipientRole.CC, frozenset()),
            AddressChoice("ext-bcc@example.test", RecipientRole.BCC, frozenset()),
        ),
    )
    schedule.language = language
    schedule.save(update_fields=("language",))
    pre_delivery = queue_forecast_slot(schedule, (day_14 - TODAY).days)
    queued = queue_forecast_slot(schedule, (day_16 - TODAY).days)

    # A future expected_return_on ends the question about its loss and is itself in no email.
    pre_at = local_dt(day_14, 9, 0, zone)
    assert len(cast(list[Any], compose(pre_delivery, pre_at).context["open_losses"])) == 2
    ctx_still_so_on_16 = compose(queued, send_at).context
    msg_still_so_on_16 = render_message(
        queued, ctx_still_so_on_16, prepared_at=send_at, stale=False
    )

    # Enter expected_return_on later (14 Dec 08:50, before pre_at = 09:00).
    set_clock(monkeypatch, local_dt(day_14, 8, 50, zone))
    save_incident(
        *scope,
        incident_id=panel_loss.pk,
        expected_revision=1,
        kind="panels",
        title="Secret panel title",
        notes="Secret panel note",
        starts_at=midnight(date(2026, 12, 7), zone),
        ends_at=None,
        effect="reduced_capacity",
        stations_out=[],
        available_dc_mw=122.0,
        expected_return_on=day_16,
    )
    ctx_with_future = compose(pre_delivery, pre_at).context
    msg_with_future = render_message(pre_delivery, ctx_with_future, prepared_at=pre_at, stale=False)
    pre_losses = cast(list[dict[str, Any]], ctx_with_future["open_losses"])
    assert [item["effect"] for item in pre_losses] == ["stations_out"]
    with translation.override(language):
        due = assumed_day(day_16)
    for body in (str(msg_with_future.body), unescape(str(msg_with_future.alternatives[0][0]))):
        assert due not in body.replace("\xa0", " ")

    # On 16 Dec: mail carries one still_so line beside one expected_return line; delivered as ONE
    # shared message to To/Cc/Bcc recipients.
    asked_ctx = compose(queued, send_at).context
    stored_losses = cast(list[dict[str, Any]], asked_ctx["open_losses"])
    assert stored_losses == [
        {
            "effect": "stations_out",
            "since": "2026-12-01",
            "question": "still_so",
            "panels_mwp": None,
            "stations_out_count": 1,
            "stations_out": [4],
            "expected_return_on": None,
        },
        {
            "effect": "reduced_capacity",
            "since": "2026-12-07",
            "question": "expected_return",
            "panels_mwp": 122.0,
            "stations_out_count": None,
            "expected_return_on": "2026-12-16",
        },
    ]
    mail.outbox.clear()
    assert process_notification(queued.pk, send_at)
    assert len(mail.outbox) == 1
    msg_asked = mail.outbox[0]
    assert isinstance(msg_asked, EmailMultiAlternatives)
    assert msg_asked.to == ["ext-to@example.test"]
    assert msg_asked.cc == ["ext-cc@example.test"]
    assert msg_asked.bcc == ["ext-bcc@example.test"]
    html_asked = unescape(str(msg_asked.alternatives[0][0]))

    # Privacy-by-difference: replacing only the expected-day question with still_so reproduces the
    # base mail byte-for-byte in both text and HTML (proving only the expected day was added).
    still_tail, expected_tail, expected_tail_html = {
        "en": (
            ". Still so?",
            "; expected return 16 Dec 2026. Back to normal?",
            "; expected return 16\xa0Dec\xa02026. Back to normal?",
        ),
        "tr": (
            ". H\u00e2l\u00e2 b\u00f6yle mi?",
            "; beklenen d\u00f6n\u00fc\u015f 16 Aral\u0131k 2026. Normale d\u00f6nd\u00fc m\u00fc?",
            "; beklenen d\u00f6n\u00fc\u015f 16\xa0Aral\u0131k\xa02026. Normale "
            "d\u00f6nd\u00fc m\u00fc?",
        ),
    }[language]
    assert str(msg_asked.body).replace(expected_tail, still_tail) == str(msg_still_so_on_16.body)
    assert str(msg_asked.alternatives[0][0]).replace(expected_tail_html, still_tail) == str(
        msg_still_so_on_16.alternatives[0][0]
    )

    expected_station, expected_panel, expected_panel_html = {
        "en": (
            "Inverter station 4 out since 1 Dec 2026, counted as out for tomorrow. Still out?",
            (
                "Only 122 MWp of panel capacity in service since 7 Dec 2026"
                "; expected return 16 Dec 2026. Back to normal?"
            ),
            (
                "Only 122\xa0MWp of panel capacity in service since 7\xa0Dec\xa02026"
                "; expected return 16\xa0Dec\xa02026. Back to normal?"
            ),
        ),
        "tr": (
            (
                "4 numaral\u0131 inverter istasyonu 1 Aral\u0131k 2026 tarihinden beri "
                "devre d\u0131\u015f\u0131; yar\u0131n\u0131n tahmininde de devre "
                "d\u0131\u015f\u0131 say\u0131l\u0131yor. H\u00e2l\u00e2 devre d\u0131\u015f\u0131 "
                "m\u0131?"
            ),
            (
                "7 Aral\u0131k 2026 tarihinden beri yaln\u0131zca 122 MWp panel g\u00fcc\u00fc "
                "devrede; beklenen d\u00f6n\u00fc\u015f 16 Aral\u0131k 2026. Normale "
                "d\u00f6nd\u00fc m\u00fc?"
            ),
            (
                "7\xa0Aral\u0131k\xa02026 tarihinden beri yaln\u0131zca 122\xa0MWp panel "
                "g\u00fcc\u00fc "
                "devrede; beklenen d\u00f6n\u00fc\u015f 16\xa0Aral\u0131k\xa02026. Normale "
                "d\u00f6nd\u00fc m\u00fc?"
            ),
        ),
    }[language]
    assert expected_station in str(msg_asked.body)
    assert expected_panel in str(msg_asked.body)
    assert expected_panel_html in html_asked
    for forbidden in ("Secret station", "Secret panel", "note 4"):
        assert forbidden not in str(msg_asked.body)
        assert forbidden not in html_asked

    # Station and panel-capacity expected_return prompts in kWp units (roof plant scaling).
    station_expected_prompt = [
        {
            "effect": "stations_out",
            "since": "2026-12-01",
            "question": "expected_return",
            "panels_mwp": None,
            "stations_out_count": 1,
            "expected_return_on": "2026-12-16",
        }
    ]
    kwp_units = display_units_for(0.5, "unlicensed").as_dict()
    msg_station_exp = render_message(
        queued,
        {**asked_ctx, "open_losses": station_expected_prompt, "display_units": kwp_units},
        prepared_at=send_at,
        stale=False,
    )
    expected_station_exp = {
        "en": (
            "1 inverter station out since 1 Dec 2026; expected return 16 Dec 2026. Back to normal?"
        ),
        "tr": (
            "1 Aral\u0131k 2026 tarihinden beri 1 inverter istasyonu "
            "devre d\u0131\u015f\u0131; beklenen d\u00f6n\u00fc\u015f 16 Aral\u0131k 2026. "
            "Normale d\u00f6nd\u00fc m\u00fc?"
        ),
    }[language]
    assert expected_station_exp in str(msg_station_exp.body)

    panel_kwp_prompt = [
        {
            "effect": "reduced_capacity",
            "since": "2026-12-07",
            "question": "expected_return",
            "panels_mwp": 0.4505,
            "stations_out_count": None,
            "expected_return_on": "2026-12-16",
        }
    ]
    msg_panel_kwp = render_message(
        queued,
        {**asked_ctx, "open_losses": panel_kwp_prompt, "display_units": kwp_units},
        prepared_at=send_at,
        stale=False,
    )
    expected_panel_kwp, expected_panel_kwp_html = {
        "en": (
            (
                "Only 450.5 kWp of panel capacity in service since 7 Dec 2026"
                "; expected return 16 Dec 2026. Back to normal?"
            ),
            (
                "Only 450.5\xa0kWp of panel capacity in service since 7\xa0Dec\xa02026"
                "; expected return 16\xa0Dec\xa02026. Back to normal?"
            ),
        ),
        "tr": (
            (
                "7 Aral\u0131k 2026 tarihinden beri yaln\u0131zca 450,5 kWp panel "
                "g\u00fcc\u00fc devrede; beklenen d\u00f6n\u00fc\u015f 16 Aral\u0131k 2026. "
                "Normale d\u00f6nd\u00fc m\u00fc?"
            ),
            (
                "7\xa0Aral\u0131k\xa02026 tarihinden beri yaln\u0131zca 450,5\xa0kWp panel "
                "g\u00fcc\u00fc "
                "devrede; beklenen d\u00f6n\u00fc\u015f 16\xa0Aral\u0131k\xa02026. Normale "
                "d\u00f6nd\u00fc m\u00fc?"
            ),
        ),
    }[language]
    assert expected_panel_kwp in str(msg_panel_kwp.body)
    assert expected_panel_kwp_html in unescape(str(msg_panel_kwp.alternatives[0][0]))

    # After "Not yet" on 16 Dec: panel loss is omitted from mail through 22 Dec, or through 19 Dec
    # when a new expected day (20 Dec) is set in the editor, and wakes on 20 Dec as expected_return.
    set_clock(monkeypatch, local_dt(day_16, 10, 5, zone))
    record_open_loss_answer(
        *scope,
        incident_id=panel_loss.pk,
        expected_revision=2,
        question=OpenLossQuestionKind.EXPECTED_RETURN,
        previous_answer_id=None,
    )
    after_not_yet = cast(
        list[dict[str, Any]],
        compose(queued, local_dt(date(2026, 12, 22), 9, 0, zone)).context["open_losses"],
    )
    assert len(after_not_yet) == 1
    assert after_not_yet[0]["effect"] == "stations_out"

    # Set new expected return day 2026-12-20 without changing loss state -> quiet 17-19, wakes 20.
    set_clock(monkeypatch, local_dt(day_16, 10, 10, zone))
    save_incident(
        *scope,
        incident_id=panel_loss.pk,
        expected_revision=2,
        kind="panels",
        title="Secret panel title",
        notes="Secret panel note",
        starts_at=midnight(date(2026, 12, 7), zone),
        ends_at=None,
        effect="reduced_capacity",
        stations_out=[],
        available_dc_mw=122.0,
        expected_return_on=date(2026, 12, 20),
    )
    quiet_19 = cast(
        list[dict[str, Any]],
        compose(queued, local_dt(date(2026, 12, 19), 9, 0, zone)).context["open_losses"],
    )
    assert len(quiet_19) == 1
    woken_20 = cast(
        list[dict[str, Any]],
        compose(queued, local_dt(date(2026, 12, 20), 9, 0, zone)).context["open_losses"],
    )
    assert len(woken_20) == 2
    assert woken_20[1]["question"] == "expected_return"
    assert woken_20[1]["expected_return_on"] == "2026-12-20"


def test_frozen_delivery_drops_answered_or_rescheduled_expected_return_and_handles_damage(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    system, plant, delivery, facts = method_email
    zone = system.region.timezone
    enrol_capacity(
        plant,
        system.admin,
        SLOT - timedelta(days=5),
        (Row(1, HISTORY_FROM, 100, 130.48, 28),),
    )
    scope = (Member(system.member), system.tenant.pk, system.region.pk, plant.pk)
    set_clock(monkeypatch, MORNING - timedelta(days=2))
    station_loss = save_incident(
        *scope,
        kind="inverter",
        title="Station 4",
        notes="",
        starts_at=midnight(TODAY - timedelta(days=3), zone),
        ends_at=None,
        effect="stations_out",
        stations_out=[4],
        available_dc_mw=None,
    )
    expected_loss = save_incident(
        *scope,
        kind="panels",
        title="Panels due today",
        notes="",
        starts_at=midnight(TODAY - timedelta(days=2), zone),
        ends_at=None,
        effect="reduced_capacity",
        stations_out=[],
        available_dc_mw=122.0,
        expected_return_on=TODAY,
    )
    _pin_issue_with_losses(
        issue(facts, TODAY, MORNING - timedelta(days=1), 55), zone, station_loss, expected_loss
    )
    _pin_issue_with_losses(issue(facts, TOMORROW, MORNING, 70), zone, station_loss, expected_loss)

    # Freeze delivery on TODAY with both still_so and expected_return prompts.
    prepare_delivery(delivery, SLOT)
    delivery.refresh_from_db()
    frozen = delivery.prepared_message
    assert frozen is not None
    assert len(frozen["report_context"]["open_losses"]) == 2
    assert "Back to normal?" in frozen["body"]
    frozen_subject = frozen["subject"]
    frozen_attachment = frozen["attachment_base64"]

    # Admin presses "Not yet" after freeze -> retry drops ONLY the expected_return prompt.
    set_clock(monkeypatch, SLOT + timedelta(minutes=2))
    record_open_loss_answer(
        *scope,
        incident_id=expected_loss.pk,
        expected_revision=1,
        question=OpenLossQuestionKind.EXPECTED_RETURN,
        previous_answer_id=None,
    )
    seen: list[EmailMultiAlternatives] = []
    with replying(lambda msg: seen.append(cast(EmailMultiAlternatives, msg))):
        assert process_notification(delivery.pk, SLOT + timedelta(minutes=3))
    delivery.refresh_from_db()
    assert len(seen) == 1
    assert seen[0].subject == frozen_subject
    assert delivery.prepared_message is not None
    assert delivery.prepared_message["attachment_base64"] == frozen_attachment
    assert "expected return" not in str(seen[0].body)
    assert "Inverter station " in str(seen[0].body)

    # Rescheduling expected_return_on into the future after a freeze drops the outdated expected
    # prompt without adding still_so (removal-only).
    set_clock(monkeypatch, SLOT - timedelta(hours=16))
    resched_loss = save_incident(
        *scope,
        kind="panels",
        title="Rescheduled panels",
        notes="",
        starts_at=midnight(TODAY - timedelta(days=2), zone),
        ends_at=None,
        effect="reduced_capacity",
        stations_out=[],
        available_dc_mw=110.0,
        expected_return_on=TODAY,
    )
    set_clock(monkeypatch, SLOT + timedelta(minutes=5))
    second_delivery = queue_forecast_slot(delivery.schedule, 1)
    second_slot = SLOT + timedelta(minutes=30)
    second_delivery.scheduled_for = second_slot
    second_delivery.preparation_deadline = second_slot + timedelta(minutes=15)
    second_delivery.save(update_fields=("scheduled_for", "preparation_deadline"))
    prepare_delivery(second_delivery, second_slot + timedelta(minutes=1))
    second_delivery.refresh_from_db()
    assert second_delivery.prepared_message is not None
    assert "110 MWp" in second_delivery.prepared_message["body"]
    set_clock(monkeypatch, second_slot + timedelta(minutes=2))
    save_incident(
        *scope,
        incident_id=resched_loss.pk,
        expected_revision=1,
        kind="panels",
        title="Rescheduled panels",
        notes="",
        starts_at=midnight(TODAY - timedelta(days=2), zone),
        ends_at=None,
        effect="reduced_capacity",
        stations_out=[],
        available_dc_mw=110.0,
        expected_return_on=TODAY + timedelta(days=4),
    )
    prepare_delivery(second_delivery, second_slot + timedelta(minutes=3))
    second_delivery.refresh_from_db()
    assert second_delivery.prepared_message is not None
    assert "110 MWp" not in second_delivery.prepared_message["body"]
    assert "Inverter station " in second_delivery.prepared_message["body"]

    # Changing ONLY expected_return_on between two dates that are BOTH due (same loss state and
    # same question kind expected_return) drops the obsolete expected-day line on retry, adds no
    # corrected line, and keeps every other frozen byte identical.
    old_due_day = TODAY - timedelta(days=1)
    set_clock(monkeypatch, SLOT - timedelta(hours=16))
    corrected_loss = save_incident(
        *scope,
        kind="panels",
        title="Overdue panels",
        notes="",
        starts_at=midnight(TODAY - timedelta(days=5), zone),
        ends_at=None,
        effect="reduced_capacity",
        stations_out=[],
        available_dc_mw=95.0,
        expected_return_on=old_due_day,
    )
    third_slot = SLOT + timedelta(minutes=50)
    set_clock(monkeypatch, third_slot)
    third_delivery = delivery_at(delivery.schedule, third_slot)
    prepare_delivery(third_delivery, third_slot + timedelta(minutes=1))
    third_delivery.refresh_from_db()
    frozen_third = copy.deepcopy(third_delivery.prepared_message)
    assert frozen_third is not None
    with translation.override(third_delivery.language):
        old_due_label = assumed_day(old_due_day)
        new_due_label = assumed_day(TODAY)
        since_label = assumed_day(TODAY - timedelta(days=5))
    assert f"Only 95 MWp of panel capacity in service since {since_label};" in frozen_third["body"]
    assert f"; expected return {old_due_label}. Back to normal?" in frozen_third["body"]
    set_clock(monkeypatch, third_slot + timedelta(minutes=2))
    save_incident(
        *scope,
        incident_id=corrected_loss.pk,
        expected_revision=1,
        kind="panels",
        title="Overdue panels",
        notes="",
        starts_at=midnight(TODAY - timedelta(days=5), zone),
        ends_at=None,
        effect="reduced_capacity",
        stations_out=[],
        available_dc_mw=95.0,
        expected_return_on=TODAY,
    )
    seen_corrected: list[EmailMultiAlternatives] = []
    with replying(lambda msg: seen_corrected.append(cast(EmailMultiAlternatives, msg))):
        assert process_notification(third_delivery.pk, third_delivery.preparation_deadline)
    third_delivery.refresh_from_db()
    refreshed_third = third_delivery.prepared_message
    assert refreshed_third is not None
    assert len(seen_corrected) == 1
    sent_body = str(seen_corrected[0].body)
    sent_html = unescape(str(seen_corrected[0].alternatives[0][0]))
    assert f"expected return {old_due_label}" not in sent_body
    assert f"expected return {new_due_label}" not in sent_body
    assert "95 MWp" not in sent_body
    assert "95\xa0MWp" not in sent_html
    assert "Inverter station " in sent_body
    assert refreshed_third["body"] == sent_body
    assert refreshed_third["html"] == str(seen_corrected[0].alternatives[0][0])
    assert [item["effect"] for item in refreshed_third["report_context"]["open_losses"]] == [
        "stations_out"
    ]
    assert all(
        item["expected_return_on"] is None
        for item in refreshed_third["report_context"]["open_losses"]
    )
    for key in frozen_third:
        if key not in ("body", "html", "report_context"):
            assert refreshed_third[key] == frozen_third[key]
    for ctx_key in frozen_third["report_context"]:
        if ctx_key != "open_losses":
            assert (
                refreshed_third["report_context"][ctx_key]
                == frozen_third["report_context"][ctx_key]
            )
    removed_line = (
        f"Only 95 MWp of panel capacity in service since {since_label}"
        f"; expected return {old_due_label}. Back to normal?"
    )
    assert frozen_third["body"].replace(f"{removed_line}\n", "") == sent_body
    removed_line_html = (
        f"Only 95\xa0MWp of panel capacity in service since {since_label.replace(' ', '\xa0')}; "
        f"expected return {old_due_label.replace(' ', '\xa0')}. Back to normal?"
    )
    assert (
        unescape(frozen_third["html"]).replace(
            '<p style="margin:12px 0 0;font-family:Arial,Helvetica,sans-serif;'
            f'font-size:15px;line-height:1.5;color:#172b36;">{removed_line_html}</p>\n',
            "",
        )
        == sent_html
    )

    # Damaged expected_return_on in IncidentRevision.snapshot logs step=open_losses without
    # failing mail.
    rev = IncidentRevision.objects.get(incident=resched_loss, revision=2)
    for bad_value in ("not-a-date", 12345):
        rev.snapshot["expected_return_on"] = bad_value
        rev.save(update_fields=("snapshot",))
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            damaged_ctx = compose(second_delivery, second_slot + timedelta(minutes=4)).context
        assert damaged_ctx["open_losses"] == []
        assert "step=open_losses" in caplog.text

    # An expected_return prompt missing expected_return_on hits the first-prep guard cleanly.
    bad_delivery = queue_forecast_slot(delivery.schedule, 4)
    prepared = compose(bad_delivery, bad_delivery.scheduled_for)
    bad_ctx = {
        **prepared.context,
        "open_losses": [
            {
                "effect": "reduced_capacity",
                "since": (TODAY - timedelta(days=2)).isoformat(),
                "question": "expected_return",
                "panels_mwp": 110.0,
                "stations_out_count": None,
                "expected_return_on": None,
            }
        ],
    }
    monkeypatch.setattr(
        "pyracast.notifications.preparation.compose",
        lambda *_args, **_kwargs: replace(prepared, context=bad_ctx),
    )
    caplog.clear()
    with caplog.at_level(logging.ERROR):
        prepare_delivery(bad_delivery, bad_delivery.scheduled_for)
    bad_delivery.refresh_from_db()
    assert bad_delivery.prepared_message is not None
    assert bad_delivery.prepared_message["report_context"]["open_losses"] == []
    assert "notification_open_loss_prompt_failed" in caplog.text


def test_expected_return_day_and_not_yet_never_change_forecast_inputs_or_outputs(
    morning: Morning,
) -> None:
    zone = morning.system.region.timezone
    morning.hold_previous()
    for member in ForecastMember:
        hold_run(member, gate_run(member, MORNING_REFERENCE), MORNING_REFERENCE)
    collect_point(MORNING_REFERENCE, MORNING_REFERENCE)

    # Seed 65 days of matching weather history and meter observations (>400 daylight hours) so
    # real open-blend-v7 issues all three target days through deliver_method_issue.
    history_first = MORNING_TODAY - 65 * MORNING_DAY
    history_last = MORNING_TODAY - MORNING_DAY
    lat = coordinate_decimal(39.0)
    lon = coordinate_decimal(35.0)
    weather_rows: list[HostedRun] = []
    utc_day = history_first - MORNING_DAY
    while utc_day <= history_last:
        first_hour = datetime.combine(utc_day, time.min, UTC)
        for model in Model:
            ghi, dni, dhi, temp, wind = [], [], [], [], []
            for offset in range(24):
                ts = first_hour + offset * MORNING_HOUR
                local_hour = (ts.hour + 3) % 24 + 0.5
                if 6.0 < local_hour < 18.0:
                    curve = math.sin(math.pi * (local_hour - 6.0) / 12.0)
                    day_factor = 0.72 + 0.28 * ((ts.date().toordinal() % 7) / 6.0)
                    ghi.append(round(820.0 * curve * day_factor, 2))
                    dni.append(round(650.0 * curve * day_factor, 2))
                    dhi.append(round(170.0 * curve * (1.0 - 0.3 * day_factor), 2))
                    temp.append(round(18.0 + 6.0 * curve, 2))
                    wind.append(3.0)
                else:
                    ghi.append(0.0)
                    dni.append(0.0)
                    dhi.append(0.0)
                    temp.append(14.0)
                    wind.append(2.5)
            digest = hashlib.sha256(
                f"{lat}:{lon}:{model.value}:fixed_24h:{first_hour.isoformat()}".encode()
            ).hexdigest()
            weather_rows.append(
                HostedRun(
                    model=model,
                    kind="fixed_24h",
                    run_time=None,
                    first_hour=first_hour,
                    hour_count=24,
                    latitude=lat,
                    longitude=lon,
                    mode="paid",
                    cell_latitude=float(lat),
                    cell_longitude=float(lon),
                    elevation_m=1000.0,
                    ghi=ghi,
                    dni=dni,
                    dhi=dhi,
                    temperature_2m=temp,
                    wind_speed_10m=wind,
                    request={},
                    fetched_at=MORNING_REFERENCE - 2 * MORNING_HOUR,
                    sha256=digest,
                )
            )
        utc_day += MORNING_DAY
    seed_hosted_runs(weather_rows, ignore_conflicts=True, batch_size=500)

    first_day = MORNING_TODAY - 5 * MORNING_DAY

    def seed_meter(system: System, plant: Plant) -> None:
        configuration = plant.current_configuration
        assert configuration is not None
        rows: list[ProductionObservation] = []
        day = history_first
        while day <= history_last:
            start, end = local_day_bounds(day, zone)
            hour = start
            while hour < end:
                local_hour = (hour.astimezone(UTC).hour + 3) % 24 + 0.5
                if 6.0 < local_hour < 18.0:
                    curve = math.sin(math.pi * (local_hour - 6.0) / 12.0)
                    day_factor = 0.72 + 0.28 * ((hour.date().toordinal() % 7) / 6.0)
                    energy = round(min(70.0, 58.0 * curve * day_factor), 3)
                else:
                    energy = 0.0
                rows.append(
                    ProductionObservation(
                        plant=plant,
                        configuration=configuration,
                        measurement_basis=configuration.measurement_basis,
                        starts_at=hour,
                        ends_at=hour + MORNING_HOUR,
                        energy_mwh=energy,
                        quality="valid",
                        source="manual",
                        is_current=True,
                        recorded_by=system.member,
                    )
                )
                hour += MORNING_HOUR
            day += MORNING_DAY
        ProductionObservation.objects.bulk_create(rows, batch_size=2000)

    def make_site(label: str | None) -> tuple[System, Plant]:
        if label is None:
            system, plant = morning.system, morning.plant
        else:
            system, plant = neutral_plant(morning.monkeypatch, label=label)
            enroll(system, plant, morning.monkeypatch, at=MORNING_REFERENCE - 4 * MORNING_DAY)
            morning.monkeypatch.setattr(timezone, "now", lambda: morning.now)
        seed_meter(system, plant)
        return system, plant

    def issue_site(plant: Plant) -> list[dict[str, Any]]:
        job = pending_slot(plant, MORNING_REFERENCE)
        morning.now = MORNING_REFERENCE + MORNING_TICK
        deliver_method_issue(job.pk)
        job.refresh_from_db()
        while job.status == SlotStatus.RETRY:
            morning.now = job.available_at + MORNING_TICK
            deliver_method_issue(job.pk)
            job.refresh_from_db()
        assert job.status == SlotStatus.SUCCEEDED
        rows = list(MethodIssue.objects.filter(plant=plant).order_by("issued_at", "target_date"))
        assert [row.target_date for row in rows] == list(MORNING_DAYS)
        records: list[dict[str, Any]] = []
        for row in rows:
            assert row.status == "issued"
            assert row.payloads is not None
            assert set(row.payloads) == {"60", "15"}
            prepared = prepare_recorded_issue(row)
            in_force = [
                fact
                for fact in prepared.inputs.plant.facts_by_date
                if fact.first_day <= row.target_date
            ][-1]
            assert in_force.dc_mw == pytest.approx(46.0)
            assumed = assumed_state_for_issue(row)
            assert assumed is not None
            assert not assumed.whole_plant
            assert assumed.panels_mwp == pytest.approx(46.0)
            normalized_payloads: dict[str, dict[str, Any]] = {}
            for resolution, payload in row.payloads.items():
                assert cast(float, payload["energy_mwh"]) > 0
                assert payload["configuration"]["id"] == row.configuration_id
                normalized_payloads[resolution] = {
                    **payload,
                    "configuration": {
                        k: v for k, v in payload["configuration"].items() if k != "id"
                    },
                }
            records.append(
                {
                    "target_date": row.target_date,
                    "intervals": {
                        res: payload["intervals"] for res, payload in row.payloads.items()
                    },
                    "steps": row.steps,
                    "daily_totals": {
                        res: (
                            payload["energy_mwh"],
                            payload["partial_energy_mwh"],
                            payload["daylight"],
                        )
                        for res, payload in row.payloads.items()
                    },
                    "dated_facts": prepared.inputs.plant.facts_by_date,
                    "facts_sha256": row.inputs["facts_sha256"],
                    "assumed_state": assumed,
                    "payloads": normalized_payloads,
                    "outage_scenarios": row.outage_scenarios,
                    "inputs_without_revision_ids": {
                        key: value
                        for key, value in row.inputs.items()
                        if key != "incident_revision_ids"
                    },
                    "incident_revision_ids": list(row.inputs["incident_revision_ids"]),
                }
            )
        return records

    def without_revision_provenance(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [
            {key: value for key, value in record.items() if key != "incident_revision_ids"}
            for record in records
        ]

    # Build three identical sites sharing the same weather runs and meter history, varying only
    # expected_return_on and "Not yet" on an open partial loss recorded before the slot.
    sites = [make_site(None), make_site("expected"), make_site("not-yet")]
    losses: list[PlantIncident] = []
    morning.now = MORNING_REFERENCE - 2 * MORNING_DAY
    for system, plant in sites:
        losses.append(
            save_incident(
                Member(system.member),
                system.tenant.pk,
                system.region.pk,
                plant.pk,
                kind="panels",
                title="Panel loss",
                notes="",
                starts_at=midnight(first_day, zone),
                ends_at=None,
                effect="reduced_capacity",
                stations_out=[],
                available_dc_mw=46.0,
                expected_return_on=None,
            )
        )

    # Sites 2 and 3 set expected_return_on = MORNING_TODAY before the slot (revision 2);
    # all three target days lie on or after the expected day.
    morning.now = MORNING_REFERENCE - 20 * MORNING_MINUTE
    for (system, plant), loss in zip(sites[1:], losses[1:], strict=True):
        save_incident(
            Member(system.member),
            system.tenant.pk,
            system.region.pk,
            plant.pk,
            incident_id=loss.pk,
            expected_revision=1,
            kind="panels",
            title="Panel loss",
            notes="",
            starts_at=midnight(first_day, zone),
            ends_at=None,
            effect="reduced_capacity",
            stations_out=[],
            available_dc_mw=46.0,
            expected_return_on=MORNING_TODAY,
        )

    # Site 3 also records "Not yet" before the slot (writes zero new IncidentRevision rows).
    morning.now = MORNING_REFERENCE - 10 * MORNING_MINUTE
    system_ny, plant_ny = sites[2]
    record_open_loss_answer(
        Member(system_ny.member),
        system_ny.tenant.pk,
        system_ny.region.pk,
        plant_ny.pk,
        incident_id=losses[2].pk,
        expected_revision=2,
        question=OpenLossQuestionKind.EXPECTED_RETURN,
        previous_answer_id=None,
    )
    assert IncidentRevision.objects.filter(incident=losses[2]).count() == 2

    baseline = issue_site(sites[0][1])
    with_expected = issue_site(sites[1][1])
    after_not_yet = issue_site(sites[2][1])

    # Forecast intervals, daily totals, dated facts, assumed state, and non-provenance inputs
    # are equal across all three runs; only inputs["incident_revision_ids"] (and each site's
    # configuration.id) reflects the revision provenance.
    assert without_revision_provenance(with_expected) == without_revision_provenance(baseline)
    assert without_revision_provenance(after_not_yet) == without_revision_provenance(baseline)
    expected_revs = [
        IncidentRevision.objects.get(incident=loss, revision=rev).pk
        for loss, rev in zip(losses, (1, 2, 2), strict=True)
    ]
    assert [record["incident_revision_ids"] for record in baseline] == [[expected_revs[0]]] * 3
    assert [record["incident_revision_ids"] for record in with_expected] == [[expected_revs[1]]] * 3
    assert [record["incident_revision_ids"] for record in after_not_yet] == [[expected_revs[2]]] * 3


def test_a_given_return_day_rests_the_question_on_the_page_and_in_the_email_alike(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system = make_system(approved=True)
    plant = make_plant(system)
    client = Client()
    client.force_login(system.member)
    first_day = date(2026, 12, 7)

    def on(day: int, hour: int = 9) -> datetime:
        return local_dt(date(2026, 12, day), hour, 0)

    def asked(day: int, hour: int = 9) -> tuple[str | None, str | None]:
        set_clock(monkeypatch, on(day, hour))
        row = client.get(outages_url(system, plant)).json()["results"][0]
        mailed = [
            prompt.question
            for prompt in open_loss_prompts_known_at(plant.pk, on(day, hour), ISTANBUL)
        ]
        page = row["open_loss_question"]
        assert mailed == ([] if page is None else [page])
        return page, row["open_loss_next_ask_on"]

    def saved(day: int, revision: int | None, **values: Any) -> None:
        set_clock(monkeypatch, on(day, 18))
        url, send = outages_url(system, plant), client.post
        loss = partial_payload(first_day, **values)
        if revision is not None:
            url, send = f"{url}{PlantIncident.objects.get().pk}/", client.put
            loss["expected_revision"] = revision
        answer = send(url, loss, content_type="application/json")
        assert answer.status_code in (200, 201), answer.content

    # Given with the first entry.
    saved(7, None, expected_return_on="2026-12-10")
    assert asked(8) == (None, "2026-12-10")
    assert asked(9, 23) == (None, "2026-12-10")
    assert asked(10, 0) == ("expected_return", None)

    # Moved on the evening it was due: the new day rests the question at most a week.
    saved(10, 1, expected_return_on="2026-12-30")
    assert asked(11) == (None, "2026-12-17")
    # The note is no word on the loss.
    saved(14, 2, expected_return_on="2026-12-30", notes="Part ordered")
    assert asked(16, 23) == (None, "2026-12-17")
    assert asked(17, 0) == ("still_so", None)
    assert asked(18) == ("still_so", None)

    # Taken away: nothing said about the loss is left.
    saved(18, 3, notes="Part ordered")
    assert asked(19) == ("still_so", None)


def test_the_page_names_who_recorded_an_open_loss_and_its_last_confirmation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system = make_system(approved=True)
    plant = make_plant(system)
    User.objects.filter(pk=system.member.pk).update(first_name="Ay\u015fe", last_name="Kaya")
    client = Client()
    client.force_login(system.member)
    set_clock(monkeypatch, local_dt(date(2026, 12, 13), 10, 0))
    recorded = client.post(
        outages_url(system, plant),
        partial_payload(date(2026, 12, 7)),
        content_type="application/json",
    ).json()
    set_clock(monkeypatch, local_dt(date(2026, 12, 14), 10, 0))

    def shown() -> tuple[str | None, str | None]:
        row = client.get(outages_url(system, plant)).json()["results"][0]
        return row["open_loss_recorded_by"], row["open_loss_confirmed_on"]

    assert shown() == ("Ay\u015fe Kaya", None)
    client.post(
        still_open_url(system, plant, recorded["id"]),
        {"expected_revision": 1, "question": "still_so", "previous_answer_id": None},
        content_type="application/json",
    )
    assert shown() == ("Ay\u015fe Kaya", "2026-12-14")
    client.post(
        f"{outages_url(system, plant)}{recorded['id']}/resolve/",
        {"expected_revision": 1, "ends_at": midnight(date(2026, 12, 14)).isoformat()},
        content_type="application/json",
    )
    assert shown() == (None, None)
