"""PostgreSQL tests: what a forecast for a market closing may read of the weather."""

import json
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from hashlib import sha256

import pytest
from django.conf import LazySettings
from django.contrib import admin
from django.utils import timezone

from pyracast.forecast_method.contract import Member
from pyracast.hosted_weather.models import HostedRun
from pyracast.hosted_weather.points import coordinate_decimal
from pyracast.method_forecasts import kept_light
from pyracast.method_forecasts.centre_weather import SourceReading, pins_of, read_source
from pyracast.method_forecasts.gate import Closing, runs_for_target
from pyracast.method_forecasts.inputs import (
    closing_at,
    prepared_together,
    recorded_call,
    recorded_inputs_match,
)
from pyracast.method_forecasts.pass_work import PassWork
from pyracast.method_forecasts.plan_replay import verified_plan_replays
from pyracast.method_forecasts.refresh import recorded
from pyracast.method_forecasts.retrospective import day_ahead_slot
from pyracast.method_forecasts.retrospective_runtime import compute_retrospective
from pyracast.plants.models import MethodIssue, MethodIssueStatus, Plant, PlantMethodFacts
from pyracast.plants.plan_source import MarketGate, gate_window
from pyracast.platform_admin.records import MethodIssueAdmin
from pyracast.weather_centres import reads
from pyracast.weather_centres.models import CentreRun, CentreRunState
from pyracast.weather_centres.runs import (
    Run,
    Source,
    bid_run,
    cloud_run,
    ensemble_run,
    evening_run,
    last_look,
    later_runs,
    morning_run,
    weathernext_runs,
)
from tests.support import morning_history
from tests.support.centre_weather import keep, stored_run, weather_hour
from tests.support.clouded_morning import SITE, clouded_plant
from tests.support.country_weather import keep_country_run
from tests.support.hosted_weather import seed_hosted_run
from tests.support.invariants import stored_again
from tests.support.method_issues import capacity_of
from tests.support.morning_history import DAY, HOUR, REFERENCE, TODAY

pytestmark = pytest.mark.django_db(transaction=True)

TICK = timedelta(microseconds=1)
MORNING = day_ahead_slot(TODAY).slot_at
SALE = gate_window(MarketGate.SALE, TODAY).deadline
PLAN = gate_window(MarketGate.PLAN, TODAY).deadline
MIDNIGHT = datetime.combine(TODAY - DAY, time(), UTC)
EVENING = MIDNIGHT - 6 * HOUR


@pytest.fixture(autouse=True)
def _nothing_is_kept() -> Iterator[None]:
    reads._clear_point_cache()
    kept_light._runs.clear()
    kept_light._bytes = 0
    yield
    reads._clear_point_cache()


def _keep_for_today(run: Run, *, published_at: datetime, share: float = 0.7) -> CentreRun:
    """A daytime run, which is stored for the next day too although it belongs to the day after."""
    row = stored_run(SITE, run, share)
    row.day, row.published_at = TODAY, published_at
    row.save(force_insert=True)
    return row


def _read(source: Source, closes: datetime = SALE, known_at: datetime = REFERENCE) -> SourceReading:
    return read_source(source, SITE, TODAY, TODAY, known_at=known_at, published_before=closes)


def _starts(reading: SourceReading) -> list[datetime]:
    return [run.starts_at for run in reading.runs]


def test_a_run_published_at_the_closing_is_not_read_for_it() -> None:
    night = bid_run(TODAY)
    _, bid = keep(SITE, weathernext_runs(TODAY)[0], night)
    after = _keep_for_today(later_runs(TODAY)[1], published_at=SALE)

    assert _starts(_read(Source.WEATHERNEXT)) == [night.starts_at]
    assert _starts(_read(Source.WEATHERNEXT, SALE + TICK)) == [after.starts_at]

    # The point is known by now, and the chosen row changes before it is unpacked: the target is
    # chosen again.
    again = _read(Source.WEATHERNEXT)
    CentreRun.objects.filter(pk=bid.pk).update(seconds=1)
    assert TODAY in again.by_day
    assert _starts(again) == [night.starts_at]


def test_a_run_that_we_kept_late_is_read_once_we_hold_it() -> None:
    dawn, bid = keep(SITE, weathernext_runs(TODAY)[0], bid_run(TODAY))
    CentreRun.objects.filter(pk=bid.pk).update(read_at=REFERENCE)

    assert _starts(_read(Source.WEATHERNEXT)) == [bid.starts_at]
    assert _starts(_read(Source.WEATHERNEXT, known_at=REFERENCE - TICK)) == [dawn.starts_at]


def test_a_late_run_leaves_its_place_to_the_one_before_or_a_gap() -> None:
    evening, morning = keep(SITE, evening_run(TODAY), morning_run(TODAY))
    CentreRun.objects.filter(pk=morning.pk).update(published_at=SALE)
    assert _starts(_read(Source.MET_OFFICE)) == [evening.starts_at]

    # What was in time for the morning is not read for a closing before it.
    (ensemble,) = keep(SITE, ensemble_run(TODAY))
    assert ensemble.published_at is not None
    assert ensemble.published_at < last_look(TODAY)
    assert _read(Source.ENSEMBLE, ensemble.published_at).runs == []


@pytest.mark.parametrize("closes", [SALE, PLAN])
def test_the_hosted_runs_of_a_closing_are_those_of_a_live_round(closes: datetime) -> None:
    def runs(member: Member, closing: Closing | None = None) -> tuple[datetime, ...]:
        return runs_for_target(member, MORNING, TODAY, closing)

    closing = Closing(closes)
    for member in (Member.IFS025, Member.AIFS025):
        assert runs(member)[0] == EVENING
        assert runs(member, closing) == (MIDNIGHT, *runs(member))
    for member in (Member.ICON_GLOBAL, Member.GFS):
        assert runs(member, closing) == runs(member)
        assert runs(member)[0] == MIDNIGHT

    late = Closing(closes, {(Member.IFS025, MIDNIGHT): closes, (Member.GFS, MIDNIGHT): closes})
    assert runs(Member.IFS025, late) == runs(Member.IFS025)
    assert runs(Member.GFS, late) == runs(Member.GFS)[1:]
    # The usual lag of IFS is eight hours.
    assert MIDNIGHT not in runs(Member.IFS025, Closing(MIDNIGHT + 8 * HOUR))
    assert MIDNIGHT in runs(Member.IFS025, Closing(MIDNIGHT + 8 * HOUR + TICK))


def test_a_closing_knows_each_recorded_publication_from_its_earliest_record() -> None:
    def seen(source: Source, starts_at: datetime, after: timedelta) -> None:
        CentreRunState.objects.create(
            source=source, starts_at=starts_at, first_seen_at=starts_at + after
        )

    keep_country_run(Run(Source.IFS, MIDNIGHT))
    seen(Source.IFS, MIDNIGHT, 10 * HOUR)
    seen(Source.AIFS, MIDNIGHT, 9 * HOUR)
    # Written again, or first asked for, days later: when it came is not known.
    seen(Source.AIFS, EVENING, 2 * DAY)
    keep_country_run(Run(Source.IFS, EVENING))
    CentreRun.objects.create(
        source=Source.ICON,
        starts_at=MIDNIGHT,
        day=TODAY,
        road="dwd",
        published_at=MIDNIGHT + 6 * HOUR,
        first_seen_at=MIDNIGHT + 7 * HOUR,
        read_at=MIDNIGHT + 7 * HOUR,
        sha256="0" * 64,
        content=b"",
    )
    seen(Source.IFS, SALE, HOUR)

    closing = closing_at(SALE)

    assert closing.published == {
        (Member.IFS025, MIDNIGHT): MIDNIGHT + 7 * HOUR,
        (Member.AIFS025, MIDNIGHT): MIDNIGHT + 9 * HOUR,
        (Member.IFS025, EVENING): EVENING + 7 * HOUR,
        (Member.ICON_GLOBAL, MIDNIGHT): MIDNIGHT + 6 * HOUR,
    }
    stored = json.loads(json.dumps(closing.record()))
    assert Closing.recorded(stored) == closing
    assert Closing.recorded({}) is None


def _hosted_run(member: Member, starts_at: datetime, *, two_days_lead: bool = False) -> HostedRun:
    """The newer a run, the darker it is."""
    factor = morning_history.MODEL_FACTORS[member.value] * (1 if starts_at == EVENING else 0.8)
    hours = 24 if two_days_lead else 72
    samples = [weather_hour(SITE, starts_at + hour * HOUR, factor) for hour in range(hours)]
    ghi, dni, dhi, temperature, wind = (list(column) for column in zip(*samples, strict=True))
    return seed_hosted_run(
        model=member,
        kind="fixed_48h" if two_days_lead else "single_run",
        first_hour=starts_at,
        run_time=None if two_days_lead else starts_at,
        hour_count=hours,
        latitude=coordinate_decimal(SITE.latitude),
        longitude=coordinate_decimal(SITE.longitude),
        mode="paid",
        cell_latitude=SITE.latitude,
        cell_longitude=SITE.longitude,
        elevation_m=SITE.altitude_m,
        ghi=ghi,
        dni=dni,
        dhi=dhi,
        temperature_2m=temperature,
        wind_speed_10m=wind,
        request={},
        sha256=sha256(f"{member.value}{starts_at}".encode()).hexdigest(),
        fetched_at=REFERENCE - HOUR,
    )


@pytest.fixture
def plant(monkeypatch: pytest.MonkeyPatch, settings: LazySettings) -> Plant:
    _, plant = clouded_plant(monkeypatch, settings, 181)
    monkeypatch.setattr(timezone, "now", lambda: REFERENCE)
    keep(SITE, evening_run(TODAY), *weathernext_runs(TODAY))
    for member in Member:
        _hosted_run(member, MIDNIGHT)
    for member in (Member.IFS025, Member.AIFS025):
        _hosted_run(member, EVENING)
    return plant


def _calculated(
    plant: Plant, closes: datetime | None, shared: PassWork | None = None, day: date = TODAY
) -> MethodIssue:
    facts = PlantMethodFacts.objects.get(plant=plant)
    result = compute_retrospective(
        plant,
        facts,
        capacity_of(plant),
        day_ahead_slot(day).slot_at,
        REFERENCE,
        lambda: 0,
        shared,
        weather_until=closes,
    )
    (row,) = result.rows
    assert row.status == MethodIssueStatus.ISSUED
    return row


def _hosted(row: MethodIssue) -> dict[Member, datetime]:
    runs = row.inputs["target_runs"].items()
    return {Member(name): datetime.fromisoformat(run["initialised_at"]) for name, run in runs}


def test_each_closing_of_a_past_day_has_its_own_weather_and_is_replayed_with_it(
    plant: Plant,
) -> None:
    bid = _keep_for_today(bid_run(TODAY), published_at=SALE + HOUR, share=0.3)
    CentreRunState.objects.create(source=Source.IFS, starts_at=MIDNIGHT, first_seen_at=SALE + HOUR)

    work = PassWork(plant.pk)
    morning = _calculated(plant, None, work)
    sale, plan = (_calculated(plant, closes, work) for closes in (SALE, PLAN))

    dawn = weathernext_runs(TODAY)[0].starts_at
    weathernext = [
        row.inputs["centre_runs"]["target"]["weathernext"]["starts_at"]
        for row in (morning, sale, plan)
    ]
    assert weathernext == [at.isoformat() for at in (dawn, dawn, bid.starts_at)]
    assert _hosted(morning) == {
        Member.ICON_GLOBAL: MIDNIGHT,
        Member.GFS: MIDNIGHT,
        Member.IFS025: EVENING,
        Member.AIFS025: EVENING,
    }
    assert _hosted(sale) == _hosted(morning) | {Member.AIFS025: MIDNIGHT}
    assert _hosted(plan) == dict.fromkeys(Member, MIDNIGHT)
    assert len({json.dumps(row.steps) for row in (morning, sale, plan)}) == 3
    # The corrections learn from the same mornings.
    assert len({row.inputs["history_sha256"] for row in (morning, sale, plan)}) == 1
    assert not {"weather_until", "weather_published"} & morning.inputs.keys()
    assert morning.inputs["centre_runs"]["target"]["weathernext"].keys() == {
        "id",
        "starts_at",
        "road",
        "sha256",
    }

    # What is learnt of a run later changes neither the replay nor its check.
    CentreRunState.objects.update(first_seen_at=MIDNIGHT + HOUR)
    CentreRun.objects.filter(pk=bid.pk).update(read_at=MIDNIGHT)
    assert _hosted(_calculated(plant, SALE)) == dict.fromkeys(Member, MIDNIGHT)
    for row in (morning, sale, plan):
        stored_again(row)
        row.refresh_from_db()
        assert recorded_inputs_match(row, recorded_call(row).prepare())
        assert row.pk in verified_plan_replays(plant.pk, {row.pk})
        MethodIssue.objects.filter(pk=row.pk).delete()
    assert [len(group) for group in prepared_together([sale, plan, sale])] == [2, 1]


@pytest.fixture
def lacking() -> Member | None:
    return None


@pytest.fixture
def before_named_runs(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings, lacking: Member | None
) -> Plant:
    """ECMWF's runs and, of the other models, the days around at two days' lead."""
    _, plant = clouded_plant(monkeypatch, settings, 181)
    monkeypatch.setattr(timezone, "now", lambda: REFERENCE)
    keep(SITE, *(run for day in (TODAY - DAY, TODAY) for run in weathernext_runs(day)))
    for offset in (-1, 0, 1):
        day = datetime.combine(TODAY + offset * DAY, time(), UTC)
        for member in (Member.ICON_GLOBAL, Member.GFS):
            _hosted_run(member, day, two_days_lead=True)
        for member in (Member.IFS025, Member.AIFS025):
            if (member, day - DAY) != (lacking, MIDNIGHT):
                _hosted_run(member, day - DAY)
    return plant


def test_a_day_before_named_runs_reads_its_two_days_lead_and_says_so(
    before_named_runs: Plant,
) -> None:
    plant, work = before_named_runs, PassWork(before_named_runs.pk)
    rows = {}
    for day in (TODAY, TODAY - DAY):
        closes = gate_window(MarketGate.SALE, day).deadline
        rows[day] = _calculated(plant, closes, work, day)
        assert _calculated(plant, closes, None, day).inputs == rows[day].inputs
        runs = rows[day].inputs["target_runs"]
        first_hour = datetime.combine(day, time(), UTC)
        for member in (Member.ICON_GLOBAL, Member.GFS):
            held = HostedRun.objects.get(model=member, kind="fixed_48h", first_hour=first_hour)
            assert runs[member] == {"id": held.pk, "sha256": held.sha256, "kind": "fixed_48h"}
        ecmwf = {runs[member]["initialised_at"] for member in (Member.IFS025, Member.AIFS025)}
        assert ecmwf == {(first_hour - DAY).isoformat()}
        # What is learnt has the shorter lead.
        learnt = recorded_call(rows[day]).prepare().inputs.history
        assert {run.kind for run in learnt if run.member == Member.GFS} == {"fixed_24h"}

    for row in rows.values():
        stored_again(row)
        row.refresh_from_db()
        assert recorded_inputs_match(row, recorded_call(row).prepare())
        assert row.pk in verified_plan_replays(plant.pk, {row.pk})
        assert recorded(row.inputs).keys() & set(Member) == {Member.IFS025, Member.AIFS025}
        shown = MethodIssueAdmin(MethodIssue, admin.site).weather_runs(row)
        assert "gfs_global: two days ahead, icon_global: two days ahead" in shown


@pytest.mark.parametrize("lacking", [Member.IFS025])
def test_a_day_before_named_runs_reads_the_run_before_one_that_our_copy_lacks(
    before_named_runs: Plant,
) -> None:
    row = _calculated(before_named_runs, SALE)
    assert row.status == MethodIssueStatus.ISSUED
    runs = row.inputs["target_runs"]
    assert runs.keys() == {Member.ICON_GLOBAL, Member.GFS, Member.IFS025, Member.AIFS025}
    assert runs[Member.IFS025]["initialised_at"] == (MIDNIGHT - DAY).isoformat()
    assert runs[Member.AIFS025]["initialised_at"] == MIDNIGHT.isoformat()
    stored_again(row)
    assert row.pk in verified_plan_replays(before_named_runs.pk, {row.pk})


def test_two_days_lead_serves_no_live_forecast_and_no_closing_that_it_came_after(
    before_named_runs: Plant,
) -> None:
    ecmwf = {Member.IFS025, Member.AIFS025}
    assert _calculated(before_named_runs, None).inputs["target_runs"].keys() == ecmwf
    row = _calculated(before_named_runs, SALE)
    CentreRunState.objects.create(
        source=Source.GFS, starts_at=MIDNIGHT - 6 * HOUR, first_seen_at=SALE
    )
    late = _calculated(before_named_runs, SALE).inputs
    assert late["target_runs"].keys() == ecmwf | {Member.ICON_GLOBAL}
    row.inputs = row.inputs | {"weather_published": late["weather_published"]}
    stored_again(row)
    assert not verified_plan_replays(before_named_runs.pk, {row.pk})


def test_a_run_that_came_after_a_closing_does_not_teach_it_either(plant: Plant) -> None:
    """The day before is learnt from the run of the morning before it, which came late here."""
    late, yesterday = MIDNIGHT - DAY, TODAY - DAY
    for starts_at in (late, late - DAY):
        _hosted_run(Member.GFS, starts_at)
    seen = CentreRunState.objects.create(
        source=Source.GFS, starts_at=late, first_seen_at=SALE + HOUR
    )
    work = PassWork(plant.pk)
    morning = _calculated(plant, None, work)
    sale, plan = (_calculated(plant, closes, work) for closes in (SALE, PLAN))

    def learnt(row: MethodIssue) -> list[datetime | None]:
        history = recorded_call(row).prepare().inputs.history
        return [
            run.initialised_at
            for run in history
            if (run.member, run.day) == (Member.GFS, yesterday)
        ]

    CentreRunState.objects.filter(pk=seen.pk).update(first_seen_at=late + HOUR)
    for row, run in ((morning, late), (sale, late - DAY), (plan, late)):
        stored_again(row)
        row.refresh_from_db()
        assert learnt(row) == [run]
        assert recorded_inputs_match(row, recorded_call(row).prepare())
        MethodIssue.objects.filter(pk=row.pk).delete()
    assert sale.inputs["history_sha256"] != plan.inputs["history_sha256"]
    assert morning.inputs["history_sha256"] == plan.inputs["history_sha256"]


def test_the_check_refuses_weather_from_after_the_closing(plant: Plant) -> None:
    row = _calculated(plant, SALE)
    weathernext = row.inputs["centre_runs"]["target"]["weathernext"]
    assert datetime.fromisoformat(weathernext["published_at"]) < SALE

    def accepted(**changed: object) -> bool:
        kept = row.inputs
        row.inputs = kept | changed
        stored_again(row)
        verified = verified_plan_replays(plant.pk, {row.pk})
        MethodIssue.objects.filter(pk=row.pk).delete()
        row.inputs = kept
        return bool(verified)

    assert accepted()
    late = {"weathernext": weathernext | {"published_at": SALE.isoformat()}}
    assert not accepted(centre_runs=row.inputs["centre_runs"] | {"target": late})
    known = {"lags": 1, "runs": {Member.GFS: {MIDNIGHT.isoformat(): SALE.isoformat()}}}
    assert not accepted(weather_published=known)


def test_an_archived_run_counts_from_its_usual_arrival_and_says_so() -> None:
    (dawn,) = keep(SITE, weathernext_runs(TODAY)[0])
    written_at = datetime(2026, 8, 26, tzinfo=UTC).isoformat()
    CentreRun.objects.filter(pk=dawn.pk).update(layout=dawn.layout | {"written_at": written_at})
    pins = pins_of([_read(Source.WEATHERNEXT)], TODAY, with_publication=True)
    target = pins["target"]
    assert isinstance(target, dict)
    assert dawn.published_at is not None
    assert target["weathernext"] == {
        "id": dawn.pk,
        "starts_at": dawn.starts_at.isoformat(),
        "road": "google",
        "sha256": dawn.sha256,
        "published_at": dawn.published_at.isoformat(),
        "written_at": written_at,
    }


def test_layers_read_later_are_late_where_another_point_saw_their_run_late() -> None:
    (clouds,) = keep(SITE, cloud_run(TODAY))
    again = SALE + 200 * DAY
    CentreRun.objects.filter(pk=clouds.pk).update(published_at=again, read_at=again)
    elsewhere = stored_run(replace(SITE, latitude=SITE.latitude + 1), cloud_run(TODAY), 0.5)
    elsewhere.part = 1

    def recorded(published_at: datetime) -> SourceReading:
        elsewhere.published_at = published_at
        elsewhere.save()
        return _read(Source.CLOUD_LAYERS, known_at=again)

    assert _starts(recorded(SALE - TICK)) == [clouds.starts_at]
    assert recorded(SALE).runs == []


def test_layers_dated_by_our_own_later_reading_count_from_their_usual_arrival() -> None:
    """Cut for the past, they carry the time at which we read them and no publication."""
    (clouds,) = keep(SITE, cloud_run(TODAY))
    again = SALE + 200 * DAY

    def dated(published_at: datetime) -> SourceReading:
        CentreRun.objects.filter(pk=clouds.pk).update(published_at=published_at, read_at=again)
        return _read(Source.CLOUD_LAYERS, known_at=again)

    # Hours late is late; no source publishes days late.
    assert dated(SALE).runs == []

    reading = dated(again)
    assert _starts(reading) == [clouds.starts_at]
    assert TODAY in reading.by_day
    # The point is known by now, and the row is chosen again before it is unpacked.
    warm = _read(Source.CLOUD_LAYERS, known_at=again)
    CentreRun.objects.filter(pk=clouds.pk).update(seconds=1)
    assert TODAY in warm.by_day

    target = pins_of([reading], TODAY, with_publication=True)["target"]
    assert isinstance(target, dict)
    pin = target["cloud_layers"]
    assert clouds.starts_at < datetime.fromisoformat(pin["published_at"]) < SALE
    assert pin["written_at"] == again.isoformat()


@pytest.mark.parametrize("delay", [-TICK, timedelta()])
def test_intraday_reads_the_near_hours_only_before_its_closing(
    plant: Plant, delay: timedelta
) -> None:
    import numpy as np

    from pyracast.method_forecasts import intraday
    from pyracast.method_forecasts.retrospective_runtime import past_weather_site
    from pyracast.openmeteo.access import Mode
    from pyracast.weather_centres.models import WeatherNextRenewal
    from pyracast.weather_centres.reading.weathernext_files import BOX_SHAPE
    from tests.support.centre_weather import weathernext_light

    closing = MIDNIGHT + DAY + timedelta(hours=3, minutes=35)
    evening = MIDNIGHT + 18 * HOUR
    light = weathernext_light(SITE, TODAY, 0.6).astype("<f4")
    WeatherNextRenewal.objects.create(
        starts_at=evening,
        day=TODAY,
        published_at=closing + delay,
        first_seen_at=REFERENCE,
        versions=["v"] * 24,
        content=np.broadcast_to(light[:, None, None], BOX_SHAPE).tobytes(),
    )
    shared = PassWork(plant.pk)
    parent = _calculated(plant, SALE, shared)
    assert parent.configuration
    site = past_weather_site(
        plant,
        parent.facts,
        parent.capacity,
        MORNING,
        Mode.PAID,
        parent.configuration.measurement_basis,
    )
    look = intraday.calculate(parent, site, REFERENCE, lambda: 0, shared)
    if delay:
        assert (
            look["inputs"]["centre_runs"]["target"]["weathernext"]["starts_at"]
            == evening.isoformat()
        )
        assert look["inputs"]["meter_known_by"] == parent.inputs["meter_known_by"]
    else:
        assert look == {}
    _hosted_run(Member.AIFS025, evening)
    _hosted_run(Member.IFS025, evening)
    CentreRunState.objects.create(source=Source.IFS, starts_at=evening, first_seen_at=closing)
    newer = intraday.calculate(parent, site, REFERENCE, lambda: 0, PassWork(plant.pk))
    assert newer["inputs"]["target_runs"][Member.AIFS025]["initialised_at"] == evening.isoformat()
    assert newer["inputs"]["target_runs"][Member.IFS025]["initialised_at"] == MIDNIGHT.isoformat()
    assert (
        len(CentreRun.objects.filter(day=TODAY, source=Source.WEATHERNEXT, starts_at=evening)) == 1
    )


@pytest.mark.parametrize("gap", ["complete", "late", "zero"])
def test_a_look_takes_only_complete_yesterday_already_on_file(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings, gap: str
) -> None:
    from pyracast.method_forecasts import intraday
    from pyracast.method_forecasts.retrospective_runtime import past_weather_site
    from pyracast.openmeteo.access import Mode
    from pyracast.plants import present_version
    from tests.support import clouded_morning

    closing = MIDNIGHT + DAY + timedelta(hours=3, minutes=35)
    monkeypatch.setattr(clouded_morning, "REFERENCE", closing + HOUR - TICK)
    monkeypatch.setattr(present_version, "TODAY_KNOWS_YESTERDAY", True)
    owner, held = clouded_plant(monkeypatch, settings, 65, last_read=TODAY - 2 * DAY)
    monkeypatch.setattr(timezone, "now", lambda: closing if gap == "late" else closing - TICK)
    morning_history.seed_meter_days(
        held,
        owner,
        TODAY - DAY,
        TODAY,
        share=lambda at: (
            0 if gap == "zero" and at.hour == 10 else clouded_morning.share_of_light(at)
        ),
    )
    monkeypatch.setattr(timezone, "now", lambda: REFERENCE)
    keep(SITE, evening_run(TODAY), *weathernext_runs(TODAY))
    for member in Member:
        _hosted_run(member, MIDNIGHT)
    _hosted_run(Member.IFS025, MIDNIGHT + 18 * HOUR)
    parent = _calculated(held, SALE)
    assert parent.configuration
    site = past_weather_site(
        held,
        parent.facts,
        parent.capacity,
        MORNING,
        Mode.PAID,
        parent.configuration.measurement_basis,
    )
    inputs = intraday.calculate(parent, site, REFERENCE, lambda: 0, None)["inputs"]
    assert inputs["calculation"].get("read_through") == (
        (TODAY - DAY).isoformat() if gap == "complete" else None
    )
    if gap == "complete":
        assert inputs["meter_known_by"] == (closing - TICK).isoformat()


def test_a_plant_joining_later_takes_only_readable_near_light_at_its_point() -> None:
    import numpy as np

    from pyracast.weather_centres.collection import keep_past_renewal
    from pyracast.weather_centres.models import WeatherNextRenewal
    from pyracast.weather_centres.reading.weathernext_files import BOX_SHAPE
    from tests.support.centre_weather import weathernext_light

    day = date(2026, 1, 2)
    start = datetime(2026, 1, 1, 18, tzinfo=UTC)
    written = datetime(2026, 8, 26, tzinfo=UTC)
    near = WeatherNextRenewal.objects.create(
        starts_at=start,
        day=day,
        published_at=written,
        first_seen_at=REFERENCE,
        versions=["v"] * 24,
        content=b"bad",
    )
    point = (SITE.latitude, SITE.longitude)
    keep_past_renewal(day, point, REFERENCE)
    near.content = np.zeros(BOX_SHAPE, "<f4").tobytes()
    near.save()
    keep_past_renewal(day, point, REFERENCE)
    assert not CentreRun.objects.exists()
    light = weathernext_light(SITE, day, 0.6).astype("<f4")
    near.content = np.broadcast_to(light[:, None, None], BOX_SHAPE).tobytes()
    near.save()
    keep_past_renewal(day, point, REFERENCE)
    row = CentreRun.objects.get()
    assert row.published_at == start + 8 * HOUR
    assert row.layout["written_at"] == written.isoformat()
