from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from django.conf import LazySettings
from django.utils import timezone

from pyracast.accounts.authorization import Member, Platform
from pyracast.hosted_weather.models import WeatherFeed
from pyracast.incidents.operations import save_incident
from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts.assemble import facts_digest
from pyracast.method_forecasts.assumed_state import assumed_state_for_issue
from pyracast.method_forecasts.capacity_save import revise_plant_declaration, save_capacity
from pyracast.method_forecasts.forecast_update_reconcile import reconcile_forecast_updates
from pyracast.method_forecasts.forecast_update_runtime import deliver_forecast_update
from pyracast.method_forecasts.inputs import (
    recorded_inputs_match,
)
from pyracast.method_forecasts.models import MethodSlotJob, SlotStatus
from pyracast.method_forecasts.readiness import (
    ForecastWaitCode,
    not_forecast_yet_plants,
    plant_forecast_reasons,
)
from pyracast.method_forecasts.runtime import deliver_method_issue
from pyracast.orchestration.delivery_health import delivery_health
from pyracast.plants.capacity import (
    Add,
    CapacityArray,
    DeclareLayout,
    Row,
    StorageSpec,
    assumed_array_for_mounting,
    capacity_rows,
)
from pyracast.plants.layout import layout_filters, method_serves_plant, with_latest_capacity_id
from pyracast.plants.models import (
    ArrayPlacement,
    ForecastUpdateState,
    MeasurementBasis,
    MethodIssueOrigin,
    MethodIssueStatus,
    MethodIssueVersion,
    MountingType,
    MountKind,
    Plant,
    PlantConfiguration,
)
from pyracast.plants.parameters import PlantParameters
from tests.support.delivery_health import answering_broker
from tests.support.forecast_replay import prepare_recorded_issue, without_reconcile_time_budget
from tests.support.immutable_rows import replace_rows
from tests.support.method_issues import (
    HISTORY_FROM,
    TRACKING_ARRAYS,
    capacity_of,
    enrol_capacity,
    enroll,
    fake_version,
    neutral_plant,
)
from tests.support.morning import (
    AFTER,
    DAY,
    DAYS,
    HOUR,
    REFERENCE,
    TICK,
    TODAY,
    TOMORROW,
    WINDOW,
    Morning,
    build_morning,
)
from tests.support.morning import morning as morning
from tests.support.retrospective import held_issue

pytestmark = pytest.mark.django_db(transaction=True)

LATER = date(2027, 3, 1)


@pytest.mark.parametrize("planned", ["nothing", "same_kind", "lower_limit", "battery"])
def test_a_change_planned_for_march_leaves_the_december_forecast(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings, planned: str
) -> None:
    morning: Morning = build_morning(monkeypatch, settings)
    plant, system = morning.plant, morning.system
    scope = (system.tenant.pk, system.region.pk, plant.pk)
    morning.now = REFERENCE - DAY
    if planned != "battery":
        assert plant.current_configuration_id is not None
        replace_rows(
            PlantConfiguration.objects.filter(pk=plant.current_configuration_id),
            measurement_basis=MeasurementBasis.AC_GENERATION,
        )
        rows = capacity_rows(capacity_of(plant))
        enrol_capacity(
            plant,
            system.admin,
            morning.now,
            tuple(replace(row, inverter_capacity_mw=row.export_limit_mw) for row in rows),
        )
    today = capacity_rows(capacity_of(plant))[-1]
    if planned != "nothing":
        assert today.export_limit_mw is not None
        limit = today.export_limit_mw + (-10 if planned == "lower_limit" else 1)
        row = replace(today, entry=0, first_day=LATER, export_limit_mw=limit, arrays=())
        save_capacity(Member(system.member), *scope, capacity_of(plant).revision, Add(row))
    if planned == "battery":
        added = capacity_rows(capacity_of(plant))[-1]
        save_capacity(
            Platform(system.admin),
            *scope,
            capacity_of(plant).revision,
            DeclareLayout(
                entry=added.entry,
                export_limit_mw=added.export_limit_mw,
                inverter_capacity_mw=added.inverter_capacity_mw,
                arrays=added.arrays,
                stations=added.stations,
                storage=StorageSpec(present=True),
                other_generation=added.other_generation,
            ),
        )

    morning.hold_previous()
    fake_version(monkeypatch)
    morning.cycle(REFERENCE + TICK)

    outcome = {row.target_date: row.status for row in morning.rows()}
    assert len(outcome) == 3
    assert max(outcome) < LATER
    assert set(outcome.values()) == {"issued"}


def _own_site(morning: Morning) -> None:
    configuration_id = morning.plant.current_configuration_id
    assert configuration_id is not None
    replace_rows(
        PlantConfiguration.objects.filter(pk=configuration_id),
        measurement_basis=MeasurementBasis.AC_GENERATION,
    )
    morning.plant.refresh_from_db()
    row = Row(1, HISTORY_FROM, 80, 100, inverter_capacity_mw=80)
    enrol_capacity(morning.plant, morning.system.admin, REFERENCE - 3 * DAY, (row,))
    morning.now = REFERENCE - HOUR


def _add(morning: Morning, first_day: date, export: float, panels: float) -> None:
    save_capacity(
        Member(morning.system.member),
        morning.system.tenant.pk,
        morning.system.region.pk,
        morning.plant.pk,
        capacity_of(morning.plant).revision,
        Add(Row(0, first_day, export, panels)),
    )


def _tomorrow_status(morning: Morning) -> str:
    morning.hold_previous()
    fake_version(morning.monkeypatch)
    morning.cycle(REFERENCE + TICK, deliver=False)
    for job in MethodSlotJob.objects.filter(plant=morning.plant, slot_at=REFERENCE):
        deliver_method_issue(job.pk)
    row = morning.rows().filter(target_date=TOMORROW).first()
    return "no forecast attempted" if row is None else str(row.status)


def test_an_own_site_plant_without_a_planned_change_is_forecast(morning: Morning) -> None:
    _own_site(morning)
    assert _tomorrow_status(morning) == "issued"


def test_a_lower_export_limit_from_march_leaves_decembers_forecast(morning: Morning) -> None:
    _own_site(morning)
    _add(morning, date(2027, 3, 1), 40, 100)
    assert _tomorrow_status(morning) == "issued"


def test_the_inverter_power_entered_after_an_extension_keeps_the_forecast(
    morning: Morning,
) -> None:
    _own_site(morning)
    _add(morning, TODAY - DAY, 160, 200)
    morning.plant.refresh_from_db()
    configuration = morning.plant.current_configuration
    assert configuration is not None
    revise_plant_declaration(
        Member(morning.system.member),
        morning.system.tenant.pk,
        morning.system.region.pk,
        morning.plant.pk,
        PlantParameters.of(morning.plant.name, configuration),
        inverter_capacity_mw=160,
    )
    in_force = capacity_rows(capacity_of(morning.plant))[-1]
    assert (in_force.export_limit_mw, in_force.inverter_capacity_mw) == (160, 160)
    assert _tomorrow_status(morning) == "issued"


BATTERY = StorageSpec(present=True)
LATER_THAN_EVERY_ROW = datetime(2027, 6, 1, 9, tzinfo=UTC)


def _with_battery_from(morning: Morning, first_day: date) -> None:
    rows = capacity_rows(capacity_of(morning.plant))
    planned = replace(rows[-1], entry=3, first_day=first_day, storage=BATTERY)
    enrol_capacity(morning.plant, morning.system.admin, REFERENCE - DAY, (*rows, planned))


def _issue_morning(morning: Morning) -> None:
    morning.hold_previous()
    fake_version(morning.monkeypatch)
    morning.cycle(REFERENCE + TICK)


def test_only_the_days_from_a_row_that_cannot_be_computed_are_refused(morning: Morning) -> None:
    _with_battery_from(morning, AFTER)
    _issue_morning(morning)

    assert {row.target_date: row.status for row in morning.rows()} == {
        TODAY: "issued",
        TOMORROW: "issued",
        AFTER: "unsupported_site_equipment",
    }
    assert morning.job().status == SlotStatus.SUCCEEDED

    def reasons(day: date) -> list[tuple[str, date | None]]:
        found = plant_forecast_reasons(morning.plant, now=morning.now, target_date=day)
        return [(reason.code, reason.first_day) for reason in found]

    assert reasons(TOMORROW) == []
    assert reasons(AFTER) == [(ForecastWaitCode.UNSUPPORTED_SITE_EQUIPMENT, AFTER)]


def test_a_new_plant_sees_its_counted_days_beside_a_refused_day(morning: Morning) -> None:
    _with_battery_from(morning, AFTER)
    for days in range(1, 6):
        morning.meter_day(TODAY - days * DAY)
    WeatherFeed.objects.update(
        entry_complete_at=morning.now, entry_remaining_items=0, recent_entry_complete_at=morning.now
    )
    morning.cycle(REFERENCE + TICK, deliver=False)
    morning.now = WINDOW[-1] + TICK
    deliver_method_issue(morning.job().pk)
    assert {row.target_date: row.status for row in morning.rows()} == {
        TODAY: "short_meter_history",
        TOMORROW: "short_meter_history",
        AFTER: "unsupported_site_equipment",
    }

    for day in (TODAY, TOMORROW):
        (reason,) = plant_forecast_reasons(morning.plant, now=morning.now, target_date=day)
        assert reason.code == ForecastWaitCode.GATHERING_HISTORY
        assert reason.progress is not None


def test_a_check_that_lost_its_lease_writes_no_refused_day(morning: Morning) -> None:
    from pyracast.method_forecasts import runtime

    _with_battery_from(morning, AFTER)
    judge = runtime._refused_days

    def judge_after_a_takeover(
        lease: runtime.Lease, days: tuple[date, ...]
    ) -> dict[date, MethodIssueStatus]:
        MethodSlotJob.objects.filter(pk=lease.job.pk).update(lease_token=uuid4())
        return judge(lease, days)

    morning.monkeypatch.setattr(runtime, "_refused_days", judge_after_a_takeover)
    _issue_morning(morning)

    assert not morning.rows().exists()


@pytest.mark.parametrize("days_before", [2, 1, 0])
def test_the_missing_forecast_alarm_judges_tomorrow_by_its_own_row(
    monkeypatch: pytest.MonkeyPatch, days_before: int
) -> None:
    system, plant = neutral_plant(monkeypatch)
    facts = enroll(system, plant, monkeypatch, at=REFERENCE - 4 * DAY)
    day_before = REFERENCE - DAY
    held_issue(
        facts, day=TODAY, slot=day_before, issued_at=day_before, origin=MethodIssueOrigin.LIVE
    )
    rows = capacity_rows(capacity_of(plant))
    battery = replace(rows[-1], entry=3, first_day=TODAY + days_before * DAY, storage=BATTERY)
    enrol_capacity(plant, system.admin, day_before, (*rows, battery))
    monkeypatch.setattr(timezone, "now", lambda: LATER_THAN_EVERY_ROW)
    answering_broker(monkeypatch)

    counts = delivery_health(REFERENCE.replace(hour=10, minute=0)).counts

    assert counts["tomorrow_missing"] == int(days_before == 2)


def test_an_issue_replays_with_the_capacity_rows_it_read(morning: Morning) -> None:
    rows = capacity_rows(capacity_of(morning.plant))
    grown = replace(rows[-1], entry=3, first_day=LATER, dc_capacity_mw=120)
    enrol_capacity(morning.plant, morning.system.admin, REFERENCE - DAY, (*rows, grown))
    _issue_morning(morning)

    issue = morning.rows().get(target_date=TOMORROW)
    assert issue.inputs["capacity_until"] == AFTER.isoformat()
    replayed = prepare_recorded_issue(issue)
    assert recorded_inputs_match(issue, replayed)
    assert assumed_state_for_issue(issue) is not None

    del issue.inputs["capacity_until"]
    with_every_row = prepare_recorded_issue(issue)
    facts = with_every_row.inputs.plant.facts_by_date
    assert [fact.first_day for fact in facts] == [*(row.first_day for row in rows), LATER]
    issue.inputs["facts_sha256"] = facts_digest(facts)
    assert recorded_inputs_match(issue, with_every_row)
    assert assumed_state_for_issue(issue) is not None


def test_a_plant_without_a_later_row_records_what_it_did_before(morning: Morning) -> None:
    _issue_morning(morning)
    assert all("capacity_until" not in row.inputs for row in morning.rows())


def test_an_outage_updates_the_days_before_a_row_that_cannot_be_computed(
    morning: Morning,
) -> None:
    _own_site(morning)
    _add(morning, LATER, 40, 100)
    _issue_morning(morning)
    morning.now = REFERENCE + HOUR
    save_incident(
        Member(morning.system.member),
        morning.system.tenant.pk,
        morning.system.region.pk,
        morning.plant.pk,
        kind="grid",
        title="Half the panels out",
        notes="",
        starts_at=local_day_bounds(TODAY, morning.system.region.timezone)[0],
        ends_at=None,
        effect="reduced_capacity",
        stations_out=[],
        available_dc_mw=50.0,
    )
    morning.now += timedelta(minutes=1)
    with without_reconcile_time_budget():
        reconcile_forecast_updates(morning.now)
    for state in ForecastUpdateState.objects.filter(plant=morning.plant):
        deliver_forecast_update(state.pk, bypass_admission=True)

    versions = MethodIssueVersion.objects.select_related("issue")
    assert {version.issue.target_date for version in versions} == set(DAYS)
    assert all(version.inputs["capacity_until"] < LATER.isoformat() for version in versions)


UNSUPPORTED = (
    CapacityArray(Decimal(1), ArrayPlacement.GROUND, MountKind.OTHER, other_description="Seasonal"),
)
ASSUMED_DIRECTION = (assumed_array_for_mounting(MountingType.FIXED),)
NET, AC = MeasurementBasis.NET_EXPORT, MeasurementBasis.AC_GENERATION
# 00:30 on 4 December in Istanbul, so the last forecast day there is the sixth.
JUST_AFTER_MIDNIGHT = datetime(2026, 12, 3, 21, 30, tzinfo=UTC)
LAST_DAY = date(2026, 12, 6)


@pytest.mark.parametrize(
    ("first_day", "served"),
    [
        (HISTORY_FROM + DAY, False),
        (LAST_DAY - DAY, False),
        (LAST_DAY, False),
        (LAST_DAY + DAY, True),
        (date(2027, 3, 1), True),
    ],
)
def test_the_query_and_the_rule_agree_on_which_dated_rows_count(
    monkeypatch: pytest.MonkeyPatch, first_day: date, served: bool
) -> None:
    system, plant = neutral_plant(monkeypatch)
    monkeypatch.setattr(timezone, "now", lambda: JUST_AFTER_MIDNIGHT)
    good = Row(1, HISTORY_FROM, 80, 100, inverter_capacity_mw=80, arrays=TRACKING_ARRAYS)
    later = replace(good, entry=2, first_day=first_day)
    dual = replace(later, arrays=(assumed_array_for_mounting(MountingType.DUAL_AXIS),))
    enrol_capacity(plant, system.admin, JUST_AFTER_MIDNIGHT - DAY, (good, dual))
    plants = with_latest_capacity_id(Plant.objects.filter(pk=plant.pk))
    assert method_serves_plant(plants.get())
    assert plants.filter(layout_filters().computable).exists()
    assert not plants.filter(layout_filters().refusal).exists()
    faults: list[tuple[MeasurementBasis, Row]] = [
        (NET, replace(later, export_limit_mw=0.0)),
        (NET, replace(later, storage=BATTERY)),
        (NET, replace(later, arrays=UNSUPPORTED)),
        (AC, replace(later, arrays=ASSUMED_DIRECTION)),
        (AC, replace(later, inverter_capacity_mw=None)),
        (AC, replace(later, export_limit_mw=40)),
        (AC, replace(later, storage=BATTERY)),
    ]
    for basis, fault in faults:
        assert plant.current_configuration_id is not None
        replace_rows(
            PlantConfiguration.objects.filter(pk=plant.current_configuration_id),
            measurement_basis=basis,
        )
        enrol_capacity(plant, system.admin, JUST_AFTER_MIDNIGHT - DAY, (good, fault))
        held = Plant.objects.get(pk=plant.pk)
        assert method_serves_plant(held) is served, (basis, fault)
        plants = with_latest_capacity_id(Plant.objects.filter(pk=plant.pk))
        assert plants.filter(layout_filters().computable).exists() is served, (basis, fault)
        assert plants.filter(layout_filters().refusal).exists() is not served, (basis, fault)
        assert not_forecast_yet_plants(JUST_AFTER_MIDNIGHT).filter(pk=plant.pk).exists()
