from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, date, datetime

import pytest
from django.conf import LazySettings
from django.contrib.auth.models import User
from django.core import mail
from django.core.mail import EmailMultiAlternatives
from django.test import Client
from django.utils import timezone

from pyracast.accounts.authorization import Member as WorkspaceMember
from pyracast.method_forecasts import issue
from pyracast.method_forecasts.inputs import recorded_call, recorded_inputs_match
from pyracast.method_forecasts.issued_days import forward_identity
from pyracast.method_forecasts.replay_reads import run_arm
from pyracast.notifications.jobs import process_notification
from pyracast.notifications.models import NotificationDelivery
from pyracast.notifications.operations import configure_reminders
from pyracast.notifications.scheduler import enqueue_due
from pyracast.plants.capacity import capacity_rows
from pyracast.plants.models import MethodIssue, MethodIssueOrigin, Plant
from pyracast.weather_centres.models import CentreRun
from pyracast.weather_centres.runs import Source, cloud_run, ensemble_run, evening_run
from tests.support.centre_weather import keep
from tests.support.clouded_morning import SITE, clouded_plant, updated
from tests.support.forecast_replay import prepare_recorded_issue
from tests.support.invariants import stored_again
from tests.support.method_issues import enrol_capacity
from tests.support.morning_history import (
    AFTER,
    HOUR,
    REFERENCE,
    TODAY,
    TOMORROW,
    run_morning_schedule,
)
from tests.support.notifications import LOCAL_MAIL, attached_workbook, member_set

pytestmark = pytest.mark.django_db(transaction=True)

NEW, BEFORE, BASE, SHARED, USUAL = (
    "open-blend-v7",
    "open-blend-v6",
    "open-blend-v5",
    "open-blend-v5-shared",
    "open-blend-v4",
)
SEND = datetime(2026, 12, 10, 6, 0, tzinfo=UTC)
type Seed = Callable[[int], tuple[User, Plant]]


@pytest.fixture
def seeded(monkeypatch: pytest.MonkeyPatch, settings: LazySettings) -> Seed:
    """A plant with so many counted days behind tomorrow, one fewer behind today."""

    def seed(record_days: int) -> tuple[User, Plant]:
        member, plant = clouded_plant(monkeypatch, settings, record_days)
        keep(SITE, *(run(TOMORROW) for run in (ensemble_run, evening_run, cloud_run)))
        return member, plant

    return seed


def _versions(plant: Plant) -> dict[date, str]:
    return {row.target_date: row.version for row in MethodIssue.objects.filter(plant=plant)}


def _tomorrow(plant: Plant) -> MethodIssue:
    return MethodIssue.objects.get(plant=plant, target_date=TOMORROW)


def _provisional_days(member: User, plant: Plant, day: date = TOMORROW) -> int | None:
    client = Client()
    client.force_login(member)
    answer = client.get(
        f"/api/tenants/{plant.region.tenant_id}/regions/{plant.region_id}"
        f"/plants/{plant.pk}/forecast/",
        {"date": day.isoformat()},
    ).json()
    assert answer["result"]["energy_mwh"] > 0
    days: int | None = answer["provisional_record_days"]
    return days


@pytest.mark.parametrize(
    ("record_days", "today", "after", "provisional"),
    [
        (7, BASE, BASE, 7),
        (13, BASE, BASE, 13),
        (14, BASE, BASE, None),
        (179, BASE, BASE, None),
        (180, BASE, SHARED, None),
    ],
)
def test_tomorrow_takes_the_newest_version_from_the_first_forecast_on(
    seeded: Seed,
    monkeypatch: pytest.MonkeyPatch,
    record_days: int,
    today: str,
    after: str,
    provisional: int | None,
) -> None:
    member, plant = seeded(record_days)

    run_morning_schedule(plant, monkeypatch)

    assert _versions(plant) == {TODAY: today, TOMORROW: NEW, AFTER: after}
    row = _tomorrow(plant)
    assert (row.status, row.diagnostics["method"]["record_days"]) == ("issued", record_days)
    assert _provisional_days(member, plant) == provisional


def test_a_long_record_is_provisional_where_the_models_in_hand_know_few_of_its_days(
    seeded: Seed, monkeypatch: pytest.MonkeyPatch
) -> None:
    member, plant = seeded(180)
    run_morning_schedule(plant, monkeypatch)
    row = MethodIssue.objects.get(plant=plant, target_date=AFTER)
    assert row.version == SHARED
    assert forward_identity(plant.pk, AFTER, SEND) is not None

    method = row.diagnostics["method"] | {"record_days": 13}
    stored_again(row, diagnostics=row.diagnostics | {"method": method})

    assert _provisional_days(member, plant, AFTER) == 13
    assert forward_identity(plant.pk, AFTER, SEND) is None


def test_six_counted_days_bring_no_forecast(seeded: Seed, monkeypatch: pytest.MonkeyPatch) -> None:
    _, plant = seeded(6)

    run_morning_schedule(plant, monkeypatch)

    rows = MethodIssue.objects.filter(plant=plant)
    assert {(row.version, row.status) for row in rows} == {(BASE, "short_meter_history")}


@pytest.mark.parametrize(("record_days", "sent"), [(13, False), (14, True)])
def test_the_first_email_waits_for_fourteen_counted_days(
    seeded: Seed,
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
    record_days: int,
    sent: bool,
) -> None:
    settings.MAILERS = LOCAL_MAIL
    member, plant = seeded(record_days)
    tenant_id = plant.region.tenant_id
    configure_reminders(
        WorkspaceMember(member),
        tenant_id,
        plant.region_id,
        expected_member_set=member_set(tenant_id),
        language="en",
        enabled=True,
        recipients=["forecast@example.com"],
        now=REFERENCE - HOUR,
    )
    run_morning_schedule(plant, monkeypatch)
    row = _tomorrow(plant)
    assert row.version == NEW
    monkeypatch.setattr(timezone, "now", lambda: SEND)

    enqueue_due(SEND)
    delivery = NotificationDelivery.objects.get(scheduled_for=SEND)
    assert process_notification(delivery.pk, SEND) is sent

    delivery.refresh_from_db()
    assert (delivery.status, delivery.last_error, delivery.method_issue_id) == (
        ("sent", "", row.pk) if sent else ("skipped", "provisional_forecast", None)
    )
    assert len(mail.outbox) == sent
    for message in mail.outbox:
        assert isinstance(message, EmailMultiAlternatives)
        cells = [
            cell
            for sheet in attached_workbook(message)
            for row_of_cells in sheet.iter_rows(values_only=True)
            for cell in row_of_cells
        ]
        told = f"{message.subject} {message.body} {message.alternatives} {cells}".lower()
        assert all(word not in told for word in ("open-blend", "open blend", "weathernext"))


def test_without_runs_of_the_centres_the_base_answers_uncorrected(
    seeded: Seed, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, plant = seeded(20)
    CentreRun.objects.filter(day=TOMORROW).delete()

    run_morning_schedule(plant, monkeypatch)

    assert _versions(plant) == dict.fromkeys((TODAY, TOMORROW, AFTER), BASE)
    row = _tomorrow(plant)
    assert (row.status, row.diagnostics["method"]["model"]) == ("issued", None)
    assert "failed_versions" not in row.diagnostics


def test_a_failure_leaves_tomorrow_to_the_base_and_is_named(
    seeded: Seed, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, plant = seeded(20)
    CentreRun.objects.filter(day=TODAY).update(content=b"damaged")

    run_morning_schedule(plant, monkeypatch)

    assert _versions(plant) == dict.fromkeys((TODAY, TOMORROW, AFTER), BASE)
    assert set(_tomorrow(plant).diagnostics["failed_versions"]) == {NEW, BEFORE}


@pytest.mark.parametrize(
    ("panels_mw", "version"), [(95.0, NEW), (80.0, BASE)], ids=["learnt", "outside the learnt"]
)
def test_an_outage_lowers_tomorrow_and_never_takes_the_correction_of_long_records(
    seeded: Seed, monkeypatch: pytest.MonkeyPatch, panels_mw: float, version: str
) -> None:
    member, plant = seeded(20)
    run_morning_schedule(plant, monkeypatch)
    row = _tomorrow(plant)
    (held,) = capacity_rows(row.capacity)
    fewer = enrol_capacity(
        plant, member, REFERENCE + HOUR, (replace(held, dc_capacity_mw=panels_mw),)
    )

    again = updated([row], fewer)[row.pk]

    payloads, steps, method = (
        again.values["payloads"],
        again.values["steps"],
        again.diagnostics["method"],
    )
    assert isinstance(payloads, dict)
    assert payloads["60"]["model_version"] == version
    assert isinstance(method, dict)
    assert method["record_days"] == 20
    assert isinstance(steps, list)
    assert row.steps is not None
    issued_mw = sum(step["power_mw"] for step in row.steps)
    assert 0 < sum(step["power_mw"] for step in steps) < issued_mw


@pytest.mark.parametrize("damage", ["lost", "unreadable", "an hour unnamed"])
def test_an_outage_lowers_tomorrow_also_without_the_recorded_runs_of_the_centres(
    seeded: Seed, monkeypatch: pytest.MonkeyPatch, damage: str
) -> None:
    member, plant = seeded(20)
    run_morning_schedule(plant, monkeypatch)
    row = _tomorrow(plant)
    assert row.version == NEW
    runs = CentreRun.objects.filter(day=TODAY)
    if damage == "lost":
        runs.delete()
    elif damage == "an hour unnamed":
        clouds = CentreRun.objects.get(source=Source.CLOUD_LAYERS, day=TOMORROW)
        clouds.layout["instants_utc"].pop()
        clouds.save()
    else:
        runs.update(content=b"damaged")
    (held,) = capacity_rows(row.capacity)
    fewer = enrol_capacity(plant, member, REFERENCE + HOUR, (replace(held, dc_capacity_mw=80.0),))

    again = updated([row], fewer)[row.pk]

    payloads, steps = again.values["payloads"], again.values["steps"]
    assert isinstance(payloads, dict)
    assert payloads["60"]["model_version"] == BASE
    assert "centre_runs" not in again.inputs
    assert isinstance(steps, list)
    assert row.steps is not None
    issued_mw = sum(step["power_mw"] for step in row.steps)
    assert 0 < sum(step["power_mw"] for step in steps) < issued_mw


def test_a_forecast_of_the_way_back_is_the_base_and_is_computed_again_as_it_was(
    seeded: Seed, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, plant = seeded(20)
    with monkeypatch.context() as before:
        before.setattr(issue, "TOMORROW_VERSIONS", ())
        run_morning_schedule(plant, monkeypatch)
    row = _tomorrow(plant)
    assert row.version == BASE

    prepared, site = prepare_recorded_issue(row), recorded_call(row).site
    assert recorded_inputs_match(row, prepared)
    again, compared = (run_arm(version, prepared, site) for version in (BASE, NEW))

    assert (again.error, again.days[TOMORROW].steps) == (None, row.steps)
    assert (compared.error, set(compared.days)) == (None, {TOMORROW})
    assert compared.days[TOMORROW].steps != row.steps


def test_a_past_day_on_a_short_record_keeps_the_usual_version(
    seeded: Seed, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, plant = seeded(60)
    run_morning_schedule(plant, monkeypatch)
    row = _tomorrow(plant)
    assert row.version == NEW
    assert row.configuration is not None

    past = issue.compute_rows(
        recorded_call(row).site,
        row.configuration,
        prepare_recorded_issue(row),
        lambda: 0.0,
        label=row.slot_at,
        origin=MethodIssueOrigin.RETROSPECTIVE,
    )

    assert {day.version for day in past} == {USUAL}
