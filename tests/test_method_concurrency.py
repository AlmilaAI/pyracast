from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from threading import Barrier, Event
from uuid import uuid4

import pytest
from django.conf import LazySettings
from django.db import IntegrityError, connection, connections, transaction
from django.utils import timezone

from pyracast.accounts.authorization import Member
from pyracast.forecast_method.contract import Member as WeatherMember
from pyracast.method_forecasts.calculation import Calculation
from pyracast.method_forecasts.inputs import Prepared
from tests.support.concurrency import behind_open_transaction
from tests.support.late_morning import LATE
from tests.support.method_issues import (
    LIVE_SLOT as SLOT,
)
from tests.support.method_issues import (
    enroll,
    fake_version,
    for_days,
    neutral_plant,
    pending_slot,
    recorded_access,
    weather_transport,
)
from tests.support.morning import (
    AFTER,
    DAY,
    HOUR,
    MINUTE,
    REFERENCE,
    TICK,
    TODAY,
    TOMORROW,
    Morning,
    morning_version,
)
from tests.support.morning import morning as morning

pytestmark = pytest.mark.django_db(transaction=True)


def test_redelivery_while_the_slot_is_running_keeps_one_set_of_issues(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    from pyracast.method_forecasts.runtime import deliver_method_issue
    from pyracast.plants.models import MethodIssue

    system, plant = neutral_plant(monkeypatch)
    enroll(system, plant, monkeypatch)
    recorded_access(monkeypatch, settings)
    weather_transport(monkeypatch)
    computing, finish = Event(), Event()

    def hold_computation() -> None:
        computing.set()
        assert finish.wait(timeout=5)

    inputs = fake_version(monkeypatch, before_return=hold_computation)
    monkeypatch.setattr(timezone, "now", lambda: SLOT)
    job = pending_slot(plant)

    def deliver() -> None:
        try:
            deliver_method_issue(job.pk)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as worker:
        first = worker.submit(deliver)
        try:
            assert computing.wait(timeout=5)
            deliver_method_issue(job.pk)
            assert not MethodIssue.objects.filter(plant=plant).exists()
        finally:
            finish.set()
        first.result(timeout=5)
    job.refresh_from_db()
    assert (len(inputs), job.attempts, job.status) == (2, 0, "succeeded")
    assert MethodIssue.objects.filter(plant=plant).count() == 3


def test_a_delivery_that_lost_its_lease_cannot_write_issues(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    from pyracast.method_forecasts.models import MethodSlotJob
    from pyracast.method_forecasts.runtime import deliver_method_issue
    from pyracast.plants.models import MethodIssue

    system, plant = neutral_plant(monkeypatch)
    enroll(system, plant, monkeypatch)
    recorded_access(monkeypatch, settings)
    weather_transport(monkeypatch)
    monkeypatch.setattr(timezone, "now", lambda: SLOT)
    job = pending_slot(plant)
    replacement = uuid4()

    def take_lease() -> None:
        assert MethodSlotJob.objects.filter(pk=job.pk).update(lease_token=replacement) == 1

    fake_version(monkeypatch, before_return=take_lease)
    deliver_method_issue(job.pk)
    job.refresh_from_db()
    assert (job.status, job.lease_token) == ("running", replacement)
    assert not MethodIssue.objects.filter(plant=plant).exists()


def test_postgresql_refuses_updates_to_facts_issues_and_checks(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    from pyracast.method_forecasts.models import MethodCheck
    from pyracast.method_forecasts.runtime import deliver_method_issue
    from pyracast.plants.models import MethodIssue, PlantMethodFacts

    system, plant = neutral_plant(monkeypatch)
    facts = enroll(system, plant, monkeypatch)
    recorded_access(monkeypatch, settings)
    weather_transport(monkeypatch)
    fake_version(monkeypatch)
    monkeypatch.setattr(timezone, "now", lambda: SLOT)
    deliver_method_issue(pending_slot(plant).pk)
    issue = MethodIssue.objects.filter(plant=plant).order_by("target_date").first()
    assert issue is not None

    with pytest.raises(IntegrityError, match="immutable"), transaction.atomic():
        PlantMethodFacts.objects.filter(pk=facts.pk).update(altitude_m=200)
    with pytest.raises(IntegrityError, match="immutable"), transaction.atomic():
        MethodIssue.objects.filter(pk=issue.pk).update(diagnostics={})
    with pytest.raises(IntegrityError, match="immutable"), transaction.atomic():
        MethodCheck.objects.filter(job__plant=plant).update(runs=[])
    with connection.cursor() as cursor:
        with pytest.raises(IntegrityError, match="immutable"), transaction.atomic():
            cursor.execute(
                "UPDATE plants_plantmethodfacts SET altitude_m = 200 WHERE id = %s", [facts.pk]
            )
        with pytest.raises(IntegrityError, match="immutable"), transaction.atomic():
            cursor.execute(
                "UPDATE plants_methodissue SET diagnostics = '{}' WHERE id = %s", [issue.pk]
            )


@pytest.mark.parametrize("cause", ["missing", "future", "unenrolled", "unqualified", "trashed"])
def test_a_delivery_without_eligible_work_claims_no_attempt(
    monkeypatch: pytest.MonkeyPatch, cause: str
) -> None:
    from pyracast.method_forecasts.runtime import deliver_method_issue
    from pyracast.plants.models import MethodIssue
    from pyracast.trash import trash_region

    system, plant = neutral_plant(monkeypatch)
    recorded = fake_version(monkeypatch)
    if cause != "unenrolled":
        enroll(system, plant, monkeypatch)
    monkeypatch.setattr(timezone, "now", lambda: SLOT)
    job = pending_slot(plant, SLOT + timedelta(minutes=1) if cause == "future" else SLOT)
    if cause == "unqualified":
        system.region.timezone = "Europe/Berlin"
        system.region.save(update_fields=("timezone",))
    if cause == "trashed":
        trash_region(Member(system.member), system.tenant.pk, system.region.pk)
    deliver_method_issue(job.pk + 1 if cause == "missing" else job.pk)
    job.refresh_from_db()
    expected = (
        ("stale", "region_changed", SLOT, 0)
        if cause == "unqualified"
        else (
            "pending",
            "",
            None,
            0,
        )
    )
    assert (job.status, job.last_error, job.finished_at, job.attempts) == expected
    assert not recorded
    assert not MethodIssue.objects.exists()


def test_an_interrupted_final_window_attempt_hands_over_to_catch_up_without_a_sixth_attempt(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    from pyracast.method_forecasts.runtime import deliver_method_issue
    from pyracast.plants.models import MethodIssue

    system, plant = neutral_plant(monkeypatch)
    enroll(system, plant, monkeypatch)
    recorded_access(monkeypatch, settings)
    recorded = fake_version(monkeypatch)
    monkeypatch.setattr(timezone, "now", lambda: SLOT)
    job = pending_slot(plant)
    job.status = "running"
    job.attempts = 5
    job.lease_token = uuid4()
    job.lease_expires_at = SLOT
    job.save()
    deliver_method_issue(job.pk)
    settled = type(job).objects.get(pk=job.pk)

    assert (
        settled.status,
        settled.phase,
        settled.attempts,
        settled.lease_token,
        settled.check_retry,
        settled.available_at,
    ) == ("retry", "catch_up", 0, None, None, SLOT.replace(hour=6, minute=25))
    assert not recorded
    assert (
        list(MethodIssue.objects.values_list("status", "slot_at"))
        == [("attempts_exhausted", SLOT)] * 3
    )


def test_concurrent_and_repeated_claims_of_a_late_final_check_pay_once(
    morning: Morning,
) -> None:
    from pyracast.method_forecasts.models import MethodCheck
    from pyracast.method_forecasts.runtime import deliver_method_issue

    morning_version(morning)
    morning.hold_previous()
    morning.cycle(LATE, deliver=False)
    job = morning.job()
    ready = Barrier(2)

    def claim() -> None:
        try:
            ready.wait(timeout=10)
            deliver_method_issue(job.pk)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as workers:
        for result in [workers.submit(claim) for _ in range(2)]:
            result.result(timeout=60)
    deliver_method_issue(job.pk)
    morning.cycle(LATE + timedelta(seconds=30))

    assert len(morning.received) == len(WeatherMember)
    assert MethodCheck.objects.filter(job=job).count() == 1
    rows = morning.rows()
    assert rows.count() == 2
    assert rows.values("target_date", "slot_at", "version").distinct().count() == 2
    assert morning.job().status == "succeeded"


def test_an_outage_saved_under_the_plant_lock_as_the_claim_starts_is_read_by_both_phases(
    morning: Morning,
) -> None:
    from pyracast.forecast_method.contract import MethodInput, MethodOutput
    from pyracast.method_forecasts import issue
    from pyracast.method_forecasts.runtime import deliver_method_issue

    morning.now = REFERENCE - TICK
    yesterday = morning.meter_day(TODAY - DAY)
    morning.hold_previous()
    morning_version(morning)
    fake = issue.forecast
    received: list[MethodInput] = []

    def forecast(
        calculation: Calculation, prepared: Prepared, asked: tuple[date, ...]
    ) -> MethodOutput:
        inputs = for_days(prepared, asked)
        received.append(inputs)
        return fake(calculation, prepared, asked)

    morning.monkeypatch.setattr(issue, "forecast", forecast)
    morning.cycle(REFERENCE + TICK, deliver=False)
    job = morning.job().pk
    morning.now = REFERENCE - MINUTE

    def stop() -> int:
        return morning.outage(yesterday + 10 * HOUR, yesterday + 11 * HOUR).revisions.get().pk

    def claim() -> None:
        morning.now = REFERENCE + TICK
        deliver_method_issue(job)

    read, _ = behind_open_transaction(stop, claim)

    assert [inputs.target_days for inputs in received] == [(TOMORROW, AFTER), (TODAY,)]
    for inputs in received:
        hours = {hour.start for hour in inputs.meter}
        assert yesterday + 9 * HOUR in hours
        assert yesterday + 10 * HOUR not in hours
    rows = morning.rows()
    assert rows.count() == 3
    assert [row.inputs["incident_revision_ids"] for row in rows] == [[read]] * 3
