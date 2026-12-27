from collections import Counter
from dataclasses import replace
from typing import Any

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from pyracast.accounts.authorization import Member as WorkspaceMember
from pyracast.hosted_weather.models import HostedRun, MorningOpportunity
from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts import inputs, issue
from pyracast.method_forecasts.capacity_save import save_capacity
from pyracast.method_forecasts.inputs import SharedWork, WeatherSite, history_refusal, prepare
from pyracast.method_forecasts.morning_opportunities import deliver_morning_opportunity
from pyracast.method_forecasts.runtime import deliver_method_issue, plant_facts
from pyracast.method_forecasts.standing_hours import LeftOut
from pyracast.openmeteo.access import Mode
from pyracast.plants.capacity import Correct, capacity_rows, current_capacity
from pyracast.plants.measurements import meter_configuration_snapshot, meter_configurations_at
from pyracast.plants.models import PlantConfiguration
from tests.support.meter_periods import attach
from tests.support.method_issues import capacity_of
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

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.usefixtures("paid_road_only"),
]


def _spy(monkeypatch: pytest.MonkeyPatch, target: object, name: str, counts: Counter[str]) -> None:
    original = getattr(target, name)

    def wrapped(*args: Any, **kwargs: Any) -> Any:
        counts[name] += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(target, name, wrapped)


def _site(morning: Morning) -> WeatherSite:
    configuration = morning.plant.current_configuration
    assert configuration is not None
    return WeatherSite(
        plant_facts(morning.system.region, morning.facts),
        morning.facts,
        capacity_of(morning.facts.plant),
        REFERENCE,
        Mode.PAID,
        configuration.measurement_basis,
    )


def _seal_morning(morning: Morning) -> list[int]:
    morning.cycle(REFERENCE + TICK, deliver=False)
    for opportunity in MorningOpportunity.objects.all():
        deliver_morning_opportunity(opportunity.pk)
    weather_ids = list(
        MorningOpportunity.objects.values_list("weather_ids", flat=True).first() or ()
    )
    return weather_ids


def test_one_morning_job_reads_meter_and_weather_once(morning: Morning) -> None:
    morning.hold_previous()
    morning.meter_day(TODAY - 2 * DAY)
    morning.meter_day(TODAY - 3 * DAY)
    morning_version(morning)
    weather_ids = _seal_morning(morning)
    job = morning.job()

    counts: Counter[str] = Counter()
    decoded_ids: list[int] = []
    for name in (
        "select_configuration_meter",
        "meter_configuration_snapshot",
        "_left_out",
        "visible_weather_snapshot",
    ):
        _spy(morning.monkeypatch, inputs, name, counts)

    original_read_weather = inputs.read_weather

    def spy_read_weather(row: HostedRun) -> Any:
        decoded_ids.append(row.pk)
        return original_read_weather(row)

    morning.monkeypatch.setattr(inputs, "read_weather", spy_read_weather)

    with CaptureQueriesContext(connection) as job_queries:
        assert deliver_method_issue(job.pk) is True

    assert set(morning.rows().values_list("status", flat=True)) == {"issued"}
    assert morning.rows().count() == 3
    assert counts["select_configuration_meter"] == 1
    assert counts["meter_configuration_snapshot"] == 1
    assert counts["_left_out"] == 1
    assert counts["visible_weather_snapshot"] == 1
    assert decoded_ids
    assert len(decoded_ids) == len(set(decoded_ids))

    # Compare DB statement count and outputs of history_refusal + two prepares: shared vs unshared.
    site = _site(morning)
    as_of = REFERENCE + TICK
    with CaptureQueriesContext(connection) as unshared_queries:
        unshared_refusal = history_refusal(
            site,
            (TODAY, TOMORROW, AFTER),
            issue.HISTORY_THRESHOLDS,
            as_of=as_of,
            weather_ids=weather_ids,
        )
        unshared_ahead = prepare(
            site, as_of, {}, weather_ids=weather_ids, target_days=(TOMORROW, AFTER)
        )
        unshared_today = prepare(site, as_of, {}, weather_ids=weather_ids, target_days=(TODAY,))

    shared = SharedWork()
    with CaptureQueriesContext(connection) as shared_queries:
        shared_refusal = history_refusal(
            site,
            (TODAY, TOMORROW, AFTER),
            issue.HISTORY_THRESHOLDS,
            as_of=as_of,
            weather_ids=weather_ids,
            shared=shared,
        )
        shared_ahead = prepare(
            site, as_of, {}, weather_ids=weather_ids, target_days=(TOMORROW, AFTER), shared=shared
        )
        shared_today = prepare(
            site, as_of, {}, weather_ids=weather_ids, target_days=(TODAY,), shared=shared
        )

    assert shared_refusal == unshared_refusal
    assert shared_ahead == unshared_ahead
    assert shared_today == unshared_today
    assert (len(unshared_queries), len(shared_queries)) == (24, 11)
    assert len(job_queries) == 64


def test_shared_work_isolates_outage_capacity_configuration_and_weather_differences(
    morning: Morning,
) -> None:
    morning.hold_previous()
    morning.meter_day(TODAY - 2 * DAY)
    morning.meter_day(TODAY - 3 * DAY)
    morning_version(morning)
    weather_ids = _seal_morning(morning)
    as_of = REFERENCE + TICK

    # 1. An outage on TOMORROW gives ahead and today different incident_revision_ids: not shared.
    tomorrow_start, _ = local_day_bounds(TOMORROW, morning.system.region.timezone)
    morning.now = REFERENCE - 2 * DAY
    morning.outage(tomorrow_start + 8 * HOUR, tomorrow_start + 12 * HOUR)
    morning.now = as_of

    counts: Counter[str] = Counter()
    for name in ("select_configuration_meter", "_left_out", "visible_weather_snapshot"):
        _spy(morning.monkeypatch, inputs, name, counts)

    site = _site(morning)
    shared = SharedWork()
    ahead = prepare(
        site, as_of, {}, weather_ids=weather_ids, target_days=(TOMORROW, AFTER), shared=shared
    )
    today = prepare(site, as_of, {}, weather_ids=weather_ids, target_days=(TODAY,), shared=shared)
    assert ahead.manifest["incident_revision_ids"] != today.manifest["incident_revision_ids"]
    assert counts["select_configuration_meter"] == 2
    assert counts["_left_out"] == 2
    assert counts["visible_weather_snapshot"] == 1
    assert ahead == prepare(site, as_of, {}, weather_ids=weather_ids, target_days=(TOMORROW, AFTER))
    assert today == prepare(site, as_of, {}, weather_ids=weather_ids, target_days=(TODAY,))

    # 2. Planned outage: equal capacity shares with history_refusal; a newer capacity does not.
    day_minus_2, _ = local_day_bounds(TODAY - 2 * DAY, morning.system.region.timezone)
    morning.now = day_minus_2 - DAY
    morning.outage(day_minus_2 + 9 * HOUR, day_minus_2 + 11 * HOUR)
    morning.now = as_of

    counts.clear()
    planned_shared = SharedWork()
    history_refusal(
        site,
        (TODAY, TOMORROW, AFTER),
        issue.HISTORY_THRESHOLDS,
        as_of=as_of,
        weather_ids=weather_ids,
        shared=planned_shared,
    )
    same_cap = prepare(
        site,
        as_of,
        {},
        weather_ids=weather_ids,
        target_days=(TOMORROW, AFTER),
        shared=planned_shared,
    )
    assert counts["select_configuration_meter"] == 1
    assert counts["_left_out"] == 1
    assert same_cap == prepare(
        site, as_of, {}, weather_ids=weather_ids, target_days=(TOMORROW, AFTER)
    )

    morning.now = REFERENCE + 30 * MINUTE
    installed = capacity_rows(current_capacity(morning.plant.pk))[0]
    save_capacity(
        WorkspaceMember(morning.system.member),
        morning.system.tenant.pk,
        morning.system.region.pk,
        morning.plant.pk,
        current_capacity(morning.plant.pk).revision,
        Correct(replace(installed, dc_capacity_mw=installed.dc_capacity_mw + 2.0)),
    )
    morning.now = as_of
    other_cap_site = replace(site, capacity=capacity_of(morning.plant))
    assert other_cap_site.capacity.pk != site.capacity.pk
    counts.clear()
    other_cap = prepare(
        other_cap_site,
        as_of,
        {},
        weather_ids=weather_ids,
        target_days=(TOMORROW, AFTER),
        shared=planned_shared,
    )
    assert counts["select_configuration_meter"] == 1
    assert counts["_left_out"] == 1
    assert other_cap == prepare(
        other_cap_site, as_of, {}, weather_ids=weather_ids, target_days=(TOMORROW, AFTER)
    )

    # 3. Unequal weather_ids or as_of must not share visible_weather_snapshot.
    before_weather = counts["visible_weather_snapshot"]
    prepare(
        site,
        as_of,
        {},
        weather_ids=weather_ids[:-1],
        target_days=(TODAY,),
        shared=planned_shared,
    )
    prepare(
        site,
        as_of + MINUTE,
        {},
        weather_ids=weather_ids,
        target_days=(TODAY,),
        shared=planned_shared,
    )
    assert counts["visible_weather_snapshot"] == before_weather + 2

    # 4. Empty meter window, pinned meter_incident_revision_ids and recorded_left_out with shared.
    empty_end = inputs.meter_window(site, None).start
    empty = prepare(
        site,
        as_of,
        {},
        weather_ids=weather_ids,
        target_days=(TODAY,),
        max_meter_end=empty_end,
        meter_incident_revision_ids=[],
        recorded_left_out=LeftOut(),
        shared=planned_shared,
    )
    assert empty.inputs.meter == ()

    # 5. Un-opened code_run: history_refusal sees more configurations than snapshot -> not shared.
    attach(morning.monkeypatch, morning.plant, morning.system.admin, REFERENCE - 4 * DAY)
    current = PlantConfiguration.objects.filter(plant=morning.plant).order_by("-revision").first()
    assert current is not None
    unopened = PlantConfiguration.objects.create(
        plant=morning.plant,
        region=current.region,
        revision=current.revision + 1,
        region_revision=current.region_revision,
        latitude=current.latitude,
        longitude=current.longitude,
        timezone=current.timezone,
        production_start=current.production_start,
        eic="40W0000000999999",
        code_run=current.code_run + 1,
        measurement_basis=current.measurement_basis,
        created_by=morning.system.member,
    )
    PlantConfiguration.objects.filter(pk=unopened.pk).update(created_at=REFERENCE - DAY)
    snap_configs, _ = meter_configuration_snapshot(morning.plant, REFERENCE)
    plain_configs = meter_configurations_at(morning.plant, REFERENCE)
    assert [row.pk for row in plain_configs] != [row.pk for row in snap_configs]

    counts.clear()
    unopened_shared = SharedWork()
    unopened_site = _site(morning)
    history_refusal(
        unopened_site,
        (TODAY, TOMORROW, AFTER),
        issue.HISTORY_THRESHOLDS,
        as_of=as_of,
        weather_ids=weather_ids,
        shared=unopened_shared,
    )
    prepare(
        unopened_site,
        as_of,
        {},
        weather_ids=weather_ids,
        target_days=(TOMORROW, AFTER),
        shared=unopened_shared,
    )
    # 1 for history_refusal (plain configs) and 1 for ahead (snapshot configs): not shared.
    assert counts["select_configuration_meter"] == 2
    # Repeating ahead's prepare DOES hit the snapshot cache (no 3rd call).
    prepare(
        unopened_site,
        as_of,
        {},
        weather_ids=weather_ids,
        target_days=(TOMORROW, AFTER),
        shared=unopened_shared,
    )
    assert counts["select_configuration_meter"] == 2
