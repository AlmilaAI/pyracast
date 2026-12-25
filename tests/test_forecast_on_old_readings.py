from datetime import date, datetime

import pytest
from django.conf import LazySettings
from django.contrib.auth.models import User
from django.utils import timezone

from pyracast.accounts.authorization import Member as WorkspaceMember
from pyracast.incidents.operations import save_incident
from pyracast.method_forecasts import inputs, issue
from pyracast.method_forecasts.calculation import Calculation
from pyracast.method_forecasts.inputs import Prepared, recorded_call, recorded_inputs_match
from pyracast.method_forecasts.replay_reads import run_arm
from pyracast.method_forecasts.standing_hours import LeftOut
from pyracast.plants.models import MethodIssue, MethodIssueOrigin, Plant
from pyracast.shared_correction import centre_version, old_readings
from pyracast.weather_centres.runs import cloud_run, ensemble_run, evening_run
from tests.support.centre_weather import keep
from tests.support.clouded_morning import SITE, clouded_plant, share_of_light, updated
from tests.support.forecast_replay import prepare_recorded_issue
from tests.support.morning_history import (
    AFTER,
    DAY,
    HOUR,
    REFERENCE,
    TODAY,
    TOMORROW,
    run_morning_schedule,
    seed_meter_days,
)
from tests.support.outage_records import local_midnight

pytestmark = pytest.mark.django_db(transaction=True)

NEW, BEFORE = "open-blend-v7", "open-blend-v6"
YESTERDAY, UNREAD_DAYS = TODAY - DAY, 24
LAST_READ = YESTERDAY - UNREAD_DAYS * DAY
RECORD_DAYS = 31


@pytest.fixture(autouse=True)
def half_a_year(monkeypatch: pytest.MonkeyPatch) -> None:
    """A shorter one is enough here and seeds in a quarter of the time."""
    monkeypatch.setattr(old_readings, "LEAST_RECORD_DAYS", RECORD_DAYS - 1)


@pytest.fixture
def seeded(monkeypatch: pytest.MonkeyPatch, settings: LazySettings) -> tuple[User, Plant]:
    """A plant whose production was last loaded 24 days ago."""
    member, plant = clouded_plant(
        monkeypatch, settings, RECORD_DAYS + UNREAD_DAYS, last_read=LAST_READ
    )
    keep(SITE, *(run(TOMORROW) for run in (ensemble_run, evening_run, cloud_run)))
    return member, plant


def _row(plant: Plant, day: date = TOMORROW) -> MethodIssue:
    return MethodIssue.objects.get(plant=plant, target_date=day)


def _figures(row: MethodIssue, version: str = NEW) -> object:
    prepared = prepare_recorded_issue(row)
    assert recorded_inputs_match(row, prepared)
    produced = run_arm(version, prepared, recorded_call(row).site, row.target_date)
    assert produced.error is None
    return produced.days[row.target_date].steps


def _computed_again(row: MethodIssue, prepared: Prepared) -> MethodIssue:
    """As a past day, which no longer waits for a mail."""
    assert row.configuration is not None
    rows = issue.compute_rows(
        recorded_call(row).site,
        row.configuration,
        prepared,
        lambda: 0.0,
        origin=MethodIssueOrigin.RETROSPECTIVE,
    )
    (again,) = [day for day in rows if day.target_date == row.target_date]
    return again


def _load(
    seeded: tuple[User, Plant], monkeypatch: pytest.MonkeyPatch, last: date, at: datetime
) -> None:
    member, plant = seeded
    monkeypatch.setattr(timezone, "now", lambda: at)
    seed_meter_days(plant, member, LAST_READ + DAY, last, share=share_of_light)


def test_a_forecast_on_old_readings_is_computed_again_as_it_was_after_younger_ones_came(
    seeded: tuple[User, Plant], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, plant = seeded
    run_morning_schedule(plant, monkeypatch)
    rows = [_row(plant, day) for day in (TODAY, TOMORROW, AFTER)]
    # The forecast of today knows the readings of the day before yesterday, both others those of
    # yesterday.
    assert [row.inputs["calculation"]["old_readings"] for row in rows] == [
        {"last_read": LAST_READ.isoformat(), "days": days, "share": 1 - 2 ** (-days / 30)}
        for days in (23, 24, 24)
    ]
    assert {(row.version, row.status) for row in rows} == {(NEW, "issued")}

    _load(seeded, monkeypatch, YESTERDAY, REFERENCE + HOUR)

    assert [_figures(row) for row in rows] == [row.steps for row in rows]
    ahead = rows[1:]
    again = updated(ahead, ahead[0].capacity)
    for row in ahead:
        assert again[row.pk].values["steps"] == row.steps
        assert again[row.pk].inputs["calculation"] == row.inputs["calculation"]


def test_a_row_without_the_age_of_its_readings_is_computed_again_without_it(
    seeded: tuple[User, Plant], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, plant = seeded
    with monkeypatch.context() as before:
        before.setattr(issue, "old_readings", lambda *_: None)
        run_morning_schedule(plant, monkeypatch)
    row = _row(plant)
    assert row.inputs["calculation"].keys() == {"corrected", "fit"}

    assert _figures(row) == row.steps
    assert updated([row], row.capacity)[row.pk].values["steps"] == row.steps
    past = _computed_again(row, prepare_recorded_issue(row))
    assert past.inputs["calculation"]["old_readings"]["days"] == UNREAD_DAYS
    assert past.steps != row.steps


def test_the_hours_of_a_proven_stop_were_read(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    _, plant = clouded_plant(monkeypatch, settings, RECORD_DAYS)
    run_morning_schedule(plant, monkeypatch)
    noon = local_midnight(plant, YESTERDAY) + 12 * HOUR

    prepared = inputs.prepare(
        recorded_call(_row(plant)).site,
        REFERENCE,
        {},
        recorded_left_out=LeftOut(((noon, noon + 2 * HOUR),)),
    )

    assert prepared.unlearnt_hours == {noon, noon + HOUR}
    assert prepared.unlearnt_hours.isdisjoint(hour.start for hour in prepared.inputs.meter)


@pytest.mark.parametrize(("loaded_until", "days"), [(YESTERDAY - 5 * DAY, 5), (YESTERDAY, None)])
def test_readings_that_come_later_make_the_next_forecast_lean_less(
    seeded: tuple[User, Plant],
    monkeypatch: pytest.MonkeyPatch,
    loaded_until: date,
    days: int | None,
) -> None:
    _, plant = seeded
    run_morning_schedule(plant, monkeypatch)
    row = _row(plant)
    later = REFERENCE + HOUR
    _load(seeded, monkeypatch, loaded_until, later)

    prepared = inputs.prepare(
        recorded_call(row).site, later, {}, meter_known_by=later, target_days=(TOMORROW,)
    )
    calculation = _computed_again(row, prepared).inputs["calculation"]

    assert calculation["corrected"]
    assert calculation.get("old_readings", {}).get("days") == days


def test_the_version_before_does_not_lean_and_the_new_one_beside_it_does(
    seeded: tuple[User, Plant], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, plant = seeded
    with monkeypatch.context() as before:
        before.setattr(issue, "SERVED", (Calculation(BEFORE), Calculation(NEW, corrected=False)))
        run_morning_schedule(plant, monkeypatch)
    row = _row(plant)
    assert (row.version, row.inputs["calculation"].keys()) == (BEFORE, {"corrected", "fit"})

    assert _figures(row, BEFORE) == row.steps
    past = _computed_again(row, prepare_recorded_issue(row))
    assert past.inputs["calculation"]["old_readings"]["days"] == UNREAD_DAYS
    assert _figures(row, NEW) == past.steps


@pytest.mark.parametrize("days_out", [0, 7])
def test_a_plant_read_every_night_never_asks_for_the_level_of_the_year(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings, days_out: int
) -> None:
    member, plant = clouded_plant(monkeypatch, settings, RECORD_DAYS + days_out)
    if days_out:
        out_since, back = (local_midnight(plant, day) for day in (TODAY - days_out * DAY, TODAY))
        save_incident(
            WorkspaceMember(member),
            plant.region.tenant_id,
            plant.region_id,
            plant.pk,
            kind="inverter",
            title="Out for days",
            notes="",
            starts_at=out_since,
            ends_at=back,
            effect="plant_stopped",
            stations_out=[],
            available_dc_mw=None,
        )
    keep(SITE, *(run(TOMORROW) for run in (ensemble_run, evening_run, cloud_run)))

    def refused(*_: object) -> None:
        raise AssertionError

    monkeypatch.setattr(centre_version._AskedDay, "at_the_level_of_the_year", refused)

    run_morning_schedule(plant, monkeypatch)

    for day in (TODAY, TOMORROW, AFTER):
        row = _row(plant, day)
        assert (row.version, row.status) == (NEW, "issued")
        assert row.inputs["calculation"].keys() == {"corrected", "fit"}
        assert "failed_versions" not in row.diagnostics
