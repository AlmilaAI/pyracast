from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from statistics import fmean
from typing import Any
from unittest.mock import patch

import pytest
from allauth.account.models import EmailAddress
from django.conf import LazySettings
from django.contrib.auth.models import User
from django.core import mail
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import OperationalError
from django.test import Client
from django.utils import timezone

from pyracast.accounts.authorization import Member as WorkspaceMember
from pyracast.forecast_method.contract import DayForecast
from pyracast.hosted_weather.models import WeatherFeed
from pyracast.incidents.operations import finish_incident, save_incident
from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts import issue
from pyracast.method_forecasts.calculation import Calculation
from pyracast.method_forecasts.inputs import recorded_call
from pyracast.method_forecasts.models import MethodSlotJob, SlotStatus
from pyracast.method_forecasts.readiness import plant_forecast_reasons
from pyracast.method_forecasts.runtime import deliver_method_issue
from pyracast.notifications.event_messages import missing_forecast_step
from pyracast.notifications.first_email import LONGER_FILE, FirstEmailWait, first_email_wait
from pyracast.notifications.jobs import process_notification
from pyracast.notifications.models import NotificationDelivery
from pyracast.notifications.operations import configure_reminders
from pyracast.notifications.scheduler import enqueue_due
from pyracast.plants.capacity import Row, StorageSpec
from pyracast.plants.models import (
    MethodIssue,
    MethodIssueOrigin,
    Plant,
    PlantCapacity,
    ProductionImportJob,
    ProductionObservation,
)
from pyracast.plants.production_import_runtime import deliver_production_import
from pyracast.shared_correction.base_record import BaseRecord
from pyracast.shared_correction.centre_version import OPEN_BLEND_V7
from pyracast.shared_correction.version import BaseDiagnostics, base_forecast
from pyracast.update_clock import catch_up_checks
from tests.support.api import verified_admin
from tests.support.forecast_replay import prepare_recorded_issue, without
from tests.support.meter_periods import meter_source
from tests.support.method_issues import TRACKING_ARRAYS, enrol_capacity, issue_only_by
from tests.support.morning_history import (
    AFTER,
    DAY,
    HOUR,
    REFERENCE,
    TICK,
    TODAY,
    TOMORROW,
    make_tracker_site,
    run_morning_schedule,
    seed_meter_days,
    seed_weather_history,
    solar_transport,
)
from tests.support.notifications import LOCAL_MAIL, member_set

pytestmark = pytest.mark.django_db(transaction=True)

SEND = datetime(2026, 12, 10, 6, 0, tzinfo=UTC)
type Site = tuple[User, User, Plant]
type Seed = Callable[..., Site]


@pytest.fixture
def seeded(monkeypatch: pytest.MonkeyPatch, settings: LazySettings) -> Seed:
    """A plant whose readings end yesterday, so today's forecast has a counted day fewer behind it
    than tomorrow's."""
    solar_transport(monkeypatch, settings)
    monkeypatch.setattr(timezone, "now", lambda: REFERENCE - HOUR)

    def seed(days: int, **readings: Any) -> Site:
        first = TODAY - days * DAY
        member, admin, _, _, plant = make_tracker_site(
            label=f"record-{days}", first_day=min(first, date(2026, 11, 1))
        )
        seed_weather_history(39.0, 35.0, first, TODAY - DAY)
        seed_meter_days(plant, member, first, TODAY - DAY, **readings)
        return member, admin, plant

    return seed


def _issued(plant: Plant) -> list[MethodIssue]:
    return list(MethodIssue.objects.filter(plant=plant).order_by("target_date"))


def _outcomes(plant: Plant) -> list[tuple[date, str, str, int | None]]:
    return [
        (
            row.target_date,
            row.version,
            row.status,
            row.diagnostics.get("method", {}).get("record_days"),
        )
        for row in _issued(plant)
    ]


def _run_once(plant: Plant, monkeypatch: pytest.MonkeyPatch) -> MethodSlotJob:
    monkeypatch.setattr(timezone, "now", lambda: REFERENCE + TICK)
    job, _ = MethodSlotJob.objects.get_or_create(
        plant=plant, slot_at=REFERENCE, defaults={"available_at": REFERENCE}
    )
    deliver_method_issue(job.pk)
    job.refresh_from_db()
    return job


def test_the_first_forecast_comes_with_the_seventh_counted_day(
    seeded: Seed, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, _, plant = seeded(7)

    run_morning_schedule(plant, monkeypatch)

    assert _outcomes(plant) == [
        (TODAY, OPEN_BLEND_V7, "short_meter_history", None),
        (TOMORROW, OPEN_BLEND_V7, "issued", 7),
        (AFTER, OPEN_BLEND_V7, "issued", 7),
    ]
    for row in _issued(plant)[1:]:
        assert row.payloads is not None
        assert {payload["model_version"] for payload in row.payloads.values()} == {OPEN_BLEND_V7}


def test_six_counted_days_ask_for_the_seventh(
    seeded: Seed, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, _, plant = seeded(6)

    run_morning_schedule(plant, monkeypatch)

    assert {(row.version, row.status) for row in _issued(plant)} == {
        (OPEN_BLEND_V7, "short_meter_history")
    }


def test_a_version_served_alone_gives_a_past_day_what_it_gave_live(
    seeded: Seed, monkeypatch: pytest.MonkeyPatch
) -> None:
    issue_only_by(monkeypatch, OPEN_BLEND_V7)
    _, _, plant = seeded(181)
    run_morning_schedule(plant, monkeypatch)
    compared = (
        "version",
        "status",
        "target_date",
        "cutoff_at",
        "payloads",
        "outage_scenarios",
        "stages",
        "steps",
    )

    rows = _issued(plant)
    assert [row.version for row in rows] == [OPEN_BLEND_V7] * 3
    for row in rows:
        assert row.configuration is not None
        prepared = prepare_recorded_issue(row)
        with patch("pyracast.method_forecasts.issue.timezone.now", return_value=row.issued_at):
            alone = {
                again.target_date: again
                for again in issue.compute_rows(
                    recorded_call(row).site,
                    row.configuration,
                    prepared,
                    lambda: 0.0,
                    label=row.slot_at,
                    origin=MethodIssueOrigin.RETROSPECTIVE,
                )
            }[row.target_date]
        assert alone.inputs == without(row.inputs, "meter_state")
        for name in compared:
            assert getattr(alone, name) == getattr(row, name), name
        ignored = {"compute_seconds": None, "past": None}
        assert alone.diagnostics | ignored == row.diagnostics | ignored


def _failing(error: Exception) -> Callable[..., Any]:
    def fail(*_: object, **__: object) -> None:
        raise error

    return fail


@pytest.mark.parametrize(
    ("base", "status"), [(True, "issued"), (False, "method_error")], ids=["base", "nothing"]
)
def test_an_uncounted_record_leaves_every_day_to_the_base_or_to_a_named_error(
    seeded: Seed, monkeypatch: pytest.MonkeyPatch, status: str, *, base: bool
) -> None:
    _, _, plant = seeded(60)
    fail = _failing(ArithmeticError("no figures"))
    monkeypatch.setattr(issue, "record_days", fail)
    if not base:
        monkeypatch.setattr(issue, "base_forecast", fail)

    run_morning_schedule(plant, monkeypatch)

    rows = _issued(plant)
    assert [(row.version, row.status) for row in rows] == [(OPEN_BLEND_V7, status)] * 3
    if base:
        for row in rows:
            assert row.diagnostics["failed_versions"] == {OPEN_BLEND_V7: "ArithmeticError"}
            assert row.diagnostics["correction_withheld"] == "ArithmeticError"


@pytest.mark.parametrize("broken", ["record_days", "centre_forecast", "base_forecast"])
def test_a_database_error_tries_the_whole_call_again(
    seeded: Seed, monkeypatch: pytest.MonkeyPatch, broken: str
) -> None:
    _, _, plant = seeded(60)
    with monkeypatch.context() as fault:
        fault.setattr(issue, broken, _failing(OperationalError("gone")))
        job = _run_once(plant, monkeypatch)
    assert job.status == SlotStatus.RETRY
    assert not MethodIssue.objects.filter(plant=plant).exists()

    run_morning_schedule(plant, monkeypatch)

    assert [(row.version, row.status) for row in _issued(plant)] == [(OPEN_BLEND_V7, "issued")] * 3


def _standstill(first: date, days: int) -> Callable[[datetime], float]:
    def share(hour: datetime) -> float:
        return 0.0 if first <= hour.astimezone(UTC).date() < first + days * DAY else 1.0

    return share


@pytest.mark.parametrize(
    "readings",
    [
        {"share": _standstill(TODAY - 12 * DAY, 8)},
        {"share": _standstill(TODAY - 9 * DAY, 9)},
        {"share": lambda hour: 0.0 if hour.day % 3 == 0 and 7 <= hour.hour <= 11 else 1.0},
    ],
    ids=["eight-day-standstill", "nine-days-to-yesterday", "zero-price-hours"],
)
def test_hours_without_production_stay_in_the_record_and_the_forecast_is_issued(
    seeded: Seed, monkeypatch: pytest.MonkeyPatch, readings: dict[str, Any]
) -> None:
    _, _, plant = seeded(20, **readings)

    run_morning_schedule(plant, monkeypatch)

    assert _outcomes(plant) == [
        (TODAY, OPEN_BLEND_V7, "issued", 19),
        (TOMORROW, OPEN_BLEND_V7, "issued", 20),
        (AFTER, OPEN_BLEND_V7, "issued", 20),
    ]


def test_a_capacity_change_in_the_first_weeks_caps_the_new_days(
    seeded: Seed, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, admin, plant = seeded(20)
    start = date(2026, 11, 1)
    enrol_capacity(
        plant,
        admin,
        REFERENCE - HOUR,
        (
            Row(1, start, 80, 100, arrays=TRACKING_ARRAYS),
            Row(2, TODAY - 5 * DAY, 30, 100, arrays=TRACKING_ARRAYS),
        ),
    )

    run_morning_schedule(plant, monkeypatch)

    rows = _issued(plant)
    assert {(row.version, row.status) for row in rows} == {(OPEN_BLEND_V7, "issued")}
    for row in rows:
        assert row.steps is not None
        assert max(step["power_mw"] for step in row.steps) <= 30


def test_readings_withdrawn_later_leave_the_stored_days(
    seeded: Seed, monkeypatch: pytest.MonkeyPatch
) -> None:
    member, _, plant = seeded(8)
    run_morning_schedule(plant, monkeypatch)
    stored = [(row.pk, row.status, row.payloads) for row in _issued(plant)]
    assert {status for _, status, _ in stored} == {"issued"}
    ProductionObservation.objects.filter(plant=plant, starts_at__lt=REFERENCE - 3 * DAY).delete()

    run_morning_schedule(plant, monkeypatch, reference=REFERENCE + DAY)

    rows = _issued(plant)
    assert [(r.pk, r.status, r.payloads) for r in rows if r.reference_at == REFERENCE] == stored
    later = [row for row in rows if row.reference_at != REFERENCE]
    assert {(row.version, row.status) for row in later} == {(OPEN_BLEND_V7, "short_meter_history")}
    assert _forecast(member, plant, TOMORROW)["provisional_record_days"] == 8


@pytest.mark.parametrize("metered", [False, True])
@pytest.mark.parametrize("days", [3, 9, 13])
def test_only_a_plant_fed_by_files_is_told_its_file_is_short(
    seeded: Seed, monkeypatch: pytest.MonkeyPatch, days: int, metered: bool
) -> None:
    member, _, plant = seeded(days)
    if metered:
        meter_source(plant, member)
    run_morning_schedule(plant, monkeypatch)

    answer = _forecast(member, plant, TOMORROW)

    if days < 7:
        (reason,) = answer["forecast_reasons"]
        assert reason["progress"]["meter_days"] == days
        assert reason["progress"]["required_meter_days"] == 7
        assert (reason["code"], reason["actor"], reason["remedy"]) == (
            ("gathering_history", "none", None)
            if metered
            else ("gathering_history", "workspace_admin", "production_file")
        )
    else:
        assert answer["provisional_record_days"] == days
        assert answer["production_by_upload"] is not metered
    wait = first_email_wait(plant, timezone.now())
    assert wait is not None
    assert wait.starts_on == (TODAY + (14 - days) * DAY if metered else None)


def test_a_meter_without_a_counted_day_names_no_first_email_day(
    seeded: Seed, monkeypatch: pytest.MonkeyPatch
) -> None:
    member, _, plant = seeded(1)
    midnight = local_day_bounds(TODAY, plant.region.timezone)[0]
    ProductionObservation.objects.filter(starts_at__lt=midnight - 2 * HOUR).delete()
    meter_source(plant, member)
    run_morning_schedule(plant, monkeypatch)

    (reason,) = _reasons(member, plant, TOMORROW)
    assert reason["progress"]["meter_days"] == 0
    wait = first_email_wait(plant, timezone.now())
    assert wait is not None
    assert wait.starts_on is None


def test_a_meter_before_its_first_forecast_names_no_first_email_day(seeded: Seed) -> None:
    member, _, plant = seeded(9)
    meter_source(plant, member)

    wait = first_email_wait(plant, timezone.now())

    assert wait is not None
    assert wait.starts_on is None


def test_a_confirmed_longer_file_is_known_until_a_forecast_counts_it(
    seeded: Seed, monkeypatch: pytest.MonkeyPatch
) -> None:
    member, _, plant = seeded(9)
    run_morning_schedule(plant, monkeypatch)
    monkeypatch.setattr(timezone, "now", lambda: REFERENCE + HOUR)
    client = Client()
    client.force_login(member)
    url = (
        f"/api/tenants/{plant.region.tenant_id}/regions/{plant.region_id}/"
        f"plants/{plant.pk}/production/imports/"
    )
    data = b"Start,End,MW\n2026-11-20 12:00,2026-11-20 13:00,10\n"
    upload = client.post(url, {"file": SimpleUploadedFile("meter.csv", data)})
    assert upload.status_code == 201, upload.content
    detail = f"{url}{upload.json()['id']}/"

    def deliver() -> dict[str, Any]:
        deliver_production_import(
            upload.json()["id"], admit_background=lambda *_: True, mark_served=lambda *_: None
        )
        return dict(client.get(detail).json())

    def known() -> bool:
        answer = _forecast(member, plant, TOMORROW)
        assert answer["provisional_record_days"] == 9
        return bool(answer["has_confirmed_file"])

    review = deliver()
    assert not known()
    confirmed = client.post(
        f"{detail}confirm/",
        {"review_version": review["review_version"]},
        content_type="application/json",
    )
    assert confirmed.json()["status"] == "queued"
    assert known()
    assert deliver()["status"] == "succeeded"
    assert known()
    assert first_email_wait(plant, timezone.now()) == FirstEmailWait((), None)
    ProductionImportJob.objects.update(finished_at=REFERENCE)
    assert not known()
    assert first_email_wait(plant, timezone.now()) == FirstEmailWait((LONGER_FILE,), None)


def _forecast(member: User, plant: Plant, day: date) -> dict[str, Any]:
    client = Client()
    client.force_login(member)
    answer: dict[str, Any] = client.get(
        f"/api/tenants/{plant.region.tenant_id}/regions/{plant.region_id}"
        f"/plants/{plant.pk}/forecast/",
        {"date": day.isoformat()},
    ).json()
    return answer


def _reasons(member: User, plant: Plant, day: date) -> list[dict[str, Any]]:
    answer = _forecast(member, plant, day)
    assert answer["result"] is None
    reasons: list[dict[str, Any]] = answer["forecast_reasons"]
    return reasons


def test_a_first_forecast_does_not_wait_for_the_whole_weather_history(
    seeded: Seed, monkeypatch: pytest.MonkeyPatch
) -> None:
    member, _, plant = seeded(20)
    WeatherFeed.objects.update(entry_complete_at=None, entry_remaining_items=1400)
    (reason,) = _reasons(member, plant, TOMORROW)
    assert (reason["code"], reason["progress"]) == ("gathering_history", None)

    run_morning_schedule(plant, monkeypatch)

    assert [row.status for row in _issued(plant)] == ["issued"] * 3
    answer = _forecast(member, plant, TOMORROW)
    assert answer["result"] is not None
    assert answer["forecast_reasons"] == []


def test_production_above_the_declared_power_asks_for_the_power(
    seeded: Seed, monkeypatch: pytest.MonkeyPatch
) -> None:
    member, admin, plant = seeded(20)
    enrol_capacity(
        plant,
        admin,
        REFERENCE - HOUR,
        (Row(1, date(2026, 11, 1), 80, 45, arrays=TRACKING_ARRAYS),),
    )

    run_morning_schedule(plant, monkeypatch)

    rows = _issued(plant)
    assert {(row.version, row.status) for row in rows} == {(OPEN_BLEND_V7, "facts_incomplete")}
    for row in rows:
        assert (row.payloads, row.steps, row.stages) == (None, None, None)
        assert fmean(row.diagnostics["method"]["levels"].values()) >= 1.55
    (reason,) = _reasons(member, plant, TOMORROW)
    assert (reason["code"], reason["actor"]) == ("production_above_power", "workspace_admin")
    console, _ = verified_admin()
    listing = console.get("/admin/plants/?issue=plants_not_forecast_yet").content.decode()
    assert "Production is higher than the plant&#x27;s details allow: level 1." in listing

    enrol_capacity(
        plant,
        admin,
        REFERENCE + HOUR,
        (Row(1, date(2026, 11, 1), 80, 100, arrays=TRACKING_ARRAYS),),
    )
    monkeypatch.setattr(timezone, "now", lambda: REFERENCE + 2 * HOUR)
    assert [reason["code"] for reason in _reasons(member, plant, TOMORROW)] == ["gathering_history"]


def test_a_corrected_power_brings_the_forecast_with_the_next_catch_up(
    seeded: Seed, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, admin, plant = seeded(20)
    for recorded_at, dc_mw in ((REFERENCE - HOUR, 45), (REFERENCE + HOUR, 100)):
        enrol_capacity(
            plant,
            admin,
            recorded_at,
            (Row(1, date(2026, 11, 1), 80, dc_mw, arrays=TRACKING_ARRAYS),),
        )
    first_after = next(at for at in catch_up_checks(REFERENCE) if at > REFERENCE + HOUR)

    run_morning_schedule(plant, monkeypatch)

    refused = MethodIssue.objects.filter(plant=plant, slot_at=REFERENCE)
    assert {row.status for row in refused} == {"facts_incomplete"}
    forecast = MethodIssue.objects.filter(plant=plant, status="issued")
    assert {(row.slot_at, row.target_date) for row in forecast} == {
        (first_after, day) for day in (TODAY, TOMORROW, AFTER)
    }


def test_a_correction_that_is_not_enough_keeps_telling_what_to_check(
    seeded: Seed, monkeypatch: pytest.MonkeyPatch
) -> None:
    member, admin, plant = seeded(20)
    for recorded_at, dc_mw in ((REFERENCE - HOUR, 45), (REFERENCE + HOUR, 46)):
        enrol_capacity(
            plant,
            admin,
            recorded_at,
            (Row(1, date(2026, 11, 1), 80, dc_mw, arrays=TRACKING_ARRAYS),),
        )
    first_after = next(at for at in catch_up_checks(REFERENCE) if at > REFERENCE + HOUR)

    run_morning_schedule(plant, monkeypatch)

    rows = MethodIssue.objects.filter(plant=plant)
    assert {row.status for row in rows} == {"facts_incomplete"}
    assert sorted((row.slot_at, row.target_date) for row in rows) == [
        (at, day) for at in (REFERENCE, first_after) for day in (TODAY, TOMORROW, AFTER)
    ]
    assert [reason["code"] for reason in _reasons(member, plant, TOMORROW)] == [
        "production_above_power"
    ]


def test_a_catch_up_keeps_the_stations_its_outages_were_recorded_for(
    seeded: Seed, monkeypatch: pytest.MonkeyPatch
) -> None:
    member, admin, plant = seeded(20)

    def with_stations(count: int, at: datetime) -> PlantCapacity:
        row = Row(
            1, date(2026, 11, 1), 80, 100, inverter_station_count=count, arrays=TRACKING_ARRAYS
        )
        return enrol_capacity(plant, admin, at, (row,))

    place = (WorkspaceMember(member), plant.region.tenant_id, plant.region_id, plant.pk)
    of_the_morning = with_stations(4, REFERENCE - HOUR)
    outage = save_incident(
        *place,
        kind="inverter",
        title="Station out",
        notes="",
        starts_at=local_day_bounds(TODAY - DAY, plant.region.timezone)[0],
        ends_at=None,
        effect="stations_out",
        stations_out=[4],
        available_dc_mw=None,
    )
    corrected_at = REFERENCE + HOUR
    monkeypatch.setattr(timezone, "now", lambda: corrected_at)
    finish_incident(*place, incident_id=outage.pk, expected_revision=outage.revision, cancel=True)
    with_stations(3, corrected_at)
    _base_at_level(monkeypatch, lambda _day: 1.6 if timezone.now() < corrected_at else 1.0)

    job = run_morning_schedule(plant, monkeypatch)

    assert job.last_error == ""
    forecast = MethodIssue.objects.filter(plant=plant, status="issued")
    assert {(row.target_date, row.capacity_id) for row in forecast} == {
        (day, of_the_morning.pk) for day in (TODAY, TOMORROW, AFTER)
    }


def _base_at_level(monkeypatch: pytest.MonkeyPatch, level_on: Callable[[date], float]) -> None:
    def levelled(record: BaseRecord, day: date) -> DayForecast:
        answer = base_forecast(record, day)
        known = answer.diagnostics
        assert isinstance(known, BaseDiagnostics)
        levels = dict.fromkeys(known.levels, level_on(day))
        return replace(answer, diagnostics=replace(known, levels=levels))

    monkeypatch.setattr(issue, "SERVED", (Calculation(OPEN_BLEND_V7, corrected=False),))
    monkeypatch.setattr(issue, "base_forecast", levelled)


@pytest.mark.parametrize(
    ("level", "status"),
    [(1.13, "issued"), (1.5499, "issued"), (1.55, "facts_incomplete"), (0.3, "issued")],
)
def test_only_a_mean_level_from_the_bound_on_refuses(
    seeded: Seed, monkeypatch: pytest.MonkeyPatch, level: float, status: str
) -> None:
    _, _, plant = seeded(20)
    _base_at_level(monkeypatch, lambda _day: level)

    run_morning_schedule(plant, monkeypatch)

    assert {(row.version, row.status) for row in _issued(plant)} == {(OPEN_BLEND_V7, status)}


def test_a_refused_day_shows_its_reason_beside_a_later_day_that_is_issued(
    seeded: Seed, monkeypatch: pytest.MonkeyPatch
) -> None:
    member, _, plant = seeded(20)
    _base_at_level(monkeypatch, lambda day: 1.6 if day == TOMORROW else 1.0)

    run_morning_schedule(plant, monkeypatch)

    assert [row.status for row in _issued(plant)] == ["issued", "facts_incomplete", "issued"]
    assert [reason["code"] for reason in _reasons(member, plant, TOMORROW)] == [
        "production_above_power"
    ]
    assert _forecast(member, plant, AFTER)["forecast_reasons"] == []
    step = missing_forecast_step(plant, TOMORROW, timezone.now())
    assert step is not None
    assert step.text == (
        "Production is higher than the plant's details allow. Check the panel power (DC), "
        "panel direction, meter point and the unit of the production values."
    )
    console, _ = verified_admin()
    page = console.get(f"/admin/plants/{plant.region_id}/").content.decode()
    assert (
        "Production is higher than the plant&#x27;s details allow: level 1.60. Check the panel "
        "power (DC), panel direction, meter point and the unit of the production values."
    ) in page


def test_a_planned_battery_does_not_hide_that_production_is_too_high(
    seeded: Seed, monkeypatch: pytest.MonkeyPatch
) -> None:
    member, admin, plant = seeded(20)
    today = Row(1, date(2026, 11, 1), 80, 100, arrays=TRACKING_ARRAYS)
    planned = replace(today, entry=2, first_day=AFTER, storage=StorageSpec(present=True))
    enrol_capacity(plant, admin, REFERENCE - HOUR, (today, planned))
    _base_at_level(monkeypatch, lambda day: 1.6 if day == TOMORROW else 1.0)

    run_morning_schedule(plant, monkeypatch)

    above, battery = "production_above_power", "unsupported_site_equipment"
    assert [reason["code"] for reason in _reasons(member, plant, TOMORROW)] == [above]
    assert [reason["code"] for reason in _reasons(member, plant, AFTER)] == [battery]
    assert {reason.code for reason in plant_forecast_reasons(plant)} == {above, battery}


@pytest.mark.parametrize(
    ("days", "sent", "with_today"), [(13, False, False), (14, True, False), (15, True, True)]
)
def test_the_first_email_goes_when_tomorrow_is_no_longer_provisional(
    seeded: Seed,
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
    days: int,
    sent: bool,
    with_today: bool,
) -> None:
    settings.MAILERS = LOCAL_MAIL
    member, _, plant = seeded(days)
    member.email = "forecast@example.com"
    member.save(update_fields=("email",))
    EmailAddress.objects.create(user=member, email=member.email, primary=True, verified=True)
    tenant_id = plant.region.tenant_id
    configure_reminders(
        WorkspaceMember(member),
        tenant_id,
        plant.region_id,
        expected_member_set=member_set(tenant_id),
        language="en",
        enabled=True,
        recipients=[member.email],
        now=REFERENCE - HOUR,
    )
    run_morning_schedule(plant, monkeypatch)
    monkeypatch.setattr(timezone, "now", lambda: SEND)
    today, tomorrow, _after = _issued(plant)
    assert (today.status, tomorrow.status) == ("issued", "issued")
    assert tomorrow.version == OPEN_BLEND_V7

    enqueue_due(SEND)
    delivery = NotificationDelivery.objects.get(scheduled_for=SEND)
    assert process_notification(delivery.pk, SEND) is sent

    delivery.refresh_from_db()
    if not sent:
        assert (delivery.status, delivery.last_error) == ("skipped", "provisional_forecast")
        assert mail.outbox == []
        enqueue_due(SEND + 30 * timedelta(minutes=1))
        assert NotificationDelivery.objects.count() == 1
        return
    assert (delivery.status, delivery.forecast_kind) == ("sent", "current")
    shown_today = today.pk if with_today else None
    assert (delivery.method_issue_id, delivery.today_issue_id) == (tomorrow.pk, shown_today)
    assert delivery.prepared_message is not None
    first, second = delivery.prepared_message["report_context"]["days"]
    assert (first["issue_id"], second["issue_id"]) == (shown_today, tomorrow.pk)
    assert "open-blend" not in str(mail.outbox[0].message())
