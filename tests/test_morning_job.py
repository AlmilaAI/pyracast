import json
from datetime import datetime, time, timedelta
from importlib import import_module
from io import StringIO

import httpx
import pytest
from django.core.management import call_command
from django.db.models import QuerySet
from django.test import Client

from pyracast.accounts.authorization import Member as WorkspaceMember
from pyracast.accounts.authorization import Platform
from pyracast.background.deadlines import LEASE
from pyracast.forecast_method.contract import Member
from pyracast.forecasts.models import CollectionJob
from pyracast.hosted_weather.models import HostedRunRecheck, MorningOpportunity
from pyracast.incidents.operations import save_incident
from pyracast.method_forecasts.gate import gate_run
from pyracast.method_forecasts.inputs import WeatherSite, prepare
from pyracast.method_forecasts.models import MethodSlotJob
from pyracast.method_forecasts.runtime import plant_facts
from pyracast.method_forecasts.scheduler import regions_missing_tomorrow
from pyracast.notifications.send_window import REGULAR_WAIT
from pyracast.openmeteo.access import Mode
from pyracast.orchestration.kinds import COLLECTION
from pyracast.plants.models import MethodIssue
from pyracast.regions.operations import correct_location
from pyracast.solar import daylight_window
from tests.support.late_morning import (
    FINAL,
    LATE,
    LOCAL_MIDNIGHT,
    SECOND,
    Provider,
    assert_labelled_by_their_weather,
    assert_labels_never_decrease,
    fail_access_once,
    retry_after_a_minute,
    stop,
    unavailable,
)
from tests.support.method_issues import capacity_of, pending_slot
from tests.support.morning import (
    AFTER,
    CATCH_UP,
    DAY,
    DAYS,
    GATE_ICON,
    GFS,
    HOUR,
    ICON,
    MINUTE,
    REFERENCE,
    TICK,
    TODAY,
    TOMORROW,
    WINDOW,
    Morning,
    forecast_payloads,
    hold_run,
    is_gate,
    is_previous,
    morning_version,
    weather,
)
from tests.support.morning import morning as morning
from tests.support.weather_accounts import key_refusal
from tests.support.weather_loads import verified_absence

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.usefixtures("paid_road_only"),
]


def late_icon(request: httpx.Request) -> httpx.Response:
    return verified_absence(request) if is_gate(request, ICON) else weather(request)


def move_location(morning: Morning) -> None:
    correct_location(
        Platform(morning.system.admin),
        morning.system.region.pk,
        expected_revision=morning.system.region.revision,
        latitude=39.1,
        longitude=35.0,
        reason="Correct the plant location",
    )


def assert_rows(rows: QuerySet[MethodIssue], *, label: int = 0, check: int = 0) -> None:
    assert list(rows.values_list("target_date", "slot_at", "issued_at")) == [
        (day, WINDOW[label], WINDOW[check] + TICK) for day in DAYS
    ]
    assert list(rows.values_list("reference_at", flat=True)) == [REFERENCE] * 3


def test_a_complete_morning_issues_three_days_in_one_check(morning: Morning) -> None:
    morning.hold_previous()
    morning_version(morning)
    morning.cycle(REFERENCE + TICK)
    assert list(MethodSlotJob.objects.values_list("slot_at", flat=True)) == [REFERENCE]
    assert_rows(morning.rows())
    assert set(morning.rows().values_list("status", flat=True)) == {"issued"}
    assert len(morning.received) == 4
    assert all(
        sum(is_gate(request, member) for request in morning.received) == 1 for member in Member
    )
    job = morning.job()
    assert (job.status, job.attempts) == ("succeeded", 0)
    check = morning.checks().get()
    assert (check.check_at, check.started_at, check.finished_at) == (
        REFERENCE,
        REFERENCE + TICK,
        REFERENCE + TICK,
    )
    assert len(check.issued) == 3
    assert check.late_days == []
    assert check.meter_day_complete is False
    for slot in (WINDOW[2], REFERENCE + 70 * MINUTE):
        morning.cycle(slot + TICK)
    assert MethodSlotJob.objects.count() == 1
    assert len(morning.received) == 4


def test_a_run_arriving_during_the_window_issues_at_the_next_check(morning: Morning) -> None:
    morning_version(morning)
    morning.hold_previous()
    morning.transport(
        lambda request: (
            late_icon(request) if morning.now < REFERENCE + 7 * MINUTE else weather(request)
        )
    )
    morning.cycle(REFERENCE + TICK)
    assert len(morning.received) == 4
    assert not morning.rows().exists()
    morning.cycle(WINDOW[1] + TICK)
    assert len(morning.received) == 5
    assert not morning.rows().exists()
    morning.cycle(WINDOW[2] + TICK)
    assert len(morning.received) == 6
    assert_rows(morning.rows(), check=2)


@pytest.fixture
def morning_with_complete_meter(morning: Morning) -> Morning:
    morning.now = REFERENCE - TICK
    morning.meter_day(TODAY - DAY)
    return morning


def test_a_complete_day_of_meter_readings_is_recorded_at_the_morning_check(
    morning_with_complete_meter: Morning,
) -> None:
    morning = morning_with_complete_meter
    morning_version(morning)
    morning.cycle(REFERENCE + TICK)
    assert morning.checks().get().meter_day_complete is True


@pytest.mark.parametrize(
    ("effect", "complete"), [("unknown", True), ("plant_stopped", False)], ids=["unknown", "stop"]
)
def test_the_morning_meter_check_counts_hours_under_an_outage_of_unknown_capacity(
    morning_with_complete_meter: Morning, effect: str, complete: bool
) -> None:
    morning = morning_with_complete_meter
    system = morning.system
    region = system.region
    daylight = daylight_window(TODAY - DAY, region.timezone, region.latitude, region.longitude)
    assert daylight.sunrise is not None
    assert daylight.sunset is not None
    save_incident(
        WorkspaceMember(system.member),
        system.tenant.pk,
        region.pk,
        morning.plant.pk,
        kind="grid",
        title="Grid outage",
        notes="",
        starts_at=daylight.sunrise,
        ends_at=daylight.sunset,
        effect=effect,
        stations_out=[],
        available_dc_mw=None,
    )

    morning_version(morning)
    morning.cycle(REFERENCE + TICK)

    assert morning.checks().get().meter_day_complete is complete


def test_a_partial_run_delays_only_the_day_with_its_daylight_gap(morning: Morning) -> None:
    morning_version(morning)
    morning.transport(
        lambda request: (
            weather(request, missing=9)
            if is_gate(request, GFS) and morning.now < WINDOW[1]
            else weather(request)
        )
    )
    morning.cycle(REFERENCE + TICK)
    assert list(morning.rows().values_list("target_date", "issued_at")) == [
        (day, REFERENCE + TICK) for day in (TOMORROW, AFTER)
    ]
    morning.cycle(WINDOW[1] + TICK)
    today = morning.rows().get(target_date=TODAY)
    assert today.issued_at == WINDOW[1] + TICK
    assert today.inputs["target_runs"][GFS]["id"] == hold_id(GFS, REFERENCE, 2)
    assert len(morning.received) == 5
    assert sum(is_gate(request, Member.IFS025) for request in morning.received) == 1


def hold_id(member: Member, reference: datetime, version: int) -> int:
    from pyracast.hosted_weather.models import HostedRun

    return HostedRun.objects.get(
        model=member.value, run_time=gate_run(member, reference), version=version
    ).pk


def test_a_missing_run_uses_held_weather_and_stops_at_the_last_catch_up(morning: Morning) -> None:
    morning_version(morning)
    morning.hold_previous()
    morning.transport(late_icon)
    for check in WINDOW:
        morning.cycle(check + TICK)
    assert len(morning.received) == 8
    assert_rows(morning.rows(), check=3)
    for day in (TODAY, TOMORROW):
        assert (
            morning.rows().get(target_date=day).inputs["target_runs"][ICON]["initialised_at"]
            == (GATE_ICON - DAY).isoformat()
        )
    assert (
        morning.rows().get(target_date=AFTER).inputs["target_runs"][ICON]["initialised_at"]
        == (GATE_ICON - timedelta(hours=6)).isoformat()
    )
    assert morning.checks().get(check_at=WINDOW[-1]).late_days == [day.isoformat() for day in DAYS]
    original = list(morning.rows().values_list("pk", flat=True))
    for index, check in enumerate(CATCH_UP, 9):
        morning.cycle(check + TICK)
        assert len(morning.received) == index
        assert is_gate(morning.received[-1], ICON)
    assert list(morning.rows().values_list("pk", flat=True)) == original
    assert (morning.job().status, morning.job().attempts) == ("succeeded", 0)
    assert morning.checks().count() == len(WINDOW) + len(CATCH_UP)


def test_a_service_outage_has_a_thirty_seven_request_limit(morning: Morning) -> None:
    morning_version(morning)
    morning.hold_previous()
    morning.transport(lambda _: httpx.Response(503))
    for check in WINDOW:
        morning.cycle(check + TICK)
    assert len(morning.received) == 17
    assert morning.received[-1].url.params["run"] == "2026-12-02T18:00"
    assert_rows(morning.rows(), check=3)
    assert set(morning.rows().get(target_date=TODAY).inputs["target_runs"]) == set(Member)
    assert set(morning.rows().get(target_date=TOMORROW).inputs["target_runs"]) == {ICON, GFS}
    assert morning.rows().get(target_date=AFTER).status == "too_few_members"
    assert morning.checks().get(check_at=WINDOW[-1]).late_days == []
    for check in CATCH_UP:
        morning.cycle(check + TICK)
    morning.cycle(CATCH_UP[-1] + MINUTE)
    assert len(morning.received) == 37
    assert morning.rows().count() == 3
    assert (morning.job().status, morning.job().attempts) == ("succeeded", 0)


def test_an_outage_over_the_final_check_still_stops_at_thirty_seven_requests(
    morning: Morning,
) -> None:
    morning_version(morning)
    morning.hold_previous()
    morning.transport(unavailable)
    for check in (*WINDOW, *CATCH_UP[:-1]):
        morning.cycle(check + TICK)
    assert len(morning.received) == 33
    for at in (LATE, LATE + 30 * SECOND):
        morning.cycle(at)
    assert len(morning.received) == 37
    assert morning.checks().get(check_at=FINAL).started_at == LATE
    for at in (LATE + 30 * MINUTE, LATE.replace(hour=14)):
        morning.cycle(at)
    assert len(morning.received) == 37
    assert morning.job().status == "succeeded"
    assert_labels_never_decrease(morning)


def test_a_morning_first_opened_during_an_outage_requests_each_member_once(
    morning: Morning,
) -> None:
    morning_version(morning)
    morning.hold_previous()
    morning.transport(unavailable)
    for at in (LATE, LATE + 30 * SECOND, LATE.replace(hour=14)):
        morning.cycle(at)
    assert len(morning.received) == len(Member)
    assert morning.checks().get().check_at == FINAL


def interrupted_before_the_final_check(morning: Morning) -> Provider:
    morning_version(morning)
    morning.hold_previous()
    provider = Provider(morning, late_icon)
    for check in (*WINDOW, *CATCH_UP[:-2]):
        morning.cycle(check + TICK)
    provider.answer = stop
    with pytest.raises(SystemExit):
        morning.cycle(CATCH_UP[-2] + TICK)
    provider.answer = weather
    return provider


@pytest.mark.parametrize("final_interrupted", [False, True])
def test_an_interrupted_check_before_an_outage_leaves_the_final_check_paid_once(
    morning: Morning, final_interrupted: bool
) -> None:
    provider = interrupted_before_the_final_check(morning)
    before = len(provider.requests)
    if final_interrupted:
        provider.answer = stop
        with pytest.raises(SystemExit):
            morning.cycle(LATE)
        provider.answer = weather
        morning.cycle(LATE + LEASE)
    else:
        morning.cycle(LATE)
        morning.cycle(LATE + 30 * SECOND)
    recovered = MorningOpportunity.objects.get(check_at=CATCH_UP[-2])
    assert (recovered.status, recovered.attempts) == ("sealed", 2)
    assert len(provider.requests) == before + 1
    assert is_gate(provider.requests[-1], ICON)
    for at in (LATE + 30 * MINUTE, LATE.replace(hour=14)):
        morning.cycle(at)
    assert len(provider.requests) == before + 1 <= 37
    assert morning.checks().filter(check_at=FINAL).count() == 1
    assert morning.job().status == "succeeded"


def test_a_failure_retry_before_an_outage_pays_the_final_check_once(morning: Morning) -> None:
    morning_version(morning)
    morning.hold_previous()
    provider = Provider(morning, late_icon)
    for check in (*WINDOW, *CATCH_UP[:-2]):
        morning.cycle(check + TICK)
    fail_access_once(morning)
    before = len(provider.requests)
    morning.cycle(CATCH_UP[-2] + TICK)
    assert len(provider.requests) == before
    assert (morning.job().status, morning.job().check_retry) == ("retry", None)
    provider.answer = weather
    for at in (LATE, LATE + 30 * SECOND, LATE.replace(hour=14)):
        morning.cycle(at)
    assert len(provider.requests) == before + 1
    final = morning.checks().get(check_at=FINAL)
    assert final.started_at == LATE
    assert set(morning.rows().filter(slot_at__gt=FINAL).values_list("target_date", flat=True)) == {
        TOMORROW,
        AFTER,
    }


@pytest.mark.parametrize(
    ("claimed", "late"), [(FINAL + MINUTE, False), (LATE, True)], ids=["on-time", "late"]
)
def test_a_retry_whose_backoff_passes_the_final_check_still_pays_it_once(
    morning: Morning, claimed: datetime, late: bool
) -> None:
    morning_version(morning)
    morning.hold_previous()
    provider = Provider(morning, late_icon)
    for check in (*WINDOW, *CATCH_UP[:-2]):
        morning.cycle(check + TICK)
    fail_access_once(morning)
    retry_after_a_minute(morning)
    before = len(provider.requests)
    morning.cycle(FINAL - 30 * SECOND)
    assert morning.job().available_at == FINAL + 30 * SECOND
    provider.answer = weather
    provider.answer_takes = TICK
    morning.cycle(claimed)
    assert len(provider.requests) == before + 1
    final = morning.checks().get(check_at=FINAL)
    assert final.started_at == claimed
    rows = morning.rows().filter(slot_at__gte=FINAL)
    assert rows.exists()
    if late:
        assert_labelled_by_their_weather(rows, claimed)
    else:
        assert set(rows.values_list("slot_at", flat=True)) == {FINAL}
    provider.answer_takes = timedelta(0)
    for at in (claimed + 30 * SECOND, LATE.replace(hour=14)):
        morning.cycle(at)
    assert len(provider.requests) == before + 1
    assert_labels_never_decrease(morning)


@pytest.mark.parametrize(("delay", "resume"), [(600, WINDOW[2]), (3600, CATCH_UP[1])])
def test_retry_after_skips_requests_without_moving_the_deadline(
    morning: Morning, delay: int, resume: datetime
) -> None:
    morning_version(morning)
    morning.hold_previous()
    morning.transport(
        lambda request: (
            httpx.Response(429, headers={"Retry-After": str(delay)})
            if morning.now < WINDOW[1]
            else late_icon(request)
        )
    )
    pending_slot(morning.plant, REFERENCE)
    morning.cycle(REFERENCE + TICK)
    assert morning.job().attempts == 0
    assert len(morning.received) == 1
    first = morning.checks().get(check_at=REFERENCE)
    assert {(run["outcome"], run["requested"]) for run in first.runs} == {
        ("transient", True),
        ("skipped_retry_after", False),
    }
    assert MethodSlotJob.objects.values_list("requests_blocked_until", flat=True).get(
        pk=morning.job().pk
    ) == REFERENCE + TICK + timedelta(seconds=delay)
    for check in (*WINDOW[1:], *CATCH_UP[:2]):
        morning.cycle(check + TICK)
        if check < resume:
            assert len(morning.received) == 1
            assert {run["outcome"] for run in morning.checks().get(check_at=check).runs} == {
                "skipped_retry_after"
            }
        if check == WINDOW[-1]:
            assert_rows(morning.rows(), check=3)
        if check == resume:
            assert len(morning.received) == 5


def test_retry_after_does_not_shorten_a_block_when_the_clock_steps_back(
    morning: Morning,
) -> None:
    morning_version(morning)
    morning.hold_previous()
    morning.transport(lambda _: httpx.Response(429, headers={"Retry-After": "300"}))
    morning.cycle(REFERENCE + TICK)
    deadline = WINDOW[1] + TICK
    assert morning.job().requests_blocked_until == deadline

    def answer(_: httpx.Request) -> httpx.Response:
        morning.now = WINDOW[1] - TICK
        return httpx.Response(429, headers={"Retry-After": "2"})

    morning.transport(answer)
    morning.cycle(deadline + TICK)

    assert len(morning.received) == 1
    assert morning.job().requests_blocked_until == deadline


@pytest.mark.parametrize("status", [400, 401])
def test_a_refused_weather_key_ends_the_morning_using_held_runs(
    morning: Morning, status: int
) -> None:
    morning.hold_previous()
    morning_version(morning)
    CollectionJob.objects.create(
        binding=morning.system.binding,
        status="succeeded",
        scheduled_for=REFERENCE,
        available_at=REFERENCE,
        target_date=TOMORROW,
    )
    morning.transport(lambda _: key_refusal(status))
    morning.cycle(REFERENCE + TICK)
    assert len(morning.received) == 1
    job = morning.job()
    assert job.status == "succeeded"
    assert list(morning.rows().values_list("target_date", flat=True)) == list(DAYS)
    assert all(
        row.inputs["provider_outcomes"]["access"] == "provider_authentication_failed"
        for row in morning.rows()
    )
    assert MethodSlotJob.objects.values_list("key_refused", flat=True).get(pk=job.pk) is True
    for day in (TODAY, TOMORROW):
        assert (
            morning.rows().get(target_date=day).inputs["target_runs"][ICON]["initialised_at"]
            == (GATE_ICON - DAY).isoformat()
        )
    assert not HostedRunRecheck.objects.exclude(cause="", last_validated_outcome="").exists()
    assert_rows(morning.rows())
    for check in CATCH_UP:
        morning.cycle(check + TICK)
    assert len(morning.received) == 1
    assert morning.checks().count() == 1


@pytest.mark.parametrize(("check", "seconds"), [(WINDOW[1], 30), (WINDOW[-1], 20)])
def test_restart_skips_elapsed_requests_and_preserves_the_failed_attempt(
    morning: Morning, check: datetime, seconds: int
) -> None:
    morning_version(morning)
    morning.hold_previous()
    yesterday = pending_slot(morning.plant, REFERENCE - DAY)
    yesterday.status = "retry"
    yesterday.save(update_fields=("status",))
    morning.transport(late_icon)
    for at in WINDOW:
        if at == check:
            break
        morning.cycle(at + TICK)
    yesterday.refresh_from_db()
    assert (yesterday.status, yesterday.last_error) == ("stale", "superseded")

    def interrupt(_: httpx.Request) -> httpx.Response:
        raise SystemExit

    morning.transport(interrupt)
    started = check + timedelta(seconds=seconds)
    with pytest.raises(SystemExit):
        morning.cycle(started)

    lost = MorningOpportunity.objects.get(check_at=check)
    assert (lost.status, lost.attempts, lost.paid_budget_spent) == ("running", 1, True)
    assert morning.job().status == "retry"
    assert not morning.checks().filter(check_at=check).exists()

    morning.transport(late_icon)
    reclaimed = started + LEASE
    morning.cycle(reclaimed)
    lost.refresh_from_db()
    assert (lost.status, lost.attempts) == ("sealed", 2)
    assert len(morning.received) == int(check == WINDOW[1])
    if check == WINDOW[1]:
        assert is_gate(morning.received[0], ICON)
        assert (morning.job().available_at, morning.job().attempts) == (WINDOW[-1], 0)
        morning.cycle(WINDOW[-1] + TICK)
        assert_rows(morning.rows(), check=3)
    else:
        assert list(morning.rows().values_list("issued_at", flat=True)) == [reclaimed] * 3
        assert morning.checks().get(check_at=check).late_days == [day.isoformat() for day in DAYS]
    assert (morning.job().phase, morning.job().attempts) == ("catch_up", 0)

    from pyracast.notifications.jobs import process_notification
    from pyracast.notifications.models import NotificationDelivery

    send = REFERENCE + 20 * MINUTE
    now = max(send + REGULAR_WAIT, morning.now)
    morning.cycle(now)
    delivery = NotificationDelivery.objects.get(scheduled_for=send)
    assert process_notification(delivery.pk, now)
    delivery.refresh_from_db()
    assert delivery.forecast_kind == "current"
    assert delivery.method_issue is not None
    assert delivery.method_issue.slot_at == REFERENCE


def test_a_compute_failure_spends_a_retry_attempt(morning: Morning) -> None:
    def fail() -> None:
        raise ValueError("Forecast calculation failed")

    morning_version(morning, before_return=fail)
    morning.transport(late_icon)
    for check in WINDOW:
        morning.cycle(check + TICK)
    assert (morning.job().status, morning.job().attempts) == ("retry", 1)
    assert not morning.rows().exists()


def test_old_scheduled_jobs_end_without_requests_or_issues(morning: Morning) -> None:
    morning_version(morning)
    jobs = [
        pending_slot(morning.plant, WINDOW[2]),
        pending_slot(morning.plant, REFERENCE - DAY + 70 * MINUTE),
    ]
    morning.cycle(REFERENCE + TICK)
    morning.cycle(WINDOW[2] + TICK)
    for job in jobs:
        job.refresh_from_db()
        assert (job.status, job.last_error) == ("stale", "schedule_changed")
    assert_rows(morning.rows())
    assert len(morning.received) == 4


@pytest.mark.parametrize("first", [LATE, LOCAL_MIDNIGHT - MINUTE], ids=["morning", "evening"])
def test_a_morning_missed_in_downtime_is_produced_once_by_its_final_check(
    morning: Morning, first: datetime
) -> None:
    morning_version(morning)
    morning.hold_previous()
    Provider(morning, answer_takes=TICK)
    morning.cycle(first)
    job = morning.job()
    check = morning.checks().get()
    assert (check.check_at, check.started_at, job.phase, job.status) == (
        FINAL,
        first,
        "window",
        "succeeded",
    )
    assert len(morning.received) == len(Member)
    assert all(
        sum(is_gate(request, member) for request in morning.received) == 1 for member in Member
    )
    rows = morning.rows()
    assert sorted(rows.values_list("target_date", flat=True)) == [TOMORROW, AFTER]
    assert set(rows.values_list("status", flat=True)) == {"issued"}
    assert_labelled_by_their_weather(rows, first + TICK)
    tomorrow = rows.get(target_date=TOMORROW)
    assert (tomorrow.origin, tomorrow.mode) == ("live", "paid")
    assert tomorrow.issued_at < tomorrow.cutoff_at
    assert morning.system.region.pk not in set(regions_missing_tomorrow(morning.now))
    assert_labels_never_decrease(morning)
    for later in (first + 30 * SECOND, LATE + 30 * MINUTE, LATE.replace(hour=14)):
        if later > first:
            morning.cycle(later)
    morning.cycle(LOCAL_MIDNIGHT - SECOND)
    assert len(morning.received) == len(Member)
    assert morning.checks().count() == 1
    assert morning.job().status == "succeeded"


def test_no_morning_job_opens_after_the_reference_day_ends(morning: Morning) -> None:
    morning.cycle(LOCAL_MIDNIGHT + SECOND, deliver=False)
    assert not MethodSlotJob.objects.filter(slot_at=REFERENCE).exists()


def test_a_window_missed_until_catch_up_pays_its_due_check_as_the_window_end(
    morning: Morning,
) -> None:
    morning_version(morning)
    morning.hold_previous()
    morning.transport(late_icon)
    claimed = CATCH_UP[0] + SECOND
    morning.cycle(claimed)
    check = morning.checks().get()
    assert (check.check_at, check.started_at) == (CATCH_UP[0], claimed)
    assert len(morning.received) == len(Member)
    assert not any(is_previous(request) for request in morning.received)
    assert list(morning.rows().values_list("target_date", "slot_at")) == [
        (day, CATCH_UP[0]) for day in DAYS
    ]
    job = morning.job()
    assert (job.phase, job.status, job.available_at) == ("catch_up", "retry", CATCH_UP[1])
    assert_labels_never_decrease(morning)


@pytest.mark.parametrize("after_ahead", [False, True])
def test_an_approved_location_move_ends_the_job_and_preserves_earlier_rows(
    morning: Morning, after_ahead: bool
) -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        if not after_ahead and not morning.received[:-1]:
            move_location(morning)
        return (
            weather(request, missing=9)
            if after_ahead and is_gate(request, GFS) and morning.now < WINDOW[1]
            else weather(request)
        )

    morning_version(morning)
    morning.transport(answer)
    morning.cycle(REFERENCE + TICK)
    if after_ahead:
        assert list(morning.rows().values_list("target_date", flat=True)) == [TOMORROW, AFTER]
        morning_version(morning, before_return=lambda: move_location(morning))
        morning.cycle(WINDOW[1] + TICK)
    assert (morning.job().status, morning.job().last_error) == ("stale", "region_changed")
    assert list(morning.rows().values_list("target_date", flat=True)) == (
        [TOMORROW, AFTER] if after_ahead else []
    )


def test_a_location_move_during_a_refused_request_ends_the_job_without_a_block(
    morning: Morning,
) -> None:
    def refuse(_: httpx.Request) -> httpx.Response:
        move_location(morning)
        return httpx.Response(429, headers={"Retry-After": "600"})

    morning_version(morning)
    morning.transport(refuse)
    morning.cycle(REFERENCE + TICK)

    job = morning.job()
    assert (job.status, job.last_error) == ("stale", "region_changed")
    assert job.requests_blocked_until is None
    assert len(morning.received) == 1
    assert not morning.rows().exists()
    assert not morning.checks().exists()


def test_a_calculation_failure_after_a_location_move_ends_the_job_without_failure_rows(
    morning: Morning,
) -> None:
    def move_and_fail() -> None:
        move_location(morning)
        raise ValueError("Forecast calculation failed")

    morning_version(morning, before_return=move_and_fail)
    morning.cycle(REFERENCE + TICK)

    job = morning.job()
    assert (job.status, job.last_error) == ("stale", "region_changed")
    assert job.check_retry is None
    assert len(morning.received) == len(Member)
    assert not morning.rows().exists()
    assert not morning.checks().exists()


def test_a_provider_job_is_held_only_during_the_morning_window(morning: Morning) -> None:
    morning_version(morning)
    morning.transport(late_icon)
    morning.cycle(REFERENCE + TICK)
    morning.cycle(WINDOW[1] + TICK)
    sent = morning.cycle(WINDOW[2] + TICK)
    provider_jobs = CollectionJob.objects.filter(
        binding=morning.system.binding, scheduled_for=REFERENCE
    )
    assert set(provider_jobs.values_list("endpoint", flat=True)) == {
        "forecasts",
        "estimated_actuals",
    }
    provider_ids = set(provider_jobs.values_list("pk", flat=True))
    assert provider_ids.isdisjoint(sent[COLLECTION.queue])
    morning.cycle(REFERENCE + 15 * MINUTE + TICK)
    sent = morning.cycle(REFERENCE + 16 * MINUTE)
    assert provider_ids.issubset(sent[COLLECTION.queue])
    later = REFERENCE + 70 * MINUTE
    sent = morning.cycle(later + TICK)
    forecast = provider_jobs.get(endpoint="forecasts")
    assert forecast.pk in sent[COLLECTION.queue]
    assert not CollectionJob.objects.filter(
        binding=morning.system.binding, scheduled_for=later
    ).exists()


@pytest.mark.parametrize("missing", [False, True])
def test_a_single_window_check_keeps_the_reference_and_uses_held_weather(
    morning: Morning, missing: bool
) -> None:
    from datetime import UTC

    clock = import_module("pyracast.update_clock")
    morning.monkeypatch.setattr(clock, "WINDOW_CHECKS_UTC", (time(5, 50, tzinfo=UTC),))
    morning.hold_previous()
    morning_version(morning)
    if missing:
        morning.transport(late_icon)
    morning.cycle(REFERENCE + TICK)
    assert morning.received == []
    morning.cycle(WINDOW[2] + TICK)
    assert len(morning.received) == (5 if missing else 4)
    assert_rows(morning.rows(), check=2)
    if missing:
        assert (
            morning.rows().get(target_date=TOMORROW).inputs["target_runs"][ICON]["initialised_at"]
            == (GATE_ICON - DAY).isoformat()
        )
    else:
        from pyracast.method_forecasts.issue import compute_rows

        site = WeatherSite(
            plant_facts(morning.system.region, morning.facts),
            morning.facts,
            capacity_of(morning.facts.plant),
            WINDOW[2],
            Mode.PAID,
            "net_export",
        )
        configuration = morning.plant.current_configuration
        assert configuration is not None
        expected = [
            row
            for days in ((TODAY,), (TOMORROW, AFTER))
            for row in compute_rows(
                site, configuration, prepare(site, morning.now, {}, target_days=days), lambda: 0
            )
        ]
        assert [forecast_payloads(row) for row in morning.rows()] == [
            forecast_payloads(row) for row in expected
        ]


def test_each_day_reads_the_newest_run_version_that_covers_it(morning: Morning) -> None:
    site = WeatherSite(
        plant_facts(morning.system.region, morning.facts),
        morning.facts,
        capacity_of(morning.facts.plant),
        REFERENCE,
        Mode.PAID,
        "net_export",
    )
    first = hold_run(ICON, GATE_ICON, REFERENCE, missing=9)
    second = hold_run(ICON, GATE_ICON, WINDOW[1], version=2, missing=33)
    prepared = prepare(site, WINDOW[1], {}, target_days=(TODAY, TOMORROW))
    assert prepared.target_runs[TOMORROW.isoformat()][ICON]["id"] == first
    assert prepared.target_runs[TODAY.isoformat()][ICON]["id"] == second
    assert prepared.manifest["weather_ids"] == [first, second]


def test_operator_replays_catch_up_inputs_and_groups_issues_under_the_morning(
    morning: Morning,
) -> None:
    morning_version(morning)
    morning.hold_previous()
    slot = CATCH_UP[1]
    aifs = Member.AIFS025
    hold_run(aifs, gate_run(aifs, slot), slot - TICK)
    morning.transport(
        lambda request: late_icon(request) if morning.now < slot else weather(request)
    )
    for check in (*WINDOW, *CATCH_UP[:2]):
        morning.cycle(check + TICK)
    assert set(morning.rows().filter(slot_at=slot).values_list("reference_at", flat=True)) == {
        REFERENCE
    }
    output = StringIO()
    options = {"username": morning.system.admin.username, "plant_id": morning.plant.pk}
    call_command("forecast_method_status", export_inputs=slot, stdout=output, **options)
    replay = json.loads(output.getvalue())
    assert {call["inputs"]["slot_at"] for call in replay["calls"]} == {REFERENCE.isoformat()}
    assert replay["digests_equal"] is True
    assert {
        run["initialised_at"]
        for call in replay["calls"]
        for run in call["inputs"]["runs"]
        if run["member"] == Member.AIFS025
    } == {gate_run(Member.AIFS025, REFERENCE).isoformat()}
    output = StringIO()
    call_command("forecast_method_status", stdout=output, **options)
    slots = json.loads(output.getvalue())["slots"]
    assert len(slots) == 1
    assert slots[0]["slot_at"] == REFERENCE.isoformat()
    assert {row["slot_at"] for row in slots[0]["issues"]} == {
        REFERENCE.isoformat(),
        slot.isoformat(),
    }
    assert len(slots[0]["checks"]) == len(WINDOW) + 2


def test_an_old_morning_cannot_resume_after_local_midnight(morning: Morning) -> None:
    morning_version(morning)
    job = pending_slot(morning.plant, REFERENCE)
    morning.cycle(REFERENCE.replace(hour=21, minute=0) + TICK)
    job.refresh_from_db()
    assert (job.status, job.last_error) == ("stale", "superseded")
    assert not morning.received
    assert not morning.rows().exists()


def test_recovering_from_a_service_fault_does_not_report_late_weather(morning: Morning) -> None:
    morning_version(morning)
    morning.hold_previous()
    morning.transport(lambda _: httpx.Response(503))
    for at in WINDOW[:-1]:
        morning.cycle(at + TICK)

    def stop(_: httpx.Request) -> httpx.Response:
        raise SystemExit

    morning.transport(stop)
    with pytest.raises(SystemExit):
        morning.cycle(WINDOW[-1] + TICK)
    morning.transport()
    morning.cycle(WINDOW[-1] + TICK + LEASE)
    assert not morning.received
    record = morning.checks().get(check_at=WINDOW[-1])
    assert record.late_days == []
    assert {run["outcome"] for run in record.runs} == {"transient"}


def test_approval_after_the_reference_opens_the_first_job_the_next_morning(
    morning: Morning,
) -> None:
    morning_version(morning)
    morning.system.region.approved_at = REFERENCE + MINUTE
    morning.system.region.save(update_fields=("approved_at",))
    old = pending_slot(morning.plant, REFERENCE)
    morning.cycle(REFERENCE + TICK)
    old.refresh_from_db()
    assert (old.status, old.last_error) == ("stale", "region_changed")
    assert len(morning.received) == 4
    assert MorningOpportunity.objects.get().all_gates_settled
    assert not morning.rows().exists()

    morning.transport()
    morning.cycle(REFERENCE + DAY + TICK)
    later = MethodSlotJob.objects.get(plant=morning.plant, slot_at=REFERENCE + DAY)
    assert later.status == "succeeded"
    assert len(morning.received) == 4


@pytest.mark.parametrize("last", [False, True])
def test_an_interrupted_catch_up_skips_elapsed_requests(morning: Morning, last: bool) -> None:
    morning_version(morning)
    morning.hold_previous()
    morning.transport(late_icon)
    for check in WINDOW:
        morning.cycle(check + TICK)
    before = list(morning.rows().values_list("pk", flat=True))
    at = CATCH_UP[-1] if last else CATCH_UP[-2]
    for check in CATCH_UP:
        if check == at:
            break
        morning.cycle(check + TICK)

    def stop(_: httpx.Request) -> httpx.Response:
        raise SystemExit

    morning.transport(stop)
    with pytest.raises(SystemExit):
        morning.cycle(at + TICK)
    morning.transport()
    morning.cycle(at + TICK + LEASE)
    assert not morning.received
    assert list(morning.rows().values_list("pk", flat=True)) == before
    job = morning.job()
    assert job.attempts == 0
    recovered = MorningOpportunity.objects.get(check_at=at)
    assert (recovered.status, recovered.attempts, recovered.paid_budget_spent) == (
        "sealed",
        2,
        True,
    )
    assert morning.checks().get(check_at=at).started_at == at + TICK
    if last:
        assert job.status == "succeeded"
    else:
        assert (job.status, job.available_at) == ("retry", CATCH_UP[-1])


def test_a_delayed_first_claim_uses_the_due_check_before_the_next_one(morning: Morning) -> None:
    morning_version(morning)
    started = REFERENCE + MINUTE
    morning.cycle(started)
    assert len(morning.received) == 4
    assert (morning.job().status, morning.job().attempts) == ("succeeded", 0)
    check = morning.checks().get()
    assert (check.check_at, check.started_at) == (REFERENCE, started)
    assert list(morning.rows().values_list("issued_at", flat=True)) == [started] * 3


def test_a_reclaimed_check_pins_the_outages_its_interrupted_phase_read(morning: Morning) -> None:
    morning.now = REFERENCE - TICK
    yesterday = morning.meter_day(TODAY - DAY)
    read = morning.outage(yesterday + 10 * HOUR, yesterday + 11 * HOUR).revisions.get()
    computed = 0

    def stop_before_today() -> None:
        nonlocal computed
        computed += 1
        if computed == 2:
            raise SystemExit

    morning.hold_previous()
    morning_version(morning, before_return=stop_before_today)
    started = REFERENCE + TICK
    with pytest.raises(SystemExit):
        morning.cycle(started)
    assert list(morning.rows().values_list("target_date", flat=True)) == [TOMORROW, AFTER]

    morning.now = started + MINUTE
    client = Client()
    client.force_login(morning.system.member)
    later = client.post(
        f"/api/tenants/{morning.system.tenant.pk}/regions/{morning.system.region.pk}"
        f"/plants/{morning.plant.pk}/outages/",
        {
            "kind": "grid",
            "title": "Grid stopped again",
            "starts_at": (yesterday + 12 * HOUR).isoformat(),
            "ends_at": (yesterday + 13 * HOUR).isoformat(),
            "effect": "plant_stopped",
        },
        content_type="application/json",
    )
    assert later.status_code == 201, later.content
    morning_version(morning)
    morning.cycle(started + LEASE)

    rows = morning.rows()
    assert sorted(rows.values_list("target_date", flat=True)) == list(DAYS)
    assert [row.inputs["incident_revision_ids"] for row in rows] == [[read.pk]] * 3
