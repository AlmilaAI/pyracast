from datetime import UTC, date, datetime, time, timedelta
from typing import TYPE_CHECKING

import pytest
from django.conf import LazySettings
from django.db import OperationalError, connection
from django.db.models import F
from django.utils import timezone

from pyracast.accounts.authorization import Member as WorkspaceMember
from pyracast.forecast_method.contract import Member, PlantFacts, Site
from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts import issue
from pyracast.method_forecasts.inputs import WeatherSite, prepare
from pyracast.method_forecasts.models import RetrospectiveRequest
from pyracast.openmeteo.access import Mode
from pyracast.plants.capacity import Row, latest_capacity
from pyracast.plants.models import (
    MethodIssue,
    PlantConfiguration,
    ProductionObservation,
)
from pyracast.regions.models import Region
from pyracast.solar import daylight_window, forecast_cutoff
from pyracast.trash import trash_region
from tests.support.concurrency import committed_elsewhere
from tests.support.domain import System, plant_today
from tests.support.immutable_rows import replace_rows
from tests.support.method_issues import (
    accept_any_record,
    capacity_of,
    enrol_capacity,
    fake_version,
    open_point_feed,
    pending_slot,
    recorded_access,
    weather_transport,
)
from tests.support.retrospective import (
    DAY,
    NOW,
    SLOT,
    TIMES,
    held_issue,
    held_run,
    retrospective_plant,
)

if TYPE_CHECKING:
    from pyracast.method_forecasts.models import RetrospectiveRequest
    from pyracast.plants.models import PlantMethodFacts
    from tests.support.domain import System

pytestmark = pytest.mark.django_db(transaction=True)


def start(system: System, facts: PlantMethodFacts, *, first: date = DAY) -> RetrospectiveRequest:
    from pyracast.method_forecasts.retrospective import start_retrospective

    return start_retrospective(
        system.admin,
        system.region.pk,
        first,
        DAY,
        TIMES,
        expected_facts=facts.pk,
        expected_capacity=capacity_of(facts.plant).pk,
        now=NOW,
    )


def test_a_retrospective_day_matches_the_real_live_method_for_tomorrow(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    from pyracast.method_forecasts.retrospective_runtime import compute_retrospective

    system, plant, facts = retrospective_plant(monkeypatch)
    first = SLOT.date() - timedelta(days=70)
    enrol_capacity(plant, system.admin, NOW, (Row(1, first, 70, 92),))
    facts = type(facts).objects.create(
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
    recorded_access(monkeypatch, settings)
    beginning, _ = local_day_bounds(first, system.region.timezone)
    hour = timedelta(hours=1)
    with monkeypatch.context() as clock:
        clock.setattr(timezone, "now", lambda: SLOT - hour)
        observations = [
            ProductionObservation(
                plant=plant,
                configuration=configuration,
                measurement_basis=configuration.measurement_basis,
                starts_at=beginning + index * hour,
                ends_at=beginning + (index + 1) * hour,
                energy_mwh=30 if 9 <= index % 24 < 15 else 0,
                source="plant meter",
                recorded_by=system.member,
            )
            for index in range(70 * 24)
        ]
        ProductionObservation.objects.bulk_create(observations, batch_size=500)
    for member in (Member.GFS, Member.ICON_GLOBAL):
        for day in range(71):
            held_run(
                datetime.combine(first + timedelta(days=day), time.min, UTC),
                fetched_at=SLOT,
                member=member,
            )
    site = WeatherSite(
        PlantFacts(Site(39, 35, 1000), system.region.timezone, (), ()),
        facts,
        capacity_of(facts.plant),
        SLOT,
        Mode.PAID,
        "net_export",
    )
    accept_any_record(monkeypatch)
    live = issue.compute_rows(site, configuration, prepare(site, NOW, {}), lambda: 0)[0]
    result = compute_retrospective(plant, facts, capacity_of(facts.plant), SLOT, NOW, lambda: 0)
    assert result.reason is None
    (row,) = result.rows
    assert (row.status, row.target_date) == (live.status, DAY) == ("issued", DAY)
    assert row.steps == live.steps
    assert row.stages == live.stages
    assert row.diagnostics["members"] == live.diagnostics["members"]
    assert row.diagnostics["method"] == live.diagnostics["method"]


@pytest.mark.parametrize("assumed", [False, True])
def test_the_last_unit_records_one_day_and_finishes_the_request_atomically(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings, assumed: bool
) -> None:
    from pyracast.method_forecasts.models import RetrospectiveRequest
    from pyracast.method_forecasts.retrospective_runtime import deliver_retrospective_unit

    recorded_access(monkeypatch, settings)
    system, plant, facts = retrospective_plant(monkeypatch)
    if assumed:
        assert plant.current_configuration_id is not None
        replace_rows(
            PlantConfiguration.objects.filter(pk=plant.current_configuration_id), created_at=NOW
        )
    previous = SLOT.replace(hour=0, minute=0) - timedelta(days=1)
    held_run(previous, fetched_at=NOW - timedelta(seconds=1))
    gate = held_run(previous + timedelta(days=1), fetched_at=NOW)
    held_run(previous + timedelta(days=2), fetched_at=NOW)
    too_late = held_run(
        previous + timedelta(days=1), fetched_at=NOW + timedelta(seconds=1), member=Member.GFS
    )
    fake_version(monkeypatch)
    request = start(system, facts)
    run_at = NOW + timedelta(hours=1)
    monkeypatch.setattr(timezone, "now", lambda: run_at)

    def unexpected_fetch(*args: object, **kwargs: object) -> None:
        pytest.fail("Retrospective work must only use stored weather")

    monkeypatch.setattr("pyracast.method_forecasts.fetching.fetch_run", unexpected_fetch)
    unit = request.units.get()
    deliver_retrospective_unit(unit.pk)
    unit.refresh_from_db()
    row, status = committed_elsewhere(
        lambda: (
            MethodIssue.objects.get(plant=plant),
            RetrospectiveRequest.objects.get(pk=request.pk).status,
        )
    )
    assert (status, unit.outcome, unit.finished_at) == ("finished", "computed", run_at)
    assert (row.target_date, row.slot_at, row.origin, row.status, row.issued_at) == (
        DAY,
        SLOT,
        "retrospective",
        "issued",
        run_at,
    )
    assert row.issued_at >= row.cutoff_at
    assert row.inputs["meter_known_by"] == NOW.isoformat()
    assert row.inputs["target_days"] == [DAY.isoformat()]
    assert row.inputs["target_runs"]["icon_global"]["id"] == gate.pk
    assert too_late.pk not in row.inputs["weather_ids"]
    assert row.diagnostics["configuration_assumed"] is assumed
    deliver_retrospective_unit(unit.pk)
    assert list(MethodIssue.objects.values_list("pk", flat=True)) == [row.pk]


def test_a_stored_issue_uses_first_daylight_at_the_site_in_force_at_delivery(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    from pyracast.method_forecasts.retrospective_runtime import deliver_retrospective_unit

    system, plant, facts = retrospective_plant(monkeypatch)
    historical = plant.current_configuration
    assert historical is not None
    revision = system.region.revision + 1
    Region.objects.filter(pk=system.region.pk).update(
        revision=revision, approved_revision=revision, approved_at=NOW
    )
    earlier_site = {"latitude": 34.05, "longitude": -118.24, "timezone": "America/Los_Angeles"}
    replace_rows(PlantConfiguration.objects.filter(pk=historical.pk), **earlier_site)
    historical.refresh_from_db()
    plant.current_configuration = PlantConfiguration.objects.create(
        production_start=plant_today(),
        plant=plant,
        region=system.region,
        revision=historical.revision + 1,
        region_revision=revision,
        latitude=system.region.latitude,
        longitude=system.region.longitude,
        timezone=system.region.timezone,
        created_by=system.member,
    )
    plant.save(update_fields=("current_configuration",))

    recorded_access(monkeypatch, settings)
    fake_version(monkeypatch)
    request = start(system, facts)
    deliver_retrospective_unit(request.units.get().pk)

    row = MethodIssue.objects.get(plant=plant)
    daylight = daylight_window(
        DAY, system.region.timezone, system.region.latitude, system.region.longitude
    )
    assert forecast_cutoff(DAY, historical) != daylight.windows[0][0]
    assert (row.configuration_id, row.status, row.cutoff_at) == (
        historical.pk,
        "issued",
        daylight.windows[0][0],
    )


@pytest.mark.parametrize(
    "reason", ["too_few_members", "unsupported_mounting", "method_error", "facts_incomplete"]
)
def test_refused_units_keep_the_reason_without_saving_an_issue(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings, reason: str
) -> None:
    from pyracast.method_forecasts.retrospective_runtime import deliver_retrospective_unit

    system, plant, facts = retrospective_plant(monkeypatch)
    recorded_access(monkeypatch, settings)
    request = start(system, facts)
    if reason == "facts_incomplete":
        Region.objects.filter(pk=system.region.pk).update(latitude=39.5, longitude=35.5)
    if reason == "unsupported_mounting":
        from dataclasses import replace
        from decimal import Decimal

        from pyracast.plants.capacity import CapacityArray, capacity_rows, record_capacity
        from pyracast.plants.models import (
            ArrayPlacement,
            CapacityOrigin,
            MountKind,
            ThermalClass,
        )

        assert plant.current_configuration_id is not None
        latest = latest_capacity(plant.pk)
        assert latest is not None
        unsupported = CapacityArray(
            dc_share=Decimal("1.000000"),
            placement=ArrayPlacement.GROUND,
            mount=MountKind.OTHER,
            other_description="Seasonally adjusted",
            gamma_pdc=-0.0035,
            thermal_class=ThermalClass.FREESTANDING,
        )
        record_capacity(
            plant,
            tuple(replace(row, arrays=(unsupported,)) for row in capacity_rows(latest)),
            actor=latest.actor,
            origin=CapacityOrigin.SYSTEM,
            revision=latest.revision + 1,
            recorded_at=latest.recorded_at,
        )
        RetrospectiveRequest.objects.filter(pk=request.pk).update(
            capacity=latest_capacity(plant.pk)
        )
    if reason == "method_error":

        def invalid(*args: object, **kwargs: object) -> None:
            raise ValueError("Incomplete input")

        monkeypatch.setattr("pyracast.method_forecasts.retrospective_runtime.prepare", invalid)
    unit = request.units.get()
    deliver_retrospective_unit(unit.pk)
    unit.refresh_from_db()
    request.refresh_from_db()
    assert (unit.status, unit.outcome, unit.reason, request.status) == (
        "done",
        "not_computed",
        reason,
        "finished",
    )
    assert not MethodIssue.objects.filter(plant=plant).exists()


def test_a_move_approved_during_the_calculation_voids_its_result(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    from pyracast.method_forecasts.retrospective_runtime import deliver_retrospective_unit

    system, plant, facts = retrospective_plant(monkeypatch)
    recorded_access(monkeypatch, settings)
    unit = start(system, facts).units.get()

    def move_and_reapprove() -> None:
        committed_elsewhere(
            lambda: Region.objects.filter(pk=system.region.pk).update(
                latitude=39.5,
                longitude=35.5,
                revision=F("revision") + 1,
                approved_revision=F("revision") + 1,
            )
        )

    fake_version(monkeypatch, before_return=move_and_reapprove)
    deliver_retrospective_unit(unit.pk)
    unit.refresh_from_db()
    assert (unit.status, unit.outcome, unit.attempts, unit.available_at) == ("retry", "", 0, NOW)
    assert (unit.lease_token, unit.lease_expires_at) == (None, None)
    assert not MethodIssue.objects.filter(plant=plant).exists()

    deliver_retrospective_unit(unit.pk)
    unit.refresh_from_db()
    assert (unit.status, unit.outcome, unit.reason) == ("done", "not_computed", "facts_incomplete")
    assert not MethodIssue.objects.filter(plant=plant).exists()


@pytest.mark.parametrize("failure", ["access", "database", "exhausted"])
def test_transient_failures_retry_until_the_attempt_budget_is_spent(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings, failure: str
) -> None:
    from pyracast.method_forecasts import retrospective_runtime

    system, plant, facts = retrospective_plant(monkeypatch)
    unit = start(system, facts).units.get()
    if failure == "access":
        settings.DEBUG = False
        settings.PYRACAST_OPENMETEO_API_KEY = "bad key"
    elif failure == "database":

        def unavailable(*args: object, **kwargs: object) -> None:
            raise OperationalError("Cannot read inputs")

        monkeypatch.setattr(retrospective_runtime, "compute_retrospective", unavailable)
    else:
        type(unit).objects.filter(pk=unit.pk).update(attempts=3)
    if failure != "exhausted":
        for attempt in (1, 2):
            now = unit.available_at
            monkeypatch.setattr(timezone, "now", lambda at=now: at)
            retrospective_runtime.deliver_retrospective_unit(unit.pk)
            unit.refresh_from_db()
            assert (unit.status, unit.outcome, unit.attempts) == ("retry", "", attempt)
            assert unit.available_at == now + timedelta(seconds=30 * 2**attempt)
            assert unit.lease_token is None
            assert unit.lease_expires_at is None
            assert unit.finished_at is None
            assert not MethodIssue.objects.filter(plant=plant).exists()
    monkeypatch.setattr(timezone, "now", lambda: unit.available_at)
    retrospective_runtime.deliver_retrospective_unit(unit.pk)
    unit.refresh_from_db()
    assert (unit.status, unit.outcome, unit.reason, unit.attempts) == (
        "done",
        "not_computed",
        "attempts_exhausted",
        3,
    )
    assert not MethodIssue.objects.filter(plant=plant).exists()


def test_an_issue_filled_by_another_connection_wins_before_finish(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    from pyracast.method_forecasts.retrospective_runtime import deliver_retrospective_unit

    system, plant, facts = retrospective_plant(monkeypatch)
    recorded_access(monkeypatch, settings)
    unit = start(system, facts).units.get()
    inserted: list[int] = []

    def fill() -> None:
        inserted.append(committed_elsewhere(lambda: held_issue(facts).pk))

    fake_version(monkeypatch, before_return=fill)
    deliver_retrospective_unit(unit.pk)
    unit.refresh_from_db()
    assert unit.outcome == "already_there"
    assert list(MethodIssue.objects.filter(plant=plant).values_list("pk", flat=True)) == inserted


def test_an_expired_lease_can_be_reclaimed_and_the_stale_owner_cannot_store(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    from pyracast.method_forecasts.retrospective_runtime import deliver_retrospective_unit

    system, plant, facts = retrospective_plant(monkeypatch)
    recorded_access(monkeypatch, settings)
    request = start(system, facts, first=DAY - timedelta(days=1))
    unit = request.units.get(slot_at=SLOT)
    inserted: list[int] = []

    def reclaim() -> None:
        unit.refresh_from_db()
        assert unit.lease_expires_at is not None
        at = unit.lease_expires_at
        monkeypatch.setattr(timezone, "now", lambda: at)
        fake_version(monkeypatch)
        committed_elsewhere(lambda: deliver_retrospective_unit(unit.pk))
        inserted.append(MethodIssue.objects.get(plant=plant).pk)

    fake_version(monkeypatch, before_return=reclaim)
    deliver_retrospective_unit(unit.pk)
    unit.refresh_from_db()
    request.refresh_from_db()
    assert (unit.attempts, unit.status, unit.outcome) == (2, "done", "computed")
    assert request.status == "open"
    assert list(MethodIssue.objects.filter(plant=plant).values_list("pk", flat=True)) == inserted


@pytest.mark.parametrize("closed", ["trashed", "finished", "in_review"])
def test_closed_work_leaves_the_unit_untouched(
    monkeypatch: pytest.MonkeyPatch, closed: str
) -> None:
    from pyracast.method_forecasts.retrospective_runtime import deliver_retrospective_unit

    system, plant, facts = retrospective_plant(monkeypatch)
    request = start(system, facts)
    if closed == "trashed":
        trash_region(WorkspaceMember(system.member), system.tenant.pk, system.region.pk)
    elif closed == "in_review":
        type(system.region).objects.filter(pk=system.region.pk).update(status="pending")
    else:
        with connection.cursor() as cursor:
            cursor.execute(
                "UPDATE method_forecasts_retrospectiverequest "
                "SET status='finished', finished_at=%s WHERE id=%s",
                [NOW, request.pk],
            )
    unit = request.units.get()
    deliver_retrospective_unit(unit.pk)
    unit.refresh_from_db()
    assert (unit.status, unit.outcome, unit.attempts) == ("pending", "", 0)
    assert not MethodIssue.objects.filter(plant=plant).exists()


def test_delivery_waits_for_due_work_and_keeps_the_request_open_until_the_last_unit(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    from pyracast.method_forecasts.retrospective_runtime import deliver_retrospective_unit

    system, plant, facts = retrospective_plant(monkeypatch)
    recorded_access(monkeypatch, settings)
    request = start(system, facts, first=DAY - timedelta(days=1))
    early, late = request.units.order_by("slot_at")
    stamp = NOW + timedelta(minutes=1)
    request.units.filter(pk=late.pk).update(available_at=stamp)
    deliver_retrospective_unit(late.pk)
    late.refresh_from_db()
    assert (late.status, late.attempts) == ("pending", 0)
    deliver_retrospective_unit(late.pk + 1)

    filled = held_issue(facts, day=early.target_date, slot=early.slot_at)
    deliver_retrospective_unit(early.pk)
    deliver_retrospective_unit(early.pk)
    early.refresh_from_db()
    request.refresh_from_db()
    assert (early.status, early.outcome, early.attempts, request.status) == (
        "done",
        "already_there",
        0,
        "open",
    )

    monkeypatch.setattr(timezone, "now", lambda: stamp)
    fake_version(monkeypatch, before_return=lambda: deliver_retrospective_unit(late.pk))
    deliver_retrospective_unit(late.pk)
    late.refresh_from_db()
    request.refresh_from_db()
    assert (late.status, late.outcome, late.attempts, request.status) == (
        "done",
        "computed",
        1,
        "finished",
    )
    assert list(
        MethodIssue.objects.filter(plant=plant)
        .order_by("slot_at")
        .values_list("slot_at", flat=True)
    ) == [filled.slot_at, late.slot_at]


def test_a_slot_that_changes_local_day_does_not_store_the_wrong_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.method_forecasts.retrospective_runtime import deliver_retrospective_unit

    system, plant, facts = retrospective_plant(monkeypatch)
    unit = start(system, facts).units.get()
    type(system.region).objects.filter(pk=system.region.pk).update(timezone="Pacific/Honolulu")
    deliver_retrospective_unit(unit.pk)
    unit.refresh_from_db()
    assert (unit.target_date, unit.status, unit.reason) == (DAY, "done", "method_error")
    assert not MethodIssue.objects.filter(plant=plant).exists()


def test_a_database_failure_during_the_method_remains_retryable(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    from pyracast.method_forecasts.retrospective_runtime import deliver_retrospective_unit

    system, plant, facts = retrospective_plant(monkeypatch)
    recorded_access(monkeypatch, settings)
    unit = start(system, facts).units.get()

    def unavailable() -> None:
        raise OperationalError("Could not read calculation data")

    fake_version(monkeypatch, before_return=unavailable)
    deliver_retrospective_unit(unit.pk)
    unit.refresh_from_db()
    assert unit.status == "retry"
    assert unit.available_at == NOW + timedelta(seconds=60)
    assert not MethodIssue.objects.filter(plant=plant).exists()


@pytest.mark.parametrize("passes", [True, False])
def test_a_fault_of_the_method_is_tried_again_before_it_is_final(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings, *, passes: bool
) -> None:
    from pyracast.method_forecasts.retrospective_runtime import deliver_retrospective_unit

    system, plant, facts = retrospective_plant(monkeypatch)
    recorded_access(monkeypatch, settings)
    unit = start(system, facts).units.get()

    def fail() -> None:
        raise ArithmeticError("no figures")

    fake_version(monkeypatch, before_return=fail)
    for attempt in (1, 2):
        deliver_retrospective_unit(unit.pk)
        unit.refresh_from_db()
        assert (unit.status, unit.attempts) == ("retry", attempt)
        monkeypatch.setattr(timezone, "now", lambda at=unit.available_at: at)
    if passes:
        fake_version(monkeypatch)

    deliver_retrospective_unit(unit.pk)

    unit.refresh_from_db()
    assert (unit.status, unit.outcome, unit.reason) == (
        ("done", "computed", "") if passes else ("done", "not_computed", "method_error")
    )
    assert MethodIssue.objects.filter(plant=plant).exists() is passes


def test_the_first_live_slot_writes_after_the_whole_retrospective_period_is_held(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    from zoneinfo import ZoneInfo

    from pyracast.local_time import local_slot
    from pyracast.method_forecasts.retrospective import computable_period
    from pyracast.method_forecasts.runtime import deliver_method_issue
    from pyracast.update_clock import morning_of

    system, plant, facts = retrospective_plant(monkeypatch)
    recorded_access(monkeypatch, settings)
    open_point_feed(facts.latitude, facts.longitude, system.region.timezone, facts.recorded_at)
    current = NOW + timedelta(days=1)
    job = pending_slot(plant, morning_of(current))
    period = computable_period(plant, current)
    assert period is not None
    zone = ZoneInfo(system.region.timezone)
    for offset in range((period.last - period.first).days + 1):
        day = period.first + timedelta(days=offset)
        for clock in TIMES:
            slot = local_slot(day - timedelta(days=1), clock, zone)
            assert slot is not None
            assert slot < job.slot_at
            held_issue(facts, day=day, slot=slot)
    weather_transport(monkeypatch)
    fake_version(monkeypatch)
    monkeypatch.setattr(timezone, "now", lambda: job.slot_at)
    deliver_method_issue(job.pk)
    assert list(
        MethodIssue.objects.filter(plant=plant, origin="live")
        .order_by("target_date")
        .values_list("target_date", "status")
    ) == [(job.slot_at.date() + timedelta(days=days), "issued") for days in range(3)]
