from datetime import timedelta

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from pyracast.method_forecasts import background_candidates, kept_past, past_schedule
from pyracast.method_forecasts.background_admission import BackgroundKind, Resource
from pyracast.method_forecasts.background_candidates import (
    Candidate,
    ranked_background_candidates,
    reserve_background_candidate,
)
from pyracast.method_forecasts.models import KeptPast
from pyracast.plants.models import Plant, PlantConfiguration
from pyracast.regions.models import Region
from pyracast.weather_centres.models import CentreRun
from pyracast.weather_centres.runs import morning_run
from tests.support.centre_weather import light_for_today, stored_run
from tests.support.morning import REFERENCE, TICK, Morning, morning_version
from tests.support.morning import morning as morning
from tests.support.refused_tables import application_role as application_role
from tests.support.refused_tables import locked, revoked
from tests.support.shared_correction import SITE

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture(autouse=True)
def silent_kept_past(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(past_schedule, "_last", None)


@pytest.mark.parametrize("denied", [False, True], ids=["locked", "revoked"])
def test_an_unavailable_past_costs_no_attempt_or_day(
    morning: Morning, application_role: None, *, denied: bool
) -> None:
    morning.hold_previous()
    morning_version(morning)
    kept_past.approve(kept_past.begin_judge(morning.plant.pk))
    with (revoked if denied else locked)(KeptPast._meta.db_table):
        morning.cycle(REFERENCE + TICK)
    expected = "denied" if denied else "locked"
    job = morning.job()
    assert (job.status, job.attempts) == ("succeeded", 0)
    assert list(morning.rows().values_list("status", flat=True)) == ["issued"] * 3
    assert [row.diagnostics.get("past") for row in morning.rows()] == [expected] * 3


def _add_plants(morning: Morning, count: int) -> list[Plant]:
    source = morning.plant.current_configuration
    assert source
    regions = Region.objects.bulk_create(
        [
            Region(
                tenant=morning.plant.region.tenant,
                name=f"site{i}",
                latitude=35 + i / 100,
                longitude=32,
                timezone="Europe/Istanbul",
                status="approved",
                approved_revision=1,
                approved_at=REFERENCE,
            )
            for i in range(count)
        ]
    )
    plants = Plant.objects.bulk_create([Plant(region=r, name=r.name) for r in regions])
    configs = PlantConfiguration.objects.bulk_create(
        [
            PlantConfiguration(
                plant=p,
                region=r,
                revision=1,
                region_revision=1,
                latitude=r.latitude,
                longitude=r.longitude,
                timezone=r.timezone,
                production_start=source.production_start,
                created_by=source.created_by,
            )
            for p, r in zip(plants, regions, strict=True)
        ]
    )
    for plant, configuration in zip(plants, configs, strict=True):
        plant.current_configuration = configuration
    Plant.objects.bulk_update(plants, ["current_configuration"])
    return plants


def test_early_readings_cannot_give_the_same_five_plants_every_turn(morning: Morning) -> None:
    plants = [morning.plant, *_add_plants(morning, 5)]
    now = REFERENCE.replace(hour=0, minute=0)
    morning.monkeypatch.setattr(timezone, "now", lambda: now)
    for plant in plants[:5]:
        assert kept_past.judge_due(plant.pk, now)
        kept_past.approve(kept_past.begin_judge(plant.pk))
    assert not kept_past.judge_due(plants[5].pk, now)
    now += timedelta(days=1)
    assert not kept_past.judge_due(plants[0].pk, now)
    assert kept_past.judge_due(plants[5].pk, now)
    kept_past.approve(kept_past.begin_judge(plants[5].pk))
    assert kept_past.judge_due(plants[0].pk, now)
    # From the full look of the morning on any plant may take a place that is left.
    assert not kept_past.judge_due(plants[1].pk, now)
    assert kept_past.judge_due(plants[1].pk, now.replace(hour=2))


def test_five_plants_are_judged_a_day_and_a_plant_counts_once(morning: Morning) -> None:
    morning.now = REFERENCE
    for plant in (1, 1, 2, 3, 4, 5, 6):
        kept_past.approve(kept_past.begin_judge(plant))
    assert sorted(kept_past._samples(REFERENCE).values()) == [1, 2, 3, 4, 5]
    assert kept_past.last_judged() == 6


def test_a_locked_past_is_woken_and_chosen_at_the_next_turn(
    morning: Morning, caplog: pytest.LogCaptureFixture
) -> None:
    now = REFERENCE.replace(hour=2, minute=0)
    morning.now = now
    morning.monkeypatch.setattr(past_schedule, "_last", None)

    def chosen() -> list[Candidate]:
        found = ranked_background_candidates(now, Resource.COMPUTATION)
        return [one for one in found if one.kind == BackgroundKind.KEPT_PAST]

    with locked(KeptPast._meta.db_table):
        past_schedule.wake(now)
        assert "past_wake_unavailable" in caplog.messages
        assert chosen() == []
    past_schedule.wake(now)
    (candidate,) = chosen()
    KeptPast.objects.update(due_at=None)
    past_schedule.wake(now)
    assert not past_schedule.waiting(now).exists()  # Once a minute is enough.
    KeptPast.objects.update(due_at=now)
    with locked(KeptPast._meta.db_table):
        assert not reserve_background_candidate(candidate, now)
    assert not reserve_background_candidate(candidate, REFERENCE)
    assert reserve_background_candidate(candidate, now)


@pytest.mark.parametrize(("transition", "future"), [(False, False), (True, False), (False, True)])
def test_past_work_skips_dual_days_without_losing_an_adjacent_tracker(
    morning: Morning, *, transition: bool, future: bool
) -> None:
    from pyracast.plants.capacity import Row, assumed_array_for_mounting, record_capacity
    from pyracast.plants.models import CapacityOrigin
    from tests.support.method_issues import HISTORY_FROM, TRACKING_ARRAYS, capacity_of
    from tests.support.morning import AFTER

    rows = [Row(1, HISTORY_FROM, 76, 100, arrays=(assumed_array_for_mounting("dual_axis"),))]
    if transition:
        rows.append(Row(2, AFTER, 76, 100, arrays=TRACKING_ARRAYS))
    record_capacity(
        morning.plant,
        tuple(rows),
        actor=morning.system.admin,
        origin=CapacityOrigin.PLATFORM,
        recorded_at=REFERENCE + timedelta(days=1 if future else -1),
        revision=capacity_of(morning.plant).revision + 1,
    )
    past_schedule.fleet_look(REFERENCE, None)
    assert KeptPast.objects.filter(plant=morning.plant, due_at=REFERENCE).exists() is (
        transition or future
    )


def test_one_statement_wakes_five_hundred_and_ten_plants(morning: Morning) -> None:
    _add_plants(morning, 509)
    early = REFERENCE.replace(hour=2, minute=0)
    minute = timedelta(minutes=1)
    for now, expected in [(early, 510), (early + minute, 0), (early + timedelta(hours=3), 510)]:
        with CaptureQueriesContext(connection) as queries:
            past_schedule.fleet_look(now, now - minute)
        assert len(queries) == 1
        assert KeptPast.objects.filter(due_at=now).count() == expected
        KeptPast.objects.update(due_at=None)
    assert not past_schedule.available(REFERENCE - timedelta(minutes=10))
    assert not past_schedule.available(REFERENCE + timedelta(minutes=39))
    assert past_schedule.available(REFERENCE + timedelta(minutes=40, seconds=1))


def test_yesterday_wakes_the_plant_before_the_full_look(morning: Morning) -> None:
    early = REFERENCE.replace(hour=0, minute=0)
    minute = timedelta(minutes=1)
    past_schedule.fleet_look(early, None)
    assert not KeptPast.objects.exists()
    morning.monkeypatch.setattr(timezone, "now", lambda: early + minute)
    morning.meter_day(early.date() - timedelta(days=1))
    past_schedule.fleet_look(early + minute, early)
    row = KeptPast.objects.get(plant=morning.plant)
    assert row.due_at == early + minute
    assert row.prepared_at is None
    KeptPast.objects.update(due_at=None)
    past_schedule.fleet_look(early + minute * 2, early + minute)
    assert not KeptPast.objects.filter(due_at__isnull=False).exists()
    KeptPast.objects.all().delete()
    past_schedule.fleet_look(early + minute * 3, early + minute * 2)
    assert KeptPast.objects.get(plant=morning.plant).due_at == early + minute * 3


def test_a_plant_whose_history_arrives_has_one_turn_an_hour(morning: Morning) -> None:
    now = REFERENCE.replace(hour=0, minute=30)
    minute = timedelta(minutes=1)
    morning.now = now
    morning.meter_day(now.date() - timedelta(days=1))
    row = KeptPast.objects.create(
        plant=morning.plant,
        target_date=now.date() + timedelta(days=1),
        members=kept_past.members_key(past_schedule.WITH_CENTRES),
        lease_expires_at=now + 10 * minute,
    )
    past_schedule.fleet_look(now, now - minute)
    row.refresh_from_db()
    assert row.due_at == now
    KeptPast.objects.update(lease_expires_at=None, finished_at=now - 10 * minute)
    past_schedule.fleet_look(now, now - minute)
    row.refresh_from_db()
    assert row.due_at == now + 50 * minute
    KeptPast.objects.update(finished_at=now - 61 * minute)
    past_schedule.fleet_look(now, now - minute)
    row.refresh_from_db()
    assert row.due_at == now
    full = REFERENCE.replace(hour=2, minute=0)
    KeptPast.objects.update(finished_at=full - minute)
    past_schedule.fleet_look(full, full - minute)
    row.refresh_from_db()
    assert row.due_at == full


def test_tomorrow_is_prepared_before_past_days_and_after_files(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    work = [
        Candidate(BackgroundKind.PRODUCTION_IMPORT, 1, 0),
        Candidate(BackgroundKind.PAST_DAY, 2, 2),
        Candidate(BackgroundKind.PAST_DAY, 3, 2),
    ]
    monkeypatch.setattr(background_candidates, "_next_past", lambda _: 9)
    ranked = background_candidates._with_kept_past(REFERENCE, work)
    assert [(one.kind, one.job_id) for one in ranked] == [
        (BackgroundKind.PRODUCTION_IMPORT, 1),
        (BackgroundKind.KEPT_PAST, 9),
        (BackgroundKind.PAST_DAY, 2),
        (BackgroundKind.PAST_DAY, 3),
    ]
    alone = background_candidates._with_kept_past(REFERENCE, work[:1])
    assert [one.kind for one in alone][-1] == BackgroundKind.KEPT_PAST


def test_light_that_only_renewed_its_day_wakes_no_past(morning: Morning) -> None:
    early = REFERENCE.replace(hour=2, minute=0)
    minute = timedelta(minutes=1)
    run = morning_run(early.date())
    past_schedule.fleet_look(early, None)
    KeptPast.objects.update(due_at=None)
    morning.monkeypatch.setattr(timezone, "now", lambda: early + minute)

    def stored(row: CentreRun) -> None:
        row.published_at = row.read_at = early + minute
        row.save()

    stored(light_for_today(SITE, run, 0.5))
    past_schedule.fleet_look(early + minute, early)
    assert KeptPast.objects.get(plant=morning.plant).due_at is None
    stored(stored_run(SITE, run, 0.5))
    past_schedule.fleet_look(early + minute, early)
    assert KeptPast.objects.get(plant=morning.plant).due_at == early + minute
