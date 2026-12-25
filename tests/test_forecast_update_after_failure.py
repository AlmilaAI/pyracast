from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import date, datetime, timedelta

import pytest
from django.conf import LazySettings
from django.test import Client

from pyracast.accounts.authorization import Member as WorkspaceMember
from pyracast.accounts.models import Tenant
from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts import issue as issue_module
from pyracast.method_forecasts.background_admission import ready_forecast_updates
from pyracast.method_forecasts.forecast_update_reconcile import reconcile_forecast_updates
from pyracast.method_forecasts.forecast_update_runtime import (
    MAX_ATTEMPTS,
    deliver_forecast_update,
)
from pyracast.plants.models import ForecastUpdateLane, ForecastUpdateState, MethodIssueVersion
from pyracast.trash import trash_region
from tests.support.concurrency import behind_open_transaction
from tests.support.delivery_health import health_count
from tests.support.forecast_replay import (
    FIRST,
    MISSED,
    ReplayPlant,
    hourly_method,
    replay_plant,
    without_reconcile_time_budget,
)
from tests.support.method_issues import LIVE_SLOT, VERSION

pytestmark = pytest.mark.django_db(transaction=True)

SAVED_AT = LIVE_SLOT + timedelta(hours=1)
SPENT_AT = SAVED_AT + timedelta(minutes=20)
MINUTE = timedelta(minutes=1)


@dataclass
class FailingPlant:
    replay: ReplayPlant
    client: Client
    calculations: int = 0
    fault: bool = True

    def cycle(self, now: datetime) -> None:
        self.replay.at(now)
        reconcile_forecast_updates(now)
        if (
            row := ready_forecast_updates(now, ForecastUpdateLane.FORWARD)
            .order_by("available_at", "pk")
            .first()
        ):
            deliver_forecast_update(row.pk, bypass_admission=True)

    def alarms(self, now: datetime) -> tuple[int, int]:
        return (
            health_count("failed_forecast_updates", now),
            health_count("overdue_forecast_updates", now),
        )

    def outage(self, panels_mw: float, at: datetime) -> None:
        start, _ = local_day_bounds(LIVE_SLOT.date(), self.replay.system.region.timezone)
        self.replay.outage(
            start, None, recorded_at=at, effect="reduced_capacity", panels_mw=panels_mw
        )

    def shown(self) -> str:
        system, plant = self.replay.system, self.replay.plant
        answer = self.client.get(
            f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}"
            f"/plants/{plant.pk}/forecast/",
            {"date": FIRST.isoformat()},
        ).json()
        return str(answer["forecast_update"]["state"])


@pytest.fixture
def ample_time() -> Iterator[None]:
    with without_reconcile_time_budget():
        yield


@pytest.fixture
def failing(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings, ample_time: None
) -> FailingPlant:
    """A plant whose outage never reached its forecasts of today and the next days."""
    replay = replay_plant(monkeypatch, settings)
    replay.register()
    for day in (25, 26, 27):
        replay.meters(date(2026, 11, day), kind="realtime_generation", value="20")
    replay.morning(LIVE_SLOT)
    client = Client()
    client.force_login(replay.system.member)
    plant = FailingPlant(replay, client)
    calculate: Callable[..., object] = issue_module.forecast

    def forecast(*args: object, **options: object) -> object:
        plant.calculations += 1
        if plant.fault:
            raise RuntimeError("the calculation is unavailable")
        return calculate(*args, **options)

    monkeypatch.setattr(issue_module, "forecast", forecast)
    plant.outage(60.0, SAVED_AT)
    plant.cycle(SAVED_AT + MINUTE)
    rows = ForecastUpdateState.objects.filter(plant=replay.plant)
    while waiting := rows.exclude(status="failed").order_by("available_at").first():
        plant.cycle(waiting.available_at)
        assert waiting.available_at < SPENT_AT
    assert set(rows.values_list("status", "attempts", "lane")) == {
        ("failed", MAX_ATTEMPTS, "forward")
    }
    assert rows.count() == 2
    assert plant.alarms(SPENT_AT) == (1, 0)
    return plant


def test_an_outage_reaches_the_forecast_after_a_fault_that_outlasted_every_attempt(
    failing: FailingPlant,
) -> None:
    failing.fault = False
    assert failing.shown() == "failed"
    failing.cycle(SPENT_AT + timedelta(minutes=30))
    assert failing.alarms(SPENT_AT + timedelta(minutes=30)) == (1, 0)

    reopened = SPENT_AT + timedelta(hours=1)
    failing.cycle(reopened)
    assert failing.alarms(reopened) == (1, 0)
    failing.cycle(reopened + MINUTE)
    assert failing.alarms(reopened + MINUTE) == (0, 0)
    assert failing.shown() == "none"
    assert MethodIssueVersion.objects.filter(issue=failing.replay.issue_on(FIRST)).count() == 1


def test_a_lasting_fault_is_tried_once_an_hour_and_stays_reported_until_its_days_have_passed(
    failing: FailingPlant,
) -> None:
    spent = failing.calculations
    for step in range(20):
        now = SPENT_AT + step * timedelta(minutes=10)
        failing.cycle(now)
        assert failing.alarms(now) == (1, 0), now
    # Two updates, today's and the next days', three times each.
    assert failing.calculations - spent == 2 * 3

    after, _ = local_day_bounds(MISSED, failing.replay.system.region.timezone)
    failing.cycle(after + MINUTE)
    assert failing.alarms(after + MINUTE) == (0, 0)
    failing.cycle(after + timedelta(hours=3))
    assert failing.calculations - spent == 2 * 3


def test_a_permanent_refusal_of_a_reopened_update_is_no_failure(failing: FailingPlant) -> None:
    failing.fault = False
    failing.replay.issue_with(
        hourly_method(
            VERSION,
            None,
            status_on=dict.fromkeys(
                (LIVE_SLOT.date(), FIRST, FIRST + timedelta(days=1)), "short_meter_history"
            ),
        )
    )
    reopened = SPENT_AT + timedelta(hours=1)
    for minute in range(3):
        failing.cycle(reopened + minute * MINUTE)

    states = ForecastUpdateState.objects.values_list("status", flat=True)
    assert set(states) == {"refused"}
    assert failing.alarms(reopened + 3 * MINUTE) == (0, 0)
    calculated = failing.calculations
    failing.cycle(reopened + timedelta(hours=2))
    assert failing.calculations == calculated


def test_a_changed_outage_starts_the_failed_update_afresh(failing: FailingPlant) -> None:
    changed = SPENT_AT + timedelta(minutes=5)
    failing.outage(40.0, changed)
    failing.replay.at(changed)
    reconcile_forecast_updates(changed)

    rows = ForecastUpdateState.objects.filter(plant=failing.replay.plant)
    assert set(rows.values_list("status", "attempts")) == {("pending", 0)}
    assert failing.alarms(changed) == (0, 0)


@pytest.mark.parametrize("absent", ["internal", "trashed"])
def test_a_failed_update_of_an_internal_or_removed_plant_is_not_reported(
    failing: FailingPlant, absent: str
) -> None:
    system = failing.replay.system
    if absent == "internal":
        Tenant.objects.filter(pk=system.tenant.pk).update(is_internal=True)
    else:
        trash_region(WorkspaceMember(system.member), system.tenant.pk, system.region.pk)

    assert failing.alarms(SPENT_AT) == (0, 0)


def test_the_hourly_reopening_leaves_a_row_that_a_worker_holds_to_the_next_cycle(
    failing: FailingPlant, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyracast.method_forecasts import forecast_update_reconcile

    monkeypatch.setattr(forecast_update_reconcile, "RECONCILE_LOCK_MILLISECONDS", 1)
    rows = ForecastUpdateState.objects.filter(plant=failing.replay.plant)
    due = SPENT_AT + timedelta(hours=1)
    failing.replay.at(due)

    held, reconciled = behind_open_transaction(
        lambda: len(rows.select_for_update()),
        lambda: reconcile_forecast_updates(due),
        expect_waiter="returns",
    )
    assert (held, reconciled) == (2, False)
    assert set(rows.values_list("status", flat=True)) == {"failed"}

    assert reconcile_forecast_updates(due + MINUTE)
    assert set(rows.values_list("status", "attempts")) == {("retry", MAX_ATTEMPTS)}
    assert failing.alarms(due + MINUTE) == (1, 0)
# Run once beside this change.
