"""A day read after later ones of its request, against the same day read alone."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta

import numpy as np
import pytest
from django.utils import timezone

from pyracast.accounts.authorization import Member as WorkspaceMember
from pyracast.forecast_method.contract import Member, Site
from pyracast.incidents.models import PlantIncident
from pyracast.incidents.operations import create_incidents
from pyracast.local_time import local_day_bounds
from pyracast.metering.models import EpiasConnection, MeterEdition, MeterWithdrawal
from pyracast.method_forecasts.centre_weather import read_source
from pyracast.method_forecasts.inputs import Prepared, SharedWork, prepare
from pyracast.method_forecasts.pass_work import PassWork
from pyracast.method_forecasts.retrospective_runtime import past_weather_site
from pyracast.openmeteo.access import Mode
from pyracast.plants.capacity import Row
from pyracast.plants.models import (
    MeasurementBasis,
    Plant,
    PlantConfiguration,
    PlantMethodFacts,
    ProductionObservation,
)
from pyracast.regions.models import Region
from pyracast.weather_centres.models import CentreRun
from pyracast.weather_centres.runs import Source, ensemble_run, morning_run, weathernext_runs
from tests.support.centre_weather import keep, stored_run
from tests.support.domain import System
from tests.support.immutable_rows import replace_rows
from tests.support.method_issues import capacity_of, enroll, neutral_plant
from tests.support.production_changes import provider
from tests.support.provisional_measurements import acquisition, published_acquisition
from tests.support.retrospective import DAY, NOW, held_run

pytestmark = pytest.mark.django_db(transaction=True)

ONE_DAY, HOUR = timedelta(days=1), timedelta(hours=1)
FIRST = DAY - 14 * ONE_DAY
PASS = tuple(DAY - offset * ONE_DAY for offset in range(5))
CAPACITY = Row(1, FIRST, 70, 92, 10, 70)
BRIGHT: list[str | None] = [str(max(0, 60 - 9 * abs(hour - 12))) for hour in range(24)]


def slot_of(day: date) -> datetime:
    return datetime.combine(day - ONE_DAY, time(5, 40), UTC)


@dataclass(frozen=True)
class Held:
    system: System
    plant: Plant
    facts: PlantMethodFacts
    configuration: PlantConfiguration
    connection: EpiasConnection

    def read(self, day: date, shared: SharedWork | None) -> Prepared:
        site = past_weather_site(
            self.plant,
            self.facts,
            capacity_of(self.plant),
            slot_of(day),
            Mode.PAID,
            self.configuration.measurement_basis,
        )
        return prepare(site, NOW, {}, meter_known_by=NOW, target_days=(day,), shared=shared)

    def snapshot(self, day: date, values: list[str | None], minute: int = 0) -> None:
        acquisition((self.configuration, self.connection), day=day, values=values, minute=minute)

    def enter(self, start: datetime, energy: float, duration: timedelta = HOUR) -> None:
        ProductionObservation.objects.create(
            plant=self.plant,
            configuration=self.configuration,
            measurement_basis=self.configuration.measurement_basis,
            code_run=self.configuration.code_run,
            starts_at=start,
            ends_at=start + duration,
            energy_mwh=energy,
            source="Meter file",
            recorded_by=self.system.member,
        )

    def stop(self, start: datetime, end: datetime) -> None:
        create_incidents(
            WorkspaceMember(self.system.member),
            self.system.tenant.pk,
            self.system.region.pk,
            self.plant.pk,
            periods=((start, end),),
            kind="maintenance",
            title="",
            notes="",
            effect="plant_stopped",
            stations_out=[],
            available_dc_mw=None,
        )


def morning(day: date) -> datetime:
    return local_day_bounds(day, "Europe/Istanbul")[0]


@pytest.fixture
def held(monkeypatch: pytest.MonkeyPatch) -> Held:
    system, plant = neutral_plant(monkeypatch)
    at = NOW - HOUR
    enroll(system, plant, monkeypatch, at=at, rows=(CAPACITY,), with_feed=False)
    facts = PlantMethodFacts.objects.create(
        plant=plant,
        revision=2,
        altitude_m=1000,
        latitude=system.region.latitude,
        longitude=system.region.longitude,
        history_from=FIRST,
        recorded_at=at,
        actor=system.admin,
        reason="A short history",
    )
    monkeypatch.setattr(timezone, "now", lambda: at)
    connection = provider(system, plant)
    plant.refresh_from_db()
    configuration = plant.current_configuration
    assert configuration is not None
    plant_held = Held(system, plant, facts, configuration, connection)
    for offset in range(15):
        day = FIRST + offset * ONE_DAY
        plant_held.snapshot(day, [*BRIGHT[1:], "0"] if offset % 4 == 0 else BRIGHT)
        for member in (Member.GFS, Member.ICON_GLOBAL):
            start = datetime.combine(day - ONE_DAY, time.min, UTC)
            held_run(start, fetched_at=at, member=member)
    return plant_held


def nothing(_: Held) -> None:
    pass


def stop_in_the_pass(held: Held) -> None:
    held.stop(morning(PASS[2]) + 9 * HOUR, morning(PASS[2]) + 14 * HOUR)


def stop_across_midnights(held: Held) -> None:
    held.stop(morning(PASS[4]) + 9 * HOUR, morning(PASS[1]) + 14 * HOUR)


def quarters_entered(held: Held) -> None:
    for quarter in range(8):
        held.enter(morning(PASS[3]) + 10 * HOUR + quarter * HOUR / 4, 3, HOUR / 4)


def hour_without_two_quarters(held: Held) -> None:
    for quarter in range(6):
        held.enter(morning(PASS[3]) + 10 * HOUR + quarter * HOUR / 4, 3, HOUR / 4)


def reading_over_midnight(held: Held) -> None:
    held.enter(morning(PASS[3]) - HOUR / 2, 5)


def planned_stop_in_which_the_plant_ran(held: Held) -> None:
    with pytest.MonkeyPatch.context() as clock:
        clock.setattr(timezone, "now", lambda: morning(PASS[4]))
        held.stop(morning(PASS[4]) + 9 * HOUR, morning(PASS[1]) + 14 * HOUR)
    assert PlantIncident.objects.get().planned


def published_from_a_later_day_on(held: Held) -> None:
    source = held.configuration, held.connection
    published_acquisition(source, PASS[3], NOW - HOUR, value="9", minute=5)


def published_hour_taken_back(held: Held) -> None:
    published_from_a_later_day_on(held)
    edition = MeterEdition.objects.get()
    MeterWithdrawal.objects.create(
        edition=edition,
        starts_at=edition.period_start + 11 * HOUR,
        ends_at=edition.period_start + 12 * HOUR,
        notice_reference="notice-790",
        notice_sha256="c" * 64,
        reason="Recalled by operator",
        effective_at=NOW - HOUR,
        recorded_by=held.system.admin,
    )


def inverter_output(held: Held) -> None:
    basis = MeasurementBasis.AC_GENERATION
    replace_rows(
        PlantConfiguration.objects.filter(pk=held.configuration.pk), measurement_basis=basis
    )
    held.configuration.refresh_from_db()
    for offset in range(14):
        held.enter(morning(FIRST + offset * ONE_DAY) + 12 * HOUR, 30 + offset)


def west_of_utc(held: Held) -> None:
    """There a day ends after the first weather run of the next UTC day."""
    Region.objects.filter(pk=held.plant.region_id).update(timezone="America/Sao_Paulo")
    held.plant.region.refresh_from_db()


def later_reading_of_one_day(held: Held) -> None:
    held.snapshot(PASS[4], ["7"] * 24, minute=5)


def damaged_day(held: Held) -> None:
    held.snapshot(PASS[3], ["7"] * 20, minute=5)


@pytest.mark.parametrize(
    "stored",
    [
        nothing,
        stop_in_the_pass,
        stop_across_midnights,
        quarters_entered,
        hour_without_two_quarters,
        reading_over_midnight,
        planned_stop_in_which_the_plant_ran,
        published_from_a_later_day_on,
        published_hour_taken_back,
        inverter_output,
        west_of_utc,
        later_reading_of_one_day,
        damaged_day,
    ],
)
def test_every_day_of_a_pass_reads_and_records_what_it_would_alone(
    held: Held, stored: Callable[[Held], None]
) -> None:
    stored(held)
    work = PassWork(held.plant.pk)
    work.start()
    seen = set()
    for day in PASS:
        work.next_day()
        together, alone = held.read(day, work), held.read(day, None)

        assert together == alone
        assert together.manifest == alone.manifest
        assert together.inputs.meter
        assert together.inputs.history
        seen.add(str(alone.manifest["meter_sha256"]))
    assert len(seen) > 2


def test_a_day_newer_than_the_last_one_reads_its_own_records(held: Held) -> None:
    work = PassWork(held.plant.pk)
    work.start()
    for day in (PASS[2], PASS[0]):
        work.next_day()
        assert held.read(day, work) == held.read(day, None)


def test_a_reading_stored_between_two_days_is_read_by_the_next(held: Held) -> None:
    work = PassWork(held.plant.pk)
    work.start()
    work.next_day()
    held.read(PASS[0], work)
    before = held.read(PASS[1], None)

    held.snapshot(PASS[4], ["7"] * 24, minute=5)
    work.next_day()
    after = held.read(PASS[1], work)

    assert after == held.read(PASS[1], None)
    assert after.inputs.meter != before.inputs.meter


SITE = Site(39, 35, 1000)


@pytest.mark.parametrize("source", [Source.ENSEMBLE, Source.MET_OFFICE, Source.WEATHERNEXT])
@pytest.mark.parametrize("include_bid", [False, True])
def test_the_run_of_the_day_itself_is_chosen_for_each_day(
    source: Source, *, include_bid: bool
) -> None:
    days = [DAY - offset * ONE_DAY for offset in range(8)]
    for day in days:
        dawn, evening = weathernext_runs(day)
        keep(SITE, ensemble_run(day), morning_run(day), evening, share=lambda _: 0.4)
        # Each day but the newest has a second run, which its own forecast may choose.
        if day != DAY:
            keep(SITE, dawn, share=lambda _: 0.7)
    late = CentreRun.objects.filter(source=source, day=days[2]).order_by("-starts_at")[0]
    CentreRun.objects.filter(pk=late.pk).update(
        published_at=datetime.combine(days[2], time(9), UTC)
    )
    work = PassWork(1)

    for day in days[:5]:
        together, alone = (
            read(source, SITE, days[-1], day, known_at=NOW, include_bid=include_bid)
            for read in (work.read_source, read_source)
        )
        assert [run.pk for run in together.runs] == [run.pk for run in alone.runs]
        assert together.by_day.keys() == alone.by_day.keys()
        for held_day, light in alone.by_day.items():
            np.testing.assert_equal(together.by_day[held_day], light)
        assert day in alone.by_day


def test_a_late_run_is_read_for_its_own_day_and_not_remembered_by_the_next() -> None:
    days = [DAY - offset * ONE_DAY for offset in range(4)]
    keep(SITE, *(ensemble_run(day) for day in days))
    late = CentreRun.objects.get(source=Source.ENSEMBLE, day=days[1])
    CentreRun.objects.filter(pk=late.pk).update(
        published_at=datetime.combine(days[1], time(9), UTC)
    )
    work = PassWork(1)

    newest = work.read_source(Source.ENSEMBLE, SITE, days[-1], days[0], known_at=NOW)
    second = work.read_source(Source.ENSEMBLE, SITE, days[-1], days[1], known_at=NOW)

    assert late.pk not in {run.pk for run in newest.runs}
    assert late.pk in {run.pk for run in second.runs}


def arrives(day: date) -> None:
    """Published in time and stored after the request was made."""
    row = stored_run(SITE, ensemble_run(day), 0.4)
    row.read_at = NOW + HOUR
    row.save()


def is_replaced(day: date) -> None:
    other = stored_run(SITE, ensemble_run(day), 0.7)
    CentreRun.objects.filter(source=Source.ENSEMBLE, day=day).update(
        content=other.content, sha256=other.sha256
    )


def is_removed(day: date) -> None:
    CentreRun.objects.filter(source=Source.ENSEMBLE, day=day).delete()


@pytest.mark.parametrize("changes", [arrives, is_replaced, is_removed])
def test_a_centre_run_that_changes_between_two_days_is_read_by_the_next(
    changes: Callable[[date], None],
) -> None:
    days = [DAY - offset * ONE_DAY for offset in range(6)]
    changed = days[3]
    keep(SITE, *(ensemble_run(day) for day in days if changes is not arrives or day != changed))
    work = PassWork(1)
    first = work.read_source(Source.ENSEMBLE, SITE, days[-1], days[0], known_at=NOW)
    before = {run.day: run for run in first.runs}
    assert len(first.by_day) == len(before)

    changes(changed)
    together, alone = (
        read(Source.ENSEMBLE, SITE, days[-1], days[1], known_at=NOW)
        for read in (work.read_source, read_source)
    )

    assert [(run.pk, run.sha256) for run in together.runs] == [
        (run.pk, run.sha256) for run in alone.runs
    ]
    assert together.by_day.keys() == alone.by_day.keys()
    for day, light in alone.by_day.items():
        np.testing.assert_equal(together.by_day[day], light)
    # Only what changed is chosen again, beside the day's own run.
    chosen_again = {run.day for run in together.runs if run is not before.get(run.day)}
    assert chosen_again == {days[1], changed} & {run.day for run in alone.runs}
