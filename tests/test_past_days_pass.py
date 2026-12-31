"""One job of the worker over many past days of a request."""

from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from threading import Event
from typing import Any

import pytest
from django.conf import LazySettings
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client
from django.utils import timezone

from pyracast.accounts.models import Tenant
from pyracast.forecast_method.contract import Member
from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts import past_days_pass
from pyracast.method_forecasts.background_candidates import other_work_comes_first
from pyracast.method_forecasts.models import MethodSlotJob, RetrospectiveRequest, RetrospectiveUnit
from pyracast.method_forecasts.past_days_pass import (
    LAST_START,
    LOOK_FOR_OTHER_WORK,
    deliver_past_days,
)
from pyracast.method_forecasts.retrospective import start_retrospective
from pyracast.method_forecasts.retrospective_runtime import (
    UnitLease,
    UnitScope,
    claim_unit,
    deliver_retrospective_unit,
    finish_unit,
    unit_scope,
)
from pyracast.plants.capacity import Row
from pyracast.plants.models import MethodIssue, Plant, PlantMethodFacts, ProductionObservation
from tests.support.concurrency import (
    committed_elsewhere,
    locks_until_waited_for,
    row_locked_elsewhere,
)
from tests.support.domain import System
from tests.support.method_issues import (
    accept_any_record,
    capacity_of,
    enrol_capacity,
    enroll,
    fake_version,
    neutral_plant,
    pending_slot,
    recorded_access,
)
from tests.support.retrospective import (
    DAY,
    ENROLLED,
    NOW,
    SLOT,
    TIMES,
    held_run,
    retrospective_plant,
)

pytestmark = pytest.mark.django_db(transaction=True)

ONE_DAY = timedelta(days=1)


@dataclass(frozen=True)
class Asked:
    system: System
    plant: Plant
    facts: PlantMethodFacts

    def days(self, count: int) -> RetrospectiveRequest:
        return start_retrospective(
            self.system.admin,
            self.system.region.pk,
            DAY - (count - 1) * ONE_DAY,
            DAY,
            TIMES,
            expected_facts=self.facts.pk,
            expected_capacity=capacity_of(self.plant).pk,
            now=NOW,
        )


@pytest.fixture
def asked(monkeypatch: pytest.MonkeyPatch, settings: LazySettings) -> Asked:
    system, plant, facts = retrospective_plant(monkeypatch)
    recorded_access(monkeypatch, settings)
    return Asked(system, plant, facts)


def newest(request: RetrospectiveRequest) -> int:
    return request.units.get(target_date=DAY).pk


def states(request: RetrospectiveRequest) -> list[tuple[str, str]]:
    """Newest day first."""
    return list(request.units.order_by("-target_date").values_list("status", "outcome"))


def stored_days() -> list[date]:
    rows = MethodIssue.objects.order_by("-target_date").values_list("target_date", flat=True)
    return committed_elsewhere(lambda: list(rows))


def in_turn(*actions: Callable[[], None]) -> Callable[[], None]:
    left = iter(actions)
    return lambda: next(left, lambda: None)()


def nothing() -> None:
    pass


def test_one_job_stores_every_day_by_itself_newest_first(
    monkeypatch: pytest.MonkeyPatch, asked: Asked
) -> None:
    request = asked.days(3)
    before_each: list[list[date]] = []
    fake_version(monkeypatch, before_return=lambda: before_each.append(stored_days()))

    deliver_past_days(newest(request))

    request.refresh_from_db()
    assert before_each == [[], [DAY], [DAY, DAY - ONE_DAY]]
    assert states(request) == [("done", "computed")] * 3
    assert set(request.units.values_list("attempts", "dispatched_at")) == {(1, None)}
    assert request.status == "finished"


class Killed(BaseException):
    pass


def test_a_worker_that_dies_loses_the_day_in_hand_alone(
    monkeypatch: pytest.MonkeyPatch, asked: Asked
) -> None:
    request = asked.days(3)

    def die() -> None:
        raise Killed

    fake_version(monkeypatch, before_return=in_turn(nothing, die))
    with pytest.raises(Killed):
        deliver_past_days(newest(request))

    assert stored_days() == [DAY]
    assert states(request) == [("done", "computed"), ("running", ""), ("pending", "")]
    lost = request.units.get(status="running")
    assert lost.lease_expires_at is not None
    assert request.units.get(status="pending").dispatched_at is None

    at = lost.lease_expires_at
    monkeypatch.setattr(timezone, "now", lambda: at)
    deliver_past_days(lost.pk)
    assert states(request) == [("done", "computed")] * 3


def test_a_day_that_fails_is_tried_later_and_the_others_go_on(
    monkeypatch: pytest.MonkeyPatch, asked: Asked
) -> None:
    request = asked.days(3)

    def fail() -> None:
        raise ArithmeticError("no figures")

    fake_version(monkeypatch, before_return=in_turn(nothing, fail))
    deliver_past_days(newest(request))

    assert states(request) == [("done", "computed"), ("retry", ""), ("done", "computed")]


def test_a_live_forecast_takes_the_place_between_two_days_and_the_pass_goes_on_after_it(
    monkeypatch: pytest.MonkeyPatch, asked: Asked
) -> None:
    request = asked.days(3)
    jobs: list[MethodSlotJob] = []
    fake_version(
        monkeypatch, before_return=in_turn(lambda: jobs.append(pending_slot(asked.plant, NOW)))
    )

    deliver_past_days(newest(request))

    assert states(request) == [("done", "computed"), ("pending", ""), ("pending", "")]
    waiting = request.units.filter(status="pending").order_by("-target_date")
    assert set(waiting.values_list("attempts", "dispatched_at")) == {(0, None)}

    (live,) = jobs
    live.delete()
    deliver_past_days(waiting[0].pk)
    assert states(request) == [("done", "computed")] * 3


def test_a_pass_ends_in_time_and_leaves_the_rest_to_the_dispatcher(
    monkeypatch: pytest.MonkeyPatch, asked: Asked
) -> None:
    request = asked.days(3)
    clock = [0.0]

    def takes_long() -> None:
        clock[0] += LAST_START.total_seconds() * 0.6

    fake_version(monkeypatch, before_return=takes_long)
    deliver_past_days(newest(request), monotonic=lambda: clock[0])

    assert states(request) == [("done", "computed")] * 2 + [("pending", "")]
    assert request.units.get(status="pending").dispatched_at is None


def test_a_worker_told_to_stop_ends_after_the_day_in_hand(
    monkeypatch: pytest.MonkeyPatch, asked: Asked
) -> None:
    request = asked.days(3)
    draining = Event()
    monkeypatch.setattr(past_days_pass, "DRAINING", draining)
    fake_version(monkeypatch, before_return=draining.set)

    deliver_past_days(newest(request))

    assert states(request) == [("done", "computed"), ("pending", ""), ("pending", "")]
    assert not request.units.filter(dispatched_at__isnull=False).exists()


@pytest.mark.parametrize("reason", ["told to stop", "out of time"])
def test_a_reserved_day_is_given_back_where_the_pass_must_end_while_a_day_is_stored(
    monkeypatch: pytest.MonkeyPatch, asked: Asked, reason: str
) -> None:
    request = asked.days(3)
    clock, draining = [0.0], Event()
    reserved: list[int] = []
    monkeypatch.setattr(past_days_pass, "DRAINING", draining)
    fake_version(monkeypatch)

    def slowly(*args: Any, **options: Any) -> None:
        finish_unit(*args, **options)
        reserved.append(request.units.filter(dispatched_at__isnull=False).count())
        if reason == "told to stop":
            draining.set()
        else:
            clock[0] += LAST_START.total_seconds()

    monkeypatch.setattr(past_days_pass, "finish_unit", slowly)
    deliver_past_days(newest(request), monotonic=lambda: clock[0])

    assert reserved == [1]
    assert states(request) == [("done", "computed"), ("pending", ""), ("pending", "")]
    left = request.units.filter(status="pending")
    assert set(left.values_list("attempts", "dispatched_at")) == {(0, None)}


def test_a_reserved_day_that_is_locked_when_the_pass_ends_does_not_keep_its_place(
    monkeypatch: pytest.MonkeyPatch, asked: Asked
) -> None:
    request = asked.days(2)
    second = request.units.get(target_date=DAY - ONE_DAY)
    draining = Event()
    monkeypatch.setattr(past_days_pass, "DRAINING", draining)
    fake_version(monkeypatch)

    with locks_until_waited_for(RetrospectiveUnit) as lock:

        def stored(*args: Any, **options: Any) -> None:
            finish_unit(*args, **options)
            draining.set()
            lock(second.pk)

        monkeypatch.setattr(past_days_pass, "finish_unit", stored)
        deliver_past_days(newest(request))

    assert states(request) == [("done", "computed"), ("pending", "")]
    assert not request.units.filter(dispatched_at__isnull=False).exists()


def test_a_day_that_the_dispatcher_sent_again_after_a_refused_claim_stays_reserved(
    monkeypatch: pytest.MonkeyPatch, asked: Asked
) -> None:
    request = asked.days(2)
    second = request.units.filter(target_date=DAY - ONE_DAY)
    sent_at = NOW + timedelta(seconds=1)
    live: list[MethodSlotJob] = []
    fake_version(
        monkeypatch, before_return=in_turn(lambda: live.append(pending_slot(asked.plant, NOW)))
    )

    def refused_and_sent(scope: UnitScope) -> UnitLease | None:
        lease = claim_unit(scope)
        if lease is None:
            assert second.filter(dispatched_at=None).update(dispatched_at=sent_at) == 1
        return lease

    monkeypatch.setattr(past_days_pass, "claim_unit", refused_and_sent)
    deliver_past_days(newest(request))

    assert states(request) == [("done", "computed"), ("pending", "")]
    assert second.get().dispatched_at == sent_at


def test_a_next_day_held_by_somebody_else_does_not_keep_the_day_in_hand_waiting(
    monkeypatch: pytest.MonkeyPatch, asked: Asked
) -> None:
    request = asked.days(2)
    second = request.units.get(target_date=DAY - ONE_DAY)
    fake_version(monkeypatch)

    with row_locked_elsewhere(RetrospectiveUnit, second.pk):
        deliver_past_days(newest(request))

    assert states(request) == [("done", "computed"), ("pending", "")]


def upload(system: System, plant: Plant) -> None:
    client = Client()
    client.force_login(system.member)
    url = (
        f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/"
        f"plants/{plant.pk}/production/imports/"
    )
    data = b"Start,End,MW\n2026-11-01 12:00,2026-11-01 13:00,10\n"
    answer = client.post(url, {"file": SimpleUploadedFile("history.csv", data)})
    assert answer.status_code == 201


@pytest.mark.parametrize("has_file", [True, False])
def test_a_customers_file_takes_the_place_of_a_running_pass(
    monkeypatch: pytest.MonkeyPatch, asked: Asked, *, has_file: bool
) -> None:
    request = asked.days(3)
    clock = [0.0]

    def passes() -> None:
        clock[0] += LOOK_FOR_OTHER_WORK.total_seconds()
        if has_file and clock[0] == LOOK_FOR_OTHER_WORK.total_seconds():
            upload(asked.system, asked.plant)

    fake_version(monkeypatch, before_return=passes)
    deliver_past_days(newest(request), monotonic=lambda: clock[0])

    left = request.units.filter(status="pending")
    assert left.count() == (2 if has_file else 0)
    assert not left.filter(dispatched_at__isnull=False).exists()


@pytest.mark.parametrize(
    ("is_internal", "other_is_internal", "gives_way"),
    [(True, False, True), (False, True, False), (False, False, False)],
)
def test_the_days_of_a_customer_come_before_our_own(
    monkeypatch: pytest.MonkeyPatch,
    asked: Asked,
    *,
    is_internal: bool,
    other_is_internal: bool,
    gives_way: bool,
) -> None:
    unit = asked.days(2).units.order_by("pk")[0]
    system, plant = neutral_plant(monkeypatch, label="Second", eic="40X000000000002P")
    facts = enroll(system, plant, monkeypatch, at=ENROLLED, with_feed=False)
    Asked(system, plant, facts).days(2)
    for tenant, internal in (
        (asked.system.tenant, is_internal),
        (system.tenant, other_is_internal),
    ):
        Tenant.objects.filter(pk=tenant.pk).update(is_internal=internal)

    assert other_work_comes_first(unit.pk, NOW) is gives_way


def test_a_day_filled_meanwhile_does_not_end_the_pass(
    monkeypatch: pytest.MonkeyPatch, asked: Asked
) -> None:
    request = asked.days(3)
    second = request.units.get(target_date=DAY - ONE_DAY)
    fake_version(
        monkeypatch,
        before_return=in_turn(lambda: deliver_retrospective_unit(second.pk)),
    )

    deliver_past_days(newest(request))

    assert states(request) == [("done", "computed")] * 3


def test_the_work_of_a_stopped_pass_is_for_its_own_request_alone(asked: Asked) -> None:
    unit = asked.days(1).units.get()
    scope = unit_scope(unit.pk)
    assert scope is not None
    other = replace(scope, request_id=scope.request_id + 1)
    kept = past_days_pass._Interrupted()

    work = kept.take(scope)
    kept.keep(scope, work)
    assert kept.take(scope) is work
    assert kept.take(scope) is not work

    kept.keep(scope, work)
    assert kept.take(other) is not work
    assert kept.take(scope) is not work


def _with_a_season_of_readings(asked: Asked, monkeypatch: pytest.MonkeyPatch) -> Asked:
    system, plant = asked.system, asked.plant
    first = SLOT.date() - 70 * ONE_DAY
    enrol_capacity(plant, system.admin, NOW, (Row(1, first, 70, 92), Row(2, DAY, 60, 92)))
    facts = PlantMethodFacts.objects.create(
        plant=plant,
        revision=2,
        altitude_m=1000,
        latitude=system.region.latitude,
        longitude=system.region.longitude,
        history_from=first,
        recorded_at=NOW,
        actor=system.admin,
        reason="Record history and capacity",
    )
    configuration = plant.current_configuration
    assert configuration is not None
    beginning, _ = local_day_bounds(first, system.region.timezone)
    hour = timedelta(hours=1)
    with monkeypatch.context() as clock:
        clock.setattr(timezone, "now", lambda: SLOT - 5 * ONE_DAY)
        ProductionObservation.objects.bulk_create(
            [
                ProductionObservation(
                    plant=plant,
                    configuration=configuration,
                    measurement_basis=configuration.measurement_basis,
                    starts_at=beginning + index * hour,
                    ends_at=beginning + (index + 1) * hour,
                    energy_mwh=20 + (index // 24) % 13 if 9 <= index % 24 < 15 else 0,
                    source="plant meter",
                    recorded_by=system.member,
                )
                for index in range(70 * 24)
            ],
            batch_size=500,
        )
    for member in (Member.GFS, Member.ICON_GLOBAL):
        for offset in range(72):
            start = datetime.combine(first + offset * ONE_DAY, time.min, UTC)
            held_run(start, fetched_at=SLOT, member=member)
    accept_any_record(monkeypatch)
    return Asked(system, plant, facts)


def _figures() -> list[dict[str, object]]:
    rows = MethodIssue.objects.order_by("target_date").values()
    timing = {"id", "issued_at", "compute_seconds"}
    return [
        {
            name: {key: held for key, held in value.items() if key not in timing}
            if isinstance(value, dict)
            else value
            for name, value in row.items()
            if name not in timing
        }
        for row in rows
    ]


def test_a_pass_stores_the_figures_and_inputs_of_days_computed_one_by_one(
    monkeypatch: pytest.MonkeyPatch, asked: Asked
) -> None:
    plant = _with_a_season_of_readings(asked, monkeypatch)
    alone = plant.days(4)
    for unit in alone.units.order_by("-target_date"):
        deliver_retrospective_unit(unit.pk)
    expected = _figures()
    assert states(alone) == [("done", "computed")] * 4
    MethodIssue.objects.all().delete()
    RetrospectiveUnit.objects.all().delete()
    RetrospectiveRequest.objects.all().delete()

    together = plant.days(4)
    deliver_past_days(newest(together))

    assert states(together) == [("done", "computed")] * 4
    assert _figures() == expected
    assert len({str(row["steps"]) for row in expected}) > 1
