import time as stdlib_time
from base64 import b64decode
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import UTC, date, datetime, time, timedelta
from itertools import takewhile
from threading import Event
from types import SimpleNamespace
from typing import Any, cast
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from django.conf import LazySettings
from django.core import mail
from django.core.mail import EmailMessage, EmailMultiAlternatives
from django.db import IntegrityError, close_old_connections, connection, connections, transaction
from django.test import Client, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from psycopg.errors import CheckViolation

from pyracast.accounts.authorization import Member as WorkspaceMember
from pyracast.accounts.authorization import Platform
from pyracast.accounts.operations import remove_workspace_member
from pyracast.background.deadlines import HEARTBEAT_LAG
from pyracast.forecast_method.contract import Member
from pyracast.forecasts.models import CollectionJob, CollectionJobStatus
from pyracast.incidents.capacity_in_service import dated_facts_in_service, partial_outages
from pyracast.incidents.evidence import pinned_incidents
from pyracast.incidents.models import PlantIncident
from pyracast.incidents.operations import finish_incident, save_incident
from pyracast.irradiance import local_day_bounds
from pyracast.mail.errors import DeliveryUncertainError, MailFailure, NotSentError
from pyracast.method_forecasts import forecast_update_scope
from pyracast.method_forecasts import issue as method_issue
from pyracast.method_forecasts.assemble import facts_digest
from pyracast.method_forecasts.forecast_update_reconcile import reconcile_forecast_updates
from pyracast.method_forecasts.forecast_update_runtime import deliver_forecast_update
from pyracast.method_forecasts.forecast_update_scope import FORECAST_UPDATE_MAX_ATTEMPTS
from pyracast.method_forecasts.models import MethodSlotJob, SlotPhase, SlotStatus
from pyracast.notifications import jobs, preparation
from pyracast.notifications.jobs import LEASE_DURATION, process_notification
from pyracast.notifications.mail import message_id, render_message
from pyracast.notifications.models import (
    NotificationDelivery,
    NotificationDeliveryError,
    NotificationDeliveryStatus,
    PreparedMessageKind,
    ReminderSchedule,
)
from pyracast.notifications.operations import configure_reminders
from pyracast.notifications.preparation import ProductionDays, compose, prepare_delivery
from pyracast.notifications.recipients import effective_recipients
from pyracast.notifications.retention import trim_rendered_mail
from pyracast.notifications.scheduler import enqueue_due
from pyracast.notifications.send_window import regular_slot, wait_cutoff
from pyracast.plants import issue_choice
from pyracast.plants.capacity import Row, capacity_rows
from pyracast.plants.issued_forecasts import issued_days
from pyracast.plants.models import (
    ForecastUpdateCallScope,
    ForecastUpdateLane,
    ForecastUpdateState,
    ForecastUpdateStatus,
    IssueVersionReason,
    MeasurementBasis,
    MethodIssue,
    MethodIssueOrigin,
    MethodIssueVersion,
    Plant,
    PlantCapacity,
    PlantConfiguration,
    PlantMethodFacts,
)
from pyracast.plants.operations import set_plant_forecast_interval
from pyracast.regions.models import Region, RegionStatus
from pyracast.regions.operations import correct_location
from tests.support.api import verified_admin
from tests.support.domain import System, make_system
from tests.support.forecast_replay import (
    DAY,
    HOUR,
    ReplayPlant,
    fixed_history,
    hourly_method,
    replay_plant,
    rewrite,
    short_record_method,
    without_reconcile_time_budget,
)
from tests.support.invariants import stored_again
from tests.support.method_email import (
    METHOD,
    MORNING,
    TODAY,
    TOMORROW,
    enroll_reminder,
    finished_morning,
    issue,
)
from tests.support.method_email import local_mail as local_mail
from tests.support.method_email import method_email as method_email
from tests.support.method_email import stable_workbook as stable_workbook
from tests.support.method_issues import (
    HISTORY_FROM,
    LIVE_SLOT,
    VERSION,
    capacity_of,
    enrol_capacity,
    enroll,
)
from tests.support.notification_groups import member as workspace_member
from tests.support.notification_transmission import BACKEND, OpeningBackend
from tests.support.notifications import (
    SLOT,
    attached_sheet,
    delivery_at,
    member_set,
    prepare_without_wait,
)
from tests.support.trash_operations import sibling_plant

pytestmark = pytest.mark.django_db(transaction=True)

ZONE = "Europe/Istanbul"
ISTANBUL = ZoneInfo(ZONE)
CUSTOMER_FORBIDDEN_WORDS = (
    "open-meteo",
    "openmeteo",
    "solcast",
    "icon",
    "gfs",
    "ifs",
    "aifs",
    "ecmwf",
    "noaa",
    "open blend",
    "open_blend",
)


@pytest.fixture(autouse=True)
def _hold_reconcile_time_budget() -> Iterator[None]:
    with without_reconcile_time_budget():
        yield


@pytest.fixture
def opening_backend() -> Iterator[None]:
    OpeningBackend.action, OpeningBackend.reply, OpeningBackend.sent = None, None, []
    try:
        with override_settings(MAILERS={"default": {"BACKEND": BACKEND}}):
            yield
    finally:
        OpeningBackend.action, OpeningBackend.reply, OpeningBackend.sent = None, None, []


def _pin_inputs(row: MethodIssue, zone: str, *records: PlantIncident) -> MethodIssue:
    ids = [record.revisions.get(revision=record.revision).pk for record in records]
    partial = partial_outages(pinned_incidents(row.plant_id, ids))
    assert row.configuration is not None
    facts = dated_facts_in_service(
        capacity_rows(row.capacity), partial, zone, row.configuration.measurement_basis
    )
    existing = dict(row.inputs) if isinstance(row.inputs, dict) else {}
    site = dict(existing.get("site", {})) if isinstance(existing.get("site"), dict) else {}
    return stored_again(
        row,
        inputs={
            **existing,
            "site": {**site, "timezone": zone},
            "incident_revision_ids": ids,
            "facts_sha256": facts_digest(facts),
        },
    )


def _scaled_payloads(
    row: MethodIssue, factor: float
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    assert row.payloads is not None
    assert row.steps is not None
    payloads = deepcopy(row.payloads)
    for res_payload in payloads.values():
        if res_payload.get("energy_mwh") is not None:
            res_payload["energy_mwh"] = round(res_payload["energy_mwh"] * factor, 6)
        daylight = res_payload.get("daylight")
        if isinstance(daylight, dict) and daylight.get("energy_mwh") is not None:
            daylight["energy_mwh"] = round(daylight["energy_mwh"] * factor, 6)
        for item in res_payload.get("intervals", ()):
            if item.get("energy_mwh") is not None:
                item["energy_mwh"] = round(item["energy_mwh"] * factor, 6)
            if item.get("partial_energy_mwh") is not None:
                item["partial_energy_mwh"] = round(item["partial_energy_mwh"] * factor, 6)
            if item.get("mean_power_mw") is not None:
                item["mean_power_mw"] = round(item["mean_power_mw"] * factor, 6)
    steps = deepcopy(row.steps)
    for step in steps:
        step["power_mw"] = round(step["power_mw"] * factor, 6)
    return payloads, steps


def _commit_version(
    row: MethodIssue,
    *,
    factor: float,
    committed_at: datetime,
    version_number: int = 1,
    reason: IssueVersionReason = IssueVersionReason.CAPACITY_RECORD,
    capacity: PlantCapacity | None = None,
    incident_revision_ids: list[int] | None = None,
    inputs: dict[str, Any] | None = None,
    limit_mw: float | None = None,
) -> MethodIssueVersion:
    payloads, steps = _scaled_payloads(row, factor)
    if limit_mw is not None:
        for res_payload in payloads.values():
            res_payload["limit_mw"] = limit_mw
    return MethodIssueVersion.objects.create(
        issue=row,
        plant_id=row.plant_id,
        capacity=row.capacity if capacity is None else capacity,
        version_number=version_number,
        call_fingerprint=f"{version_number:064x}",
        day_fingerprint=f"{version_number + 100:064x}",
        incident_revision_ids=[] if incident_revision_ids is None else incident_revision_ids,
        reason=reason,
        calculated_at=committed_at - timedelta(seconds=10),
        committed_at=committed_at,
        inputs=deepcopy(row.inputs) if inputs is None else inputs,
        diagnostics=deepcopy(row.diagnostics),
        payloads=payloads,
        steps=steps,
        stages=deepcopy(row.stages),
    )


def _seed_replay_mail_plant(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
    *,
    label: str,
    seed_weather: bool = True,
    language: str = "en",
) -> tuple[ReplayPlant, ReminderSchedule]:
    rp = replay_plant(monkeypatch, settings, label=label)
    Region.objects.filter(pk=rp.system.region.pk).update(approved_at=LIVE_SLOT - 2 * DAY)
    rp.system.region.refresh_from_db()
    first_hist = LIVE_SLOT.date() - timedelta(days=5)
    if seed_weather:
        fixed_history(first_hist, 12)
    rp.named_runs(LIVE_SLOT.date(), (Member.ICON_GLOBAL, Member.GFS), LIVE_SLOT - HOUR)
    rp.named_runs(LIVE_SLOT.date() + DAY, (Member.ICON_GLOBAL, Member.GFS), LIVE_SLOT - HOUR)
    rp.named_runs(LIVE_SLOT.date() + 2 * DAY, (Member.ICON_GLOBAL, Member.GFS), LIVE_SLOT - HOUR)
    for offset in range(1, 5):
        rp.meters(
            LIVE_SLOT.date() - timedelta(days=offset),
            collected_at=LIVE_SLOT - timedelta(days=offset) + 6 * HOUR,
        )
    rp.issue_with(hourly_method(VERSION, rp.issued_calls))
    rp.morning(LIVE_SLOT)
    CollectionJob.objects.update(
        status=CollectionJobStatus.SUCCEEDED, lease_token=None, lease_expires_at=None
    )
    schedule = configure_reminders(
        WorkspaceMember(rp.system.member),
        rp.system.tenant.pk,
        rp.system.region.pk,
        expected_member_set=member_set(rp.system.tenant.pk),
        enabled=True,
        recipients=["trader@example.com"],
        language=language,
        now=LIVE_SLOT,
    )
    return rp, schedule


def _workbook_rows(message: EmailMultiAlternatives) -> list[list[object]]:
    sheet = attached_sheet(message)
    return [list(row) for row in sheet.iter_rows(values_only=True)]


def _assert_no_confidential_words(message: EmailMultiAlternatives) -> None:
    ((html, _),) = message.alternatives
    html_text = html.decode() if isinstance(html, bytes) else html
    sheet_text = " ".join(
        str(cell) for row in _workbook_rows(message) for cell in row if cell is not None
    )
    combined = f"{message.subject}\n{message.body}\n{html_text}\n{sheet_text}".casefold()
    for word in CUSTOMER_FORBIDDEN_WORDS:
        assert word not in combined, f"Confidential word {word!r} leaked into customer mail"


# ---------------------------------------------------------------------------
# Version selection, precedence, and query budget
# ---------------------------------------------------------------------------


def test_regular_mail_carries_committed_version_and_respects_issue_precedence(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant, delivery, facts = method_email
    zone = system.region.timezone
    enrol_capacity(
        plant,
        system.admin,
        MORNING - 2 * DAY,
        (Row(1, HISTORY_FROM, 100, 130.48, 28),),
    )
    older_tomorrow = _pin_inputs(issue(facts, TOMORROW, MORNING - DAY, 40), zone)
    today_issue = _pin_inputs(issue(facts, TODAY, MORNING - DAY, 55), zone)
    newer_tomorrow = _pin_inputs(issue(facts, TOMORROW, MORNING, 70), zone)
    # Shadow, future-labelled, retrospective, and wrong-basis rows must never win.
    issue(facts, TOMORROW, MORNING + timedelta(minutes=5), 99, origin=MethodIssueOrigin.SHADOW)
    issue(facts, TOMORROW, SLOT + timedelta(minutes=10), 98)
    issue(
        facts,
        TOMORROW,
        MORNING - timedelta(hours=2),
        97,
        origin=MethodIssueOrigin.RETROSPECTIVE,
        cutoff_at=MORNING - timedelta(hours=3),
    )
    assert plant.current_configuration is not None
    wrong_cfg = deepcopy(plant.current_configuration)
    wrong_cfg.pk = None
    wrong_cfg.revision = 99
    wrong_cfg.measurement_basis = MeasurementBasis.AC_GENERATION
    wrong_cfg.save()
    wrong_basis = issue(facts, TOMORROW, MORNING + timedelta(minutes=1), 96)
    stored_again(wrong_basis, configuration_id=wrong_cfg.pk)

    # Query budget: unversioned current_forward_days = 1 query; issued_days = 1 query.
    current_forward_days = issue_choice.current_forward_days
    with CaptureQueriesContext(connection) as unversioned_queries:
        unversioned_map = current_forward_days(
            plant.pk, TODAY, TOMORROW, known_by=SLOT, slot_until=SLOT
        )
    assert len(unversioned_queries) == 1
    unversioned_tomorrow = unversioned_map[TOMORROW]
    assert unversioned_tomorrow.issue is not None
    assert unversioned_tomorrow.issue.pk == newer_tomorrow.pk
    assert unversioned_tomorrow.version is None

    with CaptureQueriesContext(connection) as issued_queries:
        issued_days(plant.pk, TODAY, TOMORROW, known_by=SLOT, slot_until=SLOT)
    assert len(issued_queries) == 1

    # Commit a newer version on the older issue AND a capacity + partial-loss version on the newer
    # issue whose assumed state and forecast basis visibly differ from the original issue.
    # Even if older_tomorrow has a newer committed_at, newer_tomorrow still wins.
    _commit_version(older_tomorrow, factor=2.0, committed_at=SLOT - timedelta(seconds=5))
    revised_cap = enrol_capacity(
        plant,
        system.admin,
        SLOT - timedelta(minutes=3),
        (Row(1, HISTORY_FROM, 80, 115.0, 28),),
    )
    monkeypatch.setattr(timezone, "now", lambda: SLOT - timedelta(hours=16))
    loss = save_incident(
        WorkspaceMember(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        kind="inverter",
        title="Partial inverter reduction",
        notes="",
        starts_at=local_day_bounds(TODAY - DAY, zone)[0],
        ends_at=None,
        effect="reduced_capacity",
        stations_out=[],
        available_dc_mw=90.0,
    )
    loss_rev_id = loss.revisions.get().pk
    assert newer_tomorrow.configuration is not None
    revised_facts_digest = facts_digest(
        dated_facts_in_service(
            capacity_rows(revised_cap),
            partial_outages(pinned_incidents(plant.pk, [loss_rev_id])),
            zone,
            newer_tomorrow.configuration.measurement_basis,
        )
    )
    tomorrow_ver = _commit_version(
        newer_tomorrow,
        factor=1.25,
        committed_at=SLOT - timedelta(minutes=1),
        reason=IssueVersionReason.OUTAGE_RECORD,
        capacity=revised_cap,
        incident_revision_ids=[loss_rev_id],
        inputs={
            **deepcopy(newer_tomorrow.inputs),
            "incident_revision_ids": [loss_rev_id],
            "facts_sha256": revised_facts_digest,
        },
        limit_mw=80.0,
    )
    today_ver = _commit_version(
        today_issue,
        factor=1.1,
        committed_at=SLOT - timedelta(minutes=1),
        reason=IssueVersionReason.OUTAGE_RECORD,
        capacity=revised_cap,
        incident_revision_ids=[loss_rev_id],
        inputs={
            **deepcopy(today_issue.inputs),
            "incident_revision_ids": [loss_rev_id],
            "facts_sha256": revised_facts_digest,
        },
        limit_mw=80.0,
    )
    Plant.objects.filter(pk=plant.pk).update(forecast_updates_dirty_since=None)

    with CaptureQueriesContext(connection) as versioned_queries:
        versioned_map = current_forward_days(
            plant.pk, TODAY, TOMORROW, known_by=SLOT, slot_until=SLOT
        )
    assert len(versioned_queries) == 2
    versioned_tomorrow = versioned_map[TOMORROW]
    versioned_today = versioned_map[TODAY]
    assert versioned_tomorrow.issue is not None
    assert versioned_tomorrow.version is not None
    assert versioned_today.version is not None
    assert versioned_tomorrow.issue.pk == newer_tomorrow.pk
    assert versioned_tomorrow.version.pk == tomorrow_ver.pk
    assert versioned_today.version.pk == today_ver.pk

    monkeypatch.setattr(timezone, "now", lambda: SLOT)
    client = Client()
    client.force_login(system.member)
    api_url = (
        f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}/forecast/"
    )
    api_tomorrow = client.get(
        api_url, {"date": TOMORROW.isoformat(), "resolution_minutes": "60"}
    ).json()
    api_today = client.get(api_url, {"date": TODAY.isoformat(), "resolution_minutes": "60"}).json()
    assert api_tomorrow["result"]["energy_mwh"] == pytest.approx(175.0)
    assert api_today["result"]["energy_mwh"] == pytest.approx(121.0)
    assert api_tomorrow["assumed_state"]["panels_mwp"] == pytest.approx(90.0)
    assert api_tomorrow["assumed_state"]["whole_plant"] is False
    assert api_tomorrow["forecast_basis"]["limit_mw"] == pytest.approx(80.0)

    assert process_notification(delivery.pk, SLOT)
    (message,) = mail.outbox
    assert isinstance(message, EmailMultiAlternatives)
    ((html, _),) = message.alternatives
    assert isinstance(html, str)
    # 70 * 2h * 1.25 = 175.00 MWh (not 140.00); 55 * 2h * 1.1 = 121.00 MWh (not 110.00)
    # Revised assumptions & basis are checked via API above; mail carries the updated totals,
    # tomorrow's hourly breakdown, and the open partial-loss question.
    assert "175.00 MWh" in str(message.body)
    assert "121.00 MWh" in str(message.body)
    assert "140.00" not in str(message.body)
    assert "90 MWp" in str(message.body)
    assert "Grid export limit" not in str(message.body)
    assert "whole plant in service" not in str(message.body)
    assert "175.00" in html
    assert "121.00" in html
    assert "90\xa0MWp" in html
    assert "Grid export limit" not in html
    assert "whole plant in service" not in html
    rows = _workbook_rows(message)
    sheet_text = " ".join(str(cell) for row in rows for cell in row if cell is not None)
    assert "Grid export limit" not in sheet_text
    assert "whole plant in service" not in sheet_text
    for expected_day, api_payload in ((TODAY, api_today), (TOMORROW, api_tomorrow)):
        day_marker = datetime.combine(expected_day, time.min)
        summary_idx, block_idx = [
            idx for idx, row in enumerate(rows) if row and row[:2] == [day_marker, None]
        ]
        assert rows[summary_idx][2] == pytest.approx(api_payload["result"]["energy_mwh"])
        header_idx = next(
            idx for idx in range(block_idx, len(rows)) if rows[idx] and rows[idx][0] == "From"
        )
        expected_hours = [
            item["energy_mwh"] for item in api_payload["result"]["intervals"] if item["energy_mwh"]
        ]
        wb_hours = [
            row[2]
            for row in takewhile(lambda row: isinstance(row[1], datetime), rows[header_idx + 1 :])
            if row[2]
        ]
        assert wb_hours == [pytest.approx(val) for val in expected_hours]
    _assert_no_confidential_words(message)

    delivery.refresh_from_db()
    assert delivery.method_issue_id == newer_tomorrow.pk
    assert delivery.today_issue_id == today_issue.pk
    assert delivery.method_issue_version_id == tomorrow_ver.pk
    assert delivery.today_issue_version_id == today_ver.pk
    assert delivery.today_overlay_revision_ids == []
    assert delivery.tomorrow_overlay_revision_ids == []
    assert delivery.today_served_minutes == 60
    assert delivery.tomorrow_served_minutes == 60
    assert delivery.today_update_status == ""
    assert delivery.tomorrow_update_status == ""


# ---------------------------------------------------------------------------
# Pre-claim waiting on dirty and clean plants and unrelated dirtiness
# ---------------------------------------------------------------------------


def test_regular_mail_waits_for_due_forecast_update_on_dirty_and_clean_plants(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    rp, _ = _seed_replay_mail_plant(monkeypatch, settings, label="mail-wait-dirty")
    today_day = LIVE_SLOT.date()
    slot_at = datetime.combine(today_day, time(10, 0), ISTANBUL).astimezone(UTC)
    day0_start, _ = local_day_bounds(today_day, ZONE)

    # (a) Dirty plant before reconciler runs: partial-capacity edit triggers wait without attempt.
    edit_at = slot_at - timedelta(minutes=5)
    loss = rp.outage(
        day0_start, None, recorded_at=edit_at, effect="reduced_capacity", panels_mw=60.0
    )
    rp.plant.refresh_from_db()
    assert rp.plant.forecast_updates_dirty_since is not None

    rp.at(slot_at)
    (delivery_id,) = enqueue_due(slot_at)
    assert not process_notification(delivery_id, slot_at)
    assert mail.outbox == []
    delivery = NotificationDelivery.objects.get(pk=delivery_id)
    assert delivery.status == NotificationDeliveryStatus.PENDING
    assert delivery.attempts == 0
    assert delivery.available_at >= slot_at + timedelta(seconds=30)
    assert delivery.available_at <= slot_at + timedelta(seconds=35)
    assert delivery.forecast_update_waited_at is not None
    assert slot_at <= delivery.forecast_update_waited_at <= slot_at + timedelta(seconds=5)
    first_waited_at = delivery.forecast_update_waited_at

    # Clean plant after reconciler clears dirty_since with PENDING state still waits.
    reconcile_at = slot_at + timedelta(seconds=15)
    rp.at(reconcile_at)
    reconcile_forecast_updates(reconcile_at)
    assert (
        Plant.objects.values_list("forecast_updates_dirty_since", flat=True).get(pk=rp.plant.pk)
        is None
    )
    state = ForecastUpdateState.objects.get(plant=rp.plant, call_scope="ahead")
    assert state.status == ForecastUpdateStatus.PENDING

    check_2 = slot_at + timedelta(seconds=35)
    rp.at(check_2)
    assert not process_notification(delivery_id, check_2)
    delivery.refresh_from_db()
    assert delivery.attempts == 0
    assert delivery.forecast_update_waited_at == first_waited_at
    assert mail.outbox == []

    # Unrelated dirtiness (with no due call diff) does not defer delivery.
    revert_at = check_2 + timedelta(seconds=10)
    rp.cancel(loss, revert_at)
    reconcile_forecast_updates(revert_at + timedelta(seconds=5))
    Plant.objects.filter(pk=rp.plant.pk).update(
        forecast_updates_dirty_since=revert_at + timedelta(seconds=10)
    )
    rp2_slot = datetime.combine(today_day, time(11, 0), ISTANBUL).astimezone(UTC)
    configure_reminders(
        WorkspaceMember(rp.system.member),
        rp.system.tenant.pk,
        rp.system.region.pk,
        expected_member_set=member_set(rp.system.tenant.pk),
        enabled=True,
        recipients=["trader@example.com"],
        language="en",
        now=revert_at + timedelta(seconds=15),
    )
    rp.at(rp2_slot)
    second = delivery_at(delivery.schedule, rp2_slot)
    assert process_notification(second.pk, rp2_slot)
    second.refresh_from_db()
    assert second.status == NotificationDeliveryStatus.SENT
    assert second.attempts == 1
    assert second.forecast_update_waited_at is None


# ---------------------------------------------------------------------------
# Wait release on commit or revert, fixed deadline, and prepared retry waits
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("record_days", [13, 14])
def test_the_first_mail_waits_for_a_correction_that_can_end_the_provisional_state(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings, record_days: int
) -> None:
    rp, _ = _seed_replay_mail_plant(monkeypatch, settings, label="mail-wait-provisional")
    for row in MethodIssue.objects.filter(plant=rp.plant):
        rewrite(row, version="open-blend-v5", diagnostics={"method": {"record_days": 13}})
    slot_at = datetime.combine(LIVE_SLOT.date(), time(10, 0), ISTANBUL).astimezone(UTC)
    rp.outage(
        local_day_bounds(LIVE_SLOT.date(), ZONE)[0],
        None,
        recorded_at=slot_at - timedelta(minutes=5),
        effect="reduced_capacity",
        panels_mw=60.0,
    )
    rp.at(slot_at)
    (delivery_id,) = enqueue_due(slot_at)

    assert not process_notification(delivery_id, slot_at)
    delivery = NotificationDelivery.objects.get(pk=delivery_id)
    assert (delivery.status, delivery.attempts) == (NotificationDeliveryStatus.PENDING, 0)

    monkeypatch.setattr(method_issue, "open_blend_v5", short_record_method([], record_days))
    corrected_at = slot_at + timedelta(minutes=1)
    rp.at(corrected_at)
    reconcile_forecast_updates(corrected_at)
    for state in ForecastUpdateState.objects.filter(plant=rp.plant):
        deliver_forecast_update(state.pk, bypass_admission=True)
    check_at = slot_at + timedelta(minutes=2)
    rp.at(check_at)

    assert process_notification(delivery_id, check_at) is (record_days == 14)
    delivery.refresh_from_db()
    assert (delivery.status, delivery.last_error) == (
        ("sent", "") if record_days == 14 else ("skipped", "provisional_forecast")
    )


def test_wait_releases_on_commit_or_revert_and_prepared_retry_waits_without_extending_deadline(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
    opening_backend: None,
) -> None:
    rp, _ = _seed_replay_mail_plant(monkeypatch, settings, label="mail-wait-release")
    today_day = LIVE_SLOT.date()
    slot_at = datetime.combine(today_day, time(10, 0), ISTANBUL).astimezone(UTC)
    day0_start, _ = local_day_bounds(today_day, ZONE)

    # First edit at 09:55 -> delivery defers at 10:00.
    loss = rp.outage(
        day0_start,
        None,
        recorded_at=slot_at - timedelta(minutes=5),
        effect="reduced_capacity",
        panels_mw=60.0,
    )
    rp.at(slot_at)
    (delivery_id,) = enqueue_due(slot_at)
    assert not process_notification(delivery_id, slot_at)
    delivery = NotificationDelivery.objects.get(pk=delivery_id)
    original_deadline = delivery.preparation_deadline
    assert delivery.attempts == 0
    assert delivery.forecast_update_waited_at is not None
    assert slot_at <= delivery.forecast_update_waited_at <= slot_at + timedelta(seconds=5)

    # Second edit during wait does NOT move preparation_deadline forward.
    second_edit_at = slot_at + timedelta(minutes=1)
    rp.at(second_edit_at)
    save_incident(
        WorkspaceMember(rp.system.member),
        rp.system.tenant.pk,
        rp.system.region.pk,
        rp.plant.pk,
        incident_id=loss.pk,
        expected_revision=loss.revision,
        kind="grid",
        title="Export restricted",
        notes="",
        starts_at=day0_start,
        ends_at=None,
        effect="reduced_capacity",
        stations_out=[],
        available_dc_mw=50.0,
    )
    assert not process_notification(delivery_id, slot_at + timedelta(minutes=2))
    delivery.refresh_from_db()
    assert delivery.preparation_deadline == original_deadline
    assert delivery.attempts == 0

    # Reconcile and commit the version -> next check releases delivery with attempts == 1.
    commit_at = slot_at + timedelta(minutes=3)
    rp.at(commit_at)
    reconcile_forecast_updates(commit_at)
    for st in ForecastUpdateState.objects.filter(plant=rp.plant):
        deliver_forecast_update(st.pk, bypass_admission=True)
    versions = list(MethodIssueVersion.objects.filter(plant=rp.plant).order_by("pk"))
    assert versions

    # Simulate transient SMTP failure on attempt 1 -> delivery freezes and enters RETRY.
    def fail_once(_msg: EmailMessage) -> None:
        raise NotSentError("Transient 451")

    OpeningBackend.reply = fail_once
    assert not process_notification(delivery_id, slot_at + timedelta(minutes=4))
    delivery.refresh_from_db()
    assert delivery.status == NotificationDeliveryStatus.RETRY
    assert delivery.attempts == 1
    first_ver_id = delivery.method_issue_version_id
    assert first_ver_id is not None

    # Now save a third edit inside preparation_deadline -> already-prepared RETRY ALSO waits!
    third_edit_at = max(delivery.available_at, slot_at + timedelta(minutes=5))
    rp.at(third_edit_at)
    loss.refresh_from_db()
    save_incident(
        WorkspaceMember(rp.system.member),
        rp.system.tenant.pk,
        rp.system.region.pk,
        rp.plant.pk,
        incident_id=loss.pk,
        expected_revision=loss.revision,
        kind="grid",
        title="Export restricted",
        notes="",
        starts_at=day0_start,
        ends_at=None,
        effect="reduced_capacity",
        stations_out=[],
        available_dc_mw=40.0,
    )
    OpeningBackend.reply = None
    assert not process_notification(delivery_id, third_edit_at + timedelta(seconds=5))
    delivery.refresh_from_db()
    assert delivery.status == NotificationDeliveryStatus.RETRY
    assert delivery.attempts == 1
    assert OpeningBackend.sent == []

    # Commit v2 -> next check rebuilds and sends v2!
    commit2_at = third_edit_at + timedelta(seconds=40)
    rp.at(commit2_at)
    reconcile_forecast_updates(commit2_at)
    for st in ForecastUpdateState.objects.filter(plant=rp.plant):
        deliver_forecast_update(st.pk, bypass_admission=True)
    send_v2_at = commit2_at + timedelta(seconds=5)
    rp.at(send_v2_at)
    assert process_notification(delivery_id, send_v2_at)
    delivery.refresh_from_db()
    assert delivery.status == NotificationDeliveryStatus.SENT
    assert delivery.attempts == 2
    assert delivery.method_issue_version_id != first_ver_id
    (wire_v2,) = OpeningBackend.sent
    assert isinstance(wire_v2, EmailMultiAlternatives)
    ((v2_html, _),) = wire_v2.alternatives
    assert isinstance(v2_html, str)
    client = Client()
    client.force_login(rp.system.member)
    v2_api = client.get(
        f"/api/tenants/{rp.system.tenant.pk}/regions/{rp.system.region.pk}"
        f"/plants/{rp.plant.pk}/forecast/",
        {"date": (today_day + DAY).isoformat(), "resolution_minutes": "60"},
    ).json()
    expected_v2_total = v2_api["result"]["daylight"]["energy_mwh"]
    assert v2_api["assumed_state"]["panels_mwp"] == pytest.approx(40.0)
    assert v2_api["assumed_state"]["whole_plant"] is False
    assert f"{expected_v2_total:.2f} MWh" in str(wire_v2.body)
    assert "Assumes:" not in str(wire_v2.body)
    assert f"{expected_v2_total:.2f}" in v2_html
    assert "Assumes:" not in v2_html
    v2_rows = _workbook_rows(wire_v2)
    v2_marker = datetime.combine(today_day + DAY, time.min)
    v2_summary_idx, v2_block_idx = [
        idx for idx, row in enumerate(v2_rows) if row and row[:2] == [v2_marker, None]
    ]
    assert v2_rows[v2_summary_idx][2] == pytest.approx(expected_v2_total)
    v2_header_idx = next(
        idx
        for idx in range(v2_block_idx, len(v2_rows))
        if v2_rows[idx] and v2_rows[idx][0] == "From"
    )
    api_by_start = {
        datetime.fromisoformat(item["start"]).astimezone(ISTANBUL).replace(tzinfo=None): item[
            "energy_mwh"
        ]
        for item in v2_api["result"]["intervals"]
    }
    wb_checked = 0
    for idx in range(v2_header_idx + 1, len(v2_rows)):
        if not v2_rows[idx] or not isinstance(v2_rows[idx][0], datetime):
            break
        start_local = cast(datetime, v2_rows[idx][0])
        assert v2_rows[idx][2] == pytest.approx(api_by_start[start_local])
        wb_checked += 1
    assert wb_checked > 0
    assert any(v2_rows[idx][2] for idx in range(v2_header_idx + 1, v2_header_idx + 1 + wb_checked))


# ---------------------------------------------------------------------------
# Version commit between claim and prepare
# ---------------------------------------------------------------------------


def test_commit_or_full_stop_between_claim_and_prepare_is_picked_up_immediately(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant, delivery, facts = method_email
    zone = system.region.timezone
    enrol_capacity(plant, system.admin, MORNING - 2 * DAY, (Row(1, HISTORY_FROM, 100, 130.48, 28),))
    _pin_inputs(issue(facts, TODAY, MORNING - DAY, 55), zone)
    tomorrow_issue = _pin_inputs(issue(facts, TOMORROW, MORNING, 70), zone)

    clock = [0.0]
    monkeypatch.setattr(
        "pyracast.background.clock.time", SimpleNamespace(monotonic=lambda: clock[0])
    )
    real_prepare = jobs._prepare
    entered_prepare = Event()
    writer_done = Event()
    committed_ids: list[int] = []

    def paused_prepare(claim: Any, job_clock: Any) -> Any:
        entered_prepare.set()
        assert writer_done.wait(timeout=10)
        clock[0] = 5.0
        return real_prepare(claim, job_clock)

    monkeypatch.setattr(jobs, "_prepare", paused_prepare)

    def commit_on_second_conn() -> None:
        close_old_connections()
        try:
            assert entered_prepare.wait(timeout=10)
            ver = _commit_version(
                tomorrow_issue, factor=1.5, committed_at=SLOT + timedelta(seconds=2)
            )
            committed_ids.append(ver.pk)
        finally:
            connections.close_all()
            writer_done.set()

    with ThreadPoolExecutor(1) as pool:
        fut = pool.submit(commit_on_second_conn)
        assert process_notification(delivery.pk, SLOT)
        fut.result(timeout=15)

    delivery.refresh_from_db()
    assert delivery.status == NotificationDeliveryStatus.SENT
    assert delivery.attempts == 1
    assert delivery.method_issue_version_id == committed_ids[0]
    (message,) = mail.outbox
    # 70 * 2h * 1.5 = 210.00 MWh
    assert "210.00 MWh" in str(message.body)


# ---------------------------------------------------------------------------
# Races around prepare and SMTP open against version commit and overlay edit
# ---------------------------------------------------------------------------


def test_prepare_and_smtp_open_races_against_version_commit_and_overlay_edit(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
    opening_backend: None,
) -> None:
    rp, _ = _seed_replay_mail_plant(monkeypatch, settings, label="mail-race-open")
    today_day = LIVE_SLOT.date()
    slot_at = regular_slot(today_day, ZONE)
    day0_start, _ = local_day_bounds(today_day, ZONE)

    # Create a partial loss and reconcile so a ForecastUpdateState is ready to run.
    edit_at = slot_at - timedelta(minutes=5)
    rp.outage(day0_start, None, recorded_at=edit_at, effect="reduced_capacity", panels_mw=60.0)
    reconcile_at = slot_at - timedelta(minutes=4)
    rp.at(reconcile_at)
    reconcile_forecast_updates(reconcile_at)
    ahead_state = ForecastUpdateState.objects.get(plant=rp.plant, call_scope="ahead")

    # Pause inside _prepare holding Region FOR UPDATE so a concurrent forecast update commit
    # hits NOWAIT and refunds its attempt; then commit during backend.open().
    rp.at(slot_at)
    (delivery_id,) = enqueue_due(slot_at)
    # Run at preparation_deadline so delivery proceeds straight to _prepare instead of waiting.
    deadline = NotificationDelivery.objects.get(pk=delivery_id).preparation_deadline
    clock = [0.0]
    monkeypatch.setattr(
        "pyracast.background.clock.time", SimpleNamespace(monotonic=lambda: clock[0])
    )
    in_prepare = Event()
    nowait_checked = Event()
    real_prepare_delivery = prepare_delivery

    refund_snapshot: dict[str, Any] = {}

    def paused_prepare_delivery(
        delivery: NotificationDelivery, now: datetime, production: ProductionDays
    ) -> None:
        in_prepare.set()
        assert nowait_checked.wait(timeout=10)
        real_prepare_delivery(delivery, now, production)

    monkeypatch.setattr(jobs, "prepare_delivery", paused_prepare_delivery)

    def try_commit_during_prepare() -> None:
        close_old_connections()
        try:
            assert in_prepare.wait(timeout=10)
            deliver_forecast_update(ahead_state.pk, bypass_admission=True)
            after_nowait = ForecastUpdateState.objects.get(pk=ahead_state.pk)
            refund_snapshot.update(
                status=after_nowait.status,
                attempts=after_nowait.attempts,
                lease_token=after_nowait.lease_token,
                lease_expires_at=after_nowait.lease_expires_at,
                last_error=after_nowait.last_error,
                versions_count=MethodIssueVersion.objects.filter(plant=rp.plant).count(),
            )
        finally:
            connections.close_all()
            nowait_checked.set()

    committed_during_open: list[int] = []
    pre_smtp_1: dict[str, Any] = {}

    def commit_while_smtp_opens() -> None:
        pre = NotificationDelivery.objects.get(pk=delivery_id)
        pre_smtp_1.update(
            prepared_at=pre.prepared_at,
            transmit_started_at=pre.transmit_started_at,
            method_issue_version_id=pre.method_issue_version_id,
            tomorrow_update_status=pre.tomorrow_update_status,
            message_id=message_id(pre),
            body=pre.prepared_message["body"] if pre.prepared_message else "",
        )
        # Advance clock so committed_at <= _mark_transmit's clock.now()
        commit_at = deadline + timedelta(seconds=2)
        rp.at(commit_at)
        clock[0] = 3.0
        # Ensure all due states are immediately claimable and commit during open.
        for st in ForecastUpdateState.objects.filter(plant=rp.plant):
            ForecastUpdateState.objects.filter(pk=st.pk).update(available_at=commit_at)
            deliver_forecast_update(st.pk, bypass_admission=True)
        ahead_ver = MethodIssueVersion.objects.get(
            plant=rp.plant, issue__target_date=today_day + DAY
        )
        committed_during_open.append(ahead_ver.pk)

    OpeningBackend.action = commit_while_smtp_opens
    with ThreadPoolExecutor(1) as pool:
        fut = pool.submit(try_commit_during_prepare)
        rp.at(deadline)
        assert process_notification(delivery_id, deadline)
        fut.result(timeout=15)

    # Confirm the NOWAIT attempt was refunded before the second publication ran.
    assert refund_snapshot == {
        "status": ForecastUpdateStatus.PENDING,
        "attempts": 0,
        "lease_token": None,
        "lease_expires_at": None,
        "last_error": "",
        "versions_count": 0,
    }
    assert pre_smtp_1["prepared_at"] is not None
    assert pre_smtp_1["transmit_started_at"] is None
    assert pre_smtp_1["method_issue_version_id"] is None
    assert pre_smtp_1["tomorrow_update_status"] == "updating"
    assert "Updating" in pre_smtp_1["body"]

    assert len(committed_during_open) == 1
    delivery = NotificationDelivery.objects.get(pk=delivery_id)
    assert delivery.status == NotificationDeliveryStatus.SENT
    assert delivery.method_issue_version_id == committed_during_open[0]
    assert delivery.tomorrow_update_status == ""
    (wire_msg,) = OpeningBackend.sent
    assert isinstance(wire_msg, EmailMultiAlternatives)
    assert "Updating" not in str(wire_msg.body)
    assert delivery.prepared_message is not None
    assert str(wire_msg.subject) == delivery.prepared_message["subject"]
    assert str(wire_msg.body) == delivery.prepared_message["body"]
    assert str(wire_msg.body) != pre_smtp_1["body"]
    ((wire_html, _),) = wire_msg.alternatives
    assert wire_html == delivery.prepared_message["html"]
    assert wire_msg.attachments[0][1] == b64decode(delivery.prepared_message["attachment_base64"])
    assert wire_msg.extra_headers["Message-ID"] == pre_smtp_1["message_id"] == message_id(delivery)

    # (b) Overlay-only full stop committed while backend.open() pauses -> _mark_transmit replaces
    # wire message and records new tomorrow_overlay_revision_ids with version unchanged.
    OpeningBackend.sent.clear()
    slot2 = datetime.combine(today_day, time(11, 0), ISTANBUL).astimezone(UTC)
    configure_reminders(
        WorkspaceMember(rp.system.member),
        rp.system.tenant.pk,
        rp.system.region.pk,
        expected_member_set=member_set(rp.system.tenant.pk),
        enabled=True,
        recipients=["trader@example.com"],
        language="en",
        now=slot2 - timedelta(minutes=10),
    )
    rp.at(slot2)
    delivery2 = delivery_at(ReminderSchedule.objects.get(region=rp.system.region), slot2)
    monkeypatch.setattr(jobs, "prepare_delivery", real_prepare_delivery)
    clock[0] = 0.0
    stop_revs: list[int] = []
    pre_smtp_2: dict[str, Any] = {}

    def add_full_stop_during_open() -> None:
        pre2 = NotificationDelivery.objects.get(pk=delivery2.pk)
        pre_smtp_2.update(
            prepared_at=pre2.prepared_at,
            transmit_started_at=pre2.transmit_started_at,
            tomorrow_overlay_revision_ids=list(pre2.tomorrow_overlay_revision_ids or []),
            method_issue_version_id=pre2.method_issue_version_id,
            message_id=message_id(pre2),
            body=pre2.prepared_message["body"] if pre2.prepared_message else "",
        )
        stop_at = slot2 + timedelta(seconds=2)
        clock[0] = 3.0
        stop = rp.outage(
            slot2 - HOUR,
            None,
            recorded_at=stop_at,
            effect="plant_stopped",
        )
        stop_revs.append(stop.revisions.get().pk)

    OpeningBackend.action = add_full_stop_during_open
    assert process_notification(delivery2.pk, slot2)
    assert pre_smtp_2["prepared_at"] is not None
    assert pre_smtp_2["transmit_started_at"] is None
    assert pre_smtp_2["tomorrow_overlay_revision_ids"] == []
    assert pre_smtp_2["method_issue_version_id"] == committed_during_open[0]
    assert "Includes the recorded full outage." not in pre_smtp_2["body"]

    delivery2.refresh_from_db()
    assert delivery2.status == NotificationDeliveryStatus.SENT
    assert delivery2.tomorrow_overlay_revision_ids == stop_revs
    assert delivery2.method_issue_version_id == committed_during_open[0]
    assert delivery2.prepared_message is not None
    (wire_msg2,) = OpeningBackend.sent
    assert isinstance(wire_msg2, EmailMultiAlternatives)
    assert "Includes the recorded full outage." in str(wire_msg2.body)
    assert str(wire_msg2.subject) == delivery2.prepared_message["subject"]
    assert str(wire_msg2.body) == delivery2.prepared_message["body"]
    ((wire_html2, _),) = wire_msg2.alternatives
    assert wire_html2 == delivery2.prepared_message["html"]
    assert wire_msg2.attachments[0][1] == b64decode(delivery2.prepared_message["attachment_base64"])
    assert (
        wire_msg2.extra_headers["Message-ID"] == pre_smtp_2["message_id"] == message_id(delivery2)
    )


def test_mark_transmit_rebuild_error_rolls_back_cleanly_without_setting_marker(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    monkeypatch: pytest.MonkeyPatch,
    opening_backend: None,
) -> None:
    system, plant, delivery, facts = method_email
    zone = system.region.timezone
    enrol_capacity(plant, system.admin, MORNING - 2 * DAY, (Row(1, HISTORY_FROM, 100, 130.48, 28),))
    _pin_inputs(issue(facts, TODAY, MORNING - DAY, 55), zone)
    tomorrow_issue = _pin_inputs(issue(facts, TOMORROW, MORNING, 70), zone)
    clock = [0.0]
    monkeypatch.setattr(
        "pyracast.background.clock.time", SimpleNamespace(monotonic=lambda: clock[0])
    )
    real_render = render_message
    call_count = [0]

    def fail_on_rebuild(*args: Any, **kwargs: Any) -> Any:
        call_count[0] += 1
        if call_count[0] >= 2:
            raise RuntimeError("Rebuild rendering fault")
        return real_render(*args, **kwargs)

    monkeypatch.setattr(preparation, "render_message", fail_on_rebuild)

    def commit_during_open() -> None:
        clock[0] = 2.0
        _commit_version(tomorrow_issue, factor=1.2, committed_at=SLOT + timedelta(seconds=1))

    OpeningBackend.action = commit_during_open
    assert not process_notification(delivery.pk, SLOT)
    assert OpeningBackend.sent == []
    delivery.refresh_from_db()
    assert delivery.status == NotificationDeliveryStatus.RETRY
    assert delivery.last_error == MailFailure.PREPARATION_FAILED
    assert delivery.transmit_started_at is None


# ---------------------------------------------------------------------------
# Deadline crossing, lag after wait, attempt cap, evening cutoff, two slots
# ---------------------------------------------------------------------------


def test_deadline_crossing_lag_after_wait_and_two_slot_independence(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    rp, _ = _seed_replay_mail_plant(monkeypatch, settings, label="mail-lag-slots", language="tr")
    today_day = LIVE_SLOT.date()
    slot_09 = regular_slot(today_day, ZONE)
    slot_10 = datetime.combine(today_day, time(10, 30), ISTANBUL).astimezone(UTC)
    day0_start, _ = local_day_bounds(today_day, ZONE)

    rp.outage(
        day0_start,
        None,
        recorded_at=slot_09 - timedelta(minutes=5),
        effect="reduced_capacity",
        panels_mw=60.0,
    )
    rp.at(slot_09)
    ids = enqueue_due(slot_09)
    id_09 = NotificationDelivery.objects.get(pk__in=ids, scheduled_for=slot_09).pk
    # First claim defers for forecast update and records forecast_update_waited_at.
    assert not process_notification(id_09, slot_09)
    d09 = NotificationDelivery.objects.get(pk=id_09)
    assert d09.forecast_update_waited_at is not None
    assert slot_09 <= d09.forecast_update_waited_at <= slot_09 + timedelta(seconds=5)
    assert d09.attempts == 0

    # Dispatcher lags past preparation_deadline + HEARTBEAT_LAG:
    # must not renew the wait window; sends immediately with due line and "Güncelleniyor".
    lag_at = d09.preparation_deadline + HEARTBEAT_LAG + timedelta(minutes=5)
    rp.at(lag_at)
    assert process_notification(id_09, lag_at)
    d09.refresh_from_db()
    assert d09.status == NotificationDeliveryStatus.SENT
    assert d09.attempts == 1
    assert lag_at <= d09.preparation_deadline <= lag_at + timedelta(seconds=5)
    assert d09.tomorrow_update_status == "updating"
    (msg_09,) = mail.outbox
    assert isinstance(msg_09, EmailMultiAlternatives)
    assert "Güncelleniyor" in str(msg_09.body)
    assert "09:30" in str(msg_09.body)
    sheet_text = " ".join(
        str(cell) for row in _workbook_rows(msg_09) for cell in row if cell is not None
    )
    assert "Güncelleniyor" in sheet_text
    _assert_no_confidential_words(msg_09)

    # Second slot at 10:00 stays independent: waits inside its own window and sends when ready.
    mail.outbox.clear()
    rp.at(slot_10)
    id_10 = delivery_at(d09.schedule, slot_10).pk
    assert not process_notification(id_10, slot_10)
    reconcile_forecast_updates(slot_10 + timedelta(seconds=10))
    rp.at(slot_10 + timedelta(seconds=15))
    for st in ForecastUpdateState.objects.filter(plant=rp.plant):
        deliver_forecast_update(st.pk, bypass_admission=True)
    rp.at(slot_10 + timedelta(seconds=35))
    assert process_notification(id_10, slot_10 + timedelta(seconds=35))
    d10 = NotificationDelivery.objects.get(pk=id_10)
    assert d10.status == NotificationDeliveryStatus.SENT
    assert d10.method_issue_version_id is not None
    assert d10.tomorrow_update_status == ""
    (msg_10,) = mail.outbox
    assert "Güncelleniyor" not in str(msg_10.body)


def test_combined_morning_and_update_wait_does_not_renew_window_after_lag(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    rp, _ = _seed_replay_mail_plant(monkeypatch, settings, label="mail-combo-wait", language="en")
    today_day = LIVE_SLOT.date()
    slot_09 = regular_slot(today_day, ZONE)
    day0_start, _ = local_day_bounds(today_day, ZONE)

    # Both a pending morning MethodSlotJob AND a dirty forecast update are due at the regular time.
    MethodSlotJob.objects.filter(plant=rp.plant).update(
        status=SlotStatus.PENDING, phase=SlotPhase.WINDOW, available_at=slot_09, finished_at=None
    )
    rp.outage(
        day0_start,
        None,
        recorded_at=slot_09 - timedelta(minutes=2),
        effect="reduced_capacity",
        panels_mw=60.0,
    )
    rp.at(slot_09)
    (delivery_id,) = enqueue_due(slot_09)
    assert not process_notification(delivery_id, slot_09)
    delivery = NotificationDelivery.objects.get(pk=delivery_id)
    assert delivery.forecast_update_waited_at is not None
    assert slot_09 <= delivery.forecast_update_waited_at <= slot_09 + timedelta(seconds=5)

    lag_at = delivery.preparation_deadline + HEARTBEAT_LAG + timedelta(minutes=5)
    rp.at(lag_at)
    assert process_notification(delivery_id, lag_at)
    delivery.refresh_from_db()
    assert delivery.status == NotificationDeliveryStatus.SENT
    assert lag_at <= delivery.preparation_deadline <= lag_at + timedelta(seconds=5)
    (msg,) = mail.outbox
    assert "Updating" in str(msg.body)


# ---------------------------------------------------------------------------
# Post-marker retry rebuild, cosmetic edit immunity, and crash recovery
# ---------------------------------------------------------------------------


def test_post_marker_retry_rebuilds_cosmetic_edit_preserves_bytes_and_crash_recovers(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    monkeypatch: pytest.MonkeyPatch,
    opening_backend: None,
) -> None:
    system, plant, delivery, facts = method_email
    zone = system.region.timezone
    enrol_capacity(
        plant, system.admin, SLOT - timedelta(hours=2), (Row(1, HISTORY_FROM, 100, 130.48, 28),)
    )
    _pin_inputs(issue(facts, TODAY, MORNING - DAY, 55), zone)
    tomorrow_issue = _pin_inputs(issue(facts, TOMORROW, MORNING, 70), zone)

    monkeypatch.setattr(timezone, "now", lambda: SLOT - timedelta(minutes=5))
    stop = save_incident(
        WorkspaceMember(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        kind="grid",
        title="Original title",
        notes="Original notes",
        starts_at=SLOT - HOUR,
        ends_at=None,
        effect="plant_stopped",
        stations_out=[],
        available_dc_mw=None,
    )
    first_rev_id = stop.revisions.get().pk
    # Clean plant: ongoing full stop after MORNING does not require a forecast update.
    Plant.objects.filter(pk=plant.pk).update(forecast_updates_dirty_since=None)

    # Attempt 1 fails with post-marker NotSentError -> RETRY with transmit_started_at non-null.
    def refuse(_msg: EmailMessage) -> None:
        raise NotSentError("Temporary 450")

    OpeningBackend.reply = refuse
    assert not process_notification(delivery.pk, SLOT)
    delivery.refresh_from_db()
    assert delivery.status == NotificationDeliveryStatus.RETRY
    assert delivery.transmit_started_at is not None
    assert delivery.tomorrow_overlay_revision_ids == [first_rev_id]
    frozen_payload = deepcopy(delivery.prepared_message)
    assert frozen_payload is not None

    # Cosmetic edit to title/notes only -> retry keeps exact frozen bytes & original revision ID.
    retry_1 = max(delivery.available_at, SLOT + timedelta(minutes=1))
    monkeypatch.setattr(timezone, "now", lambda: retry_1 - timedelta(seconds=5))
    save_incident(
        WorkspaceMember(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        incident_id=stop.pk,
        expected_revision=stop.revision,
        kind="grid",
        title="Cosmetic title update",
        notes="Cosmetic notes update",
        starts_at=SLOT - HOUR,
        ends_at=None,
        effect="plant_stopped",
        stations_out=[],
        available_dc_mw=None,
    )
    assert not process_notification(delivery.pk, retry_1)
    delivery.refresh_from_db()
    assert delivery.status == NotificationDeliveryStatus.RETRY
    assert delivery.prepared_message == frozen_payload
    assert delivery.tomorrow_overlay_revision_ids == [first_rev_id]

    # Now commit a new version -> post-marker RETRY rebuilds and sends the new version!
    retry_2 = max(delivery.available_at, retry_1 + timedelta(minutes=1))
    ver = _commit_version(tomorrow_issue, factor=1.3, committed_at=retry_2 - timedelta(seconds=5))
    OpeningBackend.reply = None
    assert process_notification(delivery.pk, retry_2)
    delivery.refresh_from_db()
    assert delivery.status == NotificationDeliveryStatus.SENT
    assert delivery.method_issue_version_id == ver.pk
    (sent_msg,) = OpeningBackend.sent
    # Normal: 70*2*1.3 = 182.00 MWh; ongoing full stop zeroes tomorrow -> 0.00 MWh with outage
    assert "0.00 MWh" in str(sent_msg.body)
    assert "Without it: 182.00 MWh." in str(sent_msg.body)


# ---------------------------------------------------------------------------
# Post-marker immutability, uncertainty, zero-recipient plant, and DB guards
# ---------------------------------------------------------------------------


def test_post_marker_immutability_uncertainty_plant_3_and_db_figure_identity_guards(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    monkeypatch: pytest.MonkeyPatch,
    opening_backend: None,
) -> None:
    system, plant, delivery, facts = method_email
    zone = system.region.timezone
    enrol_capacity(plant, system.admin, MORNING - 2 * DAY, (Row(1, HISTORY_FROM, 100, 130.48, 28),))
    today_issue = _pin_inputs(issue(facts, TODAY, MORNING - DAY, 55), zone)
    tomorrow_issue = _pin_inputs(issue(facts, TOMORROW, MORNING, 70), zone)

    # Commit a version after transmit_started_at commits while SMTP returns DeliveryUncertainError:
    # delivery becomes UNCERTAIN keeping original sent figure identity with no duplicate send.
    def uncertain_after_version(msg: EmailMessage) -> None:
        _commit_version(tomorrow_issue, factor=1.4, committed_at=SLOT + timedelta(seconds=1))
        raise DeliveryUncertainError("Socket reset after DATA")

    OpeningBackend.reply = uncertain_after_version
    assert not process_notification(delivery.pk, SLOT)
    delivery.refresh_from_db()
    assert delivery.status == NotificationDeliveryStatus.UNCERTAIN
    assert delivery.transmit_started_at is not None
    assert delivery.method_issue_version_id is None
    assert delivery.tomorrow_overlay_revision_ids == []
    # Re-running process_notification on UNCERTAIN does nothing.
    OpeningBackend.reply = None
    assert not process_notification(delivery.pk, SLOT + timedelta(minutes=1))
    assert OpeningBackend.sent == []

    # (b) Valid enabled schedule whose effective recipients are removed via a supported transition
    # records no_recipients and transmits zero emails even with a current version on that plant.
    other_plant = sibling_plant(system)
    Region.objects.filter(pk=other_plant.region_id).update(approved_at=SLOT - 2 * DAY)
    other_plant.refresh_from_db()
    other_facts = enroll(
        system,
        other_plant,
        monkeypatch,
        at=MORNING - 2 * DAY,
        rows=(Row(1, HISTORY_FROM, 100, 130.48, 28),),
        with_feed=False,
    )
    other_issue = _pin_inputs(issue(other_facts, TOMORROW, MORNING, 65), zone)
    _commit_version(other_issue, factor=1.15, committed_at=SLOT - timedelta(minutes=1))
    removed_user = workspace_member(system, "removed-recipient@example.com")
    other_schedule = configure_reminders(
        WorkspaceMember(system.member),
        system.tenant.pk,
        other_plant.region_id,
        expected_member_set=member_set(system.tenant.pk),
        enabled=True,
        recipients=[removed_user.email],
        language="en",
        now=SLOT - HOUR,
    )
    # Enqueue 10:00 slot while recipient is still active, then remove the member before processing.
    other_pending_ids = enqueue_due(SLOT)
    other_pending = NotificationDelivery.objects.get(
        pk__in=other_pending_ids, schedule=other_schedule, scheduled_for=SLOT
    )
    assert other_pending.status == NotificationDeliveryStatus.PENDING
    remove_workspace_member(WorkspaceMember(system.member), system.tenant.pk, removed_user.pk)
    other_schedule.refresh_from_db()
    assert other_schedule.enabled is True
    assert effective_recipients(other_schedule) == []
    assert not process_notification(other_pending.pk, SLOT)
    other_pending.refresh_from_db()
    assert other_pending.status == NotificationDeliveryStatus.SKIPPED
    assert other_pending.last_error == NotificationDeliveryError.NO_RECIPIENTS
    # Enqueuing the next day's slot on the enabled schedule also records SKIPPED/no_recipients.
    other_next_slot = SLOT + DAY
    other_next_ids = enqueue_due(other_next_slot)
    other_skipped = NotificationDelivery.objects.get(
        pk__in=other_next_ids, schedule=other_schedule, scheduled_for=other_next_slot
    )
    assert other_skipped.status == NotificationDeliveryStatus.SKIPPED
    assert other_skipped.last_error == NotificationDeliveryError.NO_RECIPIENTS
    assert not process_notification(other_skipped.pk, other_next_slot)
    assert OpeningBackend.sent == []

    # (c) DB guards refuse mismatched version/issue/plant/day/overlay/status writes with 23514.
    other_facts = enroll_reminder(
        make_system(label="foreign", approved=True),
        monkeypatch,
        name="Foreign plant",
        at=MORNING - 2 * DAY,
    )
    foreign_issue = issue(other_facts, TOMORROW, MORNING, 50)
    foreign_ver = _commit_version(foreign_issue, factor=1.1, committed_at=SLOT)
    own_today_ver = _commit_version(today_issue, factor=1.1, committed_at=SLOT)
    wrong_day_issue = issue(facts, TOMORROW + DAY, MORNING, 50)
    free_issue = issue(facts, TOMORROW, MORNING + timedelta(minutes=2), 50, mode="free")
    shadow_issue = issue(
        facts, TOMORROW, MORNING + timedelta(minutes=3), 50, origin=MethodIssueOrigin.SHADOW
    )
    retro_issue = issue(
        facts,
        TOMORROW,
        MORNING + timedelta(minutes=4),
        50,
        origin=MethodIssueOrigin.RETROSPECTIVE,
        cutoff_at=MORNING + timedelta(minutes=4),
    )
    monkeypatch.setattr(timezone, "now", lambda: SLOT)
    foreign_inc = save_incident(
        WorkspaceMember(other_facts.plant.region.tenant.membership_set.get().user),
        other_facts.plant.region.tenant_id,
        other_facts.plant.region_id,
        other_facts.plant_id,
        kind="grid",
        title="Foreign stop",
        notes="",
        starts_at=SLOT - HOUR,
        ends_at=SLOT,
        effect="plant_stopped",
        stations_out=[],
        available_dc_mw=None,
    )
    foreign_rev_id = foreign_inc.revisions.get().pk
    own_inc = save_incident(
        WorkspaceMember(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        kind="grid",
        title="Own stop",
        notes="",
        starts_at=SLOT - HOUR,
        ends_at=SLOT,
        effect="plant_stopped",
        stations_out=[],
        available_dc_mw=None,
    )
    own_rev_id = own_inc.revisions.get().pk

    bad_rows: list[dict[str, Any]] = [
        {"method_issue": foreign_issue},
        {"method_issue": wrong_day_issue},
        {"today_issue": tomorrow_issue},
        {"method_issue": free_issue},
        {"method_issue": shadow_issue},
        {
            "method_issue": retro_issue,
            "prepared_at": SLOT,
            "forecast_kind": PreparedMessageKind.CURRENT,
        },
        {"method_issue": tomorrow_issue, "method_issue_version": own_today_ver},
        {"method_issue": tomorrow_issue, "method_issue_version": foreign_ver},
        {"method_issue": None, "method_issue_version": own_today_ver},
        {"method_issue": tomorrow_issue, "tomorrow_overlay_revision_ids": [foreign_rev_id]},
        {"method_issue": tomorrow_issue, "tomorrow_overlay_revision_ids": [own_rev_id, own_rev_id]},
        {"method_issue": tomorrow_issue, "tomorrow_overlay_revision_ids": [0]},
        {"method_issue": tomorrow_issue, "tomorrow_overlay_revision_ids": ["1"]},
        {"method_issue": None, "tomorrow_overlay_revision_ids": []},
        {"method_issue": tomorrow_issue, "tomorrow_served_minutes": 30},
        {"method_issue": None, "tomorrow_served_minutes": 60},
        {"method_issue": None, "tomorrow_update_status": "updating"},
    ]
    for idx, overrides in enumerate(bad_rows, start=1):
        with pytest.raises(IntegrityError) as raised, transaction.atomic():
            NotificationDelivery.objects.create(
                schedule=delivery.schedule,
                scheduled_for=SLOT + timedelta(minutes=idx),
                available_at=SLOT + timedelta(minutes=idx),
                preparation_deadline=SLOT + timedelta(minutes=idx + 15),
                region_revision=delivery.region_revision,
                **overrides,
            )
        assert isinstance(raised.value.__cause__, CheckViolation), (
            f"Case {overrides} failed wrong error"
        )


# ---------------------------------------------------------------------------
# Retention trimming preserves all durable figure-identity columns
# ---------------------------------------------------------------------------


def test_trim_rendered_mail_preserves_all_figure_identity_columns(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant, delivery, facts = method_email
    zone = system.region.timezone
    enrol_capacity(
        plant, system.admin, SLOT - timedelta(hours=2), (Row(1, HISTORY_FROM, 100, 130.48, 28),)
    )
    today_issue = _pin_inputs(issue(facts, TODAY, MORNING - DAY, 55), zone)
    tomorrow_issue = _pin_inputs(issue(facts, TOMORROW, MORNING, 70), zone)
    today_ver = _commit_version(today_issue, factor=1.1, committed_at=SLOT - timedelta(minutes=1))
    tomorrow_ver = _commit_version(
        tomorrow_issue, factor=1.2, committed_at=SLOT - timedelta(minutes=1)
    )
    monkeypatch.setattr(timezone, "now", lambda: SLOT - timedelta(minutes=1))
    stop = save_incident(
        WorkspaceMember(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        kind="grid",
        title="Full stop",
        notes="",
        starts_at=SLOT - HOUR,
        ends_at=None,
        effect="plant_stopped",
        stations_out=[],
        available_dc_mw=None,
    )
    stop_rev = stop.revisions.get().pk
    Plant.objects.filter(pk=plant.pk).update(forecast_updates_dirty_since=None)

    assert process_notification(delivery.pk, SLOT)
    assert trim_rendered_mail(SLOT + timedelta(days=91), 10) == 1
    delivery.refresh_from_db()
    assert delivery.prepared_message is None
    assert delivery.method_issue_id == tomorrow_issue.pk
    assert delivery.today_issue_id == today_issue.pk
    assert delivery.method_issue_version_id == tomorrow_ver.pk
    assert delivery.today_issue_version_id == today_ver.pk
    assert delivery.today_overlay_revision_ids == [stop_rev]
    assert delivery.tomorrow_overlay_revision_ids == [stop_rev]
    assert delivery.today_served_minutes == 60
    assert delivery.tomorrow_served_minutes == 60
    assert delivery.today_update_status == ""
    assert delivery.tomorrow_update_status == ""


# ---------------------------------------------------------------------------
# Failed, refused, and exhausted-expired-lease updates do not stall delivery
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("language", ["en", "tr"])
@pytest.mark.parametrize("failure_mode", ["failed", "refused", "exhausted_running"])
def test_failed_refused_and_exhausted_updates_send_immediately_with_honest_note(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    language: str,
    failure_mode: str,
) -> None:
    system, plant, delivery, facts = method_email
    zone = system.region.timezone
    delivery.language = language
    delivery.save(update_fields=("language",))
    enrol_capacity(plant, system.admin, MORNING - 2 * DAY, (Row(1, HISTORY_FROM, 100, 130.48, 28),))
    today_issue = _pin_inputs(issue(facts, TODAY, MORNING - DAY, 55), zone)
    tomorrow_issue = _pin_inputs(issue(facts, TOMORROW, MORNING, 70), zone)

    status_map = {
        "failed": ForecastUpdateStatus.FAILED,
        "refused": ForecastUpdateStatus.REFUSED,
        "exhausted_running": ForecastUpdateStatus.RUNNING,
    }
    is_running = failure_mode == "exhausted_running"
    ForecastUpdateState.objects.create(
        plant=plant,
        reference_at=tomorrow_issue.reference_at,
        slot_at=tomorrow_issue.slot_at,
        call_scope=ForecastUpdateCallScope.AHEAD,
        lane=ForecastUpdateLane.FORWARD,
        priority_band=1,
        focus_date=TOMORROW,
        target_call_fingerprint="c" * 64,
        target_issues=[[tomorrow_issue.pk, "d" * 64]],
        due_since=SLOT - timedelta(minutes=10),
        status=status_map[failure_mode],
        available_at=SLOT - timedelta(minutes=10),
        attempts=FORECAST_UPDATE_MAX_ATTEMPTS if is_running else 1,
        lease_token=uuid4() if is_running else None,
        lease_expires_at=SLOT - timedelta(seconds=1) if is_running else None,
        settled_at=None if is_running else SLOT - timedelta(minutes=5),
    )

    # Must NOT wait (sends immediately on first claim inside preparation window!).
    assert process_notification(delivery.pk, SLOT)
    delivery.refresh_from_db()
    assert delivery.status == NotificationDeliveryStatus.SENT
    assert delivery.attempts == 1
    assert delivery.forecast_update_waited_at is None
    assert delivery.tomorrow_update_status == "failed"
    assert delivery.today_update_status == ""

    (message,) = mail.outbox
    assert isinstance(message, EmailMultiAlternatives)
    # Same-day timestamp (MORNING is 05:40 UTC = 08:40 Europe/Istanbul on TODAY) -> "08:40"
    expected_note = (
        "Could not update. Showing the forecast as of 08:40."
        if language == "en"
        else "G\u00fcncellenemedi. 08:40 itibar\u0131yla tahmin g\u00f6steriliyor."
    )
    assert expected_note in str(message.body)
    ((html, _),) = message.alternatives
    assert expected_note in str(html)
    sheet_text = " ".join(
        str(cell) for row in _workbook_rows(message) for cell in row if cell is not None
    )
    assert expected_note in sheet_text
    assert today_issue.pk == delivery.today_issue_id
    _assert_no_confidential_words(message)


# ---------------------------------------------------------------------------
# All days missing while a today issue exists freezes and sends cleanly
# ---------------------------------------------------------------------------


def test_all_missing_days_with_existing_today_issue_freezes_and_sends_without_integrity_error(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    opening_backend: None,
) -> None:
    system, plant, delivery, facts = method_email
    zone = system.region.timezone
    enrol_capacity(plant, system.admin, MORNING - 2 * DAY, (Row(1, HISTORY_FROM, 100, 130.48, 28),))
    # Polar-night today issue has energy_mwh=None, coverage_fraction=None -> gap == "missing";
    # no tomorrow issue -> all days "missing" -> render_no_forecast (no attachment!).
    _pin_inputs(issue(facts, TODAY, MORNING - DAY, 55, polar_night=True), zone)

    # First attempt fails transiently to verify retry equivalence sees match without rebuild.
    attempts_seen = [0]

    def fail_first(_msg: EmailMessage) -> None:
        attempts_seen[0] += 1
        if attempts_seen[0] == 1:
            raise NotSentError("Transient")

    OpeningBackend.reply = fail_first
    assert not process_notification(delivery.pk, SLOT)
    delivery.refresh_from_db()
    assert delivery.status == NotificationDeliveryStatus.RETRY
    assert delivery.today_issue_id is None
    assert delivery.today_issue_version_id is None
    assert delivery.today_overlay_revision_ids is None
    assert delivery.today_served_minutes is None
    assert delivery.today_update_status == ""
    frozen_prepared_at = delivery.prepared_at

    OpeningBackend.reply = None
    assert process_notification(
        delivery.pk, max(delivery.available_at, SLOT + timedelta(minutes=1))
    )
    delivery.refresh_from_db()
    assert delivery.status == NotificationDeliveryStatus.SENT
    assert delivery.today_issue_id is None
    assert delivery.prepared_at == frozen_prepared_at
    assert len(OpeningBackend.sent) == 1
    assert not OpeningBackend.sent[0].attachments


# ---------------------------------------------------------------------------
# Failing update-status reader still sends figures, workbook and failed note
# ---------------------------------------------------------------------------


def test_failing_update_status_reader_still_sends_figures_workbook_and_failed_note(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant, delivery, facts = method_email
    zone = system.region.timezone
    enrol_capacity(plant, system.admin, MORNING - 2 * DAY, (Row(1, HISTORY_FROM, 100, 130.48, 28),))
    _pin_inputs(issue(facts, TODAY, MORNING - DAY, 55), zone)
    _pin_inputs(issue(facts, TOMORROW, MORNING, 70), zone)
    Plant.objects.filter(pk=plant.pk).update(
        forecast_updates_dirty_since=SLOT - timedelta(minutes=5)
    )

    def boom(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("Unexpected update-status reader fault")

    monkeypatch.setattr(forecast_update_scope, "assess_plant_calls", boom)

    assert process_notification(delivery.pk, SLOT)
    delivery.refresh_from_db()
    assert delivery.status == NotificationDeliveryStatus.SENT
    assert delivery.attempts == 1
    assert delivery.forecast_kind == PreparedMessageKind.CURRENT
    assert delivery.tomorrow_update_status == "failed"
    assert delivery.today_update_status == "failed"
    (message,) = mail.outbox
    assert isinstance(message, EmailMultiAlternatives)
    assert message.attachments
    assert "140.00 MWh" in str(message.body)
    assert "110.00 MWh" in str(message.body)
    assert "Could not update. Showing the forecast as of 08:40." in str(message.body)
    assert "Could not update. Showing the forecast as of 9 Nov, 08:40." in str(message.body)


# ---------------------------------------------------------------------------
# Location and timezone change after freeze still allows delivery writes
# ---------------------------------------------------------------------------


def test_location_and_timezone_change_after_freeze_still_allows_skip_recovery_and_outcome_writes(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    monkeypatch: pytest.MonkeyPatch,
    opening_backend: None,
) -> None:
    system, plant, delivery, facts = method_email
    zone = system.region.timezone
    enrol_capacity(plant, system.admin, MORNING - 2 * DAY, (Row(1, HISTORY_FROM, 100, 130.48, 28),))
    _pin_inputs(issue(facts, TODAY, MORNING - DAY, 55), zone)
    _pin_inputs(issue(facts, TOMORROW, MORNING, 70), zone)
    _, operator = verified_admin()

    # Freeze delivery in Europe/Istanbul, then move location and shift timezone to Pacific/Honolulu
    # (shifts SLOT 07:00 UTC from 10 Nov to 9 Nov local!) while SMTP opens -> _skip must commit!
    def move_timezone() -> None:
        current = NotificationDelivery.objects.get(pk=delivery.pk)
        assert current.method_issue_id is not None
        assert current.today_issue_id is not None
        assert current.tomorrow_overlay_revision_ids == []
        correct_location(
            Platform(operator),
            system.region.pk,
            expected_revision=system.region.revision,
            latitude=39.9,
            longitude=32.8,
            reason="Location change after freeze",
        )
        Region.objects.filter(pk=system.region.pk).update(timezone="Pacific/Honolulu")

    OpeningBackend.action = move_timezone
    assert not process_notification(delivery.pk, SLOT)
    delivery.refresh_from_db()
    assert delivery.status == NotificationDeliveryStatus.SKIPPED
    assert delivery.last_error == "schedule_or_authority_changed"
    assert OpeningBackend.sent == []

    # Also test recovery (expired SENDING lease) and outcome writes after a timezone shift!
    system.region.refresh_from_db()
    assert system.region.timezone == "Pacific/Honolulu"
    correct_location(
        Platform(operator),
        system.region.pk,
        expected_revision=system.region.revision,
        latitude=float(facts.latitude),
        longitude=float(facts.longitude),
        reason="Restore Istanbul",
    )
    system.region.refresh_from_db()
    Region.objects.filter(pk=system.region.pk).update(
        status=RegionStatus.APPROVED,
        approved_revision=system.region.revision,
        approved_at=SLOT - HOUR,
    )
    slot_2 = SLOT + timedelta(minutes=30)
    second = delivery_at(delivery.schedule, slot_2)
    prepare_without_wait(second, slot_2)
    second.refresh_from_db()
    assert second.method_issue_id is not None

    system.region.refresh_from_db()
    correct_location(
        Platform(operator),
        system.region.pk,
        expected_revision=system.region.revision,
        latitude=39.9,
        longitude=32.8,
        reason="Second location shift",
    )
    Region.objects.filter(pk=system.region.pk).update(timezone="Pacific/Honolulu")
    system.region.refresh_from_db()
    assert system.region.timezone == "Pacific/Honolulu"
    lease = uuid4()
    NotificationDelivery.objects.filter(pk=second.pk).update(
        status=NotificationDeliveryStatus.SENDING,
        lease_token=lease,
        lease_expires_at=slot_2 - timedelta(seconds=1),
        attempts=1,
    )
    # Recovery via process_notification must commit without IntegrityError.
    assert not process_notification(second.pk, slot_2 + timedelta(seconds=5))
    second.refresh_from_db()
    assert second.status == NotificationDeliveryStatus.RETRY
    assert second.last_error == "interrupted_connection"

    # Outcome write (_record_outcome) after timezone shift must also commit cleanly.
    NotificationDelivery.objects.filter(pk=second.pk).update(
        status=NotificationDeliveryStatus.SENDING,
        lease_token=lease,
        lease_expires_at=slot_2 + LEASE_DURATION,
    )
    assert jobs._record_outcome(
        second.pk, lease, NotificationDeliveryStatus.SENT, "", slot_2 + timedelta(seconds=10)
    )
    second.refresh_from_db()
    assert second.status == NotificationDeliveryStatus.SENT

    # _freeze_unavailable(frozen=True) after timezone shift keeps method_issue_id and clears
    # today_issue_id and figure identity fields (target day checked via issue's own config tz).
    second.refresh_from_db()
    jobs._freeze_unavailable(second, slot_2 + timedelta(seconds=20), frozen=True)
    second.refresh_from_db()
    assert second.method_issue_id is not None
    assert second.today_issue_id is None
    assert second.tomorrow_overlay_revision_ids is None


# ---------------------------------------------------------------------------
# Reverse lock order, cutoffs, legacy freezes, API/DST parity, duplicate workers
# ---------------------------------------------------------------------------


def test_reverse_lock_order_prepare_blocks_behind_version_commit_and_delivers_new_version(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant, delivery, facts = method_email
    zone = system.region.timezone
    enrol_capacity(plant, system.admin, MORNING - 2 * DAY, (Row(1, HISTORY_FROM, 100, 130.48, 28),))
    _pin_inputs(issue(facts, TODAY, MORNING - DAY, 55), zone)
    tomorrow_issue = _pin_inputs(issue(facts, TOMORROW, MORNING, 70), zone)

    real_monotonic = stdlib_time.monotonic
    clock = [0.0]
    monkeypatch.setattr(
        "pyracast.background.clock.time", SimpleNamespace(monotonic=lambda: clock[0])
    )
    region_locked = Event()
    reader_ready = Event()
    claim_done = Event()
    release_writer = Event()
    committed_ids: list[int] = []
    writer_pid: list[int] = []
    reader_pid: list[int] = []
    blocked_by_writer: list[bool] = []

    real_prepare = jobs._prepare

    def trigger_writer_then_prepare(claim: Any, job_clock: Any) -> Any:
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_backend_pid()")
            pid_row = cursor.fetchone()
            assert pid_row is not None
            reader_pid.append(int(pid_row[0]))
        claim_done.set()
        assert region_locked.wait(timeout=10)
        reader_ready.set()
        return real_prepare(claim, job_clock)

    monkeypatch.setattr(jobs, "_prepare", trigger_writer_then_prepare)

    def hold_region_and_commit() -> None:
        close_old_connections()
        try:
            assert claim_done.wait(timeout=10)
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute("SELECT pg_backend_pid()")
                    pid_row = cursor.fetchone()
                    assert pid_row is not None
                    writer_pid.append(int(pid_row[0]))
                Region.objects.select_for_update().get(pk=system.region.pk)
                region_locked.set()
                assert release_writer.wait(timeout=10)
                ver = _commit_version(
                    tomorrow_issue, factor=1.4, committed_at=SLOT + timedelta(seconds=1)
                )
                committed_ids.append(ver.pk)
                clock[0] = 2.0
        finally:
            region_locked.set()
            connections.close_all()

    def release_when_blocked() -> None:
        close_old_connections()
        try:
            assert reader_ready.wait(timeout=10)
            deadline = real_monotonic() + 5.0
            while real_monotonic() < deadline:
                with connection.cursor() as cursor:
                    cursor.execute("SELECT pg_blocking_pids(%s)", [reader_pid[0]])
                    row = cursor.fetchone()
                    if row and row[0] and writer_pid[0] in row[0]:
                        blocked_by_writer.append(True)
                        break
                stdlib_time.sleep(0.01)
        finally:
            release_writer.set()
            connections.close_all()

    with ThreadPoolExecutor(2) as pool:
        f_writer = pool.submit(hold_region_and_commit)
        f_release = pool.submit(release_when_blocked)
        try:
            assert process_notification(delivery.pk, SLOT)
        finally:
            claim_done.set()
            reader_ready.set()
            release_writer.set()
        f_writer.result(timeout=15)
        f_release.result(timeout=15)

    assert blocked_by_writer == [True]

    delivery.refresh_from_db()
    assert delivery.status == NotificationDeliveryStatus.SENT
    assert delivery.attempts == 1
    assert delivery.method_issue_version_id == committed_ids[0]
    (message,) = mail.outbox
    # 70 * 2 * 1.4 = 196.00 MWh
    assert "196.00 MWh" in str(message.body)


def test_attempt_cap_evening_cutoff_legacy_freeze_and_pre_marker_crash_recovery(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    monkeypatch: pytest.MonkeyPatch,
    opening_backend: None,
) -> None:
    system, plant, delivery, facts = method_email
    zone = system.region.timezone
    enrol_capacity(plant, system.admin, MORNING - 2 * DAY, (Row(1, HISTORY_FROM, 100, 130.48, 28),))
    today_issue = _pin_inputs(issue(facts, TODAY, MORNING - DAY, 55), zone)
    tomorrow_issue = _pin_inputs(issue(facts, TOMORROW, MORNING, 70), zone)

    # (a) Evening cutoff: wait must stop before midnight - HEARTBEAT_LAG even if update is PENDING.
    ForecastUpdateState.objects.create(
        plant=plant,
        reference_at=tomorrow_issue.reference_at,
        slot_at=tomorrow_issue.slot_at,
        call_scope=ForecastUpdateCallScope.AHEAD,
        lane=ForecastUpdateLane.FORWARD,
        priority_band=1,
        focus_date=TOMORROW,
        target_call_fingerprint="e" * 64,
        target_issues=[[tomorrow_issue.pk, "f" * 64]],
        due_since=SLOT,
        status=ForecastUpdateStatus.PENDING,
        available_at=SLOT,
    )
    near_midnight = wait_cutoff(delivery) - timedelta(seconds=10)
    NotificationDelivery.objects.filter(pk=delivery.pk).update(
        preparation_deadline=wait_cutoff(delivery) + timedelta(minutes=2),
        available_at=near_midnight,
    )
    # Next check (+30s) crosses wait_cutoff -> may_wait is False -> sends immediately!
    assert process_notification(delivery.pk, near_midnight)
    delivery.refresh_from_db()
    assert delivery.status == NotificationDeliveryStatus.SENT
    assert delivery.tomorrow_update_status == "updating"

    # Legacy freeze (prepared_message present, tomorrow_overlay_revision_ids is None)
    # on a RETRY delivery recomposes once and stamps figure identity evidence.
    ForecastUpdateState.objects.filter(plant=plant).delete()
    OpeningBackend.sent.clear()
    slot_2 = SLOT + timedelta(minutes=20)
    d2 = delivery_at(delivery.schedule, slot_2)
    prepare_without_wait(d2, slot_2)
    # Simulate an older freeze row with NULL overlay revision IDs and NULL served minutes.
    NotificationDelivery.objects.filter(pk=d2.pk).update(
        status=NotificationDeliveryStatus.RETRY,
        tomorrow_overlay_revision_ids=None,
        today_overlay_revision_ids=None,
        today_served_minutes=None,
        tomorrow_served_minutes=None,
    )
    assert process_notification(d2.pk, slot_2 + timedelta(minutes=1))
    d2.refresh_from_db()
    assert d2.status == NotificationDeliveryStatus.SENT
    assert d2.tomorrow_overlay_revision_ids == []
    assert d2.today_overlay_revision_ids == []
    assert d2.tomorrow_served_minutes == 60
    assert d2.today_served_minutes == 60
    assert today_issue.pk == d2.today_issue_id

    # (c) Pre-marker crash (expired SENDING lease, transmit_started_at is None) recovers cleanly
    # and composes fresh version on retry; attempt 8 exhausts cleanly without extra attempts.
    OpeningBackend.sent.clear()
    slot_3 = SLOT + timedelta(minutes=40)
    d3 = delivery_at(delivery.schedule, slot_3)
    prepare_without_wait(d3, slot_3)
    NotificationDelivery.objects.filter(pk=d3.pk).update(
        status=NotificationDeliveryStatus.SENDING,
        lease_token=uuid4(),
        lease_expires_at=slot_3 - timedelta(seconds=1),
        transmit_started_at=None,
        attempts=1,
    )
    ver = _commit_version(tomorrow_issue, factor=1.35, committed_at=slot_3 + timedelta(seconds=1))
    # First call recovers expired pre-marker lease -> RETRY.
    assert not process_notification(d3.pk, slot_3 + timedelta(seconds=5))
    d3.refresh_from_db()
    assert d3.status == NotificationDeliveryStatus.RETRY
    # Second call rebuilds with newly committed version and sends.
    assert process_notification(d3.pk, slot_3 + timedelta(seconds=10))
    d3.refresh_from_db()
    assert d3.status == NotificationDeliveryStatus.SENT
    assert d3.method_issue_version_id == ver.pk

    # Attempt 8 exhausts cleanly on refusal without spending extra attempts.
    slot_4 = SLOT + timedelta(minutes=50)
    d4 = delivery_at(delivery.schedule, slot_4)
    NotificationDelivery.objects.filter(pk=d4.pk).update(
        attempts=7,
        status=NotificationDeliveryStatus.RETRY,
    )

    def fail_smtp(_msg: EmailMessage) -> None:
        raise NotSentError("Temporary 450")

    OpeningBackend.reply = fail_smtp
    assert not process_notification(d4.pk, slot_4)
    d4.refresh_from_db()
    assert (d4.status, d4.attempts) == (NotificationDeliveryStatus.FAILED, 8)


def test_forecast_api_mime_and_xlsx_agree_for_unknown_cancelled_quarter_and_dst(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant, delivery, facts = method_email
    zone = system.region.timezone
    enrol_capacity(plant, system.admin, MORNING - 2 * DAY, (Row(1, HISTORY_FROM, 100, 130.48, 28),))
    today_issue = _pin_inputs(issue(facts, TODAY, MORNING - DAY, 55), zone)
    tomorrow_issue = _pin_inputs(issue(facts, TOMORROW, MORNING, 70), zone)
    tomorrow_ver = _commit_version(
        tomorrow_issue, factor=1.15, committed_at=SLOT - timedelta(minutes=2)
    )

    # Record an ongoing unknown-effect outage plus a cancelled elapsed stop on today.
    monkeypatch.setattr(timezone, "now", lambda: SLOT - timedelta(minutes=3))
    unknown_inc = save_incident(
        WorkspaceMember(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        kind="grid",
        title="Unknown impact",
        notes="",
        starts_at=SLOT - HOUR,
        ends_at=None,
        effect="unknown",
        stations_out=[],
        available_dc_mw=None,
    )
    today_start, _ = local_day_bounds(TODAY, zone)
    cancelled_inc = save_incident(
        WorkspaceMember(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        kind="grid",
        title="Cancelled stop",
        notes="",
        starts_at=today_start + 7 * HOUR,
        ends_at=today_start + 8 * HOUR,
        effect="plant_stopped",
        stations_out=[],
        available_dc_mw=None,
    )
    monkeypatch.setattr(timezone, "now", lambda: SLOT - timedelta(minutes=2))
    finish_incident(
        WorkspaceMember(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        incident_id=cancelled_inc.pk,
        expected_revision=cancelled_inc.revision,
        cancel=True,
    )
    Plant.objects.filter(pk=plant.pk).update(forecast_updates_dirty_since=None)
    monkeypatch.setattr(timezone, "now", lambda: SLOT)

    # Read Forecast API for TOMORROW and TODAY at SLOT.
    client = Client()
    client.force_login(system.member)
    api_url = (
        f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}/forecast/"
    )
    api_tomorrow = client.get(
        api_url, {"date": TOMORROW.isoformat(), "resolution_minutes": "60"}
    ).json()
    api_today = client.get(api_url, {"date": TODAY.isoformat(), "resolution_minutes": "60"}).json()

    assert process_notification(delivery.pk, SLOT)
    delivery.refresh_from_db()
    assert delivery.method_issue_version_id == tomorrow_ver.pk
    assert delivery.tomorrow_overlay_revision_ids == [unknown_inc.revisions.get().pk]
    assert delivery.today_overlay_revision_ids == [unknown_inc.revisions.get().pk]
    assert delivery.today_issue_id == today_issue.pk

    (message,) = mail.outbox
    assert isinstance(message, EmailMultiAlternatives)
    # Unknown-effect outage keeps the normal versioned figure (70*2*1.15 = 161.00 MWh), never 0!
    assert api_tomorrow["result"]["energy_mwh"] == pytest.approx(161.0)
    assert api_tomorrow["outage_scenario"]["status"] == "unknown_impact"
    assert api_today["outage_scenario"]["status"] == "unknown_impact"
    assert "161.00 MWh" in str(message.body)
    assert "The recorded outage is not included in this figure." in str(message.body)
    assert "110.00 MWh" in str(message.body)
    rows = _workbook_rows(message)
    assert any(
        isinstance(cell, str) and "the recorded outage is not included" in cell
        for row in rows
        for cell in row
    )


def test_suspended_plant_and_other_year_timestamp_format_in_failed_note(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
) -> None:
    system, plant, delivery, facts = method_email
    zone = system.region.timezone
    enrol_capacity(plant, system.admin, MORNING - 2 * DAY, (Row(1, HISTORY_FROM, 100, 130.48, 28),))
    # Issue whose issued_at falls in a previous year (2025) exercises other-year formatting!
    prev_year_slot = datetime(2025, 12, 31, 6, 0, tzinfo=UTC)
    _pin_inputs(issue(facts, TOMORROW, prev_year_slot, 70), zone)
    Plant.objects.filter(pk=plant.pk).update(
        forecast_updates_dirty_since=SLOT - timedelta(minutes=5)
    )
    Region.objects.filter(pk=system.region.pk).update(status=RegionStatus.SUSPENDED)
    plant.refresh_from_db()
    plant.region.refresh_from_db()

    # Suspended plant never waits and shows "failed" with full year timestamp!
    assert preparation.defer_for_morning_forecast(delivery, SLOT) is False
    prepared = compose(delivery, SLOT, plant=plant)
    assert prepared.tomorrow_update_status == "failed"
    day_tomorrow = cast(list[dict[str, Any]], prepared.context["days"])[1]
    assert day_tomorrow["update_status"] == "failed"
    assert day_tomorrow["update_as_of"] == prev_year_slot.isoformat()
    rendered = render_message(delivery, prepared.context, prepared_at=SLOT, stale=True)
    assert "Could not update. Showing the forecast as of 31 Dec 2025, 09:00." in str(rendered.body)


def test_competing_duplicate_workers_send_at_most_once_with_committed_version(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    opening_backend: None,
) -> None:
    system, plant, delivery, facts = method_email
    zone = system.region.timezone
    enrol_capacity(plant, system.admin, MORNING - 2 * DAY, (Row(1, HISTORY_FROM, 100, 130.48, 28),))
    _pin_inputs(issue(facts, TODAY, MORNING - DAY, 55), zone)
    tomorrow_issue = _pin_inputs(issue(facts, TOMORROW, MORNING, 70), zone)
    ver = _commit_version(tomorrow_issue, factor=1.2, committed_at=SLOT - timedelta(minutes=1))

    in_open = Event()
    release_open = Event()

    def pause_open() -> None:
        in_open.set()
        assert release_open.wait(timeout=10)

    OpeningBackend.action = pause_open

    def second_worker() -> bool:
        close_old_connections()
        try:
            assert in_open.wait(timeout=10)
            return process_notification(delivery.pk, SLOT + timedelta(seconds=1))
        finally:
            connections.close_all()
            release_open.set()

    with ThreadPoolExecutor(1) as pool:
        fut = pool.submit(second_worker)
        first_result = process_notification(delivery.pk, SLOT)
        second_result = fut.result(timeout=15)

    assert sorted([first_result, second_result]) == [False, True]
    assert len(OpeningBackend.sent) == 1
    delivery.refresh_from_db()
    assert delivery.status == NotificationDeliveryStatus.SENT
    assert delivery.method_issue_version_id == ver.pk


@pytest.mark.parametrize("dst_day", [date(2026, 3, 29), date(2026, 10, 25)], ids=["spring", "fall"])
def test_quarter_interval_version_and_dst_days_agree_across_mime_and_xlsx(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    monkeypatch: pytest.MonkeyPatch,
    dst_day: date,
) -> None:
    system, plant, delivery, facts = method_email
    tz_name = "Europe/Berlin"
    berlin = ZoneInfo(tz_name)
    Region.objects.filter(pk=system.region.pk).update(timezone=tz_name)
    assert plant.current_configuration_id is not None
    PlantConfiguration.objects.filter(pk=plant.current_configuration_id).update(timezone=tz_name)
    system.region.refresh_from_db()
    plant.refresh_from_db()
    enrol_capacity(
        plant,
        system.admin,
        datetime(2026, 1, 1, 0, 0, tzinfo=UTC),
        (Row(1, date(2025, 11, 1), 100, 130.48, 28),),
    )
    set_plant_forecast_interval(
        WorkspaceMember(system.member), system.tenant.pk, system.region.pk, plant.pk, 15
    )

    prev_day = dst_day - DAY
    slot_at = datetime.combine(prev_day, time(10, 0), berlin).astimezone(UTC)
    start, end = local_day_bounds(dst_day, tz_name)
    hours_count = int((end - start).total_seconds() // 3600)
    assert hours_count in (23, 25)
    daylight_start = start + 8 * HOUR
    daylight_end = daylight_start + 2 * HOUR
    hourly_rows = []
    steps = []
    quarters = []
    for idx in range(hours_count):
        h_start = start + idx * HOUR
        h_end = h_start + HOUR
        power = 40.0 if daylight_start <= h_start < daylight_end else 0.0
        steps.append(
            {
                "start": h_start.isoformat(),
                "end": h_end.isoformat(),
                "power_mw": power,
                "source": "blend",
            }
        )
        hourly_rows.append(
            {
                "start": h_start.isoformat(),
                "end": h_end.isoformat(),
                "energy_mwh": power,
                "complete": True,
            }
        )
        for q in range(4):
            q_start = h_start + timedelta(minutes=15 * q)
            q_end = q_start + timedelta(minutes=15)
            q_energy = power * 0.25
            quarters.append(
                {
                    "start": q_start.isoformat(),
                    "end": q_end.isoformat(),
                    "mean_power_mw": power,
                    "energy_mwh": q_energy,
                    "partial_energy_mwh": q_energy,
                    "coverage_fraction": 1.0,
                    "complete": True,
                }
            )
    window = {"start": daylight_start.isoformat(), "end": daylight_end.isoformat()}
    daylight = {
        "windows": [window],
        "complete": True,
        "energy_mwh": 80.0,
        "coverage_fraction": 1.0,
        "status": "normal",
        "sunrise": window["start"],
        "sunset": window["end"],
    }
    base_payload = {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "complete": True,
        "energy_mwh": 80.0,
        "daylight": daylight,
        "provenance": {"series": METHOD.value},
        "limit_mw": 100.0,
        "factor": 1.0,
        "configuration": {},
        "model_version": METHOD.value,
        "quality_flags": [],
    }
    dst_issue = MethodIssue.objects.create(
        plant=plant,
        capacity=capacity_of(plant),
        facts=facts,
        configuration_id=plant.current_configuration_id,
        target_date=dst_day,
        slot_at=slot_at - HOUR,
        reference_at=slot_at - HOUR,
        issued_at=slot_at - timedelta(minutes=30),
        cutoff_at=start + 16 * HOUR,
        version=METHOD,
        mode="paid",
        status="issued",
        origin=MethodIssueOrigin.LIVE,
        payloads={
            "60": {**deepcopy(base_payload), "resolution_minutes": 60, "intervals": hourly_rows},
            "15": {**deepcopy(base_payload), "resolution_minutes": 15, "intervals": quarters},
        },
        outage_scenarios={"60": None, "15": None},
        steps=steps,
        inputs={
            "site": {
                "latitude": float(facts.latitude),
                "longitude": float(facts.longitude),
                "timezone": tz_name,
            },
            "as_of": (slot_at - timedelta(minutes=30)).isoformat(),
            "weather_ids": [],
            "meter_snapshot_ids": [],
        },
    )
    ver = _commit_version(dst_issue, factor=1.25, committed_at=slot_at - timedelta(minutes=1))
    Plant.objects.filter(pk=plant.pk).update(forecast_updates_dirty_since=None)
    monkeypatch.setattr(timezone, "now", lambda: slot_at)
    client = Client()
    client.force_login(system.member)
    api_url = (
        f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}/forecast/"
    )
    api_15 = client.get(api_url, {"date": dst_day.isoformat(), "resolution_minutes": "15"}).json()
    api_60 = client.get(api_url, {"date": dst_day.isoformat(), "resolution_minutes": "60"}).json()

    finished_morning(plant, slot_at)
    Region.objects.filter(pk=system.region.pk).update(approved_at=slot_at - HOUR)
    ReminderSchedule.objects.update(effective_from=slot_at - HOUR)
    delivery.schedule.region.refresh_from_db()
    dst_delivery = delivery_at(delivery.schedule, slot_at)
    assert process_notification(dst_delivery.pk, slot_at)
    dst_delivery.refresh_from_db()
    assert dst_delivery.method_issue_version_id == ver.pk
    assert dst_delivery.tomorrow_served_minutes == 15
    (msg,) = mail.outbox
    assert isinstance(msg, EmailMultiAlternatives)
    ((html, _),) = msg.alternatives
    assert isinstance(html, str)
    # 2 daylight hours at 40 MW * 1.25 = 100.00 MWh total (50 MWh/daylight hour, 12.5 MWh/quarter).
    assert api_15["result"]["energy_mwh"] == pytest.approx(100.0)
    assert api_15["result"]["daylight"]["energy_mwh"] == pytest.approx(100.0)
    assert api_60["result"]["energy_mwh"] == pytest.approx(100.0)
    assert api_60["result"]["daylight"]["energy_mwh"] == pytest.approx(100.0)
    assert len(api_60["result"]["intervals"]) == hours_count
    assert len(api_15["result"]["intervals"]) == hours_count * 4
    assert [row["energy_mwh"] for row in api_60["result"]["intervals"] if row["energy_mwh"]] == [
        pytest.approx(50.0),
        pytest.approx(50.0),
    ]
    assert [row["energy_mwh"] for row in api_15["result"]["intervals"] if row["energy_mwh"]] == [
        pytest.approx(12.5)
    ] * 8
    assert "100.00 MWh" in str(msg.body)
    assert "125.00" not in str(msg.body)
    assert "100.00" in html
    assert "125.00" not in html
    assert "50.000" in str(msg.body)
    assert "attached Excel file" not in str(msg.body)
    rows = _workbook_rows(msg)
    day_marker = datetime.combine(dst_day, time.min)
    day_row_indices = [idx for idx, row in enumerate(rows) if row and row[:2] == [day_marker, None]]
    assert len(day_row_indices) == 3
    summary_idx, hourly_block_idx, quarter_block_idx = day_row_indices
    assert rows[summary_idx][2] == pytest.approx(100.0)
    hourly_header = next(
        idx for idx in range(hourly_block_idx, len(rows)) if rows[idx] and rows[idx][0] == "From"
    )
    hourly_values: list[object] = []
    for idx in range(hourly_header + 1, len(rows)):
        if not rows[idx] or not isinstance(rows[idx][0], datetime):
            break
        hourly_values.append(rows[idx][2])
    assert len(hourly_values) == hours_count
    assert [value for value in hourly_values if value] == [pytest.approx(50.0)] * 2
    assert any(row and row[0] == "15-minute values" for row in rows[:quarter_block_idx])
    quarter_header = next(
        idx for idx in range(quarter_block_idx, len(rows)) if rows[idx] and rows[idx][0] == "From"
    )
    quarter_values: list[object] = []
    for idx in range(quarter_header + 1, len(rows)):
        if not rows[idx] or not isinstance(rows[idx][0], datetime):
            break
        quarter_values.append(rows[idx][2])
    assert quarter_values == [pytest.approx(12.5)] * 8


def test_forecast_update_state_classification_and_database_errors(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    monkeypatch: pytest.MonkeyPatch,
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    from pyracast.notifications.forecast_updates import (
        FORECAST_UPDATE_CHECK_FAILED,
        forecast_update_statuses,
        safe_forecast_update_waiting,
    )
    from pyracast.plants.issue_choice import Chosen

    system, plant, delivery, facts = method_email
    zone = system.region.timezone
    enrol_capacity(
        plant, system.admin, SLOT - timedelta(hours=2), (Row(1, HISTORY_FROM, 100, 130.48, 28),)
    )
    tomorrow_issue = _pin_inputs(issue(facts, TOMORROW, MORNING, 60), zone)
    Plant.objects.filter(pk=plant.pk).update(forecast_updates_dirty_since=None)
    plant.refresh_from_db()

    # Unsaved or missing issues are ignored cleanly.
    unsaved = MethodIssue(
        plant=plant,
        capacity=capacity_of(plant),
        facts=facts,
        configuration_id=plant.current_configuration_id,
        target_date=TOMORROW,
        slot_at=MORNING,
        reference_at=MORNING,
        issued_at=MORNING,
        cutoff_at=MORNING + DAY,
    )
    assert (
        forecast_update_statuses(
            plant,
            {TODAY: Chosen(None, None), TOMORROW: Chosen(unsaved, None)},
            SLOT,
        )
        == {}
    )

    days = {TOMORROW: Chosen(tomorrow_issue, None)}
    key = forecast_update_scope.call_key_for_issue(tomorrow_issue, zone)
    state = ForecastUpdateState.objects.create(
        plant=plant,
        reference_at=key.reference_at,
        slot_at=key.slot_at,
        call_scope=key.call_scope,
        lane=ForecastUpdateLane.FORWARD,
        priority_band=1,
        focus_date=TOMORROW,
        status=ForecastUpdateStatus.RUNNING,
        available_at=SLOT - timedelta(minutes=1),
        lease_token=uuid4(),
        lease_expires_at=SLOT + timedelta(minutes=5),
        attempts=1,
        target_call_fingerprint="a" * 64,
        target_issues=[[tomorrow_issue.pk, "b" * 64]],
        due_since=SLOT - timedelta(minutes=2),
    )

    # Active RUNNING lease waits inside the window, stops at deadline, and reports "updating".
    assert safe_forecast_update_waiting(delivery, plant, days, SLOT) is True
    assert (
        safe_forecast_update_waiting(delivery, plant, days, delivery.preparation_deadline) is False
    )
    assert forecast_update_statuses(plant, days, SLOT) == {TOMORROW: "updating"}

    # RETRY before deadline waits; RETRY at/after deadline stops waiting; both report "failed".
    state.status = ForecastUpdateStatus.RETRY
    state.lease_token = None
    state.lease_expires_at = None
    state.available_at = SLOT + timedelta(minutes=2)
    state.save(update_fields=("status", "lease_token", "lease_expires_at", "available_at"))
    assert safe_forecast_update_waiting(delivery, plant, days, SLOT) is True
    assert forecast_update_statuses(plant, days, SLOT) == {TOMORROW: "failed"}

    # An update that has spent its attempts is tried again each hour, but holds no mail back.
    state.attempts = forecast_update_scope.FORECAST_UPDATE_MAX_ATTEMPTS
    state.save(update_fields=("attempts",))
    assert safe_forecast_update_waiting(delivery, plant, days, SLOT) is False
    assert forecast_update_statuses(plant, days, SLOT) == {TOMORROW: "failed"}
    state.attempts = 1
    state.save(update_fields=("attempts",))

    state.available_at = delivery.preparation_deadline
    state.save(update_fields=("available_at",))
    assert safe_forecast_update_waiting(delivery, plant, days, SLOT) is False
    assert forecast_update_statuses(plant, days, SLOT) == {TOMORROW: "failed"}

    # Dirty plant whose due call matches an existing state row delegates to state classification.
    enrol_capacity(
        plant, system.admin, SLOT - timedelta(minutes=5), (Row(1, HISTORY_FROM, 85, 110.0, 28),)
    )
    Plant.objects.filter(pk=plant.pk).update(
        forecast_updates_dirty_since=SLOT - timedelta(minutes=5)
    )
    plant.refresh_from_db()
    assert plant.forecast_updates_dirty_since is not None
    assessment = forecast_update_scope.assess_plant_calls(plant, SLOT, call_keys=(key,))
    assert len(assessment.due) == 1
    due = assessment.due[0]
    state.target_call_fingerprint = due.target_call_fingerprint
    state.target_issues = due.target_issues
    state.save(update_fields=("target_call_fingerprint", "target_issues"))
    assert safe_forecast_update_waiting(delivery, plant, days, SLOT) is False
    assert forecast_update_statuses(plant, days, SLOT) == {TOMORROW: "failed"}
    assert FORECAST_UPDATE_CHECK_FAILED not in pyracast_logs.text


def test_overlay_signature_and_equivalence_edge_cases(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.incidents.evidence import IncidentEvidence
    from pyracast.incidents.models import OutageEffect
    from pyracast.notifications.preparation import (
        _day_identity_matches,
        _frozen_resolution_minutes,
        _overlay_matches,
        delivery_matches_live,
        effective_overlay_signature,
        revalidate_before_transmit,
    )

    system, plant, delivery, facts = method_email
    zone = system.region.timezone
    day_start, day_end = local_day_bounds(TOMORROW, zone)

    def evidence(
        rev_id: int,
        starts: datetime,
        ends: datetime | None,
        effect: OutageEffect,
        *,
        cancelled: datetime | None = None,
    ) -> IncidentEvidence:
        return IncidentEvidence(
            incident_id=rev_id,
            revision_id=rev_id,
            revision=1,
            recorded_at=SLOT - HOUR,
            kind="grid",
            title="Incident",
            notes="",
            starts_at=starts,
            ends_at=ends,
            effect=effect,
            stations_out=(),
            available_dc_mw=None,
            declared_configuration_id=cast(int, plant.current_configuration_id),
            cancelled_at=cancelled,
        )

    # Overlapping + disjoint full stops merge properly; cancelled and outside-day rows are skipped;
    # unknown spans appear independently even when no full stop is present.
    sig = effective_overlay_signature(
        [
            evidence(1, day_start + HOUR, day_start + 3 * HOUR, OutageEffect.PLANT_STOPPED),
            evidence(2, day_start + 2 * HOUR, day_start + 4 * HOUR, OutageEffect.PLANT_STOPPED),
            evidence(3, day_start + 6 * HOUR, day_start + 7 * HOUR, OutageEffect.PLANT_STOPPED),
            evidence(
                4,
                day_start + HOUR,
                day_start + 5 * HOUR,
                OutageEffect.PLANT_STOPPED,
                cancelled=SLOT,
            ),
            evidence(5, day_start - 2 * HOUR, day_start - HOUR, OutageEffect.PLANT_STOPPED),
            evidence(6, day_start + 8 * HOUR, day_start + 9 * HOUR, OutageEffect.UNKNOWN),
            evidence(7, day_start + 9 * HOUR, day_start + 10 * HOUR, OutageEffect.STATIONS_OUT),
        ],
        day_start,
        day_end,
    )
    assert sig == (
        (
            "full_stop",
            (
                ((day_start + HOUR).astimezone(UTC), (day_start + 4 * HOUR).astimezone(UTC)),
                ((day_start + 6 * HOUR).astimezone(UTC), (day_start + 7 * HOUR).astimezone(UTC)),
            ),
        ),
        (
            "unknown",
            (((day_start + 8 * HOUR).astimezone(UTC), (day_start + 9 * HOUR).astimezone(UTC)),),
        ),
    )
    unknown_only = effective_overlay_signature(
        [evidence(7, day_start + HOUR, day_start + 2 * HOUR, OutageEffect.UNKNOWN)],
        day_start,
        day_end,
    )
    assert unknown_only == (
        (
            "unknown",
            (((day_start + HOUR).astimezone(UTC), (day_start + 2 * HOUR).astimezone(UTC)),),
        ),
    )

    assert _frozen_resolution_minutes(None) is None
    assert _frozen_resolution_minutes({"report_context": "invalid"}) is None
    assert _frozen_resolution_minutes({"report_context": {"resolution_minutes": True}}) is None
    assert _frozen_resolution_minutes({"report_context": {"resolution_minutes": 30}}) is None
    assert _frozen_resolution_minutes({"report_context": {"resolution_minutes": 15}}) == 15

    enrol_capacity(
        plant, system.admin, SLOT - timedelta(hours=2), (Row(1, HISTORY_FROM, 100, 130.48, 28),)
    )
    tomorrow_issue = _pin_inputs(issue(facts, TOMORROW, MORNING, 60), zone)
    monkeypatch.setattr(timezone, "now", lambda: SLOT - timedelta(minutes=2))
    stop = save_incident(
        WorkspaceMember(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        kind="grid",
        title="Full stop",
        notes="",
        starts_at=SLOT - HOUR,
        ends_at=None,
        effect="plant_stopped",
        stations_out=[],
        available_dc_mw=None,
    )
    stop_rev_id = stop.revisions.get().pk
    # Empty stored vs non-empty live overlay -> mismatch; missing revision id -> mismatch.
    assert _overlay_matches(plant.pk, tomorrow_issue, [], SLOT) is False
    assert _overlay_matches(plant.pk, tomorrow_issue, [999_999_999], SLOT) is False

    # Served-minutes mismatch (stored 15 when live payload only serves 60) -> mismatch.
    assert (
        _day_identity_matches(
            live_issue=tomorrow_issue,
            live_version=None,
            live_status="",
            stored_issue_id=tomorrow_issue.pk,
            stored_version_id=None,
            stored_overlay_ids=[stop_rev_id],
            stored_served_minutes=15,
            stored_status="",
        )
        is False
    )

    # Matching tomorrow with a newly committed today version still fails delivery_matches_live.
    today_issue = _pin_inputs(issue(facts, TODAY, MORNING - DAY, 55), zone)
    _commit_version(today_issue, factor=1.1, committed_at=SLOT - timedelta(minutes=1))
    Plant.objects.filter(pk=plant.pk).update(forecast_updates_dirty_since=None)
    plant.refresh_from_db()
    delivery.forecast_kind = PreparedMessageKind.CURRENT
    delivery.method_issue = tomorrow_issue
    delivery.tomorrow_overlay_revision_ids = [stop_rev_id]
    delivery.tomorrow_served_minutes = 60
    delivery.today_issue = today_issue
    delivery.today_issue_version = None
    delivery.today_overlay_revision_ids = [stop_rev_id]
    delivery.today_served_minutes = 60
    assert delivery_matches_live(delivery, plant, SLOT) is False

    # Damaged payloads in _day_identity_matches and delivery_matches_live trigger rebuild cleanly.
    broken_payloads: dict[str, object] = {"bad": {}}
    MethodIssueVersion.objects.filter(issue=today_issue).delete()
    stored_again(tomorrow_issue, payloads=broken_payloads)
    stored_again(today_issue, payloads=broken_payloads)
    tomorrow_issue.refresh_from_db()
    assert (
        _day_identity_matches(
            live_issue=tomorrow_issue,
            live_version=None,
            live_status="",
            stored_issue_id=tomorrow_issue.pk,
            stored_version_id=None,
            stored_overlay_ids=[stop_rev_id],
            stored_served_minutes=60,
            stored_status="",
        )
        is False
    )
    Plant.objects.filter(pk=plant.pk).update(forecast_updates_dirty_since=None)
    plant.refresh_from_db()
    delivery.forecast_kind = PreparedMessageKind.CURRENT
    delivery.method_issue = tomorrow_issue
    delivery.tomorrow_served_minutes = 60
    assert delivery_matches_live(delivery, plant, SLOT) is False

    # Already-sent deliveries are ignored by revalidate_before_transmit.
    delivery.status = NotificationDeliveryStatus.SENT
    assert revalidate_before_transmit(delivery, SLOT) is False


def test_combined_wait_recheck_and_database_error_isolation(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from django.db import OperationalError

    from pyracast.notifications.preparation import defer_for_morning_forecast
    from tests.support.method_issues import count_stations

    system, plant, delivery, facts = method_email
    zone = system.region.timezone
    count_stations(plant, system.admin, SLOT - timedelta(hours=17))
    today_issue = _pin_inputs(issue(facts, TODAY, MORNING - DAY, 45), zone)
    # Create morning wait (no tomorrow issue yet) with forecast_update_waited_at already set:
    # defer_for_morning_forecast defers for morning without re-querying update waiting.
    MethodSlotJob.objects.filter(plant=plant).update(
        phase=SlotPhase.WINDOW, status=SlotStatus.PENDING, finished_at=None
    )
    delivery.forecast_update_waited_at = SLOT - timedelta(minutes=1)
    delivery.save(update_fields=("forecast_update_waited_at",))

    def should_not_query_updates(*args: object, **kwargs: object) -> bool:
        raise AssertionError("Update waiting should not be queried once already recorded.")

    monkeypatch.setattr(preparation, "safe_forecast_update_waiting", should_not_query_updates)
    assert defer_for_morning_forecast(delivery, SLOT) is True
    assert today_issue.pk is not None

    # Open-loss refresh DatabaseError propagates cleanly out of _refresh_open_losses.
    MethodSlotJob.objects.all().delete()
    tomorrow_issue = _pin_inputs(issue(facts, TOMORROW, MORNING, 60), zone)
    monkeypatch.setattr(timezone, "now", lambda: SLOT - timedelta(hours=16))
    save_incident(
        WorkspaceMember(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        kind="inverter",
        title="Station outage",
        notes="",
        starts_at=local_day_bounds(TODAY - timedelta(days=2), zone)[0],
        ends_at=None,
        effect="stations_out",
        stations_out=[4],
        available_dc_mw=None,
    )
    Plant.objects.filter(pk=plant.pk).update(forecast_updates_dirty_since=None)
    prepare_delivery(delivery, SLOT)
    delivery.refresh_from_db()
    assert delivery.method_issue_id == tomorrow_issue.pk

    def open_loss_db_error(*args: object, **kwargs: object) -> object:
        raise OperationalError("database unavailable during open-loss refresh")

    monkeypatch.setattr(preparation, "open_loss_prompts_known_at", open_loss_db_error)
    with pytest.raises(OperationalError):
        prepare_delivery(delivery, SLOT + timedelta(minutes=1))

    # _revalidate_message re-raises DatabaseError without logging notification_revalidation_failed.
    def revalidate_db_error(*args: object, **kwargs: object) -> bool:
        raise OperationalError("database unavailable during revalidation")

    monkeypatch.setattr(jobs, "revalidate_before_transmit", revalidate_db_error)
    caplog.clear()
    with pytest.raises(OperationalError):
        jobs._revalidate_message(delivery, SLOT, EmailMultiAlternatives(), {})
    assert "notification_revalidation_failed" not in caplog.text


def test_update_status_line_without_timestamp_and_preview_update_warning(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from io import StringIO

    from allauth.account.models import EmailAddress
    from django.core.management import call_command
    from django.utils import translation

    from pyracast.notifications.presentation import ReportDay
    from pyracast.notifications.report_notes import update_status_line

    day = ReportDay(
        day=TOMORROW,
        slot_at=MORNING,
        total=60.0,
        partial=60.0,
        coverage=1.0,
        outage_total=None,
        outage_partial=0.0,
        outage_coverage=None,
        has_outage=False,
        intervals=(),
        update_status="failed",
        update_as_of=None,
    )
    with translation.override("en"):
        assert (
            update_status_line(day, timezone="Europe/Istanbul", today=TODAY) == "Could not update."
        )
    with translation.override("tr"):
        assert update_status_line(day, timezone="Europe/Istanbul", today=TODAY) == "Güncellenemedi."

    # preview_forecast_email prints the pending update warning when only forecast update is pending.
    system, plant, _, facts = method_email
    zone = system.region.timezone
    enrol_capacity(
        plant, system.admin, SLOT - timedelta(hours=2), (Row(1, HISTORY_FROM, 100, 130.48, 28),)
    )
    _pin_inputs(issue(facts, TODAY, MORNING - DAY, 45), zone)
    tomorrow_issue = _pin_inputs(issue(facts, TOMORROW, MORNING, 60), zone)
    key = forecast_update_scope.call_key_for_issue(tomorrow_issue, zone)
    ForecastUpdateState.objects.create(
        plant=plant,
        reference_at=key.reference_at,
        slot_at=key.slot_at,
        call_scope=key.call_scope,
        lane=ForecastUpdateLane.FORWARD,
        priority_band=1,
        focus_date=TOMORROW,
        status=ForecastUpdateStatus.PENDING,
        available_at=SLOT,
        target_call_fingerprint="e" * 64,
        target_issues=[[tomorrow_issue.pk, "f" * 64]],
        due_since=SLOT - timedelta(minutes=1),
    )
    Plant.objects.filter(pk=plant.pk).update(forecast_updates_dirty_since=None)
    EmailAddress.objects.create(
        user=system.admin,
        email="preview-admin@example.com",
        primary=True,
        verified=True,
    )
    monkeypatch.setattr(timezone, "now", lambda: SLOT)
    stdout = StringIO()
    call_command(
        "preview_forecast_email",
        username=system.admin.username,
        plant_id=plant.pk,
        to="preview-admin@example.com",
        stdout=stdout,
    )
    assert "The scheduled forecast update is still pending." in stdout.getvalue()
    assert len(mail.outbox) == 1


def test_recoverable_postgresql_update_read_errors_preserve_figures_and_contracts(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from django.db import InterfaceError

    from pyracast.notifications.forecast_updates import (
        FORECAST_UPDATE_CHECK_FAILED,
        FORECAST_UPDATE_STATUS_FAILED,
        safe_forecast_update_statuses,
        safe_forecast_update_waiting,
    )
    from pyracast.notifications.models import PreparedMessageFormat
    from pyracast.plants.issue_choice import Chosen

    system, plant, delivery, facts = method_email
    zone = system.region.timezone
    enrol_capacity(plant, system.admin, MORNING - 2 * DAY, (Row(1, HISTORY_FROM, 100, 130.48, 28),))
    _pin_inputs(issue(facts, TODAY, MORNING - DAY, 55), zone)
    tomorrow_issue = _pin_inputs(issue(facts, TOMORROW, MORNING, 70), zone)

    # (a) Recoverable PostgreSQL error on ForecastUpdateState inside claim/prepare/transmit
    # rolls back only the nested savepoint and mails figures, workbook and failed note.
    def fail_update_state_sql(execute: Any, sql: str, params: Any, many: bool, context: Any) -> Any:
        if "plants_forecastupdatestate" in sql:
            return execute("SELECT 1 / 0", None, False, context)
        return execute(sql, params, many, context)

    caplog.clear()
    with connection.execute_wrapper(fail_update_state_sql):
        assert process_notification(delivery.pk, SLOT)

    delivery.refresh_from_db()
    assert delivery.status == NotificationDeliveryStatus.SENT
    assert delivery.forecast_kind == PreparedMessageKind.CURRENT
    assert delivery.prepared_message is not None
    assert delivery.prepared_message["format"] == PreparedMessageFormat.XLSX
    assert delivery.tomorrow_update_status == "failed"
    assert delivery.today_update_status == "failed"
    assert FORECAST_UPDATE_CHECK_FAILED in caplog.text
    assert FORECAST_UPDATE_STATUS_FAILED in caplog.text
    (msg_a,) = mail.outbox
    assert isinstance(msg_a, EmailMultiAlternatives)
    assert msg_a.attachments
    assert "140.00 MWh" in str(msg_a.body)
    assert "110.00 MWh" in str(msg_a.body)
    assert "Could not update. Showing the forecast as of 08:40." in str(msg_a.body)

    # (b) Recoverable PostgreSQL error on readiness-only published_days lookup (dirty plant)
    # skips only the update wait and still mails figures and workbook, not the plain notice.
    mail.outbox.clear()
    caplog.clear()
    Plant.objects.filter(pk=plant.pk).update(
        forecast_updates_dirty_since=SLOT - timedelta(minutes=2)
    )
    slot_b = SLOT + timedelta(minutes=20)
    delivery_b = delivery_at(delivery.schedule, slot_b)
    method_issue_reads = [0]

    def fail_first_readiness_issue_read(
        execute: Any, sql: str, params: Any, many: bool, context: Any
    ) -> Any:
        if "plants_methodissue" in sql and method_issue_reads[0] == 0:
            method_issue_reads[0] += 1
            return execute("SELECT 1 / 0", None, False, context)
        return execute(sql, params, many, context)

    with connection.execute_wrapper(fail_first_readiness_issue_read):
        assert process_notification(delivery_b.pk, slot_b)

    delivery_b.refresh_from_db()
    assert delivery_b.status == NotificationDeliveryStatus.SENT
    assert delivery_b.forecast_kind == PreparedMessageKind.CURRENT
    assert delivery_b.prepared_message is not None
    assert delivery_b.prepared_message["format"] == PreparedMessageFormat.XLSX
    assert FORECAST_UPDATE_CHECK_FAILED in caplog.text
    (msg_b,) = mail.outbox
    assert isinstance(msg_b, EmailMultiAlternatives)
    assert msg_b.attachments
    assert "140.00 MWh" in str(msg_b.body)

    # (c) Existing method-wait failure path stays: SQL error in method_waiting yields plain notice.
    mail.outbox.clear()
    Plant.objects.filter(pk=plant.pk).update(forecast_updates_dirty_since=None)
    slot_c = SLOT + timedelta(minutes=40)
    delivery_c = delivery_at(delivery.schedule, slot_c)

    def fail_method_slot_job_sql(
        execute: Any, sql: str, params: Any, many: bool, context: Any
    ) -> Any:
        if "method_forecasts_methodslotjob" in sql:
            return execute("SELECT 1 / 0", None, False, context)
        return execute(sql, params, many, context)

    with connection.execute_wrapper(fail_method_slot_job_sql):
        assert process_notification(delivery_c.pk, slot_c)

    delivery_c.refresh_from_db()
    assert delivery_c.status == NotificationDeliveryStatus.SENT
    assert delivery_c.forecast_kind == PreparedMessageKind.UNAVAILABLE
    assert delivery_c.prepared_message is not None
    assert delivery_c.prepared_message["format"] == PreparedMessageFormat.PLAIN
    (msg_c,) = mail.outbox
    assert not msg_c.attachments

    # (d) Errors that leave the connection/transaction unusable still propagate.
    plant.refresh_from_db()
    days = {TOMORROW: Chosen(tomorrow_issue, None)}

    def raise_interface_error(*args: object, **kwargs: object) -> object:
        raise InterfaceError("connection already closed")

    monkeypatch.setattr(forecast_update_scope, "assess_plant_calls", raise_interface_error)
    Plant.objects.filter(pk=plant.pk).update(forecast_updates_dirty_since=SLOT)
    plant.refresh_from_db()
    with pytest.raises(InterfaceError):
        safe_forecast_update_waiting(delivery_c, plant, days, slot_c)
    with pytest.raises(InterfaceError):
        safe_forecast_update_statuses(delivery_c, plant, days, slot_c)


def test_deliver_notification_actor_samples_clock_after_preflight_before_transmission(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    monkeypatch: pytest.MonkeyPatch,
    opening_backend: None,
) -> None:
    from pyracast.notifications import runtime
    from pyracast.notifications.outbox import claim_and_send_one_urgent_mail

    system, plant, delivery, facts = method_email
    zone = system.region.timezone
    enrol_capacity(plant, system.admin, MORNING - 2 * DAY, (Row(1, HISTORY_FROM, 100, 130.48, 28),))
    _pin_inputs(issue(facts, TODAY, MORNING - DAY, 55), zone)
    tomorrow_issue = _pin_inputs(issue(facts, TOMORROW, MORNING, 70), zone)

    actor_now = [SLOT]
    mono = [0.0]
    monkeypatch.setattr(runtime, "datetime", SimpleNamespace(now=lambda _tz=None: actor_now[0]))
    monkeypatch.setattr(
        "pyracast.background.clock.time", SimpleNamespace(monotonic=lambda: mono[0])
    )

    def slow_preflight(now: datetime, eligible: Any) -> bool:
        result = claim_and_send_one_urgent_mail(now, eligible)
        # Simulate preflight taking 2 seconds without sleeping.
        actor_now[0] = SLOT + timedelta(seconds=2)
        return result

    monkeypatch.setattr(runtime, "claim_and_send_one_urgent_mail", slow_preflight)
    committed_ids: list[int] = []

    def commit_during_open() -> None:
        # Advance monotonic clock by 1s inside process_notification:
        # post-preflight clock is SLOT + 3s >= committed_at (SLOT + 2.5s),
        # while stale entry clock would only reach SLOT + 1s < committed_at.
        mono[0] = 1.0
        ver = _commit_version(
            tomorrow_issue, factor=1.5, committed_at=SLOT + timedelta(milliseconds=2500)
        )
        committed_ids.append(ver.pk)

    OpeningBackend.action = commit_during_open
    runtime.deliver_notification(delivery.pk)

    delivery.refresh_from_db()
    assert delivery.status == NotificationDeliveryStatus.SENT
    assert delivery.method_issue_version_id == committed_ids[0]
    (wire_msg,) = OpeningBackend.sent
    assert "210.00 MWh" in str(wire_msg.body)


def test_db_guard_rejects_bare_retrospective_wrong_day_and_schedule_or_slot_rewrites(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
) -> None:
    from tests.support.meter_periods import legacy_staging

    system, plant, delivery, facts = method_email
    zone = system.region.timezone
    enrol_capacity(plant, system.admin, MORNING - 2 * DAY, (Row(1, HISTORY_FROM, 100, 130.48, 28),))
    today_issue = _pin_inputs(issue(facts, TODAY, MORNING - DAY, 55), zone)
    tomorrow_issue = _pin_inputs(issue(facts, TOMORROW, MORNING, 70), zone)
    wrong_day_issue = issue(facts, TOMORROW + DAY, MORNING, 50)
    retro_tomorrow = issue(
        facts,
        TOMORROW,
        MORNING + timedelta(minutes=2),
        50,
        origin=MethodIssueOrigin.RETROSPECTIVE,
        cutoff_at=MORNING + timedelta(minutes=2),
    )
    retro_today = issue(
        facts,
        TODAY,
        MORNING - DAY + timedelta(minutes=2),
        50,
        origin=MethodIssueOrigin.RETROSPECTIVE,
        cutoff_at=MORNING - DAY + timedelta(minutes=2),
    )

    bare_cases: list[dict[str, Any]] = [
        {"method_issue": retro_tomorrow},
        {"today_issue": retro_today},
        {"method_issue": wrong_day_issue},
        {"today_issue": tomorrow_issue},
    ]
    for idx, overrides in enumerate(bare_cases, start=1):
        with pytest.raises(IntegrityError) as raised, transaction.atomic():
            NotificationDelivery.objects.create(
                schedule=delivery.schedule,
                scheduled_for=SLOT + timedelta(minutes=idx),
                available_at=SLOT + timedelta(minutes=idx),
                preparation_deadline=SLOT + timedelta(minutes=idx + 15),
                region_revision=delivery.region_revision,
                **overrides,
            )
        assert isinstance(raised.value.__cause__, CheckViolation), overrides
        assert raised.value.__cause__.sqlstate == "23514"

    # Rewriting only scheduled_for or schedule_id on a linked row cannot bypass validation via D3.
    linked = NotificationDelivery.objects.create(
        schedule=delivery.schedule,
        scheduled_for=SLOT + timedelta(minutes=20),
        available_at=SLOT + timedelta(minutes=20),
        preparation_deadline=SLOT + timedelta(minutes=35),
        region_revision=delivery.region_revision,
        method_issue=tomorrow_issue,
        today_issue=today_issue,
    )
    with pytest.raises(IntegrityError) as shifted_day, transaction.atomic():
        NotificationDelivery.objects.filter(pk=linked.pk).update(scheduled_for=SLOT + DAY)
    assert isinstance(shifted_day.value.__cause__, CheckViolation)
    assert shifted_day.value.__cause__.sqlstate == "23514"

    other_plant = sibling_plant(system)
    other_schedule = configure_reminders(
        WorkspaceMember(system.member),
        system.tenant.pk,
        other_plant.region_id,
        expected_member_set=member_set(system.tenant.pk),
        enabled=False,
        recipients=[],
        language="en",
        now=SLOT - HOUR,
    )
    with pytest.raises(IntegrityError) as moved_schedule, transaction.atomic():
        NotificationDelivery.objects.filter(pk=linked.pk).update(schedule=other_schedule)
    assert isinstance(moved_schedule.value.__cause__, CheckViolation)
    assert moved_schedule.value.__cause__.sqlstate == "23514"

    # A genuinely pre-existing retrospective link still allows unrelated status writes via D3.
    with legacy_staging(
        ("notifications_notificationdelivery", "notificationdelivery_figure_identity_guard")
    ):
        legacy_row = NotificationDelivery.objects.create(
            schedule=delivery.schedule,
            scheduled_for=SLOT + timedelta(minutes=30),
            available_at=SLOT + timedelta(minutes=30),
            preparation_deadline=SLOT + timedelta(minutes=45),
            region_revision=delivery.region_revision,
            method_issue=retro_tomorrow,
        )
    NotificationDelivery.objects.filter(pk=legacy_row.pk).update(
        status=NotificationDeliveryStatus.CANCELLED
    )
    legacy_row.refresh_from_db()
    assert legacy_row.status == NotificationDeliveryStatus.CANCELLED
    assert legacy_row.method_issue_id == retro_tomorrow.pk


def test_replacement_render_failure_keeps_original_frozen_issue_and_prepared_at(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    monkeypatch: pytest.MonkeyPatch,
    opening_backend: None,
) -> None:
    from pyracast.notifications.models import PreparedMessageFormat

    system, plant, delivery, facts = method_email
    zone = system.region.timezone
    enrol_capacity(plant, system.admin, MORNING - 2 * DAY, (Row(1, HISTORY_FROM, 100, 130.48, 28),))
    _pin_inputs(issue(facts, TODAY, MORNING - DAY, 55), zone)
    issue_a = _pin_inputs(issue(facts, TOMORROW, MORNING, 70), zone)

    # Attempt 1 prepares issue A at SLOT and fails SMTP -> RETRY with frozen A at SLOT.
    def refuse_once(_msg: EmailMessage) -> None:
        raise NotSentError("Temporary 451")

    OpeningBackend.reply = refuse_once
    assert not process_notification(delivery.pk, SLOT)
    delivery.refresh_from_db()
    assert delivery.status == NotificationDeliveryStatus.RETRY
    assert delivery.method_issue_id == issue_a.pk
    original_prepared_at = delivery.prepared_at
    assert original_prepared_at is not None

    # Newer live issue B supersedes A before attempt 2; render_message faults during replacement.
    retry_at = max(delivery.available_at, SLOT + timedelta(minutes=2))
    issue_b = _pin_inputs(issue(facts, TOMORROW, SLOT + timedelta(minutes=1), 90), zone)
    assert issue_b.pk != issue_a.pk

    def fail_render(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("Replacement rendering fault")

    monkeypatch.setattr(preparation, "render_message", fail_render)
    OpeningBackend.reply = None
    assert process_notification(delivery.pk, retry_at)

    delivery.refresh_from_db()
    assert delivery.status == NotificationDeliveryStatus.SENT
    assert delivery.forecast_kind == PreparedMessageKind.UNAVAILABLE
    assert delivery.prepared_message is not None
    assert delivery.prepared_message["format"] == PreparedMessageFormat.PLAIN
    # Plain fallback keeps the original frozen issue A and original prepared_at, never B.
    assert delivery.method_issue_id == issue_a.pk
    assert delivery.prepared_at == original_prepared_at
    assert delivery.today_issue_id is None
