import logging
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from types import MappingProxyType

import pytest
from django.conf import LazySettings
from django.contrib.auth.models import User
from django.db import connections
from django.test import Client
from django.utils import timezone
from dramatiq.brokers.stub import StubBroker

from pyracast.forecast_method.contract import Site
from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts import forecast_update_runtime as updates
from pyracast.method_forecasts import issue
from pyracast.method_forecasts.forecast_update_scope import DueCall
from pyracast.method_forecasts.inputs import recorded_call, recorded_inputs_match
from pyracast.method_forecasts.models import MethodCheck, MethodSlotJob, SlotStatus
from pyracast.method_forecasts.replay_reads import run_arm
from pyracast.method_forecasts.runtime import deliver_method_issue
from pyracast.orchestration.dispatcher import phases
from pyracast.orchestration.kinds import register_actors
from pyracast.plants.models import MethodIssue, MethodIssueOrigin, Plant
from pyracast.shared_correction import day_net
from pyracast.weather_centres.models import CentreRun
from pyracast.weather_centres.runs import (
    Run,
    Source,
    cloud_run,
    ensemble_run,
    evening_run,
    morning_run,
)
from tests.support import morning_history
from tests.support.centre_weather import cloud_of, keep, keep_history, weather_hour
from tests.support.forecast_replay import prepare_recorded_issue
from tests.support.morning_history import (
    AFTER,
    DAY,
    HOUR,
    REFERENCE,
    TICK,
    TODAY,
    TOMORROW,
    WINDOW,
    make_tracker_site,
    run_morning_schedule,
    seed_meter_days,
    seed_weather_history,
    solar_transport,
)

pytestmark = pytest.mark.django_db(transaction=True)

NEW, SHARED, USUAL = "open-blend-v6", "open-blend-v5-shared", "open-blend-v4"
SITE = Site(39.0, 35.0, 1000.0)
RECORD_DAYS = 181
CENTRE_DAYS = 40
MINUTE = timedelta(minutes=1)


def _shine(monkeypatch: pytest.MonkeyPatch, named_after: timedelta) -> None:
    monkeypatch.setattr(
        morning_history,
        "_solar_point",
        lambda at, model: weather_hour(
            SITE, at - named_after, morning_history.MODEL_FACTORS[model]
        ),
    )


@pytest.fixture
def owner(monkeypatch: pytest.MonkeyPatch, settings: LazySettings) -> User:
    """Of one plant with a long record, whose centres' runs are held until today."""
    solar_transport(monkeypatch, settings)
    monkeypatch.setattr(timezone, "now", lambda: REFERENCE - HOUR)
    first = TODAY - RECORD_DAYS * DAY
    member, _, _, _, plant = make_tracker_site(label="tomorrow", first_day=first)
    _shine(monkeypatch, timedelta(0))
    seed_weather_history(39.0, 35.0, first, TODAY - DAY)
    seed_meter_days(
        plant, member, first, TODAY - DAY, share=lambda hour: 0.6 * cloud_of(hour.date())
    )
    # The provider names an hour by its end.
    _shine(monkeypatch, HOUR)
    keep_history(SITE, TODAY - CENTRE_DAYS * DAY, TODAY)
    return member


@pytest.fixture
def plant(owner: User) -> Plant:
    return Plant.objects.get()


@pytest.fixture
def damaged_net(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    day_net.day_net.cache_clear()
    monkeypatch.setattr(day_net, "FILE_SHA256", "0" * 64)
    yield
    day_net.day_net.cache_clear()


def _versions(plant: Plant) -> dict[str, str]:
    rows = MethodIssue.objects.filter(plant=plant, origin=MethodIssueOrigin.LIVE)
    assert set(rows.values_list("status", flat=True)) == {"issued"}
    return {row.target_date.isoformat(): row.version for row in rows}


def _all(tomorrow: str) -> dict[str, str]:
    return {
        TODAY.isoformat(): SHARED,
        TOMORROW.isoformat(): tomorrow,
        AFTER.isoformat(): SHARED,
    }


def _tomorrow(plant: Plant) -> MethodIssue:
    return MethodIssue.objects.get(plant=plant, target_date=TOMORROW)


def _target(row: MethodIssue) -> dict[str, dict[str, object]]:
    target: dict[str, dict[str, object]] = row.inputs["centre_runs"]["target"]
    return target


def _keep_tomorrow(*wanted: Callable[..., Run]) -> None:
    keep(SITE, *(run(TOMORROW) for run in wanted))


def _powers(row: MethodIssue) -> list[float]:
    assert row.steps is not None
    return [step["power_mw"] for step in row.steps]


def test_tomorrow_reads_the_weather_centres_and_the_other_days_do_not(
    owner: User, plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> None:
    _keep_tomorrow(ensemble_run, evening_run, morning_run, cloud_run)

    run_morning_schedule(plant, monkeypatch)

    assert _versions(plant) == _all(NEW)
    row = _tomorrow(plant)
    assert row.slot_at == REFERENCE
    assert set(_target(row)) == {"ensemble", "met_office", "cloud_layers"}
    held = CentreRun.objects.get(
        source=Source.MET_OFFICE, starts_at=morning_run(TOMORROW).starts_at
    )
    assert _target(row)["met_office"] == {
        "id": held.pk,
        "starts_at": "2026-12-10T00:00:00+00:00",
        "road": "aws",
        "sha256": held.sha256,
    }
    assert len(row.inputs["centre_runs"]["ids"]) == 2 * (CENTRE_DAYS + 2) + 1
    assert all(
        "centre_runs" not in other.inputs for other in MethodIssue.objects.exclude(pk=row.pk)
    )
    assert row.diagnostics["method"]["model"] == "centres"

    client = Client()
    client.force_login(owner)
    answer = client.get(
        f"/api/tenants/{plant.region.tenant_id}/regions/{plant.region_id}"
        f"/plants/{plant.pk}/forecast/",
        {"date": TOMORROW.isoformat()},
    )
    assert answer.status_code == 200
    for word in ("open-blend", "ukmo", "ensemble", "centres"):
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
    produced = run_arm(row.version, prepared, call.site)
    assert (produced.error, set(produced.days)) == (None, {TOMORROW})
    assert produced.days[TOMORROW].steps == row.steps

    row.inputs["centre_runs"]["sha256"] = "0" * 64
    assert not recorded_inputs_match(row, prepared)


def test_an_update_computes_each_day_with_its_own_version(
    plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> None:
    _keep_tomorrow(ensemble_run, morning_run, cloud_run)
    run_morning_schedule(plant, monkeypatch)
    rows = list(MethodIssue.objects.filter(target_date__gt=TODAY).order_by("-target_date"))
    assert [row.version for row in rows] == [SHARED, NEW]

    (group,) = updates._prepared_together(rows)
    due = DueCall(
        call_key=(plant.pk, REFERENCE, REFERENCE),  # type: ignore[arg-type]
        lane="",
        priority_band=0,
        focus_date=TOMORROW,
        directly_covered=True,
        automatic_candidate=True,
        target_call_fingerprint="",
        reason="",
        target_days=(TOMORROW, AFTER),
        issue_ids=tuple(row.pk for row in rows),
        day_fingerprints=MappingProxyType({}),
        incident_revision_ids=(),
        capacity=rows[0].capacity,
    )
    again = updates._recalculate(
        group, due, "Europe/Istanbul", known_at=REFERENCE + HOUR, started=0.0
    )

    for row in rows:
        assert again[row.pk].values["steps"] == row.steps
        assert ("centre_runs" in again[row.pk].inputs) == (row.version == NEW)
    tomorrow = _tomorrow(plant)
    assert again[tomorrow.pk].inputs["centre_runs"] == tomorrow.inputs["centre_runs"]


@pytest.mark.parametrize(
    ("held", "sources"),
    [
        ((ensemble_run, evening_run, cloud_run), {"ensemble", "met_office", "cloud_layers"}),
        ((ensemble_run, cloud_run), {"ensemble", "cloud_layers"}),
        ((evening_run,), {"met_office"}),
    ],
    ids=["evening run", "no met office", "met office alone"],
)
def test_tomorrow_goes_out_at_the_first_check_with_what_is_there(
    plant: Plant,
    monkeypatch: pytest.MonkeyPatch,
    held: tuple[Callable[..., Run], ...],
    sources: set[str],
) -> None:
    _keep_tomorrow(*held)

    run_morning_schedule(plant, monkeypatch)

    assert _versions(plant) == _all(NEW)
    row = _tomorrow(plant)
    assert row.issued_at < WINDOW[0] + MINUTE
    assert set(_target(row)) == sources
    if evening_run in held:
        assert _target(row)["met_office"]["starts_at"] == "2026-12-09T18:00:00+00:00"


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


def test_without_any_run_for_tomorrow_the_version_before_answers_at_once(
    plant: Plant, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING):
        run_morning_schedule(plant, monkeypatch)

    assert _versions(plant) == _all(SHARED)
    assert _tomorrow(plant).issued_at < WINDOW[0] + MINUTE
    withheld = f"method_version_withheld plant_id={plant.pk} version={NEW}"
    assert f"{withheld} statuses=no_run_of_a_weather_centre" in caplog.messages


@pytest.mark.usefixtures("damaged_net")
def test_a_damaged_file_leaves_tomorrow_to_the_version_before(
    plant: Plant, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _keep_tomorrow(ensemble_run, morning_run, cloud_run)

    with caplog.at_level(logging.ERROR):
        run_morning_schedule(plant, monkeypatch)
        row = _tomorrow(plant)

        def fail(*_: object) -> None:
            raise ArithmeticError("no figures")

        monkeypatch.setattr(issue, "open_blend_v5_shared", fail)
        assert row.configuration is not None
        again = issue.compute_rows(
            recorded_call(row).site,
            row.configuration,
            prepare_recorded_issue(row),
            lambda: 0.0,
            label=row.slot_at,
        )

    assert _versions(plant) == _all(SHARED)
    assert {day.version for day in again} == {USUAL}
    assert f"version={NEW} error_type=DamagedCorrectionFileError" in caplog.text


def test_one_constant_takes_the_version_back(plant: Plant, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(issue, "TOMORROW_VERSION", issue.LONG_RECORD_VERSION)
    _keep_tomorrow(ensemble_run, evening_run, cloud_run)

    run_morning_schedule(plant, monkeypatch)

    assert _versions(plant) == _all(SHARED)
    assert _tomorrow(plant).issued_at < WINDOW[0] + MINUTE


def test_a_past_day_is_estimated_with_the_version_before(
    plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> None:
    _keep_tomorrow(ensemble_run, morning_run, cloud_run)
    run_morning_schedule(plant, monkeypatch)
    row = _tomorrow(plant)
    assert row.configuration is not None

    def versions(origin: MethodIssueOrigin) -> set[str]:
        assert row.configuration is not None
        again = issue.compute_rows(
            recorded_call(row).site,
            row.configuration,
            prepare_recorded_issue(row),
            lambda: 0.0,
            label=row.slot_at,
            origin=origin,
        )
        return {day.version for day in again if day.target_date == TOMORROW}

    assert versions(MethodIssueOrigin.SHADOW) == {NEW}
    assert versions(MethodIssueOrigin.RETROSPECTIVE) == {SHARED}
    assert local_day_bounds(TOMORROW, "Europe/Istanbul")[0] > row.issued_at
