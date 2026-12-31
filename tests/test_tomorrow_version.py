import logging
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from threading import Barrier
from typing import Any

import httpx
import numpy as np
import pytest
from django.conf import LazySettings
from django.contrib.auth.models import User
from django.db import DatabaseError, connection, connections, transaction
from django.db.models import F
from django.forms import model_to_dict
from django.test import Client
from django.utils import timezone
from dramatiq.brokers.stub import StubBroker

from pyracast.db import read_snapshot
from pyracast.forecast_method.contract import DayForecast, FloatArray, Site
from pyracast.method_forecasts import calculation, gate, inputs, issue
from pyracast.method_forecasts.calculation import Calculation
from pyracast.method_forecasts.centre_weather import read_source, sources_of
from pyracast.method_forecasts.inputs import recorded_call, recorded_inputs_match
from pyracast.method_forecasts.models import MethodCheck, MethodSlotJob, SlotStatus
from pyracast.method_forecasts.replay_reads import ReplayArms, replay_report, run_arm
from pyracast.method_forecasts.runtime import deliver_method_issue
from pyracast.method_forecasts.status import export_inputs
from pyracast.openmeteo.client import OpenMeteoError
from pyracast.openmeteo.public_store.child import NOT_READY
from pyracast.orchestration.delivery_health import DISPATCH_LAG, Window, check, listed
from pyracast.orchestration.dispatcher import phases
from pyracast.orchestration.kinds import register_actors
from pyracast.plants.capacity import capacity_rows
from pyracast.plants.models import MethodIssue, MethodIssueOrigin, Plant
from pyracast.shared_correction import centre_version
from pyracast.shared_correction import version as base_version
from pyracast.shared_correction.base_record import BaseRecord
from pyracast.shared_correction.centre_version import (
    CENTRE_VERSIONS,
    Fit,
    WithheldError,
    centre_forecast,
)
from pyracast.shared_correction.correction_file import DamagedCorrectionFileError
from pyracast.shared_correction.day_net import DayNet
from pyracast.shared_correction.version import BaseDiagnostics
from pyracast.weather_centres import collection
from pyracast.weather_centres.models import CentreRun
from pyracast.weather_centres.point_history import missing_history_points
from pyracast.weather_centres.reading.child import ReadRun
from pyracast.weather_centres.runs import (
    Run,
    Source,
    bid_run,
    cloud_run,
    ensemble_run,
    evening_run,
    last_look,
    morning_run,
    weathernext_runs,
)
from pyracast.weather_centres.values import packed
from tests.support import morning_history
from tests.support.centre_weather import cloud_of, keep, stored_run, weathernext_light
from tests.support.clouded_morning import CENTRE_DAYS, SITE, clouded_plant, updated
from tests.support.forecast_replay import prepare_recorded_issue
from tests.support.method_issues import capacity_of, enrol_capacity, issue_only_by
from tests.support.morning_history import (
    AFTER,
    DAY,
    HOUR,
    REFERENCE,
    TICK,
    TODAY,
    TOMORROW,
    WINDOW,
    run_morning_schedule,
)
from tests.support.refused_tables import locked
from tests.support.weather_centres import deliver
from tests.support.weather_loads import verified_absence
from tests.support.weather_roads import centre_keeps

pytestmark = pytest.mark.django_db(transaction=True)

NEW, BEFORE = (
    "open-blend-v7",
    "open-blend-v6",
)
*_, DECEMBER_FIT, SERVED_FIT = CENTRE_VERSIONS[NEW].fits
OWN_BASE = Calculation(NEW, corrected=False)
RECORD_DAYS = 181
MINUTE = timedelta(minutes=1)


@pytest.fixture
def owner(monkeypatch: pytest.MonkeyPatch, settings: LazySettings) -> User:
    """Of one plant with a long record, whose centres' runs are held until today."""
    return clouded_plant(monkeypatch, settings, RECORD_DAYS)[0]


@pytest.fixture
def plant(owner: User) -> Plant:
    return Plant.objects.get()


def _hold_fits(monkeypatch: pytest.MonkeyPatch, fits: Mapping[str, tuple[Fit, ...]]) -> None:
    changed = {
        version: replace(CENTRE_VERSIONS[version], fits=held) for version, held in fits.items()
    }
    monkeypatch.setattr(calculation, "CENTRE_VERSIONS", {**CENTRE_VERSIONS, **changed})


@pytest.fixture
def damage_nets(monkeypatch: pytest.MonkeyPatch) -> Callable[..., None]:
    def damage(*versions: str) -> None:
        damaged = {
            version: tuple(
                replace(fit, net_sha256="0" * 64) for fit in CENTRE_VERSIONS[version].fits
            )
            for version in versions
        }
        _hold_fits(monkeypatch, damaged)

    return damage


def _versions(plant: Plant) -> dict[str, str]:
    rows = MethodIssue.objects.filter(plant=plant, origin=MethodIssueOrigin.LIVE)
    assert set(rows.values_list("status", flat=True)) == {"issued"}
    return {row.target_date.isoformat(): row.version for row in rows}


def _all(version: str, after: str = NEW) -> dict[str, str]:
    """`after` of the day after tomorrow, which no run reaches and the version before asks for."""
    return {TODAY.isoformat(): version, TOMORROW.isoformat(): version, AFTER.isoformat(): after}


def _row(plant: Plant, day: date) -> MethodIssue:
    return MethodIssue.objects.get(plant=plant, target_date=day)


def _tomorrow(plant: Plant) -> MethodIssue:
    return _row(plant, TOMORROW)


def _withheld(plant: Plant) -> dict[date, str]:
    """Why each day has the base alone, on every day that has it."""
    rows = [
        row for row in MethodIssue.objects.filter(plant=plant) if "correction" in row.diagnostics
    ]
    for row in rows:
        assert row.version == NEW
        assert row.diagnostics["correction"] == "none"
        assert row.inputs["calculation"] == {"corrected": False}
        assert "centre_runs" not in row.inputs
        assert row.diagnostics["reserve_for"] == NEW
    return {row.target_date: row.diagnostics["correction_withheld"] for row in rows}


def _target(row: MethodIssue) -> dict[str, dict[str, object]]:
    target: dict[str, dict[str, object]] = row.inputs["centre_runs"]["target"]
    return target


def _keep_tomorrow(*wanted: Callable[..., Run]) -> None:
    keep(SITE, *(run(TOMORROW) for run in wanted))


def _dawn_run(day: date) -> Run:
    return weathernext_runs(day)[0]


def _noon_run(day: date) -> Run:
    return weathernext_runs(day)[1]


def _keep_weathernext(days: int) -> None:
    """Of so many days until tomorrow."""
    keep(SITE, *(_dawn_run(TOMORROW - back * DAY) for back in range(days)))


def _rings(plant: Plant, after: timedelta = timedelta(0)) -> bool:
    window = Window(timezone.now() + after, DISPATCH_LAG)
    return listed(check("forecast_version_failed"), window).filter(pk=plant.region_id).exists()


def _powers(row: MethodIssue) -> list[float]:
    assert row.steps is not None
    return [step["power_mw"] for step in row.steps]


def test_every_live_day_has_the_version_of_tomorrow_with_the_runs_that_reach_it(
    owner: User, plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> None:
    _keep_tomorrow(ensemble_run, evening_run, cloud_run)
    _keep_weathernext(3)

    run_morning_schedule(plant, monkeypatch)

    assert _versions(plant) == _all(NEW)
    row = _tomorrow(plant)
    assert row.slot_at == REFERENCE
    assert set(_target(row)) == {"ensemble", "met_office", "cloud_layers", "weathernext"}
    held = CentreRun.objects.get(
        source=Source.MET_OFFICE, starts_at=evening_run(TOMORROW).starts_at
    )
    assert _target(row)["met_office"] == {
        "id": held.pk,
        "starts_at": "2026-12-09T18:00:00+00:00",
        "road": "aws",
        "sha256": held.sha256,
    }
    assert len(row.inputs["centre_runs"]["ids"]) == 2 * (CENTRE_DAYS + 2) + 1 + 3
    assert _target(_row(plant, TODAY))["met_office"]["starts_at"] == "2026-12-09T00:00:00+00:00"
    assert _target(_row(plant, AFTER)) == {}
    for issued in MethodIssue.objects.all():
        # The second learner was not tried for the day after tomorrow.
        second = issued.target_date != AFTER
        model = "centres_last_days_and_second" if second else "centres_and_last_days"
        assert issued.diagnostics["method"]["model"] == model
        assert issued.inputs["calculation"] == {"corrected": True, "fit": DECEMBER_FIT.digests}
        assert "second" in issued.inputs["calculation"]["fit"]
        assert not {"correction", "reserve_for", "failed_versions"} & issued.diagnostics.keys()

    client = Client()
    client.force_login(owner)
    answer = client.get(
        f"/api/tenants/{plant.region.tenant_id}/regions/{plant.region_id}"
        f"/plants/{plant.pk}/forecast/",
        {"date": TOMORROW.isoformat()},
    )
    assert answer.status_code == 200
    for word in ("open-blend", "ukmo", "ensemble", "weathernext", "centres"):
        assert word not in answer.content.decode()


def test_an_issue_is_computed_again_from_the_runs_it_recorded(
    plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> None:
    _keep_tomorrow(ensemble_run, evening_run, cloud_run)
    CentreRun.objects.filter(day=TODAY - 3 * DAY).delete()
    run_morning_schedule(plant, monkeypatch, start=WINDOW[-1] + TICK)
    row = _tomorrow(plant)
    _keep_tomorrow(morning_run)
    keep(SITE, ensemble_run(TODAY - 3 * DAY))

    prepared = prepare_recorded_issue(row)

    assert recorded_inputs_match(row, prepared)
    call = recorded_call(row)
    produced = run_arm(row.version, prepared, call.site, TOMORROW)
    assert produced.day is not None, produced.error
    assert produced.day.steps == row.steps

    row.inputs["centre_runs"]["sha256"] = "0" * 64
    assert not recorded_inputs_match(row, prepared)


@pytest.mark.parametrize("its_centre_has_it", [True, False])
def test_every_day_reads_the_same_german_run_and_again_when_computed_anew(
    plant: Plant, monkeypatch: pytest.MonkeyPatch, *, its_centre_has_it: bool
) -> None:
    midnight = datetime(2026, 12, 10, tzinfo=UTC)
    whole = morning_history._solar_answer

    def without_midnight(request: httpx.Request) -> httpx.Response:
        params = request.url.params
        asked = (params["models"], params.get("run"))
        late = asked == ("icon_global", "2026-12-10T00:00")
        return verified_absence(request) if late else whole(request)

    def not_ready(*_: object) -> object:
        raise OpenMeteoError(NOT_READY, retryable=True)

    monkeypatch.setattr(morning_history, "_solar_answer", without_midnight)
    monkeypatch.setattr("pyracast.method_forecasts.morning_store.read_runs_apart", not_ready)
    monkeypatch.setattr(gate, "EVENING_STANDS_IN_FROM", TODAY)
    _keep_tomorrow(ensemble_run, evening_run, cloud_run)
    if its_centre_has_it:
        centre_keeps(midnight)

    run_morning_schedule(plant, monkeypatch, start=WINDOW[-1] + TICK)

    assert _versions(plant) == _all(NEW)
    used = midnight if its_centre_has_it else midnight - 6 * HOUR
    for row in MethodIssue.objects.filter(plant=plant):
        assert row.inputs["target_runs"]["icon_global"]["initialised_at"] == used.isoformat()
        prepared = prepare_recorded_issue(row)
        assert recorded_inputs_match(row, prepared)
        produced = run_arm(row.version, prepared, recorded_call(row).site, row.target_date)
        assert produced.day is not None, produced.error
        assert produced.day.steps == row.steps


def _days_ahead() -> list[MethodIssue]:
    rows = list(MethodIssue.objects.filter(target_date__gt=TODAY).order_by("-target_date"))
    assert [row.version for row in rows] == [NEW, NEW]
    return rows


def test_an_update_computes_each_day_with_the_runs_of_its_own(
    plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> None:
    _keep_tomorrow(ensemble_run, evening_run, cloud_run)
    run_morning_schedule(plant, monkeypatch)
    rows = _days_ahead()

    again = updated(rows, rows[0].capacity)

    for row in rows:
        assert again[row.pk].values["steps"] == row.steps
        for name in ("centre_runs", "calculation"):
            assert again[row.pk].inputs[name] == row.inputs[name]
    after, tomorrow = rows
    assert after.inputs["centre_runs"]["ids"] != tomorrow.inputs["centre_runs"]["ids"]


def _version_of(payloads: object) -> str:
    assert isinstance(payloads, dict)
    version: str = payloads["60"]["model_version"]
    return version


def test_an_update_gives_only_the_day_that_the_version_refuses_to_the_one_before(
    plant: Plant, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _keep_tomorrow(ensemble_run, evening_run, cloud_run)
    run_morning_schedule(plant, monkeypatch)
    rows = _days_ahead()

    def above_the_level(version: str, record: BaseRecord, *asked: Any, **how: Any) -> DayForecast:
        day = centre_forecast(version, record, *asked, **how)
        if (version, day.day) != (NEW, TOMORROW):
            return day
        assert isinstance(day.diagnostics, BaseDiagnostics)
        levels = dict.fromkeys(day.diagnostics.levels, base_version.MAX_MEAN_LEVEL + 0.01)
        return replace(day, diagnostics=replace(day.diagnostics, levels=levels))

    monkeypatch.setattr(issue, "centre_forecast", above_the_level)

    again = updated(rows, rows[0].capacity)

    versions = [_version_of(again[row.pk].values["payloads"]) for row in rows]
    assert versions == [NEW, BEFORE]
    assert f"version={NEW} reason=facts_incomplete" in caplog.text


def test_an_update_whose_fit_can_no_longer_be_read_takes_the_version_before(
    plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> None:
    _keep_tomorrow(ensemble_run, evening_run, cloud_run)
    run_morning_schedule(plant, monkeypatch)
    rows = _days_ahead()
    whole = centre_version.centre_net

    def damaged(fit: Fit) -> DayNet:
        if fit in CENTRE_VERSIONS[NEW].fits:
            raise DamagedCorrectionFileError("unreadable")
        return whole(fit)

    monkeypatch.setattr(centre_version, "centre_net", damaged)

    again = updated(rows, rows[0].capacity)

    after, tomorrow = (again[row.pk] for row in rows)
    assert _version_of(tomorrow.values["payloads"]) == BEFORE
    assert after.inputs["calculation"] == {"corrected": False}
    assert after.diagnostics["correction_withheld"] == "unreadable"


def test_the_export_names_the_days_that_its_pins_made(
    plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> None:
    _keep_tomorrow(ensemble_run, evening_run, cloud_run)
    run_morning_schedule(plant, monkeypatch)

    exported: Any = export_inputs(plant, REFERENCE)

    assert exported["digests_equal"]
    assert [call["issue_days"] for call in exported["calls"]] == [[TODAY], [TOMORROW], [AFTER]]
    for call in exported["calls"]:
        (day,) = call["issue_days"]
        assert call["pins"] == _row(plant, day).inputs


def test_fewer_panels_than_the_version_learnt_update_the_days_ahead_with_its_base(
    owner: User, plant: Plant, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _keep_tomorrow(ensemble_run, evening_run, cloud_run)
    run_morning_schedule(plant, monkeypatch)
    rows = _days_ahead()
    (held,) = capacity_rows(rows[0].capacity)
    fewer = enrol_capacity(plant, owner, REFERENCE + HOUR, (replace(held, dc_capacity_mw=80.0),))

    again = updated(rows, fewer)

    assert "reason=outside_what_was_learnt:dcac" in caplog.text
    for row in rows:
        payloads = again[row.pk].values["payloads"]
        assert isinstance(payloads, dict)
        assert payloads["60"]["model_version"] == NEW
        assert "centre_runs" not in again[row.pk].inputs
        assert again[row.pk].inputs["calculation"] == {"corrected": False}
        assert again[row.pk].diagnostics["correction"] == "none"
        assert again[row.pk].diagnostics["correction_withheld"] == "outside_what_was_learnt:dcac"
        steps = again[row.pk].values["steps"]
        assert isinstance(steps, list)
        assert 0 < sum(step["power_mw"] for step in steps) < sum(_powers(row))


@pytest.mark.parametrize("unknown", ["version", "fit"])
def test_fewer_panels_update_a_day_of_a_later_release_with_what_this_one_knows(
    owner: User,
    plant: Plant,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    unknown: str,
) -> None:
    _keep_tomorrow(ensemble_run, evening_run, cloud_run)
    run_morning_schedule(plant, monkeypatch)
    row = _tomorrow(plant)
    if unknown == "version":
        row.version = "open-blend-v99"
        row.inputs["centre_runs"] = {"kept": "as only the later release reads it"}
    else:
        row.inputs["calculation"]["fit"] = {"trees": "of a later release", "net": "too"}
    (held,) = capacity_rows(row.capacity)
    fewer = enrol_capacity(plant, owner, REFERENCE + HOUR, (replace(held, dc_capacity_mw=92.0),))

    kept = updated([row], row.capacity)[row.pk]
    again = updated([row], fewer)[row.pk]

    assert kept.values["steps"] == row.steps
    assert kept.inputs["calculation"] == row.inputs["calculation"]
    reason = "unknown_version:open-blend-v99" if unknown == "version" else "unknown_fit"
    assert f"version={row.version} reason={reason}" in caplog.text
    payloads, steps = again.values["payloads"], again.values["steps"]
    assert isinstance(payloads, dict)
    assert payloads["60"]["model_version"] == (NEW if unknown == "version" else BEFORE)
    assert isinstance(steps, list)
    assert steps != row.steps


@pytest.mark.parametrize(
    ("held", "sources"),
    [
        ((ensemble_run, evening_run, cloud_run), {"ensemble", "met_office", "cloud_layers"}),
        ((ensemble_run, cloud_run), {"ensemble", "cloud_layers"}),
        ((evening_run,), {"met_office"}),
        ((evening_run, _dawn_run), {"met_office", "weathernext"}),
        ((evening_run, _noon_run), {"met_office", "weathernext"}),
    ],
    ids=["no weathernext", "no met office", "met office alone", "dawn run", "noon run alone"],
)
def test_tomorrow_goes_out_at_the_first_check_with_what_is_there(
    plant: Plant,
    monkeypatch: pytest.MonkeyPatch,
    held: tuple[Callable[..., Run], ...],
    sources: set[str],
) -> None:
    point = (SITE.latitude, SITE.longitude)
    assert missing_history_points(REFERENCE, {point}) == {point}
    _keep_tomorrow(*held)

    run_morning_schedule(plant, monkeypatch)

    assert _versions(plant) == _all(NEW)
    assert missing_history_points(REFERENCE, {point}) == {point}
    row = _tomorrow(plant)
    assert row.issued_at < WINDOW[0] + MINUTE
    assert set(_target(row)) == sources
    if evening_run in held:
        assert _target(row)["met_office"]["starts_at"] == "2026-12-09T18:00:00+00:00"


def test_a_run_that_came_late_changes_no_later_day_and_is_there_for_its_own(
    plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = TODAY - 3 * DAY
    _keep_tomorrow(ensemble_run, evening_run, cloud_run)
    CentreRun.objects.filter(source=Source.MET_OFFICE, day=before).delete()
    evening, *late = keep(
        SITE, evening_run(before), *(morning_run(day) for day in (before, TOMORROW))
    )
    for run in late:
        run.published_at = last_look(run.day) + 5 * MINUTE
        run.save()

    run_morning_schedule(plant, monkeypatch, start=WINDOW[-1])

    row = _tomorrow(plant)
    read = set(row.inputs["centre_runs"]["ids"])
    assert evening.pk in read
    assert not read & {run.pk for run in late}
    assert _target(row)["met_office"]["starts_at"] == "2026-12-09T18:00:00+00:00"

    past = read_source(Source.MET_OFFICE, SITE, before, before, known_at=row.issued_at)
    assert past.runs == late[:1]


@pytest.mark.parametrize("minute", [49, 51])
def test_a_worker_that_starts_again_around_the_last_look_reads_the_newest_run_in_hand(
    plant: Plant, monkeypatch: pytest.MonkeyPatch, minute: int
) -> None:
    _keep_tomorrow(ensemble_run, evening_run, morning_run, cloud_run)
    started = REFERENCE.replace(minute=minute)

    run_morning_schedule(plant, monkeypatch, start=started)

    assert _versions(plant) == _all(NEW)
    row = _tomorrow(plant)
    assert started <= row.issued_at < started + MINUTE
    assert _target(row)["met_office"]["starts_at"] == "2026-12-10T00:00:00+00:00"


def test_two_workers_issue_tomorrow_once(plant: Plant, monkeypatch: pytest.MonkeyPatch) -> None:
    _keep_tomorrow(ensemble_run, evening_run, cloud_run)
    now = WINDOW[-1] + TICK
    monkeypatch.setattr(timezone, "now", lambda: now)
    dict(phases(register_actors(StubBroker()), now))["method"]()
    job = MethodSlotJob.objects.get(plant=plant)
    ready = Barrier(2)

    def deliver() -> None:
        try:
            ready.wait(timeout=10)
            deliver_method_issue(job.pk)
        finally:
            connections.close_all()

    # In the first round one of them fetches the weather and the other comes back later.
    for _ in range(2):
        with ThreadPoolExecutor(max_workers=2) as workers:
            for result in [workers.submit(deliver) for _ in range(2)]:
                result.result(timeout=120)
        now += 6 * TICK

    assert _versions(plant) == _all(NEW)
    assert MethodIssue.objects.count() == 3
    assert MethodCheck.objects.filter(job=job).count() == 1
    job.refresh_from_db()
    assert job.status != SlotStatus.RUNNING


def test_runs_of_weathernext_change_nothing_for_the_version_before(
    plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> None:
    _keep_tomorrow(ensemble_run, evening_run, cloud_run)
    run_morning_schedule(plant, monkeypatch)
    row = _tomorrow(plant)
    assert row.version == NEW
    call = recorded_call(row)

    def forecast() -> tuple[object, object]:
        prepared = prepare_recorded_issue(row)
        produced = run_arm(BEFORE, prepared, call.site, TOMORROW)
        assert produced.day is not None, produced.error
        assert produced.day.uncorrected_hours is not None
        return produced.day, prepared.centre_pins(TOMORROW, BEFORE)

    without = forecast()
    keep(SITE, *weathernext_runs(TOMORROW), *weathernext_runs(TODAY))

    assert forecast() == without


def _read(source: Source, site: Site) -> Mapping[date, FloatArray]:
    return read_source(source, site, TOMORROW, TOMORROW, known_at=REFERENCE + HOUR).by_day


def test_the_run_before_the_bid_changes_no_forecast_yet() -> None:
    _keep_weathernext(3)
    late = REFERENCE + 6 * HOUR

    def read() -> dict[date, list[float]]:
        reading = read_source(Source.WEATHERNEXT, SITE, TODAY - DAY, TOMORROW, known_at=late)
        return {day: light.tolist() for day, light in reading.by_day.items()}

    without = read()
    keep(SITE, *(bid_run(TOMORROW - back * DAY) for back in range(3)), share=lambda _: 0.1)
    CentreRun.objects.filter(starts_at=bid_run(TOMORROW - DAY).starts_at).update(
        published_at=F("starts_at")
    )

    assert set(without) == {TODAY - DAY, TODAY, TOMORROW}
    assert read() == without


def test_the_clouds_of_a_plant_are_read_at_its_weather_point() -> None:
    plant_site = Site(39.9334, 32.8597, 900.0)
    keep(plant_site, cloud_run(TOMORROW))

    clouds = _read(Source.CLOUD_LAYERS, plant_site)

    # An hour takes the instant it ends at, and the run's last is 21 UTC.
    assert clouds[TOMORROW][:, :21].tolist() == [[40.0] * 21] * 3


def test_a_plant_that_came_after_the_reading_of_the_points_goes_without_them() -> None:
    keep(SITE, ensemble_run(TOMORROW), cloud_run(TOMORROW), weathernext_runs(TOMORROW)[0])
    newcomer = Site(37.5, 33.0, 1000.0)

    held = {source: set(_read(source, newcomer)) for source in sources_of(NEW)}

    assert held == {
        Source.ENSEMBLE: {TOMORROW},
        Source.MET_OFFICE: set(),
        Source.CLOUD_LAYERS: set(),
        Source.WEATHERNEXT: set(),
    }


def test_a_plant_whose_point_a_run_of_weathernext_lacks_is_served_without_it(
    plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> None:
    _keep_tomorrow(ensemble_run, evening_run, cloud_run)
    keep(Site(37.5, 33.0, 1000.0), _dawn_run(TOMORROW))

    run_morning_schedule(plant, monkeypatch)

    assert _versions(plant) == _all(NEW)
    row = _tomorrow(plant)
    assert "failed_versions" not in row.diagnostics
    CentreRun.objects.filter(source=Source.WEATHERNEXT).delete()
    for name in ("centre_runs", "calculation"):
        row.inputs.pop(name)
    assert _figures(row, NEW) == row.steps


def test_the_hours_of_weathernext_are_told_by_their_end() -> None:
    (run,) = keep(SITE, weathernext_runs(TOMORROW)[0])
    assert run.layout["hours_end_utc"][0] == 1

    light = _read(Source.WEATHERNEXT, SITE)[TOMORROW]

    expected = weathernext_light(SITE, TOMORROW, cloud_of(TOMORROW))
    assert light == pytest.approx(expected, abs=1)


def test_an_issue_without_runs_is_compared_on_what_had_come_by_then(
    plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> None:
    _keep_tomorrow(evening_run)
    with monkeypatch.context() as before:
        issue_only_by(before, BEFORE)
        run_morning_schedule(plant, monkeypatch)
    row = _tomorrow(plant)
    assert row.version == BEFORE
    _keep_tomorrow(morning_run)
    prepared = prepare_recorded_issue(row)

    compared = run_arm(NEW, prepared, recorded_call(row).site, TOMORROW)

    assert compared.error is None
    target = prepared.centre_pins(TOMORROW, NEW)["target"]
    assert isinstance(target, dict)
    assert target["met_office"]["starts_at"] == "2026-12-09T18:00:00+00:00"

    CentreRun.objects.filter(day=TOMORROW).delete()
    without_runs = prepare_recorded_issue(row)
    assert _figures_of(NEW, without_runs, row) == _figures_of(BEFORE, without_runs, row)


def test_runs_that_cannot_be_read_in_time_leave_every_day_to_the_base(
    plant: Plant, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _keep_tomorrow(ensemble_run, evening_run, cloud_run)
    monkeypatch.setattr(issue, "CENTRE_READ_LIMIT", timedelta(milliseconds=200))

    with caplog.at_level(logging.ERROR), locked("weather_centres_"):
        run_morning_schedule(plant, monkeypatch)

    assert _versions(plant) == _all(NEW)
    assert set(_withheld(plant)) == {TODAY, TOMORROW, AFTER}
    logged_versions = {
        (r.msg.get("version"), r.msg.get("error_type"))
        for r in caplog.records
        if isinstance(r.msg, dict)
    }
    for version in (NEW, BEFORE):
        assert (version, "OperationalError") in logged_versions
    assert _rings(plant)


def _of_another_shape(run: CentreRun) -> None:
    run.layout["shape"][0] += 1


def _of_another_country(run: CentreRun) -> None:
    run.layout["latitudes"]["first"] += 20


@pytest.mark.parametrize("damage", [_of_another_shape, _of_another_country])
def test_a_run_of_both_versions_that_cannot_answer_leaves_every_day_to_the_base(
    plant: Plant,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    damage: Callable[[CentreRun], None],
) -> None:
    _keep_tomorrow(ensemble_run, evening_run, cloud_run)
    run = CentreRun.objects.get(source=Source.ENSEMBLE, day=TODAY - 3 * DAY)
    damage(run)
    run.save()

    with caplog.at_level(logging.ERROR):
        run_morning_schedule(plant, monkeypatch)

    assert _versions(plant) == _all(NEW)
    withheld = _withheld(plant)
    assert set(withheld) == {TODAY, TOMORROW, AFTER}
    for row in MethodIssue.objects.all():
        assert row.issued_at < WINDOW[0] + MINUTE
        failed = row.diagnostics["failed_versions"]
        assert set(failed) == {NEW, BEFORE}
        assert withheld[row.target_date] == failed[NEW]
        logged_versions = {
            (r.msg.get("version"), r.msg.get("error_type"))
            for r in caplog.records
            if isinstance(r.msg, dict)
        }
        for version, error in failed.items():
            assert (version, error) in logged_versions


def test_a_failed_version_rings_until_the_day_has_a_forecast_without_one(
    plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> None:
    _keep_tomorrow(ensemble_run, evening_run, cloud_run)
    run = CentreRun.objects.get(source=Source.ENSEMBLE, day=TODAY)
    _of_another_shape(run)
    run.save()
    run_morning_schedule(plant, monkeypatch)

    assert _rings(plant)
    assert not _rings(plant, 3 * DAY)

    for row in list(MethodIssue.objects.all()):
        assert _rings(plant)
        row.pk = None
        row.slot_at += HOUR
        row.issued_at += HOUR
        del row.diagnostics["failed_versions"]
        row.save()
    assert not _rings(plant)


def _other_numbers(row: CentreRun) -> bytes:
    return packed(np.ones(row.layout["shape"]), 1)


@pytest.mark.parametrize("damage", [lambda _: b"damaged", _other_numbers], ids=["torn", "other"])
def test_a_damaged_run_of_the_past_is_not_used_and_is_read_again(
    plant: Plant,
    monkeypatch: pytest.MonkeyPatch,
    pyracast_logs: pytest.LogCaptureFixture,
    damage: Callable[[CentreRun], bytes],
) -> None:
    _keep_tomorrow(ensemble_run, evening_run, cloud_run)
    run = ensemble_run(TODAY)
    row = CentreRun.objects.get(source=run.source, starts_at=run.starts_at)
    CentreRun.objects.filter(pk=row.pk).update(content=damage(row))

    run_morning_schedule(plant, monkeypatch)

    issues = list(MethodIssue.objects.all())
    failed = [issue for issue in issues if "failed_versions" in issue.diagnostics]
    assert 0 < len(failed) < len(issues)
    for issued in issues:
        assert issued.inputs["calculation"]["corrected"] == (issued not in failed)
        assert row.pk not in issued.inputs.get("centre_runs", {"ids": []})["ids"]
    assert f"centre_run_damaged id={row.pk}" in pyracast_logs.text
    emptied = CentreRun.objects.get(pk=row.pk)
    assert (model_to_dict(emptied), emptied.content) == (model_to_dict(row), b"")
    later = timezone.now() + HOUR
    monkeypatch.setattr(timezone, "now", lambda: later)
    assert run in {due.run for due in collection._due_runs_with_mode(later)}

    answer = ReadRun(later, later, 1, row.layout, bytes(row.content or b""))
    monkeypatch.setattr(collection, "read_apart", lambda *_args, **_options: answer)
    deliver(run)

    again = CentreRun.objects.get(source=run.source, starts_at=run.starts_at)
    assert (model_to_dict(again), again.content) == (model_to_dict(row), row.content)


def test_a_forecast_outlives_the_damage_that_another_reader_found_in_one_of_its_runs(
    plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> None:
    _keep_tomorrow(ensemble_run, evening_run, cloud_run)
    _keep_weathernext(5)
    run_morning_schedule(plant, monkeypatch)
    row = _tomorrow(plant)

    def next_round() -> tuple[object, object]:
        again = updated([row], row.capacity)[row.pk]
        payloads, made = again.values["payloads"], again.inputs["calculation"]
        assert isinstance(payloads, dict)
        assert isinstance(made, dict)
        return payloads["60"]["model_version"], made["corrected"]

    figures = {version: _figures(row, version) for version in (NEW, BEFORE)}
    assert next_round() == (NEW, True)
    run = CentreRun.objects.get(source=Source.WEATHERNEXT, day=TODAY)
    CentreRun.objects.filter(pk=run.pk).update(content=_other_numbers(run))

    _again(row, MethodIssueOrigin.RETROSPECTIVE)

    assert CentreRun.objects.get(pk=run.pk).content == b""
    assert next_round() == (BEFORE, True)
    assert _figures(row, BEFORE) == figures[BEFORE]

    collection._save_rows([stored_run(SITE, _dawn_run(TODAY), cloud_of(TODAY))])

    assert next_round() == (NEW, True)
    assert {version: _figures(row, version) for version in figures} == figures


def test_a_whole_run_that_a_forecast_cannot_read_is_kept(
    plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> None:
    _keep_tomorrow(ensemble_run, evening_run, cloud_run)
    runs = CentreRun.objects.filter(source=Source.ENSEMBLE, day=TODAY)
    held = list(runs.values_list("pk", flat=True))
    runs.update(layout={})

    run_morning_schedule(plant, monkeypatch)

    assert _tomorrow(plant).diagnostics["failed_versions"]
    assert list(runs.values_list("pk", flat=True)) == held


def test_production_above_the_declared_power_refuses_every_calculation(
    plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> None:
    _keep_tomorrow(ensemble_run, evening_run, cloud_run)
    monkeypatch.setattr(base_version, "MAX_MEAN_LEVEL", 0.0)

    run_morning_schedule(plant, monkeypatch)

    for row in MethodIssue.objects.all():
        assert (row.version, row.status) == (NEW, "facts_incomplete")
        assert row.inputs["calculation"] == {"corrected": False}
        assert not {"correction", "reserve_for"} & row.diagnostics.keys()


def _computed_again(row: MethodIssue) -> Callable[[], list[MethodIssue]]:
    site, configuration = recorded_call(row).site, row.configuration
    assert configuration is not None
    prepared = replace(prepare_recorded_issue(row), centre_runs=None)
    return lambda: issue.compute_rows(site, configuration, prepared, lambda: 0.0, label=row.slot_at)


@pytest.mark.parametrize("marked", [True, False], ids=["marked for rollback", "aborted"])
def test_a_broken_transaction_ends_the_call_instead_of_the_new_version(
    plant: Plant, monkeypatch: pytest.MonkeyPatch, marked: bool
) -> None:
    _keep_tomorrow(ensemble_run, evening_run, cloud_run)
    run_morning_schedule(plant, monkeypatch)
    compute = _computed_again(_tomorrow(plant))

    with transaction.atomic():
        if marked:
            transaction.set_rollback(True)
        else:
            with pytest.raises(DatabaseError), connection.cursor() as cursor:
                cursor.execute("SELECT 1 / 0")
        with pytest.raises(DatabaseError):
            compute()
        transaction.set_rollback(True)


def test_a_connection_lost_while_the_runs_are_read_leaves_every_day_to_the_base(
    plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> None:
    _keep_tomorrow(ensemble_run, evening_run, cloud_run)

    def lose_the_connection(*_: object, **__: object) -> None:
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_terminate_backend(pg_backend_pid())")

    monkeypatch.setattr(inputs, "read_source", lose_the_connection)
    run_morning_schedule(plant, monkeypatch)

    assert _versions(plant) == _all(NEW)
    assert set(_withheld(plant)) == {TODAY, TOMORROW, AFTER}


def test_without_any_run_for_tomorrow_its_base_answers_at_once(
    plant: Plant, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING):
        run_morning_schedule(plant, monkeypatch)

    assert _versions(plant) == _all(NEW)
    assert _withheld(plant) == {TOMORROW: "no_run_of_a_weather_centre"}
    assert _tomorrow(plant).issued_at < WINDOW[0] + MINUTE
    for version in (NEW, BEFORE):
        withheld = f"method_version_withheld plant_id={plant.pk} version={version}"
        assert f"{withheld} statuses=no_run_of_a_weather_centre" in caplog.messages
    assert not _rings(plant)


def test_a_plant_outside_what_was_learnt_has_the_base_for_good(
    owner: User, plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """DC over AC is 1.06; no later run brings the correction, so the days are no reserve."""
    _keep_tomorrow(ensemble_run, evening_run, cloud_run)
    capacity = capacity_of(plant)
    rows = tuple(replace(held, dc_capacity_mw=84.8) for held in capacity_rows(capacity))
    enrol_capacity(plant, owner, REFERENCE - HOUR, rows)

    run_morning_schedule(plant, monkeypatch)

    assert _versions(plant) == _all(NEW)
    for row in MethodIssue.objects.all():
        assert row.inputs["calculation"] == {"corrected": False}
        assert row.diagnostics["correction_withheld"] == "outside_what_was_learnt:dcac"
        assert not {"reserve_for", "failed_versions"} & row.diagnostics.keys()
    assert not _rings(plant)


def test_pinned_base_rechecks_only_dcac_on_each_target_day(
    owner: User, plant: Plant, monkeypatch: pytest.MonkeyPatch, damage_nets: Callable[..., None]
) -> None:
    _keep_tomorrow(ensemble_run, evening_run, cloud_run)
    (held,) = capacity_rows(capacity_of(plant))
    low = replace(held, dc_capacity_mw=84.8)
    enrol_capacity(plant, owner, REFERENCE - HOUR, (low,))
    run_morning_schedule(plant, monkeypatch)
    rows = _days_ahead()
    dcac = "outside_what_was_learnt:dcac"
    for row in rows:
        assert row.diagnostics["correction_withheld"] == dcac
        row.diagnostics["correction_withheld"] = dcac + "+sun"

    def reasons(first: float, second: float) -> dict[date, object]:
        dated = (
            replace(low, dc_capacity_mw=first),
            replace(low, first_day=AFTER, entry=low.entry + 1, dc_capacity_mw=second),
        )
        revised = enrol_capacity(plant, owner, REFERENCE + HOUR, dated)
        answers = updated(rows, revised)
        return {r.target_date: answers[r.pk].diagnostics["correction_withheld"] for r in rows}

    eligible = "no_correction_served"
    assert reasons(86.4, 100.0) == {TOMORROW: dcac, AFTER: eligible}
    # Just beyond the decimal limits, but exactly at both endpoints in fit precision.
    assert reasons(90.3999999, 144.0000001) == {TOMORROW: eligible, AFTER: eligible}
    with monkeypatch.context() as unavailable:
        unavailable.setattr(issue, "SERVED", (issue.SERVED[-1],))
        assert reasons(86.4, 145.0) == {TOMORROW: eligible, AFTER: eligible}
    damage_nets(BEFORE)
    assert reasons(86.4, 145.0) == {TOMORROW: eligible, AFTER: eligible}


def test_the_days_ahead_share_the_values_of_the_runs_they_share(
    plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_morning_schedule(plant, monkeypatch)
    prepared = replace(prepare_recorded_issue(_tomorrow(plant)), centre_runs=None)

    tomorrow, after = (prepared.centre(day, NEW) for day in (TOMORROW, AFTER))

    assert set(tomorrow.met_office) == set(after.met_office) != set()
    assert tomorrow.met_office is after.met_office


def test_a_damaged_file_of_the_new_version_gives_way_to_the_one_before_and_rings(
    plant: Plant, monkeypatch: pytest.MonkeyPatch, damage_nets: Callable[..., None]
) -> None:
    _keep_tomorrow(ensemble_run, evening_run, cloud_run)
    damage_nets(NEW)

    run_morning_schedule(plant, monkeypatch)

    assert _versions(plant) == _all(BEFORE)
    row = _tomorrow(plant)
    assert row.issued_at < WINDOW[0] + MINUTE
    assert row.diagnostics["failed_versions"] == {NEW: "DamagedCorrectionFileError"}
    assert row.diagnostics["reserve_for"] == NEW
    assert _withheld(plant) == {AFTER: "DamagedCorrectionFileError"}
    assert _rings(plant)


def test_a_day_that_only_the_new_version_withholds_goes_to_the_one_before_in_silence(
    plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> None:
    _keep_tomorrow(ensemble_run, evening_run, cloud_run)

    def withheld(version: str, *asked: Any, **options: Any) -> DayForecast:
        if version == NEW:
            raise WithheldError("outside_what_was_learnt")
        return centre_forecast(version, *asked, **options)

    monkeypatch.setattr(issue, "centre_forecast", withheld)
    run_morning_schedule(plant, monkeypatch)

    assert _versions(plant) == _all(BEFORE)
    assert "failed_versions" not in _tomorrow(plant).diagnostics
    assert not _rings(plant)


def test_damaged_files_of_both_versions_leave_every_day_to_the_base(
    plant: Plant,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    damage_nets: Callable[..., None],
) -> None:
    _keep_tomorrow(ensemble_run, evening_run, cloud_run)
    damage_nets(NEW, BEFORE)

    with caplog.at_level(logging.ERROR):
        run_morning_schedule(plant, monkeypatch)
        row = _tomorrow(plant)

        def fail(*_: object) -> None:
            raise ArithmeticError("no figures")

        monkeypatch.setattr(issue, "base_forecast", fail)
        assert row.configuration is not None
        again = issue.compute_rows(
            recorded_call(row).site,
            row.configuration,
            prepare_recorded_issue(row),
            lambda: 0.0,
            label=row.slot_at,
        )

    assert _versions(plant) == _all(NEW)
    assert set(_withheld(plant)) == {TODAY, TOMORROW, AFTER}
    assert {(day.version, day.status) for day in again} == {(NEW, "method_error")}
    assert not any("reserve_for" in day.diagnostics for day in again)
    failed = {day.target_date: list(day.diagnostics["failed_versions"]) for day in again}
    assert failed == {TOMORROW: [NEW, BEFORE], AFTER: [NEW, BEFORE]}
    logged_versions = {
        (r.msg.get("version"), r.msg.get("error_type"))
        for r in caplog.records
        if isinstance(r.msg, dict)
    }
    for version in (NEW, BEFORE):
        assert (version, "DamagedCorrectionFileError") in logged_versions


def _served(monkeypatch: pytest.MonkeyPatch, *versions: str) -> None:
    corrections = (Calculation(version) for version in versions)
    monkeypatch.setattr(issue, "SERVED", (*corrections, OWN_BASE))


@pytest.mark.parametrize(
    ("versions", "answers"), [((BEFORE,), BEFORE), ((), NEW)], ids=["one back", "both back"]
)
def test_one_constant_takes_a_version_back(
    plant: Plant, monkeypatch: pytest.MonkeyPatch, versions: tuple[str, ...], answers: str
) -> None:
    _served(monkeypatch, *versions)
    _keep_tomorrow(ensemble_run, evening_run, cloud_run)

    run_morning_schedule(plant, monkeypatch)

    assert _versions(plant) == _all(answers)
    assert _tomorrow(plant).issued_at < WINDOW[0] + MINUTE
    row = _row(plant, AFTER)
    why = "no_run_of_a_weather_centre" if versions else "no_correction_served"
    again = updated([row], row.capacity)[row.pk]
    assert again.values["steps"] == row.steps
    for made in (row, again):
        assert made.inputs["calculation"] == {"corrected": False}
        assert made.diagnostics["correction_withheld"] == why

    CentreRun.objects.filter(day=TOMORROW).delete()
    tomorrow = _tomorrow(plant)
    tomorrow.inputs.pop("centre_runs", None)
    past = _again(tomorrow, MethodIssueOrigin.RETROSPECTIVE)
    assert (past.status, past.diagnostics["correction_withheld"]) == ("issued", why)


@pytest.mark.parametrize(
    ("stored", "served_now"), [(BEFORE, (NEW, BEFORE)), (NEW, (BEFORE,))], ids=["switch", "back"]
)
def test_a_change_of_the_constant_leaves_a_stored_day_to_its_own_version(
    plant: Plant, monkeypatch: pytest.MonkeyPatch, stored: str, served_now: tuple[str, ...]
) -> None:
    _keep_tomorrow(ensemble_run, evening_run, cloud_run)
    _keep_weathernext(3)
    with monkeypatch.context() as then:
        _served(then, stored)
        run_morning_schedule(plant, monkeypatch)
    issued = list(MethodIssue.objects.order_by("pk").values())
    _served(monkeypatch, *served_now)

    run_morning_schedule(plant, monkeypatch, start=WINDOW[-1] + TICK)
    row = _tomorrow(plant)
    again = updated([row], row.capacity)[row.pk]

    assert list(MethodIssue.objects.order_by("pk").values()) == issued
    payloads = again.values["payloads"]
    assert isinstance(payloads, dict)
    assert payloads["60"]["model_version"] == row.version == stored
    assert again.values["steps"] == row.steps


def _again(row: MethodIssue, origin: MethodIssueOrigin) -> MethodIssue:
    assert row.configuration is not None
    rows = issue.compute_rows(
        recorded_call(row).site,
        row.configuration,
        prepare_recorded_issue(row),
        lambda: 0.0,
        label=row.slot_at,
        origin=origin,
    )
    (again,) = [day for day in rows if day.target_date == row.target_date]
    return again


def test_past_days_have_the_version_of_tomorrow(
    plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> None:
    _keep_tomorrow(ensemble_run, evening_run, cloud_run)
    run_morning_schedule(plant, monkeypatch)
    row = _tomorrow(plant)

    again = _again(row, MethodIssueOrigin.RETROSPECTIVE)

    assert (again.version, again.steps) == (NEW, row.steps)
    assert again.inputs["calculation"] == row.inputs["calculation"]


def test_a_past_day_takes_no_other_version(
    plant: Plant, monkeypatch: pytest.MonkeyPatch, damage_nets: Callable[..., None]
) -> None:
    """A fault leaves it to be computed again; without runs its base is all it can have."""
    _keep_tomorrow(ensemble_run, evening_run, cloud_run)
    run_morning_schedule(plant, monkeypatch)
    row = _tomorrow(plant)
    damage_nets(NEW)

    failed = _again(row, MethodIssueOrigin.RETROSPECTIVE)

    assert (failed.version, failed.status) == (NEW, "method_error")
    assert _again(row, MethodIssueOrigin.LIVE).version == BEFORE
    _hold_fits(monkeypatch, {NEW: (DECEMBER_FIT, SERVED_FIT)})
    CentreRun.objects.filter(day=TOMORROW).delete()
    row.inputs.pop("centre_runs")
    past = _again(row, MethodIssueOrigin.RETROSPECTIVE)
    assert (past.version, past.status) == (NEW, "issued")
    assert past.inputs["calculation"] == {"corrected": False}
    assert past.diagnostics["correction_withheld"] == "no_run_of_a_weather_centre"
    assert "reserve_for" not in past.diagnostics


def test_a_day_of_the_base_stays_on_it_when_its_runs_and_fits_can_be_read_again(
    plant: Plant, monkeypatch: pytest.MonkeyPatch, damage_nets: Callable[..., None]
) -> None:
    _keep_tomorrow(ensemble_run, evening_run, cloud_run)
    with monkeypatch.context() as broken:
        broken.setattr(issue, "centre_forecast", _refused)
        run_morning_schedule(plant, monkeypatch)
    row = _tomorrow(plant)
    assert _withheld(plant)[TOMORROW] == "ArithmeticError"

    again = updated([row], row.capacity)[row.pk]

    assert _figures(row, NEW) == again.values["steps"] == row.steps
    assert again.inputs["calculation"] == {"corrected": False}
    assert again.diagnostics["correction_withheld"] == "ArithmeticError"
    row.inputs.pop("calculation")
    assert _figures(row, NEW) != row.steps


def test_a_day_keeps_the_fit_that_made_it(plant: Plant, monkeypatch: pytest.MonkeyPatch) -> None:
    """One from before the record named the fit has that of its day."""
    _keep_tomorrow(ensemble_run, evening_run, cloud_run)
    run_morning_schedule(plant, monkeypatch)
    row = _tomorrow(plant)
    unnamed = _tomorrow(plant)
    unnamed.inputs.pop("calculation")
    assert _figures(unnamed, NEW) == row.steps
    assert updated([unnamed], row.capacity)[row.pk].values["steps"] == row.steps

    later = replace(
        DECEMBER_FIT, net=SERVED_FIT.net, net_sha256=SERVED_FIT.net_sha256, first_day=TOMORROW
    )
    _hold_fits(monkeypatch, {NEW: (DECEMBER_FIT, later)})

    assert _figures(row, NEW) == row.steps
    assert _figures(unnamed, NEW) != row.steps


def _refused(*_: object, **__: object) -> DayForecast:
    raise ArithmeticError("no figures")


def _figures_of(version: str, prepared: inputs.Prepared, row: MethodIssue) -> object:
    produced = run_arm(version, prepared, recorded_call(row).site, row.target_date)
    assert produced.day is not None, produced.error
    return produced.day.steps


def _figures(row: MethodIssue, version: str) -> object:
    return _figures_of(version, prepare_recorded_issue(row), row)


def test_an_issue_with_the_last_days_is_computed_again_and_the_version_before_beside_it(
    plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> None:
    _keep_tomorrow(ensemble_run, evening_run, cloud_run)
    _keep_weathernext(30)
    run_morning_schedule(plant, monkeypatch, start=WINDOW[-1] + TICK)
    row = _tomorrow(plant)
    assert row.version == NEW
    before = _figures(row, BEFORE)

    CentreRun.objects.filter(source=Source.WEATHERNEXT).update(published_at=row.issued_at + HOUR)
    prepared = prepare_recorded_issue(row)

    assert recorded_inputs_match(row, prepared)
    assert _figures(row, NEW) == row.steps
    assert _figures(row, BEFORE) == before != row.steps
    target = prepared.centre_pins(TOMORROW, BEFORE)["target"]
    assert target == {name: run for name, run in _target(row).items() if name != "weathernext"}


def test_an_issue_of_the_version_before_is_compared_with_the_runs_that_only_the_new_one_reads(
    plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> None:
    _keep_tomorrow(ensemble_run, evening_run, cloud_run)
    with monkeypatch.context() as before:
        _served(before, BEFORE)
        run_morning_schedule(plant, monkeypatch, start=WINDOW[-1] + TICK)
    row = _tomorrow(plant)
    assert row.version == BEFORE
    without = _figures(row, NEW)
    _keep_weathernext(30)
    _keep_tomorrow(morning_run)

    assert _figures(row, NEW) != without
    assert _figures(row, BEFORE) == row.steps
    target = prepare_recorded_issue(row).centre_pins(TOMORROW, NEW)["target"]
    assert isinstance(target, dict)
    assert target["met_office"] == _target(row)["met_office"]
    assert "weathernext" in target


def test_a_recorded_run_of_weathernext_that_is_damaged_stops_only_the_version_that_reads_it(
    plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> None:
    _keep_tomorrow(ensemble_run, evening_run, cloud_run)
    _keep_weathernext(5)
    run_morning_schedule(plant, monkeypatch)
    assert _tomorrow(plant).version == NEW
    CentreRun.objects.filter(source=Source.WEATHERNEXT, day=TODAY).update(content=b"damaged")

    with read_snapshot():
        report = replay_report(
            plant,
            TOMORROW,
            TOMORROW,
            timezone.now(),
            ReplayArms(BEFORE, None),
            tolerance_percent=Decimal(8),
        )

    (day,) = report.days
    assert (day.a.error, day.b.error, day.b.status) == ("DamagedStoredDataError", None, "issued")
    (mismatch,) = report.replay_check.mismatches
    assert (mismatch.inputs_equal, mismatch.output_equal) == (True, False)


@pytest.mark.parametrize("damage", [{"content": b"damaged"}, {"layout": {"points": None}}])
def test_an_update_whose_recorded_run_is_damaged_takes_the_version_that_does_not_read_it(
    plant: Plant,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    damage: dict[str, Any],
) -> None:
    _keep_tomorrow(ensemble_run, evening_run, cloud_run)
    _keep_weathernext(5)
    run_morning_schedule(plant, monkeypatch)
    row = _tomorrow(plant)
    assert row.version == NEW
    CentreRun.objects.filter(source=Source.WEATHERNEXT, day=TOMORROW).update(**damage)

    again = updated([row], row.capacity)[row.pk]

    assert f"forecast_update_withheld version={NEW}" in caplog.text
    payloads = again.values["payloads"]
    assert isinstance(payloads, dict)
    assert payloads["60"]["model_version"] == BEFORE


def test_damaged_weathernext_is_skipped_at_the_target_and_fails_in_history(
    plant: Plant, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _keep_tomorrow(ensemble_run, evening_run, cloud_run)
    _keep_weathernext(5)
    CentreRun.objects.filter(source=Source.WEATHERNEXT, day=TODAY).update(content=b"damaged")

    with caplog.at_level(logging.ERROR):
        run_morning_schedule(plant, monkeypatch)

    assert _versions(plant) == {**_all(BEFORE), TODAY.isoformat(): NEW}
    today = _row(plant, TODAY)
    assert "weathernext" not in today.inputs["centre_runs"]["target"]
    assert "failed_versions" not in today.diagnostics
    assert list(_tomorrow(plant).diagnostics["failed_versions"]) == [NEW]
    assert any(
        isinstance(r.msg, dict) and r.msg.get("version") == NEW and r.msg.get("error_type")
        for r in caplog.records
    )
    assert _rings(plant)
