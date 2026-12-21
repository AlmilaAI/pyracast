import json
from collections.abc import Callable
from datetime import UTC, date, datetime, time, timedelta
from io import BytesIO, StringIO
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

import openpyxl
import pytest
from allauth.account.models import EmailAddress
from django.conf import LazySettings
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import IntegrityError, transaction
from django.db.models import Exists, OuterRef
from django.test import Client
from django.utils import timezone
from dramatiq import Message
from dramatiq.brokers.stub import StubBroker

from pyracast.accounts.authorization import Member as WorkspaceMember
from pyracast.accounts.authorization import Platform
from pyracast.db import violated_constraint
from pyracast.forecast_method.contract import Member
from pyracast.forecasts.models import CollectionJob
from pyracast.irradiance import local_day_bounds
from pyracast.method_forecasts import issue, retrospective_runtime
from pyracast.method_forecasts.as_issued_reads import as_issued_report
from pyracast.method_forecasts.assemble import ZERO_HISTORY_THRESHOLDS
from pyracast.method_forecasts.gate import gate_run
from pyracast.method_forecasts.models import (
    MethodSlotJob,
    RetrospectiveRequest,
    RetrospectiveUnit,
    SlotPhase,
    SlotStatus,
    UnitOutcome,
    UnitStatus,
)
from pyracast.method_forecasts.morning_opportunities import deliver_morning_opportunity
from pyracast.method_forecasts.outage_shadow import evaluate_outage_shadow
from pyracast.method_forecasts.readiness import ever_issued_live_paid
from pyracast.method_forecasts.replay_reads import arm_a_versions
from pyracast.method_forecasts.retrospective import (
    Slot,
    first_morning_at,
    issue_keys,
)
from pyracast.method_forecasts.retrospective_freshness import (
    SlotAssessment,
    SlotState,
    classify_slots,
)
from pyracast.method_forecasts.retrospective_runtime import RetrospectiveResult, UnitLease
from pyracast.method_forecasts.runtime import deliver_method_issue
from pyracast.method_forecasts.status import regions_with_weather_key_refusal
from pyracast.notifications.models import NotificationDelivery, ReminderSchedule
from pyracast.notifications.operations import configure_reminders
from pyracast.notifications.scheduler import enqueue_due
from pyracast.orchestration.dispatcher import phases
from pyracast.orchestration.kinds import METHOD_ISSUE, MORNING_WEATHER, register_actors
from pyracast.orchestration.weather_withdrawal import preview_run_withdrawal, withdraw_hosted_run
from pyracast.plants.issued_forecasts import (
    comparison_issues_by_id,
    day_ahead_issues,
    issue_options,
    issued_days,
    issues_by_id,
    latest_current_issue_at,
    official_plan_issue_ids,
    plan_replay_issues,
    plans_with_issue_ids,
    retrospective_days,
)
from pyracast.plants.models import (
    MeasurementBasis,
    MethodIssue,
    MethodIssueOrigin,
    MethodIssueStatus,
    Plant,
)
from pyracast.regions.models import Region
from tests.support.domain import NOW
from tests.support.method_email import stable_workbook as stable_workbook
from tests.support.method_issues import (
    capacity_of,
    enroll,
    fake_version,
    neutral_plant,
    recorded_access,
    weather_transport,
)
from tests.support.morning import DAY, HOUR, MINUTE, hold_run, weather
from tests.support.notifications import LOCAL_MAIL, member_set, prepare_without_wait
from tests.support.series_reads import (
    METHOD,
    ROWS,
    SeriesReads,
    company_plan,
    days_by_date,
    local_day,
)

pytestmark = pytest.mark.django_db(transaction=True)

MARKET = ZoneInfo("Europe/Istanbul")
SHADOW_DATE = date(2026, 12, 20)
MORNING_REF = datetime(2026, 12, 20, 5, 40, tzinfo=UTC)
SHADOW_SLOT = datetime(2026, 12, 20, 10, 15, tzinfo=UTC)
RUN_00Z = datetime(2026, 12, 20, 0, 0, tzinfo=UTC)


def _make_read(monkeypatch: pytest.MonkeyPatch, *, label: str = "") -> SeriesReads:
    system, plant = neutral_plant(monkeypatch, label=label)
    facts = enroll(system, plant, monkeypatch, at=NOW - timedelta(days=10), rows=ROWS)
    client = Client()
    client.force_login(system.member)
    return SeriesReads(system, plant, facts, client)


def _create_shadow_issue(
    read: SeriesReads,
    offset: int,
    *,
    slot_at: datetime,
    issued_at: datetime | None = None,
    power_mw: float = 75.0,
) -> MethodIssue:
    day = local_day(offset)
    configuration = read.plant.current_configuration
    assert configuration is not None
    start, _ = local_day_bounds(day, configuration.timezone)
    stamped_at = issued_at or slot_at
    payloads, scenarios, steps = read._payloads(
        day,
        slot_at=slot_at,
        issued_at=stamped_at,
        damage=False,
        partial=False,
        frozen=False,
        power_mw=power_mw,
    )
    return MethodIssue.objects.create(
        plant=read.plant,
        capacity=capacity_of(read.plant),
        facts=read.facts,
        configuration=configuration,
        version=METHOD,
        target_date=day,
        slot_at=slot_at,
        reference_at=slot_at,
        issued_at=stamped_at,
        cutoff_at=start + 6 * HOUR,
        mode="paid",
        origin=MethodIssueOrigin.SHADOW,
        status=MethodIssueStatus.ISSUED,
        payloads=payloads,
        outage_scenarios=scenarios,
        steps=steps,
        inputs={"target_runs": {}},
        diagnostics={},
    )


def _xlsx_values(raw: bytes) -> list[object]:
    workbook = openpyxl.load_workbook(BytesIO(raw), data_only=True)
    return [
        cell
        for sheet in workbook.worksheets
        for row in sheet.iter_rows(values_only=True)
        for cell in row
        if cell is not None
    ]


def test_every_customer_reader_api_export_and_tenant_boundary_excludes_shadow_issues(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    read_a = _make_read(monkeypatch)
    read_b = _make_read(monkeypatch, label="tenant-b")
    read_a.seed_readings()

    # Seed morning LIVE (10 MW -> distinct energy) and later SHADOW (75 MW -> distinct energy)
    # on yesterday (-1) and tomorrow (+1).
    yesterday = local_day(-1)
    tomorrow = local_day(1)
    live_slot_y = datetime.combine(local_day(-2), time(5, 40), UTC)
    shadow_slot_y = datetime.combine(local_day(-2), time(10, 15), UTC)
    live_y = read_a.issue(-1, slot_at=live_slot_y, issued_at=live_slot_y + MINUTE, power_mw=10.0)
    shadow_y = _create_shadow_issue(
        read_a, -1, slot_at=shadow_slot_y, issued_at=shadow_slot_y + MINUTE, power_mw=75.0
    )
    live_slot_t = datetime.combine(local_day(0), time(5, 40), UTC)
    shadow_slot_t = datetime.combine(local_day(0), time(10, 15), UTC)
    live_t = read_a.issue(1, slot_at=live_slot_t, issued_at=live_slot_t + MINUTE, power_mw=10.0)
    shadow_t = _create_shadow_issue(
        read_a, 1, slot_at=shadow_slot_t, issued_at=shadow_slot_t + 2 * MINUTE, power_mw=75.0
    )
    # Also seed a day (-3) that has ONLY a shadow issue and no live/retrospective issue.
    day_only_shadow = local_day(-3)
    shadow_only = _create_shadow_issue(
        read_a,
        -3,
        slot_at=datetime.combine(local_day(-4), time(10, 15), UTC),
        power_mw=75.0,
    )
    company_plan(read_a, -1, dict.fromkeys(range(24), 12))

    known_by = max(NOW, shadow_t.issued_at + MINUTE)
    monkeypatch.setattr(timezone, "now", lambda: known_by)
    plant_id = read_a.plant.pk

    # Every function in plants/issued_forecasts.py must ignore shadow rows, even by direct PK.
    by_day = issued_days(plant_id, day_only_shadow, tomorrow, known_by=known_by)
    assert by_day[yesterday].issue.pk == live_y.pk
    assert by_day[tomorrow].issue.pk == live_t.pk
    assert day_only_shadow not in by_day

    options = issue_options(
        plant_id,
        [day_only_shadow, yesterday, tomorrow],
        known_by=known_by,
        today=local_day(0),
        include_retrospective=True,
    )
    option_ids = {opt.forecast_id for opts in options.values() for opt in opts}
    assert {live_y.pk, live_t.pk} <= option_ids
    assert not ({shadow_y.pk, shadow_t.pk, shadow_only.pk} & option_ids)

    assert set(issues_by_id(plant_id, [live_t.pk, shadow_t.pk])) == {live_t.pk}
    assert set(comparison_issues_by_id(plant_id, [live_y.pk, shadow_y.pk])) == {live_y.pk}
    assert list(
        plan_replay_issues(plant_id, [live_y.pk, shadow_y.pk]).values_list("pk", flat=True)
    ) == [live_y.pk]

    da = day_ahead_issues(
        plant_id,
        {
            yesterday: shadow_slot_y + HOUR,
            day_only_shadow: datetime.combine(local_day(-4), time(12, 0), UTC),
        },
    )
    assert {day: row.pk for day, row in da.items()} == {yesterday: live_y.pk}

    plans = plans_with_issue_ids(read_a.plant, yesterday, yesterday, known_by=known_by)
    assert len(plans) == 1
    assert plans[0].live_issue_id == live_y.pk
    assert shadow_y.pk not in plans[0].historical_issue_ids

    official_live, official_hist = official_plan_issue_ids(
        plant_id,
        {yesterday: (shadow_slot_y + HOUR, MeasurementBasis.NET_EXPORT.value)},
        known_by=known_by,
    )
    assert shadow_y.pk not in official_live.get(yesterday, [])
    assert shadow_y.pk not in official_hist.get(yesterday, [])

    retro = retrospective_days(plant_id, day_only_shadow, yesterday, local_day(0))
    assert day_only_shadow not in retro
    assert all(row.origin == MethodIssueOrigin.RETROSPECTIVE for row in retro.values())

    latest_at = (
        Region.objects.filter(pk=read_a.system.region.pk)
        .annotate(latest=latest_current_issue_at(OuterRef("pk")))
        .values_list("latest", flat=True)
        .get()
    )
    assert latest_at == live_t.issued_at
    assert latest_at != shadow_t.issued_at

    # Customer APIs (forecast, direct forecast_id=shadow.pk, days, performance, export).
    assert live_t.payloads is not None
    assert shadow_t.payloads is not None
    assert live_y.payloads is not None
    assert shadow_y.payloads is not None
    live_t_energy = live_t.payloads["60"]["energy_mwh"]
    shadow_t_energy = shadow_t.payloads["60"]["energy_mwh"]
    assert live_t_energy != shadow_t_energy

    forecast_body = read_a.forecast(1)
    assert forecast_body["selection"]["forecast_id"] == live_t.pk
    assert shadow_t.pk not in [
        option["forecast_id"] for option in forecast_body["selection"]["options"]
    ]

    direct_shadow = read_a.client.get(
        read_a.path("forecast"),
        {
            "date": tomorrow.isoformat(),
            "resolution_minutes": "60",
            "forecast_id": str(shadow_t.pk),
        },
    )
    assert direct_shadow.status_code == 400
    assert set(direct_shadow.json()["fields"]) == {"forecast_id"}

    assert days_by_date(read_a)[day_only_shadow.isoformat()]["freshness"] == "missing"

    perf_days = read_a.compare(-1, -1)
    assert len(perf_days) == 1
    assert datetime.fromisoformat(perf_days[0]["issue"]["slot_at"]) == live_y.slot_at

    export_resp = read_a.client.get(
        read_a.path("performance/export"),
        {"start_date": yesterday.isoformat(), "end_date": yesterday.isoformat()},
    )
    assert export_resp.status_code == 200
    assert shadow_y.payloads["60"]["energy_mwh"] not in _xlsx_values(export_resp.content)

    # Foreign tenant B sees nothing of Tenant A's live or shadow issues.
    assert read_b.client.get(
        read_a.path("forecast"), {"date": tomorrow.isoformat(), "resolution_minutes": "60"}
    ).status_code in (403, 404)
    assert read_b.client.get(read_a.path("days")).status_code in (403, 404)
    assert issued_days(read_b.plant.pk, day_only_shadow, tomorrow, known_by=known_by) == {}


def test_mail_preparation_and_postgresql_delivery_trigger_refuse_shadow_issues(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    read = _make_read(monkeypatch)
    live_slot = datetime.combine(local_day(0), time(5, 40), UTC)
    shadow_slot = datetime.combine(local_day(0), time(10, 15), UTC)
    live = read.issue(1, slot_at=live_slot, issued_at=live_slot + MINUTE, power_mw=10.0)
    shadow = _create_shadow_issue(
        read, 1, slot_at=shadow_slot, issued_at=shadow_slot + MINUTE, power_mw=75.0
    )
    retro = read.retrospective(-2, time(5, 40))

    configure_reminders(
        WorkspaceMember(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        expected_member_set=member_set(read.system.tenant.pk),
        language="en",
        enabled=True,
        recipients=["plant@example.com"],
        times=["17:00"],
        now=live_slot - DAY,
    )
    send_at = datetime.combine(local_day(0), time(14, 0), UTC)
    monkeypatch.setattr(timezone, "now", lambda: send_at)
    (delivery_id,) = enqueue_due(send_at)
    delivery = NotificationDelivery.objects.get(pk=delivery_id)
    prepare_without_wait(delivery, send_at)
    delivery.refresh_from_db()
    assert delivery.method_issue_id == live.pk
    assert delivery.method_issue_id != shadow.pk

    schedule = ReminderSchedule.objects.get(region=read.system.region)
    with pytest.raises(IntegrityError), transaction.atomic():
        NotificationDelivery.objects.create(
            schedule=schedule,
            scheduled_for=send_at + HOUR,
            available_at=send_at + HOUR,
            preparation_deadline=send_at + 2 * HOUR,
            region_revision=read.system.region.revision,
            method_issue=shadow,
        )
    with pytest.raises(IntegrityError), transaction.atomic():
        NotificationDelivery.objects.create(
            schedule=schedule,
            scheduled_for=send_at + 2 * HOUR,
            available_at=send_at + 2 * HOUR,
            preparation_deadline=send_at + 3 * HOUR,
            region_revision=read.system.region.revision,
            today_issue=shadow,
        )
    # Linking a RETROSPECTIVE issue is rejected for both issue fields with SQLSTATE 23514.
    from psycopg.errors import CheckViolation

    for offset, overrides in ((3, {"method_issue": retro}), (4, {"today_issue": retro})):
        with pytest.raises(IntegrityError) as raised, transaction.atomic():
            NotificationDelivery.objects.create(
                schedule=schedule,
                scheduled_for=send_at + offset * HOUR,
                available_at=send_at + offset * HOUR,
                preparation_deadline=send_at + (offset + 1) * HOUR,
                region_revision=read.system.region.revision,
                **overrides,
            )
        assert isinstance(raised.value.__cause__, CheckViolation)
        assert raised.value.__cause__.sqlstate == "23514"


def test_internal_pipelines_retrospective_and_key_refusal_ignore_shadow_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    read = _make_read(monkeypatch)
    day_past = local_day(-3)
    shadow_slot_past = datetime.combine(local_day(-4), time(10, 15), UTC)
    shadow_past = _create_shadow_issue(read, -3, slot_at=shadow_slot_past, power_mw=75.0)
    morning_slot_past = Slot(day_past, datetime.combine(local_day(-4), time(5, 40), UTC))

    # retrospective_freshness and issue_keys ignore SHADOW.
    (assessment,) = classify_slots(
        read.plant, read.facts, capacity_of(read.plant), [morning_slot_past], NOW
    )
    assert assessment.state == SlotState.ABSENT
    assert not issue_keys(read.plant).filter(pk=shadow_past.pk).exists()

    # first_morning_at ignores shadow jobs, including mid-morning enrollment (05:40..10:15).
    MethodSlotJob.objects.create(
        plant=read.plant,
        slot_at=SHADOW_SLOT,
        phase=SlotPhase.SHADOW,
        available_at=SHADOW_SLOT,
        status=SlotStatus.SUCCEEDED,
        finished_at=SHADOW_SLOT + MINUTE,
    )
    assert first_morning_at(read.plant) is None
    next_morning = MORNING_REF + DAY
    MethodSlotJob.objects.create(
        plant=read.plant,
        slot_at=next_morning,
        phase=SlotPhase.WINDOW,
        available_at=next_morning,
        status=SlotStatus.PENDING,
    )
    assert first_morning_at(read.plant) == next_morning

    # ever_issued_live_paid, day_ahead_accuracy, replay_reads, outage_shadow ignore SHADOW.
    assert (
        not Plant.objects.filter(pk=read.plant.pk)
        .filter(Exists(ever_issued_live_paid(NOW)))
        .exists()
    )
    as_issued = as_issued_report(read.plant, day_past, day_past, NOW)
    assert as_issued.missed_days == (day_past,)
    assert arm_a_versions(read.plant, day_past, day_past, NOW) == {"open-blend-v4"}
    outage_eval: dict[str, Any] = evaluate_outage_shadow(read.plant, day_past, day_past, NOW)
    assert outage_eval["days"][0]["status"] == "no_day_ahead_issue"

    # retrospective_runtime._finish_replacement locks only customer-visible issues when a SHADOW
    # row shares the exact same (plant, slot_at, target_date) with a smaller primary key.
    configuration = read.plant.current_configuration
    assert configuration is not None
    start_past, _ = local_day_bounds(day_past, configuration.timezone)
    payloads, scenarios, steps = read._payloads(
        day_past,
        slot_at=shadow_slot_past,
        issued_at=NOW,
        damage=False,
        partial=False,
        frozen=False,
        power_mw=12.0,
    )
    retro_same_slot = MethodIssue.objects.create(
        plant=read.plant,
        capacity=capacity_of(read.plant),
        facts=read.facts,
        configuration=configuration,
        version=METHOD,
        target_date=day_past,
        slot_at=shadow_slot_past,
        reference_at=shadow_slot_past,
        issued_at=NOW,
        cutoff_at=start_past + 6 * HOUR,
        mode="paid",
        origin=MethodIssueOrigin.RETROSPECTIVE,
        status=MethodIssueStatus.ISSUED,
        payloads=payloads,
        outage_scenarios=scenarios,
        steps=steps,
        inputs={"target_runs": {}, "incident_revision_ids": []},
        diagnostics={"configuration_assumed": False},
    )
    assert shadow_past.pk < retro_same_slot.pk
    replacement_key = "a" * 64
    request = RetrospectiveRequest.objects.create(
        plant=read.plant,
        capacity=capacity_of(read.plant),
        facts=read.facts,
        actor=read.system.admin,
        first_day=day_past,
        last_day=day_past,
        times=["13:15"],
        created_at=NOW,
    )
    lease_token = uuid4()
    unit = RetrospectiveUnit.objects.create(
        request=request,
        target_date=day_past,
        slot_at=shadow_slot_past,
        status=UnitStatus.RUNNING,
        replaces_issue_id=retro_same_slot.pk,
        replacement_key=replacement_key,
        available_at=NOW,
        lease_token=lease_token,
        lease_expires_at=NOW + HOUR,
    )
    new_retro = MethodIssue(
        plant=read.plant,
        capacity=capacity_of(read.plant),
        facts=read.facts,
        configuration=configuration,
        version=METHOD,
        target_date=day_past,
        slot_at=shadow_slot_past,
        reference_at=shadow_slot_past,
        issued_at=NOW,
        cutoff_at=start_past + 6 * HOUR,
        mode="paid",
        origin=MethodIssueOrigin.RETROSPECTIVE,
        status=MethodIssueStatus.ISSUED,
        payloads=payloads,
        outage_scenarios=scenarios,
        steps=steps,
        inputs={"target_runs": {}, "incident_revision_ids": []},
        diagnostics={"configuration_assumed": False},
    )
    monkeypatch.setattr(
        retrospective_runtime,
        "_replacement",
        lambda _unit, _now: SlotAssessment(
            Slot(day_past, shadow_slot_past),
            SlotState.STALE,
            source_issue_id=retro_same_slot.pk,
            source_mode="paid",
            replacement_key=replacement_key,
            current_incident_ids=(),
        ),
    )
    monkeypatch.setattr(
        retrospective_runtime, "verified_plan_replays", lambda _plant_id, ids: set(ids)
    )
    with transaction.atomic():
        retrospective_runtime._finish_replacement(
            unit,
            UnitLease(unit, lease_token, read.system.region.revision),
            NOW,
            RetrospectiveResult([new_retro], None, None),
        )
    unit.refresh_from_db()
    assert unit.outcome == UnitOutcome.REPLACED
    assert MethodIssue.objects.filter(pk=shadow_past.pk).exists()
    assert not MethodIssue.objects.filter(pk=retro_same_slot.pk).exists()
    assert MethodIssue.objects.filter(
        plant=read.plant,
        slot_at=shadow_slot_past,
        target_date=day_past,
        origin=MethodIssueOrigin.RETROSPECTIVE,
    ).exists()

    # regions_with_weather_key_refusal: morning key_refused + later shadow succeeded still alarms.
    MethodSlotJob.objects.filter(plant=read.plant).delete()
    MethodSlotJob.objects.create(
        plant=read.plant,
        slot_at=MORNING_REF,
        phase=SlotPhase.WINDOW,
        available_at=MORNING_REF,
        status=SlotStatus.FAILED,
        key_refused=True,
        finished_at=MORNING_REF + 20 * MINUTE,
    )
    MethodSlotJob.objects.create(
        plant=read.plant,
        slot_at=SHADOW_SLOT,
        phase=SlotPhase.SHADOW,
        available_at=SHADOW_SLOT,
        status=SlotStatus.SUCCEEDED,
        key_refused=False,
        finished_at=SHADOW_SLOT + 5 * MINUTE,
    )
    assert read.system.region.pk in set(regions_with_weather_key_refusal(MORNING_REF - HOUR))


def test_morning_replay_digests_and_mail_are_byte_equal_with_and_without_shadow(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings, stable_workbook: None
) -> None:
    system, plant = neutral_plant(monkeypatch)
    enroll(system, plant, monkeypatch, at=MORNING_REF - 4 * DAY)
    CollectionJob.objects.filter(binding=system.binding).update(status="succeeded")
    system.member.email = "owner@example.com"
    system.member.save(update_fields=("email",))
    EmailAddress.objects.create(
        user=system.member, email=system.member.email, primary=True, verified=True
    )
    configure_reminders(
        WorkspaceMember(system.member),
        system.tenant.pk,
        system.region.pk,
        expected_member_set=member_set(system.tenant.pk),
        language="en",
        enabled=True,
        recipients=["owner@example.com"],
        times=["10:00"],
        now=MORNING_REF,
    )
    recorded_access(monkeypatch, settings)
    settings.MAILERS = LOCAL_MAIL
    now = MORNING_REF
    monkeypatch.setattr(timezone, "now", lambda: now)
    monkeypatch.setattr(issue, "HISTORY_THRESHOLDS", ZERO_HISTORY_THRESHOLDS)
    fake_version(monkeypatch)
    for member in Member:
        for offset in (1, 2, 3):
            slot = MORNING_REF - offset * DAY
            hold_run(member, gate_run(member, slot), slot)
    weather_transport(monkeypatch, weather)

    def run_method(at: datetime) -> None:
        nonlocal now
        now = at
        broker = StubBroker()
        actors = register_actors(broker)
        try:
            outcome = dict(phases(actors, at))["method"]()
            assert not outcome.error
            deliveries: dict[str, Callable[[int], None]] = {
                METHOD_ISSUE.actor: deliver_method_issue,
                MORNING_WEATHER.actor: deliver_morning_opportunity,
            }
            queue = broker.queues[METHOD_ISSUE.queue]
            for _ in range(queue.qsize()):
                msg = Message.decode(queue.get_nowait())
                deliveries[msg.actor_name](msg.args[0])
        finally:
            broker.close()

    run_method(MORNING_REF)

    flags = ("--username", system.admin.username, "--plant-id", str(plant.pk))
    before_out = StringIO()
    call_command(
        "forecast_method_status",
        *flags,
        "--export-inputs",
        MORNING_REF.isoformat(),
        stdout=before_out,
    )
    before_bytes = before_out.getvalue()
    assert json.loads(before_bytes)["digests_equal"] is True

    # Prepare morning email before shadow exists.
    mail_at = datetime(2026, 12, 20, 7, 0, tzinfo=UTC)
    now = mail_at
    (delivery_id,) = enqueue_due(mail_at)
    delivery_before = NotificationDelivery.objects.get(pk=delivery_id)
    prepare_without_wait(delivery_before, mail_at)
    delivery_before.refresh_from_db()
    mail_before = delivery_before.prepared_message

    # Now store 00 UTC ECMWF runs and run the 10:15 UTC shadow slot.
    hold_run(Member.AIFS025, RUN_00Z, SHADOW_SLOT - 5 * MINUTE)
    hold_run(Member.IFS025, RUN_00Z, SHADOW_SLOT - 5 * MINUTE)
    run_method(SHADOW_SLOT)
    assert MethodIssue.objects.filter(plant=plant, origin=MethodIssueOrigin.SHADOW).count() == 3

    # Morning export (default and explicit --origin live) is byte-equal with shadow present.
    after_default = StringIO()
    call_command(
        "forecast_method_status",
        *flags,
        "--export-inputs",
        MORNING_REF.isoformat(),
        stdout=after_default,
    )
    assert after_default.getvalue() == before_bytes

    after_live = StringIO()
    call_command(
        "forecast_method_status",
        *flags,
        "--export-inputs",
        MORNING_REF.isoformat(),
        "--origin",
        "live",
        stdout=after_live,
    )
    assert after_live.getvalue() == before_bytes

    # Shadow export replays with digests_equal = True.
    shadow_out = StringIO()
    call_command(
        "forecast_method_status",
        *flags,
        "--export-inputs",
        SHADOW_SLOT.isoformat(),
        "--origin",
        "shadow",
        stdout=shadow_out,
    )
    assert json.loads(shadow_out.getvalue())["digests_equal"] is True

    # --origin without --export-inputs is refused with exit code 2.
    with pytest.raises(CommandError) as exc:
        call_command("forecast_method_status", *flags, "--origin", "shadow", stdout=StringIO())
    assert exc.value.returncode == 2

    # Morning mail prepared with shadow rows present is byte-identical.
    NotificationDelivery.objects.filter(pk=delivery_before.pk).delete()
    now = mail_at
    (delivery_after_id,) = enqueue_due(mail_at)
    delivery_after = NotificationDelivery.objects.get(pk=delivery_after_id)
    prepare_without_wait(delivery_after, mail_at)
    delivery_after.refresh_from_db()
    assert delivery_after.prepared_message == mail_before


def test_partial_uniqueness_allows_late_live_and_shadow_coexistence_while_blocking_duplicates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    read = _make_read(monkeypatch)
    target = local_day(1)
    collision_slot = SHADOW_SLOT

    # (a) Late morning catch-up LIVE issue whose slot_at lands on 10:15 UTC coexists with SHADOW.
    live_late = read.issue(
        1,
        slot_at=collision_slot,
        issued_at=collision_slot + MINUTE,
        power_mw=15.0,
    )
    shadow = _create_shadow_issue(
        read,
        1,
        slot_at=collision_slot,
        issued_at=collision_slot + MINUTE,
        power_mw=25.0,
    )
    assert (live_late.slot_at, live_late.target_date) == (shadow.slot_at, shadow.target_date)
    assert live_late.target_date == target

    # (b) Second SHADOW issue at the same (plant, slot_at, target_date) raises IntegrityError.
    with pytest.raises(IntegrityError) as duplicate_shadow, transaction.atomic():
        _create_shadow_issue(
            read,
            1,
            slot_at=collision_slot,
            issued_at=collision_slot + 2 * MINUTE,
            power_mw=30.0,
        )
    assert violated_constraint(duplicate_shadow.value) == "methodissue_shadow_slot_day_uniq"


def test_live_and_retrospective_remain_mutually_exclusive_on_the_same_slot_and_day(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    read = _make_read(monkeypatch)
    slot = datetime.combine(local_day(-3), time(5, 40), MARKET)
    read.issue(-2, slot_at=slot, issued_at=slot + MINUTE, power_mw=12.0)
    with pytest.raises(IntegrityError) as collision, transaction.atomic():
        read.retrospective(-2, time(5, 40))
    assert violated_constraint(collision.value) == "methodissue_slot_day_uniq"


def test_weather_withdrawal_preview_digest_is_unchanged_by_shadow_issues(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    system, plant = neutral_plant(monkeypatch)
    enroll(system, plant, monkeypatch, at=MORNING_REF - 4 * DAY)
    CollectionJob.objects.filter(binding=system.binding).update(status="succeeded")
    recorded_access(monkeypatch, settings)
    now = MORNING_REF
    monkeypatch.setattr(timezone, "now", lambda: now)
    monkeypatch.setattr(issue, "HISTORY_THRESHOLDS", ZERO_HISTORY_THRESHOLDS)
    fake_version(monkeypatch)
    for member in Member:
        for offset in (1, 2, 3):
            slot = MORNING_REF - offset * DAY
            hold_run(member, gate_run(member, slot), slot)
    weather_transport(monkeypatch, weather)

    def run_method(at: datetime) -> None:
        nonlocal now
        now = at
        broker = StubBroker()
        actors = register_actors(broker)
        try:
            outcome = dict(phases(actors, at))["method"]()
            assert not outcome.error
            deliveries: dict[str, Callable[[int], None]] = {
                METHOD_ISSUE.actor: deliver_method_issue,
                MORNING_WEATHER.actor: deliver_morning_opportunity,
            }
            queue = broker.queues[METHOD_ISSUE.queue]
            for _ in range(queue.qsize()):
                msg = Message.decode(queue.get_nowait())
                deliveries[msg.actor_name](msg.args[0])
        finally:
            broker.close()

    run_method(MORNING_REF)
    live_issue = MethodIssue.objects.get(
        plant=plant, origin=MethodIssueOrigin.LIVE, target_date=SHADOW_DATE + DAY
    )
    icon_run_id = live_issue.inputs["target_runs"][Member.ICON_GLOBAL.value]["id"]

    now = SHADOW_SLOT - MINUTE
    access = Platform(system.admin)
    preview_before = preview_run_withdrawal(access, icon_run_id, now=now)

    hold_run(Member.AIFS025, RUN_00Z, SHADOW_SLOT - 5 * MINUTE)
    run_method(SHADOW_SLOT)
    assert MethodIssue.objects.filter(plant=plant, origin=MethodIssueOrigin.SHADOW).count() == 3

    # Confirming the withdrawal with the pre-shadow token still succeeds (token digest unchanged).
    now = SHADOW_SLOT + MINUTE
    withdraw_hosted_run(
        access,
        icon_run_id,
        reason="Sensor fault",
        preview_token=preview_before.token,
        now=now,
    )
    assert MethodIssue.objects.filter(plant=plant, origin=MethodIssueOrigin.SHADOW).count() == 3
