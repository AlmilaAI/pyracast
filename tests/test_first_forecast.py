import logging
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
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
from pyracast.forecast_method.contract import DayForecast, MethodOutput
from pyracast.hosted_weather.models import WeatherFeed
from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts import issue
from pyracast.method_forecasts.inputs import recorded_call
from pyracast.method_forecasts.models import MethodSlotJob, SlotStatus
from pyracast.method_forecasts.runtime import deliver_method_issue
from pyracast.notifications.first_email import LONGER_FILE, FirstEmailWait, first_email_wait
from pyracast.notifications.jobs import process_notification
from pyracast.notifications.models import NotificationDelivery
from pyracast.notifications.operations import configure_reminders
from pyracast.notifications.scheduler import enqueue_due
from pyracast.plants.capacity import Row
from pyracast.plants.models import (
    MethodIssue,
    MethodIssueOrigin,
    Plant,
    ProductionImportJob,
    ProductionObservation,
)
from pyracast.plants.production_import_runtime import deliver_production_import
from pyracast.shared_correction.base_record import BaseRecord
from pyracast.shared_correction.version import NewBaseDiagnostics, open_blend_v5
from tests.support.api import verified_admin
from tests.support.forecast_replay import prepare_recorded_issue
from tests.support.meter_periods import meter_source
from tests.support.method_issues import TRACKING_ARRAYS, enrol_capacity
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

SHORT, LONG, USUAL = "open-blend-v5", "open-blend-v5-shared", "open-blend-v4"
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
        (TODAY, SHORT, "short_meter_history", None),
        (TOMORROW, SHORT, "issued", 7),
        (AFTER, SHORT, "issued", 7),
    ]


def test_six_counted_days_ask_for_the_seventh(
    seeded: Seed, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, _, plant = seeded(6)

    run_morning_schedule(plant, monkeypatch)

    assert {(row.version, row.status) for row in _issued(plant)} == {(SHORT, "short_meter_history")}


def test_each_day_takes_the_version_of_its_own_record(
    seeded: Seed, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, _, plant = seeded(180)

    run_morning_schedule(plant, monkeypatch)

    assert _outcomes(plant) == [
        (TODAY, SHORT, "issued", 179),
        (TOMORROW, LONG, "issued", 180),
        (AFTER, LONG, "issued", 180),
    ]
    for row in _issued(plant):
        assert row.payloads is not None
        assert {payload["model_version"] for payload in row.payloads.values()} == {row.version}


def test_one_constant_gives_long_records_back_to_the_usual_version_alone(
    seeded: Seed, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(issue, "LONG_RECORD_VERSION", USUAL)
    _, _, plant = seeded(181)
    run_morning_schedule(plant, monkeypatch)
    compared = (
        "version",
        "status",
        "target_date",
        "cutoff_at",
        "inputs",
        "payloads",
        "outage_scenarios",
        "stages",
        "steps",
    )

    rows = _issued(plant)
    assert [row.version for row in rows] == [USUAL] * 3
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
        for name in compared:
            assert getattr(alone, name) == getattr(row, name), name
        assert alone.diagnostics | {"compute_seconds": None} == row.diagnostics | {
            "compute_seconds": None
        }


def _failing(error: Exception) -> Callable[..., MethodOutput]:
    def fail(*_: object) -> MethodOutput:
        raise error

    return fail


@pytest.mark.parametrize(
    ("broken", "days", "status"),
    [
        ("open_blend_v5", 60, "issued"),
        ("open_blend_v5", 10, "short_analog_history"),
        ("record_days", 60, "issued"),
    ],
    ids=["enough-for-the-usual", "too-short-for-it", "uncounted-record"],
)
def test_a_failed_new_base_leaves_the_day_to_the_usual_version(
    seeded: Seed,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    broken: str,
    days: int,
    status: str,
) -> None:
    _, _, plant = seeded(days)
    monkeypatch.setattr(issue, broken, _failing(ArithmeticError("no base")))

    with caplog.at_level(logging.ERROR):
        _run_once(plant, monkeypatch)

    failures = [text for text in caplog.messages if text.startswith("method_version_failed")]
    # Today's forecast and that of the days ahead are two calls.
    assert len(failures) == 2
    assert all(f"version={SHORT}" in text for text in failures)
    if status == "issued":
        assert {(row.version, row.status) for row in _issued(plant)} == {(USUAL, status)}
    else:
        run_morning_schedule(plant, monkeypatch)
        assert {(row.version, row.status) for row in _issued(plant)} == {(USUAL, status)}


def test_a_database_error_is_tried_again_and_not_answered_by_the_usual_version(
    seeded: Seed, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, _, plant = seeded(60)
    with monkeypatch.context() as broken:
        broken.setattr(issue, "open_blend_v5", _failing(OperationalError("gone")))
        job = _run_once(plant, monkeypatch)
    assert job.status == SlotStatus.RETRY
    assert not MethodIssue.objects.filter(plant=plant).exists()

    run_morning_schedule(plant, monkeypatch)

    assert {(row.version, row.status) for row in _issued(plant)} == {(SHORT, "issued")}


@pytest.mark.parametrize("broken", [SHORT, LONG, USUAL])
def test_a_database_error_in_one_version_tries_the_whole_call_again(
    seeded: Seed, monkeypatch: pytest.MonkeyPatch, broken: str
) -> None:
    _, _, plant = seeded(180)
    if (long := USUAL if broken == USUAL else LONG) == USUAL:
        monkeypatch.setattr(issue, "LONG_RECORD_VERSION", USUAL)
    days = {TOMORROW: 179, AFTER: 180}
    monkeypatch.setattr(
        issue, "record_days", lambda inputs: {day: days.get(day, 180) for day in inputs.target_days}
    )
    with monkeypatch.context() as fault:
        name = {SHORT: "open_blend_v5", LONG: "open_blend_v5_shared", USUAL: "forecast"}[broken]
        fault.setattr(issue, name, _failing(OperationalError("gone")))
        job = _run_once(plant, monkeypatch)
    assert job.status == SlotStatus.RETRY
    assert not MethodIssue.objects.filter(plant=plant, target_date__gte=TOMORROW).exists()

    run_morning_schedule(plant, monkeypatch)

    assert [(row.target_date, row.version, row.status) for row in _issued(plant)] == [
        (TODAY, long, "issued"),
        (TOMORROW, SHORT, "issued"),
        (AFTER, long, "issued"),
    ]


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
        (TODAY, SHORT, "issued", 19),
        (TOMORROW, SHORT, "issued", 20),
        (AFTER, SHORT, "issued", 20),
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
    assert {(row.version, row.status) for row in rows} == {(SHORT, "issued")}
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
    assert {(row.version, row.status) for row in later} == {(SHORT, "short_meter_history")}
    assert _forecast(member, plant, TOMORROW)["provisional_record_days"] == 8


@pytest.mark.parametrize("metered", [False, True])
@pytest.mark.parametrize("days", [3, 9, 13])
def test_only_a_plant_fed_by_files_is_told_its_file_is_short(
    seeded: Seed, monkeypatch: pytest.MonkeyPatch, days: int, metered: bool
) -> None:
    member, _, plant = seeded(days)
    _weather_history_downloaded()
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
    _weather_history_downloaded()
    meter_source(plant, member)
    run_morning_schedule(plant, monkeypatch)

    (reason,) = _reasons(member, plant, TOMORROW)
    assert reason["progress"]["meter_days"] == 0
    wait = first_email_wait(plant, timezone.now())
    assert wait is not None
    assert wait.starts_on is None


def test_a_meter_before_its_first_forecast_names_no_first_email_day(seeded: Seed) -> None:
    member, _, plant = seeded(9)
    _weather_history_downloaded()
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


def test_a_plant_that_loses_its_long_record_returns_to_the_short_one(
    seeded: Seed, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, _, plant = seeded(181)
    run_morning_schedule(plant, monkeypatch)
    assert {row.version for row in _issued(plant)} == {LONG}
    ProductionObservation.objects.filter(plant=plant, starts_at__lt=REFERENCE - 178 * DAY).delete()

    run_morning_schedule(plant, monkeypatch, reference=REFERENCE + DAY)

    later = [row for row in _issued(plant) if row.reference_at != REFERENCE]
    assert {(row.version, row.status) for row in later} == {(SHORT, "issued")}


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


def _weather_history_downloaded() -> None:
    WeatherFeed.objects.update(
        entry_complete_at=REFERENCE - HOUR,
        entry_remaining_items=0,
        recent_entry_complete_at=REFERENCE - HOUR,
    )


@pytest.mark.parametrize(
    ("downloaded", "otherwise"),
    [(True, "gathering_history"), (False, "downloading_weather_history")],
)
def test_production_above_the_declared_power_asks_for_the_power(
    seeded: Seed, monkeypatch: pytest.MonkeyPatch, downloaded: bool, otherwise: str
) -> None:
    member, admin, plant = seeded(20)
    if downloaded:
        _weather_history_downloaded()
    enrol_capacity(
        plant,
        admin,
        REFERENCE - HOUR,
        (Row(1, date(2026, 11, 1), 80, 45, arrays=TRACKING_ARRAYS),),
    )

    run_morning_schedule(plant, monkeypatch)

    rows = _issued(plant)
    assert {(row.version, row.status) for row in rows} == {(SHORT, "facts_incomplete")}
    for row in rows:
        assert (row.payloads, row.steps, row.stages) == (None, None, None)
        assert min(row.diagnostics["method"]["levels"].values()) > 1.05
    (reason,) = _reasons(member, plant, TOMORROW)
    assert (reason["code"], reason["actor"]) == ("production_above_power", "workspace_admin")
    console, _ = verified_admin()
    listing = console.get("/admin/plants/?issue=plants_not_forecast_yet").content.decode()
    assert "Production is above what the declared power gives: level 1." in listing

    enrol_capacity(
        plant,
        admin,
        REFERENCE + HOUR,
        (Row(1, date(2026, 11, 1), 80, 100, arrays=TRACKING_ARRAYS),),
    )
    monkeypatch.setattr(timezone, "now", lambda: REFERENCE + 2 * HOUR)
    assert [reason["code"] for reason in _reasons(member, plant, TOMORROW)] == [otherwise]


def _levelled(level_on: Callable[[date], float]) -> Callable[..., MethodOutput]:
    def at_level(day: DayForecast) -> DayForecast:
        known = day.diagnostics
        assert isinstance(known, NewBaseDiagnostics)
        levels = dict.fromkeys(known.levels, level_on(day.day))
        return replace(day, diagnostics=replace(known, levels=levels))

    def forecast(record: BaseRecord, days: tuple[date, ...] | None = None) -> MethodOutput:
        output = open_blend_v5(record, days)
        return replace(output, days=tuple(map(at_level, output.days)))

    return forecast


@pytest.mark.parametrize(
    ("level", "status"), [(1.05, "issued"), (1.0501, "facts_incomplete"), (0.3, "issued")]
)
def test_only_a_mean_level_above_the_bound_refuses(
    seeded: Seed, monkeypatch: pytest.MonkeyPatch, level: float, status: str
) -> None:
    _, _, plant = seeded(20)
    monkeypatch.setattr(issue, "open_blend_v5", _levelled(lambda _day: level))

    run_morning_schedule(plant, monkeypatch)

    assert {(row.version, row.status) for row in _issued(plant)} == {(SHORT, status)}


def test_a_refused_day_shows_its_reason_beside_a_later_day_that_is_issued(
    seeded: Seed, monkeypatch: pytest.MonkeyPatch
) -> None:
    member, _, plant = seeded(20)
    _weather_history_downloaded()
    monkeypatch.setattr(
        issue, "open_blend_v5", _levelled(lambda day: 1.06 if day == TOMORROW else 1.0)
    )

    run_morning_schedule(plant, monkeypatch)

    assert [row.status for row in _issued(plant)] == ["issued", "facts_incomplete", "issued"]
    assert [reason["code"] for reason in _reasons(member, plant, TOMORROW)] == [
        "production_above_power"
    ]
    assert _forecast(member, plant, AFTER)["forecast_reasons"] == []
    console, _ = verified_admin()
    page = console.get(f"/admin/plants/{plant.region_id}/").content.decode()
    assert "Production is above what the declared power gives: level 1.06." in page


@pytest.mark.parametrize(
    ("days", "sent", "version"), [(13, False, SHORT), (14, True, SHORT), (181, True, LONG)]
)
def test_the_first_email_goes_when_tomorrow_is_no_longer_provisional(
    seeded: Seed,
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
    days: int,
    sent: bool,
    version: str,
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
    assert tomorrow.version == version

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
    shown_today = today.pk if version == LONG else None
    assert (delivery.method_issue_id, delivery.today_issue_id) == (tomorrow.pk, shown_today)
    assert delivery.prepared_message is not None
    first, second = delivery.prepared_message["report_context"]["days"]
    assert (first["issue_id"], second["issue_id"]) == (shown_today, tomorrow.pk)
    assert "open-blend" not in str(mail.outbox[0].message())
# Run once beside this change.
