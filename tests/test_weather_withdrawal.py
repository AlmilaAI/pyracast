from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from threading import Barrier

import pytest
from django.conf import LazySettings
from django.contrib.auth.models import User
from django.db import connections
from django.test import Client
from django.utils import timezone

from pyracast.accounts.authorization import Platform
from pyracast.errors import ConflictError
from pyracast.forecast_method.contract import Member
from pyracast.hosted_weather.models import HostedRun, WeatherPurchaseAttempt
from pyracast.hosted_weather.selection import admissible_runs, evaluate_held_weather
from pyracast.method_forecasts.forecast_deletion import delete_estimates, estimate_deletion
from pyracast.method_forecasts.models import RetrospectiveRequest
from pyracast.method_forecasts.operator import reconcile_method_facts, store_facts
from pyracast.method_forecasts.retrospective import latest_facts
from pyracast.method_forecasts.retrospective_reconcile import reconcile_retrospective
from pyracast.method_forecasts.retrospective_runtime import deliver_retrospective_unit
from pyracast.method_forecasts.runtime import deliver_method_issue
from pyracast.method_forecasts.scheduler import regions_missing_tomorrow
from pyracast.method_forecasts.status import export_inputs
from pyracast.notifications.issue_mail_status import forget_forecasts
from pyracast.notifications.models import NotificationDelivery, ReminderSchedule
from pyracast.openmeteo.access import Mode
from pyracast.plants.api import OFFICIAL_PLAN_READ
from pyracast.plants.models import (
    MethodIssue,
    MethodIssueOrigin,
    MethodIssueVersion,
    Plant,
    PlantMethodFacts,
)
from pyracast.regions.operations import correct_location
from pyracast.trash import restore_region, trash_region
from tests.support.api import verified_admin
from tests.support.approvals import approve_region
from tests.support.domain import System
from tests.support.hosted_weather import seed_hosted_runs
from tests.support.invariants import stored_again
from tests.support.method_issues import (
    HISTORY_FROM,
    capacity_of,
    count_stations,
    enrol_capacity,
    enroll,
    fake_version,
    neutral_plant,
    pending_slot,
    recorded_access,
)
from tests.support.morning import (
    CATCH_UP,
    DAY,
    HOUR,
    REFERENCE,
    TOMORROW,
    Morning,
    morning_version,
)
from tests.support.morning import morning as morning
from tests.support.notifications import delivery_at
from tests.support.retrospective import NOW, SLOT, held_issue, held_run
from tests.support.weather_acquisitions import NAMED, POINT, START, purchase, series
from tests.support.weather_loads import WeatherScenario, shorten_history, weather_feed
from tests.support.weather_loads import weather as weather

pytestmark = pytest.mark.django_db(transaction=True)
WITHDRAW = NOW + HOUR
RUN = SLOT.replace(hour=0, minute=0)


def withdraw(actor: User, run_id: int, now: datetime = WITHDRAW) -> None:
    from pyracast.orchestration.weather_withdrawal import (
        preview_run_withdrawal,
        withdraw_hosted_run,
    )

    access = Platform(actor)
    preview = preview_run_withdrawal(access, run_id, now=now)
    withdraw_hosted_run(access, run_id, reason="Bad sensor", preview_token=preview.token, now=now)


def automatic(plant: Plant, run: HostedRun, at: datetime = NOW - HOUR) -> PlantMethodFacts:
    return PlantMethodFacts.objects.create(
        plant=plant,
        revision=1,
        latitude=plant.region.latitude,
        longitude=plant.region.longitude,
        history_from=HISTORY_FROM,
        altitude_m=run.elevation_m,
        source_run=run,
        origin="system",
        recorded_at=at,
    )


@pytest.fixture
def site(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> tuple[System, Plant, HostedRun]:
    system, plant = neutral_plant(monkeypatch)
    recorded_access(monkeypatch, settings)
    monkeypatch.setattr(timezone, "now", lambda: WITHDRAW)
    enrol_capacity(plant, system.admin, NOW - 2 * HOUR)
    plant.refresh_from_db()
    return system, plant, held_run(RUN, fetched_at=NOW - 2 * HOUR)


def unchanged(estimate: MethodIssue) -> None:
    reconcile_retrospective(WITHDRAW)
    assert not RetrospectiveRequest.objects.exists()
    assert MethodIssue.objects.filter(pk=estimate.pk).values().get() == {
        k: v for k, v in vars(estimate).items() if not k.startswith("_")
    }


def test_restored_plant_rechecks_facts_whose_source_was_withdrawn_while_trashed(
    site: tuple[System, Plant, HostedRun],
) -> None:
    system, plant, run = site
    estimate = held_issue(automatic(plant, run))
    held_run(RUN, fetched_at=NOW, version=2, elevation_m=850)
    access = Platform(system.admin)
    trash_region(access, system.tenant.pk, plant.region_id)
    withdraw(system.admin, run.pk)
    restore_region(access, system.tenant.pk, plant.region_id)
    assert latest_facts(plant, WITHDRAW) is None
    (fresh,) = reconcile_method_facts(WITHDRAW)
    assert fresh.reassessed_for_withdrawal_id == run.pk
    assert fresh.effective_from == WITHDRAW
    assert plant.withdrawal_impacts.get().recorded_issue_id == estimate.pk
    unchanged(estimate)


@pytest.mark.parametrize("delayed", [False, True])
@pytest.mark.parametrize("altitude", [1000, 780])
def test_withdrawal_and_reassessed_system_facts_queue_no_automatic_replacement(
    site: tuple[System, Plant, HostedRun], delayed: bool, altitude: int
) -> None:
    system, plant, run = site
    facts = automatic(plant, run)
    estimate = held_issue(facts)
    if delayed:
        withdraw(system.admin, run.pk)
        assert latest_facts(plant, WITHDRAW) is None
    survivor = held_run(
        RUN, version=2, fetched_at=WITHDRAW if delayed else NOW, elevation_m=altitude
    )
    if not delayed:
        withdraw(system.admin, run.pk)
    reconcile_method_facts(WITHDRAW)
    current = latest_facts(plant, WITHDRAW)
    assert current
    assert current.altitude_m == altitude
    if altitude == 1000:
        assert current == facts
        assert PlantMethodFacts.objects.count() == 1
        assert current.validities.get().source_run == survivor
    else:
        assert current.effective_from == WITHDRAW
        assert current.source_run == survivor
        assert current.reassessed_for_withdrawal_id == run.pk
    assert latest_facts(plant, NOW) == facts
    unchanged(estimate)


def test_withdrawal_reassesses_system_facts_preserves_person_facts_and_holds_without_source(
    site: tuple[System, Plant, HostedRun], monkeypatch: pytest.MonkeyPatch
) -> None:
    system, plant, run = site
    facts = automatic(plant, run)
    peer, other = neutral_plant(monkeypatch, label="Peer")
    person = enroll(peer, other, monkeypatch)
    withdraw(system.admin, run.pk)
    assert latest_facts(other, WITHDRAW) == person
    assert latest_facts(plant, WITHDRAW) is None
    facts.refresh_from_db()
    assert facts.source_run == run
    assert not WeatherPurchaseAttempt.objects.exists()


def replaced(request: RetrospectiveRequest, old: MethodIssue) -> MethodIssue:
    unit = request.units.get()
    deliver_retrospective_unit(unit.pk)
    unit.refresh_from_db()
    assert (unit.outcome, unit.reason) == ("replaced", "")
    new = MethodIssue.objects.get(plant=old.plant, target_date=old.target_date)
    assert new.pk != old.pk
    return new


def test_person_site_change_refreshes_applicable_past_days_through_rc1(
    site: tuple[System, Plant, HostedRun], monkeypatch: pytest.MonkeyPatch
) -> None:
    system, plant, run = site
    fake_version(monkeypatch)
    estimate = held_issue(automatic(plant, run))
    held_run(RUN, fetched_at=NOW, member=Member.GFS)
    change = correct_location(
        Platform(system.admin),
        plant.region_id,
        expected_revision=plant.region.revision,
        latitude=39.004,
        longitude=35.004,
    )
    approve_region(system.admin, plant.region_id, WITHDRAW, verified_market_code=False)
    plant.refresh_from_db()
    (fresh,) = reconcile_method_facts(WITHDRAW)
    assert fresh.site_location_change_id == change.pk
    assert fresh.effective_from is None
    reconcile_retrospective(WITHDRAW)
    new = replaced(RetrospectiveRequest.objects.get(origin="automatic"), estimate)
    assert new.facts == fresh
    corrected = store_facts(
        system.admin,
        plant,
        832,
        fresh.history_from,
        "Survey",
        expected_revision=fresh.revision,
        region_revision=plant.region.revision,
    )
    reconcile_retrospective(WITHDRAW)
    assert replaced(RetrospectiveRequest.objects.latest("pk"), new).facts == corrected


@pytest.mark.parametrize("held", [False, True])
def test_capacity_edit_after_withdrawal_refreshes_past_days_once_without_explicit_start(
    site: tuple[System, Plant, HostedRun], monkeypatch: pytest.MonkeyPatch, held: bool
) -> None:
    system, plant, run = site
    fake_version(monkeypatch)
    facts = automatic(plant, run)
    estimate = held_issue(facts)
    if not held:
        held_run(RUN, fetched_at=NOW, version=2, elevation_m=890)
    withdraw(system.admin, run.pk)
    current = latest_facts(plant, WITHDRAW)
    assert (current is None) == held
    assert current != facts
    unchanged(estimate)

    later = WITHDRAW + HOUR
    monkeypatch.setattr(timezone, "now", lambda: later)
    if held:
        held_run(RUN, fetched_at=later, version=2, elevation_m=890)
        assert latest_facts(plant, later) is None
    survivor = held_run(RUN, fetched_at=later, member=Member.GFS)
    capacity = count_stations(plant, system.admin, later)
    reconcile_retrospective(later)
    request = RetrospectiveRequest.objects.get()
    assert request.origin == "automatic"
    new = replaced(request, estimate)
    assert new.facts == facts
    assert new.capacity == capacity
    assert survivor.pk in new.inputs["weather_ids"]
    assert run.pk not in new.inputs["weather_ids"]
    reconcile_retrospective(later)
    assert RetrospectiveRequest.objects.count() == 1


def test_manual_range_after_withdrawal_keeps_its_facts_only_for_selected_days(
    site: tuple[System, Plant, HostedRun], monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyracast.method_forecasts.retrospective import start_retrospective
    from tests.support.retrospective import DAY as TARGET_DAY
    from tests.support.retrospective import TIMES

    system, plant, run = site
    fake_version(monkeypatch)
    facts = automatic(plant, run)
    selected = held_issue(facts)
    other = held_issue(facts, day=TARGET_DAY - DAY, slot=SLOT - DAY)
    held_run(RUN, fetched_at=NOW, version=2, elevation_m=890)
    for member in (Member.ICON_GLOBAL, Member.GFS):
        held_run(RUN - DAY, fetched_at=NOW, member=member)
    held_run(RUN, fetched_at=NOW, member=Member.GFS)
    withdraw(system.admin, run.pk)
    fresh = latest_facts(plant, WITHDRAW)
    assert fresh
    assert fresh != facts
    request = start_retrospective(
        system.admin,
        plant.region_id,
        TARGET_DAY,
        TARGET_DAY,
        TIMES,
        expected_facts=fresh.pk,
        expected_capacity=capacity_of(plant).pk,
        now=WITHDRAW,
    )
    current = replaced(request, selected)
    assert current.facts == fresh
    reconcile_retrospective(WITHDRAW)
    assert RetrospectiveRequest.objects.count() == 1
    other.refresh_from_db()
    assert other.facts == facts

    capacity = count_stations(plant, system.admin, WITHDRAW)
    for old in (current, other):
        reconcile_retrospective(WITHDRAW)
        new = replaced(RetrospectiveRequest.objects.latest("pk"), old)
        assert new.facts == old.facts
        assert new.capacity == capacity
        assert run.pk not in new.inputs["weather_ids"]
    reconcile_retrospective(WITHDRAW)
    assert RetrospectiveRequest.objects.count() == 3


@pytest.mark.parametrize("survey", [True, False])
def test_explicit_operator_start_after_withdrawal_replaces_listed_past_days(
    site: tuple[System, Plant, HostedRun], monkeypatch: pytest.MonkeyPatch, survey: bool
) -> None:
    from pyracast.method_forecasts.retrospective import start_withdrawal_replacement

    system, plant, run = site
    fake_version(monkeypatch)
    facts = enroll(system, plant, monkeypatch) if survey else automatic(plant, run)
    estimate = held_issue(facts)
    # Pin the exact run as target weather even for surveyed sites.
    from tests.support.invariants import stored_again

    estimate.inputs.update(weather_ids=[run.pk], target_runs={run.model: {"id": run.pk}})
    stored_again(estimate)
    held_run(RUN, fetched_at=NOW, version=2, elevation_m=890)
    held_run(RUN, fetched_at=NOW, member=Member.GFS)
    withdraw(system.admin, run.pk)
    fresh = latest_facts(plant, WITHDRAW)
    assert fresh
    assert (fresh == facts) == survey
    request = start_withdrawal_replacement(
        system.admin,
        run.pk,
        plant.region_id,
        expected_facts=fresh.pk,
        expected_capacity=capacity_of(plant).pk,
        now=WITHDRAW,
    )
    new = replaced(request, estimate)
    assert new.facts == fresh
    assert run.pk not in new.inputs["weather_ids"]
    reconcile_retrospective(WITHDRAW)
    assert RetrospectiveRequest.objects.count() == 1
    count_stations(plant, system.admin, WITHDRAW)
    reconcile_retrospective(WITHDRAW)
    assert replaced(RetrospectiveRequest.objects.get(origin="automatic"), new).facts == fresh


def test_a_withdrawal_brings_no_deleted_estimate_back(
    site: tuple[System, Plant, HostedRun], monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyracast.method_forecasts.retrospective import start_withdrawal_replacement
    from tests.support.retrospective import DAY as TARGET_DAY

    system, plant, run = site
    fake_version(monkeypatch)
    held_issue(automatic(plant, run))
    held_run(RUN, fetched_at=NOW, version=2, elevation_m=890)
    held_run(RUN, fetched_at=NOW, member=Member.GFS)
    withdraw(system.admin, run.pk)
    days = (TARGET_DAY, TARGET_DAY)
    found = estimate_deletion(plant, *days, now=WITHDRAW, official_plan_read=OFFICIAL_PLAN_READ)
    delete_estimates(
        Platform(system.admin),
        plant.region_id,
        *days,
        seen=found.seen,
        now=WITHDRAW,
        official_plan_read=OFFICIAL_PLAN_READ,
        forget_mails=forget_forecasts,
    )
    fresh = latest_facts(plant, WITHDRAW)
    assert fresh is not None
    with pytest.raises(ConflictError):
        start_withdrawal_replacement(
            system.admin,
            run.pk,
            plant.region_id,
            expected_facts=fresh.pk,
            expected_capacity=capacity_of(plant).pk,
            now=WITHDRAW,
        )
    reconcile_retrospective(WITHDRAW)
    assert not RetrospectiveRequest.objects.filter(status="open").exists()
    assert not MethodIssue.objects.filter(origin="retrospective").exists()


@pytest.mark.parametrize("state", ["sent", "frozen", "pending", "retry", "upcoming", "none"])
def test_withdrawal_preview_and_audit_record_live_issues_and_mail_state(
    morning: Morning, state: str
) -> None:
    from pyracast.orchestration.weather_withdrawal import (
        preview_run_withdrawal,
        withdraw_hosted_run,
    )

    morning_version(morning)
    morning.cycle(REFERENCE)
    issue = morning.rows().get(target_date=TOMORROW)
    run_id = next(iter(issue.inputs["target_runs"].values()))["id"]
    now = REFERENCE + timedelta(minutes=21)
    schedule = ReminderSchedule.objects.get()
    schedule.enabled = state == "upcoming"
    schedule.save()
    if state not in ("upcoming", "none"):
        frozen = state in ("sent", "frozen")
        NotificationDelivery.objects.create(
            schedule=schedule,
            scheduled_for=now,
            available_at=now,
            preparation_deadline=now + HOUR,
            region_revision=morning.plant.region.revision,
            status="pending" if state == "frozen" else state,
            method_issue=issue if frozen else None,
            prepared_at=now if frozen else None,
            forecast_kind="current" if frozen else "",
            sent_at=now if state == "sent" else None,
        )
    before = list(NotificationDelivery.objects.values())
    access = Platform(morning.system.admin)
    preview = preview_run_withdrawal(access, run_id, now=now)
    expected = state if state in ("sent", "none") else "pending"
    assert (issue.pk, expected) in [
        (row.recorded_issue_id, row.mail_status) for row in preview.impacts
    ]
    with pytest.raises(ConflictError):
        withdraw_hosted_run(
            access, run_id, preview_token=preview.token + "x", reason="Fault", now=now
        )
    withdraw_hosted_run(access, run_id, preview_token=preview.token, reason="Fault", now=now)
    assert morning.plant.withdrawal_impacts.get(recorded_issue_id=issue.pk).mail_status == expected
    assert list(NotificationDelivery.objects.values()) == before
    assert morning.rows().get(pk=issue.pk).inputs == issue.inputs


@pytest.mark.parametrize(("corrected_days", "expected"), [(13, "none"), (14, "pending")])
def test_an_upcoming_email_carries_a_day_by_its_latest_record_days(
    morning: Morning, corrected_days: int, expected: str
) -> None:
    from pyracast.orchestration.weather_withdrawal import preview_run_withdrawal

    morning_version(morning)
    morning.cycle(REFERENCE)
    issue = stored_again(
        morning.rows().get(target_date=TOMORROW),
        version="open-blend-v7",
        diagnostics={"method": {"record_days": 13}},
    )
    now = REFERENCE + timedelta(minutes=21)
    MethodIssueVersion.objects.create(
        issue=issue,
        plant=morning.plant,
        capacity=issue.capacity,
        version_number=1,
        call_fingerprint="a" * 64,
        day_fingerprint="b" * 64,
        incident_revision_ids=[],
        reason="outage_record",
        calculated_at=now,
        committed_at=now,
        inputs=issue.inputs,
        diagnostics={"method": {"record_days": corrected_days}},
        payloads=issue.payloads,
        steps=issue.steps,
        stages=issue.stages,
    )
    run_id = next(iter(issue.inputs["target_runs"].values()))["id"]

    preview = preview_run_withdrawal(Platform(morning.system.admin), run_id, now=now)

    assert (issue.pk, expected) in [
        (row.recorded_issue_id, row.mail_status) for row in preview.impacts
    ]


@pytest.mark.parametrize("minutes", [19, 21], ids=["before-the-send-time", "after-it"])
@pytest.mark.parametrize(("answered", "expected"), [(False, "pending"), (True, "none")])
def test_a_day_awaits_its_mail_until_one_answers_it(
    morning: Morning, minutes: int, answered: bool, expected: str
) -> None:
    from pyracast.orchestration.weather_withdrawal import preview_run_withdrawal

    morning_version(morning)
    morning.cycle(REFERENCE)
    issue = morning.rows().get(target_date=REFERENCE.date())
    run_id = next(iter(issue.inputs["target_runs"].values()))["id"]
    now = REFERENCE + timedelta(minutes=minutes)
    if answered:
        sent = delivery_at(ReminderSchedule.objects.get(), now)
        NotificationDelivery.objects.filter(pk=sent.pk).update(status="sent")
    preview = preview_run_withdrawal(Platform(morning.system.admin), run_id, now=now)
    states = {row.recorded_issue_id: row.mail_status for row in preview.impacts}
    assert states[issue.pk] == expected


@pytest.mark.parametrize(
    ("mode", "expected_a", "expected_b"),
    [
        ("retry_xlsx", "none", "pending"),
        ("retry_plain", "pending", "none"),
        ("sent", "sent", "none"),
        ("uncertain", "pending", "none"),
        ("sending_transmitting", "pending", "none"),
    ],
)
def test_prepared_retry_superseded_by_newer_live_issue_reports_replacement_exposure(
    morning: Morning,
    mode: str,
    expected_a: str,
    expected_b: str,
) -> None:
    from copy import deepcopy
    from uuid import uuid4

    from pyracast.notifications.models import PreparedMessageFormat, PreparedMessageKind
    from pyracast.orchestration.weather_withdrawal import (
        preview_run_withdrawal,
        withdraw_hosted_run,
    )

    morning_version(morning)
    morning.cycle(REFERENCE)
    issue_a = morning.rows().get(target_date=TOMORROW)
    run_id = next(iter(issue_a.inputs["target_runs"].values()))["id"]
    now = REFERENCE + timedelta(minutes=25)
    # Newer live issue B supersedes A on the same target day and uses the same weather run.
    issue_b = MethodIssue.objects.create(
        plant=morning.plant,
        capacity=issue_a.capacity,
        facts=issue_a.facts,
        configuration=issue_a.configuration,
        version=issue_a.version,
        target_date=issue_a.target_date,
        slot_at=issue_a.slot_at + timedelta(minutes=10),
        reference_at=issue_a.reference_at + timedelta(minutes=10),
        cutoff_at=issue_a.cutoff_at,
        issued_at=issue_a.issued_at + timedelta(minutes=10),
        mode=issue_a.mode,
        origin=MethodIssueOrigin.LIVE,
        status=issue_a.status,
        payloads=deepcopy(issue_a.payloads),
        outage_scenarios=deepcopy(issue_a.outage_scenarios),
        steps=deepcopy(issue_a.steps),
        stages=deepcopy(issue_a.stages),
        inputs=deepcopy(issue_a.inputs),
        diagnostics=deepcopy(issue_a.diagnostics),
    )
    schedule = ReminderSchedule.objects.get()
    schedule.enabled = False
    schedule.save(update_fields=("enabled",))

    is_plain = mode == "retry_plain"
    status_by_mode = {
        "retry_xlsx": "retry",
        "retry_plain": "retry",
        "sent": "sent",
        "uncertain": "uncertain",
        "sending_transmitting": "sending",
    }
    NotificationDelivery.objects.create(
        schedule=schedule,
        scheduled_for=now,
        available_at=now,
        preparation_deadline=now + HOUR,
        region_revision=morning.plant.region.revision,
        status=status_by_mode[mode],
        lease_token=uuid4() if mode == "sending_transmitting" else None,
        lease_expires_at=now + HOUR if mode == "sending_transmitting" else None,
        method_issue=issue_a,
        prepared_at=now - timedelta(minutes=15),
        forecast_kind=PreparedMessageKind.UNAVAILABLE if is_plain else PreparedMessageKind.CURRENT,
        prepared_message={
            "format": PreparedMessageFormat.PLAIN if is_plain else PreparedMessageFormat.XLSX,
            "subject": "Forecast",
            "body": "Body",
        },
        transmit_started_at=(
            now - timedelta(minutes=1)
            if mode in ("sent", "uncertain", "sending_transmitting")
            else None
        ),
        sent_at=now - timedelta(seconds=30) if mode == "sent" else None,
    )

    access = Platform(morning.system.admin)
    preview = preview_run_withdrawal(access, run_id, now=now)
    preview_map = {row.recorded_issue_id: row.mail_status for row in preview.impacts}
    assert preview_map[issue_a.pk] == expected_a
    assert preview_map[issue_b.pk] == expected_b

    withdraw_hosted_run(access, run_id, preview_token=preview.token, reason="Fault", now=now)
    audit_map = dict(
        morning.plant.withdrawal_impacts.values_list("recorded_issue_id", "mail_status")
    )
    assert audit_map[issue_a.pk] == expected_a
    assert audit_map[issue_b.pk] == expected_b


def test_tomorrow_issue_after_same_morning_withdrawal_excludes_withdrawn_run(
    morning: Morning, monkeypatch: pytest.MonkeyPatch
) -> None:
    morning_version(morning)
    morning.cycle(REFERENCE)
    prior = morning.rows().get(target_date=TOMORROW)
    run_id = next(iter(prior.inputs["target_runs"].values()))["id"]
    with monkeypatch.context() as sibling:
        system, plant = neutral_plant(sibling, label="Sibling")
    enrol_capacity(plant, system.admin, REFERENCE - DAY)
    facts = automatic(plant, HostedRun.objects.get(pk=run_id), REFERENCE)
    job = pending_slot(plant, REFERENCE)
    job.phase = "catch_up"
    job.save(update_fields=("phase",))
    morning.now = REFERENCE + timedelta(minutes=20)
    withdraw(morning.system.admin, run_id, morning.now)
    morning.now = CATCH_UP[0]
    deliver_method_issue(job.pk)
    issued = MethodIssue.objects.get(plant=plant, target_date=TOMORROW)
    assert issued.status == "issued"
    assert run_id not in issued.inputs["weather_ids"]
    assert issued.facts.source_run_id != run_id or issued.facts.validities.exists()
    assert facts.source_run_id == run_id
    assert morning.rows().get(pk=prior.pk).inputs == prior.inputs
    for owner, slot in ((plant, issued.slot_at), (morning.plant, prior.slot_at)):
        assert export_inputs(owner, slot)["digests_equal"]


@pytest.mark.parametrize("fixed", [True, False])
def test_withdrawal_repair_is_bounded_and_never_reuses_withdrawn_bytes_or_overwrites_fixed_lead(
    weather: WeatherScenario, fixed: bool
) -> None:
    from pyracast.hosted_weather.settlement import settle_acquisition_attempt
    from pyracast.hosted_weather.withdrawals import disposition
    from pyracast.method_forecasts.weather_feed_planning import delivery_items
    from pyracast.method_forecasts.weather_history_operations import retry_weather_feed
    from tests.support.weather_acquisitions import FIXED

    plant = weather.plant()
    now = weather.clock.now
    feed = weather_feed(
        plant,
        status="stopped",
        recent_entry_complete_at=now,
        entry_complete_at=now,
        forward_cursor=now,
    )
    item = FIXED if fixed else NAMED
    initial = purchase(item, now - HOUR)
    stored = settle_acquisition_attempt(
        initial.token, series(item, now - HOUR), clock=lambda: now - HOUR
    )
    assert stored.stored_run
    withdraw(weather.admin, stored.stored_run.pk, now)
    feed.refresh_from_db()
    assert feed.status == "stopped"
    assert feed.entry_complete_at == now
    assert retry_weather_feed(
        Platform(weather.admin), feed.pk, expected_generation=feed.stop_generation, now=now
    )
    feed.refresh_from_db()
    assert (item in delivery_items(feed, now)) == (not fixed)
    if not fixed:
        weather.slice(feed.pk)
        attempt = WeatherPurchaseAttempt.objects.latest("pk")
        assert (attempt.outcome, attempt.stored_run_id) == ("withdrawn_repeat", None)
        assert not attempt.item.cause
        assert not attempt.item.due_at
        assert item not in delivery_items(feed, now + DAY)
        assert disposition(HostedRun.objects.get(), feed, now) == "repeat"
    else:
        held = evaluate_held_weather(
            POINT, Mode.PAID, {item: (item.window.start.date(),)}, cutoff=now, zone=feed.timezone
        )[item]
        assert held.slot_blocked
        assert not held.buyable(now)
    assert HostedRun.objects.count() == 1
    assert not admissible_runs(Mode.PAID, now).exists()


@pytest.mark.parametrize(
    "survivor", ["none", "complete", "zero", "gap", "null", "wind", "free", "complement"]
)
def test_withdrawal_selection_matrix_preserves_whole_versions_and_validity_rules(
    site: tuple[System, Plant, HostedRun], survivor: str
) -> None:
    system, _, _ = site
    run = held_run(START, fetched_at=NOW - HOUR)
    if survivor != "none":
        other = HostedRun.objects.get(pk=run.pk)
        other.pk = None
        other.version = 2
        if survivor == "free":
            other.mode = "free"
        if survivor in ("null", "wind", "zero"):
            other.ghi = [0.0 if survivor == "zero" else None] * 72
        if survivor == "wind":
            other.dni = other.dhi = other.temperature_2m = [None] * 72
        if survivor in ("gap", "complement"):
            other.dni[10] = None
        seed_hosted_runs([other])
        if survivor == "complement":
            third = HostedRun.objects.get(pk=run.pk)
            third.pk = None
            third.version = 3
            third.dni[11] = None
            seed_hosted_runs([third])
    withdraw(system.admin, run.pk)
    days = (START.date(), START.date() + DAY)
    held = evaluate_held_weather(
        POINT, Mode.PAID, {NAMED: days}, cutoff=WITHDRAW, zone="Europe/Istanbul"
    )[NAMED]
    assert held.ready == (survivor in ("complete", "zero"))
    assert bool(held.days[days[1]].selected) == (
        survivor in ("complete", "zero", "gap", "complement")
    )
    assert not held.buyable(WITHDRAW + DAY)
    assert admissible_runs(Mode.PAID, NOW).filter(pk=run.pk).exists()
    assert not admissible_runs(Mode.PAID, WITHDRAW).filter(pk=run.pk).exists()


def test_concurrent_withdrawal_races_live_writes_facts_reconcile_and_duplicate_confirm(
    site: tuple[System, Plant, HostedRun],
) -> None:
    from pyracast.orchestration.weather_withdrawal import (
        preview_run_withdrawal,
        withdraw_hosted_run,
    )

    system, plant, run = site
    automatic(plant, run)
    access = Platform(system.admin)
    preview = preview_run_withdrawal(access, run.pk, now=WITHDRAW)
    barrier = Barrier(2, timeout=10)

    def confirm() -> bool:
        try:
            barrier.wait()
            withdraw_hosted_run(
                access, run.pk, preview_token=preview.token, reason="Fault", now=WITHDRAW
            )
            return True
        except ConflictError:
            return False
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(lambda _: confirm(), range(2))) == [False, True]
    assert latest_facts(plant, WITHDRAW) is None


def test_console_withdrawal_and_site_review_en_tr_roles_and_offline_fa1_replay(
    morning: Morning,
) -> None:
    from tests.support.support_visits import operator_in_visit

    morning_version(morning)
    morning.cycle(REFERENCE)
    run_id = HostedRun.objects.first()
    assert run_id
    path = f"/admin/settings/weather/runs/{run_id.pk}/withdraw/"
    client, admin = verified_admin()
    assert client.get(path).status_code == 200
    assert "Hava gözlemini geri çek" in client.get(path, HTTP_ACCEPT_LANGUAGE="tr").content.decode()
    visitor, _ = operator_in_visit(morning.system.tenant)
    assert visitor.get(path).status_code == 403
    member = Client()
    member.force_login(morning.system.member)
    assert member.get(path).status_code in (302, 403)
    withdraw(admin, run_id.pk, REFERENCE + timedelta(seconds=1))
    assert export_inputs(morning.plant, REFERENCE)["digests_equal"]


@pytest.mark.parametrize("step", ["_store", "_finish"])
def test_withdrawal_during_live_calculation_fences_both_writes(morning: Morning, step: str) -> None:
    from pyracast.method_forecasts import runtime
    from tests.support.concurrency import paused_in

    morning_version(morning)
    morning.cycle(REFERENCE, deliver=False)
    job = morning.job()
    withdrawn = []

    def after_compute() -> None:
        run = HostedRun.objects.get(
            model="icon_global", first_hour=REFERENCE.replace(hour=0, minute=0)
        )
        morning.now += timedelta(seconds=1)
        withdraw(morning.system.admin, run.pk, morning.now)
        withdrawn.append(run.pk)

    paused_in(
        morning.monkeypatch, runtime, step, lambda: deliver_method_issue(job.pk), after_compute
    )
    job.refresh_from_db()
    assert job.check_retry is None
    assert len(morning.received) == 4
    assert withdrawn
    rows = morning.rows().filter(issued_at__gte=morning.now)
    for row in rows:
        assert withdrawn[0] not in row.inputs["weather_ids"]
    if step == "_finish":
        prior = morning.rows().get(target_date=TOMORROW)
        assert morning.plant.withdrawal_impacts.filter(recorded_issue_id=prior.pk).exists()


def test_withdrawal_reassessing_unrelated_facts_source_recomputes_with_new_altitude(
    morning: Morning,
) -> None:
    import httpx

    from pyracast.hosted_weather.plan import HistoryItem
    from pyracast.hosted_weather.store import store_series
    from pyracast.method_forecasts import runtime
    from pyracast.openmeteo.access import configured_access
    from pyracast.openmeteo.fetch import fetch_by_lead
    from pyracast.openmeteo.series import HourWindow, Model
    from tests.support.concurrency import paused_in
    from tests.support.hosted_weather import recorded_history

    morning_version(morning)
    day = (REFERENCE - 5 * DAY).replace(hour=0, minute=0, second=0, microsecond=0)
    window = HourWindow(day, day + DAY)
    item = HistoryItem(Model.ICON_GLOBAL, "fixed_48h", None, window)
    fixed = fetch_by_lead(
        configured_access(),
        Model.ICON_GLOBAL,
        POINT,
        window,
        2,
        now=lambda: REFERENCE - 2 * DAY,
        transport=httpx.MockTransport(recorded_history),
    )
    assert store_series(item, fixed, POINT, clock=lambda: REFERENCE - 2 * DAY) == "stored"
    source = HostedRun.objects.get(kind="fixed_48h", first_hour=day)
    survivor = held_run(
        (REFERENCE - 3 * DAY).replace(hour=0, minute=0),
        fetched_at=REFERENCE - DAY,
        elevation_m=source.elevation_m + 15.0,
    )
    facts = PlantMethodFacts.objects.create(
        plant=morning.plant,
        revision=morning.facts.revision + 1,
        latitude=morning.system.region.latitude,
        longitude=morning.system.region.longitude,
        history_from=morning.facts.history_from,
        altitude_m=source.elevation_m,
        source_run=source,
        origin="system",
        recorded_at=REFERENCE - HOUR,
    )
    morning.cycle(REFERENCE, deliver=False)
    job = morning.job()

    def withdraw_facts_source() -> None:
        morning.now += timedelta(seconds=1)
        withdraw(morning.system.admin, source.pk, morning.now)

    paused_in(
        morning.monkeypatch,
        runtime,
        "_store",
        lambda: deliver_method_issue(job.pk),
        withdraw_facts_source,
    )
    rows = list(morning.rows())
    assert len(rows) == 3
    reassessed = PlantMethodFacts.objects.filter(plant=morning.plant).order_by("-revision").first()
    assert reassessed is not None
    assert reassessed.pk != facts.pk
    assert reassessed.source_run_id == survivor.pk
    assert reassessed.altitude_m == survivor.elevation_m
    assert all(row.facts_id == reassessed.pk for row in rows)
    assert all(source.pk not in row.inputs["weather_ids"] for row in rows)


def test_withdrawal_rejects_stale_affected_lists_and_inactive_operators(
    site: tuple[System, Plant, HostedRun], monkeypatch: pytest.MonkeyPatch
) -> None:
    from django.core.signing import TimestampSigner

    from pyracast.errors import DomainError, ForbiddenError
    from pyracast.orchestration.weather_withdrawal import (
        preview_run_withdrawal,
        withdraw_hosted_run,
    )

    system, plant, run = site
    access = Platform(system.admin)
    facts = automatic(plant, run)
    preview = preview_run_withdrawal(access, run.pk, now=WITHDRAW)
    with monkeypatch.context() as expired:
        expired.setattr(TimestampSigner, "timestamp", lambda self: "1")
        old = preview_run_withdrawal(access, run.pk, now=WITHDRAW)
    with pytest.raises(ConflictError):
        withdraw_hosted_run(access, run.pk, reason="Fault", preview_token=old.token, now=WITHDRAW)
    held_issue(facts)
    with pytest.raises(ConflictError):
        withdraw_hosted_run(
            access, run.pk, reason="Fault", preview_token=preview.token, now=WITHDRAW
        )
    with pytest.raises(DomainError):
        withdraw_hosted_run(access, run.pk, reason=" ", preview_token=preview.token, now=WITHDRAW)
    User.objects.filter(pk=system.admin.pk).update(is_active=False)
    with pytest.raises(ForbiddenError):
        withdraw_hosted_run(
            access, run.pk, reason="Fault", preview_token=preview.token, now=WITHDRAW
        )
    assert not plant.withdrawal_impacts.exists()
    assert latest_facts(plant, WITHDRAW) == facts


def test_weather_console_filters_confirms_and_starts_only_listed_days(
    site: tuple[System, Plant, HostedRun],
) -> None:
    _, plant, run = site
    estimate = held_issue(automatic(plant, run))
    held_run(RUN, fetched_at=NOW, version=2)
    client, _ = verified_admin()
    path = f"/admin/settings/weather/runs/{run.pk}/withdraw/"
    listing = "/admin/settings/weather/"
    assert path in client.get(listing).content.decode()
    result = client.get(
        listing,
        {
            "run_id": str(run.pk),
            "status": "active",
            "model": run.model,
            "kind": run.kind,
            "latitude": "39",
            "longitude": "35",
            "first": "2026-11-23",
            "last": "2026-11-23",
        },
    )
    assert result.status_code == 200
    assert path in result.content.decode()
    response = client.get(path)
    assert response.status_code == 200
    data = {"reason": "Fault", "preview_token": response.context["preview"].token}
    assert client.post(path, data).status_code == 400
    assert client.post(path, {**data, "confirm": "on"}).status_code == 302
    assert path in client.get(listing, {"status": "withdrawn"}).content.decode()
    detail = client.get(path)
    assert detail.status_code == 200
    assert detail.context["past"][0].dates == (estimate.target_date,)
    assert (
        client.post(
            path,
            {
                "action": "replace",
                "region_id": plant.region_id,
                "expected_facts": estimate.facts_id,
                "expected_capacity": estimate.capacity_id,
            },
        ).status_code
        == 302
    )
    assert RetrospectiveRequest.objects.get().withdrawal_id == run.pk


@pytest.mark.parametrize("answer", ["gap", "unusable", "different", "absence"])
def test_withdrawal_spends_one_repair_and_only_complete_coverage_ends_history_trial(
    weather: WeatherScenario, answer: str
) -> None:
    from pyracast.hosted_weather.rechecks import apply_history_response
    from pyracast.hosted_weather.settlement import settle_acquisition_attempt
    from pyracast.hosted_weather.withdrawals import disposition
    from pyracast.method_forecasts.weather_feed_planning import delivery_items
    from pyracast.openmeteo.client import OpenMeteoError

    plant = weather.plant()
    now = weather.clock.now
    feed = weather_feed(
        plant,
        entry_complete_at=now,
        recent_entry_complete_at=now,
        forward_cursor=now,
        no_data_count=3,
        next_work_tier=None,
        next_work_at=None,
    )
    original = purchase(NAMED, now - HOUR)
    first = settle_acquisition_attempt(
        original.token, series(NAMED, now - HOUR), clock=lambda: now - HOUR
    )
    assert first.stored_run
    withdraw(weather.admin, first.stored_run.pk, now)
    feed.refresh_from_db()
    assert (feed.next_work_tier, feed.next_work_at) == (1, now)
    assert NAMED in delivery_items(feed, now)
    claim = purchase(NAMED, now, version=2)
    response = (
        OpenMeteoError("provider_run_empty", retryable=False)
        if answer == "absence"
        else series(NAMED, now, answer)
    )
    settled = settle_acquisition_attempt(claim.token, response, clock=lambda: now)
    apply_history_response(feed, settled, recheck=True)
    assert feed.no_data_count == (0 if answer == "different" else 3)
    assert not settled.item.cause
    assert NAMED not in delivery_items(feed, now + DAY)
    assert disposition(HostedRun.objects.get(pk=first.stored_run.pk), feed, now) == (
        "covered_by_other_version" if answer == "different" else "unavailable"
    )
    client, _ = verified_admin()
    page = client.get("/admin/settings/weather/", {"status": "gap"}).context["page"]
    assert list(page.object_list) == ([] if answer == "different" else [first.stored_run])


def test_console_marks_location_error_and_corrects_only_a_suspended_site(
    site: tuple[System, Plant, HostedRun],
) -> None:
    _, plant, _ = site
    region = plant.region
    path = f"/admin/plants/{region.pk}/"
    client, _ = verified_admin()
    assert "Mark location error" in client.get(path, HTTP_ACCEPT_LANGUAGE="en").content.decode()
    data = {
        "expected_revision": region.revision,
        "action": "correct_location",
        "latitude": 39.004,
        "longitude": 35,
        "reason": "Survey",
    }
    assert client.post(path, data).status_code == 302
    region.refresh_from_db()
    assert region.latitude == 39
    assert (
        client.post(
            path + "decision/",
            {
                "expected_status": region.status,
                "expected_revision": region.revision,
                "decision_reason": "Bad point",
                "action": "mark_location_error",
            },
        ).status_code
        == 302
    )
    region.refresh_from_db()
    assert region.status == "suspended"
    assert client.post(path, {**data, "latitude": 39}).status_code == 302
    region.refresh_from_db()
    assert region.status == "suspended"
    assert client.post(path, data).status_code == 302
    region.refresh_from_db()
    assert (region.status, region.latitude) == ("pending", 39.004)


def test_withdrawal_between_facts_selection_and_lock_never_records_the_old_source(
    site: tuple[System, Plant, HostedRun], monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyracast.method_forecasts import operator
    from tests.support.concurrency import paused_in

    system, plant, run = site
    created, _ = paused_in(
        monkeypatch,
        operator,
        "_record_candidate_facts",
        lambda: reconcile_method_facts(WITHDRAW),
        lambda: withdraw(system.admin, run.pk),
    )
    assert created == []
    assert not PlantMethodFacts.objects.filter(plant=plant).exists()


def test_late_answer_cannot_reopen_or_erase_a_completed_withdrawal_repair(
    weather: WeatherScenario,
) -> None:
    from pyracast.hosted_weather.coordination import expire_weather_claim
    from pyracast.hosted_weather.settlement import settle_acquisition_attempt
    from pyracast.method_forecasts.weather_feed_planning import delivery_items

    plant = weather.plant()
    now = weather.clock.now
    feed = weather_feed(
        plant, entry_complete_at=now, recent_entry_complete_at=now, forward_cursor=now
    )
    initial = purchase(NAMED, now - 3 * HOUR)
    first = settle_acquisition_attempt(
        initial.token, series(NAMED, now - 3 * HOUR), clock=lambda: now - 3 * HOUR
    )
    assert first.stored_run
    late = purchase(NAMED, now - 2 * HOUR, version=2)
    assert expire_weather_claim(late.pk, clock=lambda: now - HOUR)
    withdraw(weather.admin, first.stored_run.pk, now)
    repair = purchase(NAMED, now, version=2)
    second = settle_acquisition_attempt(
        repair.token, series(NAMED, now, "different"), clock=lambda: now
    )
    assert second.stored_run

    def settle_late() -> WeatherPurchaseAttempt:
        try:
            return settle_acquisition_attempt(
                late.token, series(NAMED, now - 2 * HOUR, "gap"), clock=lambda: now
            )
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as pool:
        result = pool.submit(settle_late).result(timeout=20)
    assert result.outcome == "withheld_conflict"
    assert not result.stored_run_id
    assert not result.item.cause
    assert result.item.last_validated_generation == repair.generation
    assert NAMED not in delivery_items(feed, now + DAY)
    assert admissible_runs(Mode.PAID, now).get() == second.stored_run


@pytest.mark.parametrize("facts_only", [False, True])
def test_withdrawal_fences_an_estimate_requested_before_the_decision(
    site: tuple[System, Plant, HostedRun], monkeypatch: pytest.MonkeyPatch, facts_only: bool
) -> None:
    from pyracast.method_forecasts.retrospective import start_retrospective
    from tests.support.retrospective import DAY as TARGET_DAY
    from tests.support.retrospective import TIMES

    system, plant, run = site
    fake_version(monkeypatch)
    if facts_only:
        run = held_run(RUN + DAY, fetched_at=NOW - 2 * HOUR, elevation_m=890)
    facts = automatic(plant, run)
    held_run(RUN, fetched_at=NOW, member=Member.GFS)
    request = start_retrospective(
        system.admin,
        plant.region_id,
        TARGET_DAY,
        TARGET_DAY,
        TIMES,
        expected_facts=facts.pk,
        expected_capacity=capacity_of(plant).pk,
        now=NOW,
    )
    withdraw(system.admin, run.pk)
    unit = request.units.get()
    deliver_retrospective_unit(unit.pk)
    unit.refresh_from_db()
    assert unit.outcome == "not_computed"
    assert unit.reason == "superseded_inputs"
    assert not MethodIssue.objects.filter(plant=plant).exists()


def test_withdrawal_follows_the_last_confirmation_and_never_revives_the_original(
    site: tuple[System, Plant, HostedRun],
) -> None:
    system, plant, run = site
    facts = automatic(plant, run)
    other = held_run(RUN, version=2, fetched_at=NOW)
    withdraw(system.admin, run.pk)
    assert latest_facts(plant, WITHDRAW) == facts
    later = WITHDRAW + HOUR
    withdraw(system.admin, other.pk, later)
    assert latest_facts(plant, WITHDRAW) == facts
    assert latest_facts(plant, later) is None
    assert facts.validities.get().source_run == other
    assert facts.source_run == run


def test_withdrawal_does_not_list_an_unused_forecast_snapshot_entry(morning: Morning) -> None:
    from pyracast.orchestration.weather_withdrawal import preview_run_withdrawal
    from tests.support.morning import GATE_ICON, ICON, hold_run

    older = hold_run(ICON, GATE_ICON, REFERENCE - HOUR)
    hold_run(ICON, GATE_ICON, REFERENCE, version=2)
    morning_version(morning)
    morning.cycle(REFERENCE)
    issue = morning.rows().get(target_date=TOMORROW)
    assert older in issue.inputs["weather_ids"]
    assert issue.inputs["target_runs"][ICON]["id"] != older
    preview = preview_run_withdrawal(Platform(morning.system.admin), older, now=REFERENCE + HOUR)
    assert issue.pk not in {row.recorded_issue_id for row in preview.impacts}
    assert preview.state == "covered_by_other_version"


def test_withdrawal_of_the_only_altitude_source_keeps_tomorrow_missing(
    site: tuple[System, Plant, HostedRun],
) -> None:
    system, plant, run = site
    facts = automatic(plant, run)
    held_issue(
        facts,
        origin=MethodIssueOrigin.LIVE,
        slot=REFERENCE - DAY,
        day=REFERENCE.date(),
        issued_at=REFERENCE - DAY,
    )
    due = REFERENCE + HOUR
    assert list(regions_missing_tomorrow(due)) == [plant.region_id]
    withdraw(system.admin, run.pk, due)
    assert latest_facts(plant, due) is None
    assert list(regions_missing_tomorrow(CATCH_UP[-1])) == [plant.region_id]


def test_withdrawal_waits_for_a_new_source_only_until_the_last_morning_check(
    site: tuple[System, Plant, HostedRun], monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.support.morning import WINDOW

    system, plant, run = site
    automatic(plant, run)
    withdraw(system.admin, run.pk)
    job = pending_slot(plant, REFERENCE)
    monkeypatch.setattr(timezone, "now", lambda: REFERENCE)
    deliver_method_issue(job.pk)
    job.refresh_from_db()
    assert (job.status, job.available_at) == ("retry", WINDOW[1])
    monkeypatch.setattr(timezone, "now", lambda: CATCH_UP[-1])
    deliver_method_issue(job.pk)
    job.refresh_from_db()
    assert (job.status, job.last_error) == ("stale", "waiting_for_weather")
    assert not WeatherPurchaseAttempt.objects.exists()
    assert not MethodIssue.objects.filter(plant=plant).exists()


def test_withdrawal_discards_a_saved_retry_snapshot(morning: Morning) -> None:
    from pyracast.method_forecasts.runtime import CheckAttempt
    from tests.support.morning import GATE_ICON, ICON, hold_run

    old = hold_run(ICON, GATE_ICON, REFERENCE - HOUR)
    hold_run(ICON, GATE_ICON, REFERENCE, version=2)
    morning_version(morning)
    morning.cycle(REFERENCE, deliver=False)
    job = morning.job()
    job.check_retry = CheckAttempt(REFERENCE, REFERENCE, REFERENCE, (old,), (), {}).record()
    job.save(update_fields=("check_retry",))
    morning.now = REFERENCE + timedelta(seconds=1)
    withdraw(morning.system.admin, old, morning.now)
    deliver_method_issue(job.pk)
    assert morning.job().check_retry is None
    assert old not in morning.rows().get(target_date=TOMORROW).inputs["weather_ids"]


def test_withdrawn_retry_at_a_rowless_point_recovers_after_the_next_check(
    morning: Morning,
) -> None:
    from pyracast.hosted_weather.models import MorningOpportunity, WeatherFeed
    from pyracast.method_forecasts.gate import gate_run
    from pyracast.method_forecasts.runtime import CheckAttempt
    from tests.support.morning import GATE_ICON, ICON, TICK, WINDOW, hold_run

    morning.hold_previous()
    old = hold_run(ICON, GATE_ICON, REFERENCE - HOUR)
    for member in Member:
        hold_run(member, gate_run(member, REFERENCE), REFERENCE, version=2 if member == ICON else 1)
    morning_version(morning)
    WeatherFeed.objects.all().delete()
    morning.cycle(REFERENCE, deliver=False)
    job = morning.job()
    job.status = "retry"
    job.last_error = "method_error"
    job.started_check_at = REFERENCE
    job.check_retry = CheckAttempt(REFERENCE, REFERENCE, REFERENCE, (old,), (), {}).record()
    job.available_at = WINDOW[1] + TICK
    job.save(
        update_fields=(
            "status",
            "last_error",
            "started_check_at",
            "check_retry",
            "available_at",
        )
    )
    morning.now = WINDOW[1] + TICK
    withdraw(morning.system.admin, old, morning.now)
    assert not MorningOpportunity.objects.exists()
    deliver_method_issue(job.pk)
    assert morning.job().check_retry is None
    assert not MorningOpportunity.objects.exists()
    assert morning.checks().get().check_at == WINDOW[1]
    assert old not in morning.rows().get(target_date=TOMORROW).inputs["weather_ids"]


@pytest.mark.parametrize("fixed", [False, True])
def test_withdrawal_distinguishes_used_historical_weather_from_target_runs(
    morning: Morning, fixed: bool
) -> None:
    from pyracast.orchestration.weather_withdrawal import preview_run_withdrawal
    from tests.support.morning import GATE_ICON

    older = None if fixed else held_run(GATE_ICON - 4 * DAY, fetched_at=REFERENCE - 2 * HOUR)
    run = held_run(
        GATE_ICON - (3 if fixed else 4) * DAY,
        fetched_at=REFERENCE - HOUR,
        fixed=fixed,
        version=1 if fixed else 2,
    )
    morning_version(morning)
    morning.cycle(REFERENCE)
    issue = morning.rows().get(target_date=TOMORROW)
    assert run.pk in issue.inputs["weather_ids"]
    at = REFERENCE + HOUR
    if older:
        earlier = preview_run_withdrawal(Platform(morning.system.admin), older.pk, now=at)
        assert issue.pk not in {row.recorded_issue_id for row in earlier.impacts}
    preview = preview_run_withdrawal(Platform(morning.system.admin), run.pk, now=at)
    assert (issue.pk, "history_weather") in [
        (row.recorded_issue_id, row.usage_kind) for row in preview.impacts
    ]
    withdraw(morning.system.admin, run.pk, at)
    export = export_inputs(morning.plant, REFERENCE)
    assert export["digests_equal"]
    calls = export["calls"]
    assert isinstance(calls, list)
    source = next(r for call in calls for r in call["weather_sources"] if r["id"] == run.pk)
    assert source["withdrawal__withdrawn_at"] == at
    assert source["availability__available_at"] == run.availability.available_at
    assert source["evidence__dni_mask"] == run.evidence.dni_mask


def test_withdrawal_does_not_offer_an_out_of_archive_repair(
    site: tuple[System, Plant, HostedRun],
) -> None:
    from pyracast.hosted_weather.plan import SINGLE_RUNS_FROM
    from pyracast.orchestration.weather_withdrawal import preview_run_withdrawal

    system, _, _ = site
    run = held_run(SINGLE_RUNS_FROM - DAY, fetched_at=NOW)
    preview = preview_run_withdrawal(Platform(system.admin), run.pk, now=WITHDRAW)
    assert preview.state == "explicit_gap_archive_boundary"


def test_withdrawal_console_refuses_changed_or_unlisted_estimates(
    site: tuple[System, Plant, HostedRun],
) -> None:
    _, plant, run = site
    facts = automatic(plant, run)
    second = held_run(RUN, fetched_at=NOW, version=2)
    client, _ = verified_admin()
    path = f"/admin/settings/weather/runs/{run.pk}/withdraw/"
    form: dict[str, str | int] = {
        "action": "replace",
        "region_id": plant.region_id,
        "expected_facts": facts.pk,
        "expected_capacity": capacity_of(plant).pk,
    }
    preview = client.get(path).context["preview"]
    decision = {"confirm": "on", "reason": "Fault", "preview_token": preview.token}
    assert client.post(path, {"action": "replace"}).status_code == 400
    assert client.post(path, form).status_code == 409
    assert client.post(path, {**form, "region_id": plant.region_id + 1}).status_code == 404
    assert client.post(path, {**form, "expected_facts": facts.pk + 1}).status_code == 409
    held_issue(facts)
    assert client.post(path, decision).status_code == 409
    decision.update(preview_token=client.get(path).context["preview"].token)
    assert client.post(path, decision).status_code == 302
    assert client.post(path, decision).status_code == 409
    assert client.post(path, form).status_code == 302
    assert client.post(path, form).status_code == 409
    assert RetrospectiveRequest.objects.count() == 1
    unknown = f"/admin/settings/weather/runs/{second.pk + 1}/withdraw/"
    assert client.get(unknown).status_code == 404
    assert client.post(unknown, decision).status_code == 404


def test_withdrawal_mail_status_respects_suspension_and_absent_schedules(
    site: tuple[System, Plant, HostedRun],
) -> None:
    from pyracast.orchestration.weather_withdrawal import preview_run_withdrawal
    from pyracast.plants.approval import decide_review
    from pyracast.plants.models import MethodIssueOrigin

    system, plant, run = site
    issue = held_issue(
        automatic(plant, run),
        day=WITHDRAW.date() + DAY,
        origin=MethodIssueOrigin.LIVE,
        slot=NOW,
    )
    access = Platform(system.admin)
    assert not ReminderSchedule.objects.filter(region=plant.region).exists()
    for suspended in (False, True):
        if suspended:
            decide_review(system.admin, plant.region_id, "suspend", reason="Incorrect site")
        preview = preview_run_withdrawal(access, run.pk, now=WITHDRAW)
        (impact,) = preview.impacts
        assert (impact.recorded_issue_id, impact.mail_status) == (issue.pk, "none")


def test_withdrawal_replacement_refuses_missing_inputs_and_an_already_replaced_issue(
    site: tuple[System, Plant, HostedRun], monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyracast.method_forecasts.retrospective import start_withdrawal_replacement
    from pyracast.method_forecasts.slots import plant_morning_to_open
    from pyracast.method_forecasts.status import status

    system, plant, run = site
    fake_version(monkeypatch)
    facts = automatic(plant, run)
    estimate = held_issue(facts)
    withdraw(system.admin, run.pk)
    assert status(plant, 1)["facts_revision"] is None

    def start(expected: int) -> RetrospectiveRequest:
        return start_withdrawal_replacement(
            system.admin,
            run.pk,
            plant.region_id,
            expected_facts=expected,
            expected_capacity=capacity_of(plant).pk,
            now=WITHDRAW,
        )

    with pytest.raises(ConflictError):
        start(facts.pk)
    held_run(RUN, version=2, fetched_at=WITHDRAW, elevation_m=820)
    held_run(RUN, fetched_at=WITHDRAW, member=Member.GFS)
    (fresh,) = reconcile_method_facts(WITHDRAW)
    assert plant_morning_to_open(plant.pk, REFERENCE) == REFERENCE
    assert replaced(start(fresh.pk), estimate).facts == fresh
    with pytest.raises(ConflictError):
        start(fresh.pk)
    assert RetrospectiveRequest.objects.count() == 1


def test_withdrawal_of_the_only_source_during_a_check_leaves_the_morning_open(
    site: tuple[System, Plant, HostedRun], monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyracast.method_forecasts import runtime
    from tests.support.concurrency import paused_in
    from tests.support.morning import WINDOW

    system, plant, run = site
    automatic(plant, run)
    job = pending_slot(plant, REFERENCE)
    monkeypatch.setattr(timezone, "now", lambda: REFERENCE)
    paused_in(
        monkeypatch,
        runtime,
        "_finish",
        lambda: deliver_method_issue(job.pk),
        lambda: withdraw(system.admin, run.pk, REFERENCE),
    )
    job.refresh_from_db()
    assert (job.status, job.available_at, job.attempts) == ("retry", WINDOW[1], 0)
    assert not MethodIssue.objects.filter(plant=plant).exists()
    assert not WeatherPurchaseAttempt.objects.exists()


@pytest.mark.parametrize("lease_lost", [True, False])
def test_withdrawal_during_a_refresh_never_repeats_a_purchase(
    morning: Morning, lease_lost: bool
) -> None:
    from pyracast.background.deadlines import LEASE
    from pyracast.method_forecasts import runtime
    from tests.support.concurrency import committed_elsewhere

    morning_version(morning)
    morning.hold_previous()
    morning.cycle(REFERENCE, deliver=False)
    job = morning.job()
    store = runtime._store
    removed: list[int] = []
    purchases: list[int] = []

    def interrupt(
        lease: runtime.Lease, rows: list[MethodIssue], attempt: runtime.CheckAttempt
    ) -> None:
        run_id = max(attempt.weather_ids)
        removed.append(run_id)
        purchases.append(len(morning.received))
        morning.now += timedelta(seconds=1)
        committed_elsewhere(lambda: withdraw(morning.system.admin, run_id, morning.now))
        try:
            store(lease, rows, attempt)
        except runtime.WeatherChangedError:
            if lease_lost:
                morning.now += LEASE
            raise

    morning.monkeypatch.setattr(runtime, "_store", interrupt)
    deliver_method_issue(job.pk)
    job.refresh_from_db()
    assert not morning.rows().exists()
    assert len(morning.received) == purchases[0] == 4
    if lease_lost:
        assert job.status == "running"
        assert len(removed) == 1
    else:
        assert (job.status, job.last_error) == ("retry", "weather_withdrawn")
        assert len(set(removed)) == 2


def test_withdrawal_rejects_a_plant_entering_the_point_after_lock_discovery(
    site: tuple[System, Plant, HostedRun], monkeypatch: pytest.MonkeyPatch
) -> None:
    from django.db.models import QuerySet

    from pyracast.method_forecasts import weather_withdrawal
    from pyracast.regions.models import Region
    from tests.support.concurrency import committed_elsewhere

    system, _, run = site
    with monkeypatch.context() as sibling:
        _, other = neutral_plant(sibling, label="New site")
    region = Region.objects.filter(pk=other.region_id)
    region.update(latitude=40)
    select = weather_withdrawal._plants
    calls = 0

    def entering(observation: HostedRun) -> QuerySet[Plant]:
        nonlocal calls
        calls += 1
        if calls == 3:
            committed_elsewhere(lambda: region.update(latitude=39))
        return select(observation)

    monkeypatch.setattr(weather_withdrawal, "_plants", entering)
    with pytest.raises(ConflictError):
        withdraw(system.admin, run.pk)
    assert region.get().latitude == 39
    assert admissible_runs(Mode.PAID, WITHDRAW).get() == run


def test_withdrawal_lists_no_mail_for_a_superseded_issue_and_omits_yesterday(
    morning: Morning,
) -> None:
    from pyracast.orchestration.weather_withdrawal import preview_run_withdrawal
    from pyracast.plants.models import MethodIssueOrigin

    morning_version(morning)
    morning.cycle(REFERENCE)
    active = morning.rows().get(target_date=TOMORROW)
    run_id = next(iter(active.inputs["target_runs"].values()))["id"]
    earlier = []
    for day in (TOMORROW, TOMORROW - 2 * DAY):
        earlier.append(
            held_issue(
                active.facts,
                day=day,
                origin=MethodIssueOrigin.LIVE,
                slot=REFERENCE - DAY,
                issued_at=REFERENCE - DAY,
                inputs={"target_runs": active.inputs["target_runs"]},
            )
        )
    now = REFERENCE + timedelta(minutes=21)
    schedule = ReminderSchedule.objects.get()
    NotificationDelivery.objects.create(
        schedule=schedule,
        scheduled_for=now,
        available_at=now,
        preparation_deadline=now + HOUR,
        region_revision=morning.plant.region.revision,
        status="pending",
    )
    preview = preview_run_withdrawal(Platform(morning.system.admin), run_id, now=now)
    states = {row.recorded_issue_id: row.mail_status for row in preview.impacts}
    assert states[active.pk] == "pending"
    assert states[earlier[0].pk] == "none"
    assert earlier[1].pk not in states


def test_withdrawal_without_a_feed_preserves_the_existing_recheck(weather: WeatherScenario) -> None:
    from pyracast.hosted_weather.models import RecheckCause, WithdrawalReplacementState
    from pyracast.hosted_weather.settlement import settle_acquisition_attempt

    now = weather.clock.now
    at = now - HOUR
    purchase_attempt = purchase(NAMED, at)
    settled = settle_acquisition_attempt(
        purchase_attempt.token, series(NAMED, at, "unusable"), clock=lambda: at
    )
    run = settled.stored_run
    assert run
    receipt = settled.item
    assert receipt.cause == RecheckCause.MATURE_UNUSABLE_STORED
    due = receipt.due_at
    assert due
    assert due > now
    withdraw(weather.admin, run.pk, now)
    assert run.withdrawal.replacement_state == WithdrawalReplacementState.NO_FEED
    receipt.refresh_from_db()
    assert receipt.cause == RecheckCause.MATURE_UNUSABLE_STORED
    assert receipt.due_at == due
    assert receipt.recorded_at == at


def test_response_armed_before_withdrawal_preserves_the_bounded_repair(
    weather: WeatherScenario,
) -> None:
    from pyracast.hosted_weather.models import RecheckCause
    from pyracast.hosted_weather.settlement import settle_acquisition_attempt

    plant = weather.plant()
    now = weather.clock.now
    weather_feed(plant, entry_complete_at=now, recent_entry_complete_at=now, forward_cursor=now)
    initial = purchase(NAMED, now - 2 * HOUR)
    first = settle_acquisition_attempt(
        initial.token, series(NAMED, now - 2 * HOUR), clock=lambda: now - 2 * HOUR
    )
    assert first.stored_run
    existing = purchase(NAMED, now - HOUR, version=2)
    withdraw(weather.admin, first.stored_run.pk, now)
    settled = settle_acquisition_attempt(
        existing.token, series(NAMED, now, "gap"), clock=lambda: now
    )
    assert settled.item.cause == RecheckCause.WITHDRAWN_REPAIR
    assert settled.item.due_at == now


def test_withdrawing_extension_runs_updates_days_wakes_spend_and_handles_repeat_and_recheck(
    weather: WeatherScenario,
) -> None:
    shorten_history(weather)
    from datetime import UTC, date

    from django.db import transaction

    from pyracast.hosted_weather.models import (
        AttemptOutcome,
        WeatherArchiveFloor,
        WeatherExtensionDay,
        WeatherExtensionDayStatus,
        WeatherFeed,
        WeatherPointSpend,
        WeatherPurchaseAttempt,
    )
    from pyracast.hosted_weather.rechecks import DeliveryOutcome
    from pyracast.method_forecasts.weather_extension_discovery import admit_extension_spans
    from pyracast.method_forecasts.weather_feeds import point_fields
    from pyracast.method_forecasts.weather_history_attempts import reconcile_pending_feed_attempt
    from pyracast.method_forecasts.weather_history_operations import record_weather_archive_floor
    from tests.support.weather_loads import MIDNIGHT_MODELS

    plant = weather.plant()
    now = weather.clock.now
    feed = weather_feed(
        plant, recent_entry_complete_at=now, entry_complete_at=now, forward_cursor=now
    )
    WeatherFeed.objects.filter(pk=feed.pk).update(entry_first_day=date(2026, 4, 5))
    feed.refresh_from_db()
    for model in MIDNIGHT_MODELS:
        WeatherArchiveFloor.objects.get_or_create(
            mode=feed.mode,
            model=model,
            kind="single_run",
            defaults={
                "status": "verified",
                "floor_utc": date(2026, 4, 2),
                "evidence_kind": "provider_specification",
                "evidence_reference": "open-meteo-single-runs-2026-04-02",
                "verified_at": datetime(2026, 4, 2, tzinfo=UTC),
            },
        )
    point = point_fields(feed)
    assert admit_extension_spans(point, [(date(2026, 4, 4), date(2026, 4, 5))], now)
    weather.reconcile()
    weather.slice(feed.pk)
    resolved_days = WeatherExtensionDay.objects.filter(
        status=WeatherExtensionDayStatus.RESOLVED, kind="single_run", resolved_run__isnull=False
    ).order_by("pk")
    assert resolved_days.count() >= 2
    first_day, second_day = resolved_days[0], resolved_days[1]
    assert first_day.resolved_run_id
    assert second_day.resolved_run_id
    first_run = HostedRun.objects.get(pk=first_day.resolved_run_id)
    WeatherPointSpend.objects.filter(**point).update(
        extension_complete_at=now, extension_next_work_at=None
    )

    withdraw(weather.admin, first_run.pk, now + HOUR)
    withdrawn_first = WeatherExtensionDay.objects.get(pk=first_day.pk)
    assert withdrawn_first.status == WeatherExtensionDayStatus.WITHDRAWN
    assert withdrawn_first.resolved_run_id is None
    spend = WeatherPointSpend.objects.get(**point)
    assert spend.extension_complete_at is None
    assert spend.extension_next_work_at == now + HOUR

    WeatherExtensionDay.objects.filter(pk=first_day.pk).update(
        status=WeatherExtensionDayStatus.UNUSABLE_STORED
    )
    weather.clock.now = now + HOUR
    weather.reconcile()
    first_day.refresh_from_db()
    assert first_day.status == WeatherExtensionDayStatus.WITHDRAWN
    weather.reconcile()
    first_day.refresh_from_db()
    assert first_day.status == WeatherExtensionDayStatus.WITHDRAWN

    weather.slice(feed.pk)
    assert WeatherPurchaseAttempt.objects.filter(outcome=AttemptOutcome.WITHDRAWN_REPEAT).exists()
    first_day.refresh_from_db()
    assert first_day.status == WeatherExtensionDayStatus.WITHDRAWN

    second_run = HostedRun.objects.get(pk=second_day.resolved_run_id)
    withdraw(weather.admin, second_run.pk, weather.clock.now + HOUR)
    recheck_attempt = WeatherPurchaseAttempt.objects.filter(stored_run=second_run).first()
    assert recheck_attempt
    WeatherFeed.objects.filter(pk=feed.pk).update(
        pending_attempt_token=recheck_attempt.token,
        pending_attempt_bucket="repair",
        pending_attempt_is_extension=True,
        pending_attempt_recheck=True,
    )
    feed.refresh_from_db()
    with transaction.atomic():
        assert reconcile_pending_feed_attempt(feed, recheck_attempt) is DeliveryOutcome.NEUTRAL

    floor, _ = WeatherArchiveFloor.objects.get_or_create(
        mode=feed.mode, model=MIDNIGHT_MODELS[0], kind="fixed_24h"
    )
    record_weather_archive_floor(
        Platform(weather.admin),
        floor.mode,
        floor.model,
        floor.kind,
        date(2025, 12, 1),
        "archive_audit",
        "Verified fixed coverage",
        expected_revision=floor.revision,
        now=weather.clock.now,
    )
    assert admit_extension_spans(point, [(date(2025, 12, 8), date(2025, 12, 9))], weather.clock.now)
    weather.reconcile()
    weather.slice(feed.pk)
    fixed_day = WeatherExtensionDay.objects.filter(
        status=WeatherExtensionDayStatus.RESOLVED, kind="fixed_24h", resolved_run__isnull=False
    ).first()
    assert fixed_day
    assert fixed_day.resolved_run_id
    withdraw(weather.admin, fixed_day.resolved_run_id, weather.clock.now + 2 * HOUR)
    withdrawn_fixed = WeatherExtensionDay.objects.get(pk=fixed_day.pk)
    assert withdrawn_fixed.status == WeatherExtensionDayStatus.PERMANENT_GAP
    assert withdrawn_fixed.resolved_run_id is None


@pytest.mark.parametrize("admitted_stopped", [False, True])
def test_withdrawing_earlier_run_keeps_unadmitted_or_stopped_extension_asleep(
    weather: WeatherScenario, admitted_stopped: bool
) -> None:
    from datetime import date

    from pyracast.hosted_weather.models import (
        RecheckCause,
        WeatherExtensionStatus,
        WeatherFeed,
        WeatherPointSpend,
        WithdrawalReplacementState,
    )
    from pyracast.hosted_weather.settlement import settle_acquisition_attempt
    from pyracast.method_forecasts.weather_extension_discovery import admit_extension_spans
    from pyracast.method_forecasts.weather_feeds import point_fields

    plant = weather.plant()
    now = weather.clock.now
    feed = weather_feed(
        plant, recent_entry_complete_at=now, entry_complete_at=now, forward_cursor=now
    )
    WeatherFeed.objects.filter(pk=feed.pk).update(
        entry_first_day=date(2026, 4, 5), next_work_at=None, next_work_tier=None
    )
    feed.refresh_from_db()
    point = point_fields(feed)
    attempt = purchase(NAMED, now - HOUR)
    settled = settle_acquisition_attempt(
        attempt.token, series(NAMED, now - HOUR), clock=lambda: now - HOUR
    )
    run = settled.stored_run
    assert run
    if admitted_stopped:
        assert admit_extension_spans(point, [(date(2026, 4, 4), date(2026, 4, 5))], now)
        WeatherPointSpend.objects.filter(**point).update(
            extension_status=WeatherExtensionStatus.STOPPED,
            extension_stop_generation=1,
            extension_stop_reason="request_refused",
            extension_stopped_at=now,
            extension_complete_at=now,
            extension_next_work_at=None,
        )

    withdraw(weather.admin, run.pk, now + HOUR)
    assert run.withdrawal.replacement_state == WithdrawalReplacementState.REPAIR_QUEUED
    feed.refresh_from_db()
    assert feed.next_work_at is None
    spend = WeatherPointSpend.objects.get(**point)
    assert spend.extension_revision == int(admitted_stopped)
    assert spend.extension_complete_at is None
    assert spend.extension_next_work_at is None
    settled.item.refresh_from_db()
    assert settled.item.cause == RecheckCause.WITHDRAWN_REPAIR
    assert settled.item.due_at == now + HOUR
