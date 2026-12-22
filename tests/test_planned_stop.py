from collections.abc import Callable
from dataclasses import replace
from datetime import datetime
from typing import Any
from uuid import uuid4

import pytest
from django.core import mail
from django.utils import timezone

from pyracast.accounts.authorization import Member
from pyracast.change_requests.operations import submit_incident
from pyracast.errors import ForbiddenError
from pyracast.forecasts.faults import DamagedStoredDataError
from pyracast.incidents.evidence import incident_evidence
from pyracast.incidents.models import IncidentRevision, PlantIncident
from pyracast.incidents.operations import create_incidents, finish_incident, save_incident
from pyracast.irradiance import local_day_bounds
from pyracast.method_forecasts.as_issued_reads import span_truth
from pyracast.method_forecasts.forecast_update_reconcile import reconcile_forecast_updates
from pyracast.notifications.jobs import process_notification
from pyracast.notifications.models import NotificationDelivery
from pyracast.notifications.scheduler import enqueue_due
from pyracast.plants.incident_forecasts import overlay_records
from pyracast.plants.issue_choice import chosen_days
from pyracast.plants.measurements import MeterHoursBySource, select_measurements
from pyracast.plants.models import MethodIssue, ProductionObservation
from pyracast.regions.models import Region
from tests.support.change_request_boundaries import incident_values, make_request_case
from tests.support.domain import NOW
from tests.support.method_email import TOMORROW
from tests.support.method_email import local_mail as local_mail
from tests.support.series_reads import HOUR, SeriesReads, local_day
from tests.support.series_reads import series_reads_fixture as series_reads_fixture
from tests.test_change_requests import approve
from tests.test_updated_forecast_mail import DUE, MINUTE, NINE, PLAN, SALE, Morning
from tests.test_updated_forecast_mail import morning as morning

pytestmark = pytest.mark.django_db(transaction=True)

type Clock = Callable[[datetime], None]


@pytest.fixture
def at(monkeypatch: pytest.MonkeyPatch) -> Clock:
    return lambda moment: monkeypatch.setattr(timezone, "now", lambda: moment)


def day_start(read: SeriesReads, offset: int) -> datetime:
    return local_day_bounds(local_day(offset), read.system.region.timezone)[0]


def planned(start: datetime, end: datetime | None, **fields: Any) -> dict[str, Any]:
    return {
        "kind": "maintenance",
        "title": "",
        "starts_at": start.isoformat(),
        "ends_at": end and end.isoformat(),
        "effect": "plant_stopped",
        **fields,
    }


def send(
    read: SeriesReads, body: dict[str, Any], path: str = "outages", method: str = "post"
) -> Any:
    return getattr(read.client, method)(read.path(path), body, content_type="application/json")


def plan(read: SeriesReads, *periods: tuple[datetime, datetime]) -> list[PlantIncident]:
    return create_incidents(
        Member(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        periods=periods,
        kind="price",
        title="",
        notes="",
        effect="plant_stopped",
        stations_out=[],
        available_dc_mw=None,
    )


def test_two_intervals_of_tomorrow_are_recorded_once_and_change_only_its_forecast(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    for offset in (0, 1):
        read.issue(offset, power_mw=40)
    start = day_start(read, 1)
    body = planned(
        start + 10 * HOUR,
        start + 11 * HOUR,
        kind="price",
        further_periods=[
            {
                "starts_at": (start + 13 * HOUR).isoformat(),
                "ends_at": (start + 15 * HOUR).isoformat(),
            }
        ],
        idempotency_key=str(uuid4()),
    )

    first, repeat = send(read, body), send(read, body)

    assert first.status_code == 201, first.json()
    assert (first.json()["status"], first.json()["planned"]) == ("planned", True)
    assert repeat.json() == first.json()
    assert PlantIncident.objects.count() == IncidentRevision.objects.count() == 2
    fewer = send(read, {**body, "further_periods": []})
    assert (fewer.status_code, fewer.json()["code"]) == (409, "idempotency_key_reused")

    tomorrow = read.forecast(1)
    scenario = tomorrow["outage_scenario"]
    assert scenario["status"] == "planned"
    hours = [
        (datetime.fromisoformat(normal["start"]) - start) / HOUR
        for normal, stopped in zip(
            tomorrow["result"]["intervals"], scenario["result"]["intervals"], strict=True
        )
        if normal["energy_mwh"] and not stopped["energy_mwh"]
    ]
    assert hours == [10, 13, 14]
    assert read.forecast(0)["outage_scenario"] is None


def test_overlapping_intervals_record_nothing(series_reads: SeriesReads) -> None:
    start = day_start(series_reads, 1)
    again = {"starts_at": start + 11 * HOUR, "ends_at": start + 13 * HOUR}
    answer = send(
        series_reads,
        planned(start + 10 * HOUR, start + 12 * HOUR, further_periods=[again]),
    )
    assert (answer.status_code, answer.json()["code"]) == (400, "incident_overlap")
    assert not PlantIncident.objects.exists()


@pytest.mark.parametrize(
    ("first", "last", "fields", "field"),
    [
        (24, None, {}, "ends_at"),
        (24.5, 26, {}, "starts_at"),
        (24, 26.25, {}, "ends_at"),
        (15 * 24 - 1, 15 * 24 + 1, {}, "ends_at"),
        (24, 26, {"effect": "unknown", "title": "Loss"}, "starts_at"),
        (1, 26, {"effect": "unknown", "title": "Loss"}, "ends_at"),
    ],
    ids=["no end", "half hour", "quarter hour", "fifteenth day", "not a stop", "running loss"],
)
def test_a_plan_outside_its_limits_is_refused_at_its_field(
    series_reads: SeriesReads,
    first: float,
    last: float | None,
    fields: dict[str, Any],
    field: str,
) -> None:
    start = day_start(series_reads, 0)
    answer = send(
        series_reads,
        planned(start + first * HOUR, None if last is None else start + last * HOUR, **fields),
    )
    assert answer.status_code == 400
    assert field in str(answer.json())
    assert not PlantIncident.objects.exists()


@pytest.mark.parametrize(
    ("zone", "now", "first", "last"),
    [
        ("Europe/Berlin", "2026-10-24T10:00:00Z", "2026-10-24T22:00:00Z", "2026-10-25T23:00:00Z"),
        ("Europe/Berlin", "2026-03-28T10:00:00Z", "2026-03-28T23:00:00Z", "2026-03-29T22:00:00Z"),
        ("Asia/Kolkata", "2026-10-24T10:00:00Z", "2026-10-24T18:30:00Z", "2026-10-25T18:30:00Z"),
    ],
    ids=["25 hours", "23 hours", "half-hour offset"],
)
def test_a_whole_local_day_abroad_can_be_planned_from_midnight_to_midnight(
    series_reads: SeriesReads, at: Clock, zone: str, now: str, first: str, last: str
) -> None:
    read = series_reads
    Region.objects.filter(pk=read.system.region.pk).update(timezone=zone)
    start, end = datetime.fromisoformat(first), datetime.fromisoformat(last)
    at(datetime.fromisoformat(now))
    [row] = plan(read, (start, end))
    day = local_day_bounds((start + 6 * HOUR).date(), zone)
    assert (row.starts_at, row.ends_at) == day
    assert row.planned


def test_a_plan_across_midnight_marks_both_days(series_reads: SeriesReads) -> None:
    read = series_reads
    for offset in (0, 1, 2):
        read.issue(offset, power_mw=40)
    midnight = day_start(read, 2)
    plan(read, (midnight - 12 * HOUR, midnight + 12 * HOUR))
    states = [read.forecast(offset)["outage_scenario"] for offset in (0, 1, 2)]
    assert states[0] is None
    assert [state["status"] for state in states[1:]] == ["planned", "planned"]


def test_a_plan_is_changed_and_cancelled_in_one_step_before_it_starts(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    read.issue(1, power_mw=40)
    start = day_start(read, 1)
    [row] = plan(read, (start + 10 * HOUR, start + 12 * HOUR))

    body = planned(start + 11 * HOUR, start + 12 * HOUR, expected_revision=1)
    changed = send(read, body, f"outages/{row.pk}", "put")
    assert (changed.status_code, changed.json()["status"]) == (200, "planned")
    stale = send(read, body, f"outages/{row.pk}", "put")
    assert stale.status_code == 409

    cancelled = send(read, {"expected_revision": 2}, f"outages/{row.pk}/cancel")
    assert (cancelled.status_code, cancelled.json()["status"]) == (200, "cancelled")
    assert read.forecast(1)["outage_scenario"] is None


def test_a_form_open_while_the_stop_starts_still_changes_it_and_it_ends_by_itself(
    series_reads: SeriesReads, at: Clock
) -> None:
    read = series_reads
    start = NOW + HOUR
    [row] = plan(read, (start, start + 3 * HOUR))
    at(start + 20 * MINUTE)
    prolonged = send(
        read,
        planned(start, start + 5 * HOUR, expected_revision=1),
        f"outages/{row.pk}",
        "put",
    )
    assert (prolonged.status_code, prolonged.json()["status"]) == (200, "active")
    at(start + 5 * HOUR)
    [listed] = read.read("outages")["results"]
    assert (listed["status"], listed["revision"]) == ("resolved", 2)


def test_ending_a_running_plan_early_makes_it_an_observation(
    series_reads: SeriesReads, at: Clock
) -> None:
    read = series_reads
    start = NOW + HOUR
    [row] = plan(read, (start, start + 4 * HOUR))
    at(start + 2 * HOUR)
    later = send(
        read,
        {"expected_revision": 1, "ends_at": (start + 3 * HOUR).isoformat()},
        f"outages/{row.pk}/resolve",
    )
    assert (later.status_code, later.json()["code"]) == (400, "incident_ends_in_future")
    ended = send(
        read,
        {"expected_revision": 1, "ends_at": (start + HOUR).isoformat()},
        f"outages/{row.pk}/resolve",
    )
    assert ended.status_code == 200, ended.json()
    assert (ended.json()["status"], ended.json()["planned"]) == ("resolved", False)


def test_a_viewer_proposes_a_plan_that_an_administrator_records(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = make_request_case(monkeypatch)
    start = NOW + 2 * HOUR
    end = start + 2 * HOUR
    values = incident_values() | {"title": "", "effect": "plant_stopped"}
    values |= {"starts_at": start, "ends_at": end}
    with pytest.raises(ForbiddenError):
        save_incident(*case.scope(case.proposer), **values)
    request = submit_incident(
        *case.scope(case.proposer), action="create", idempotency_key=uuid4(), values=values
    )
    assert not PlantIncident.objects.exists()
    approve(case, request)
    assert PlantIncident.objects.get().planned


def test_a_plan_beside_an_open_loss_leaves_the_loss_open(series_reads: SeriesReads) -> None:
    read = series_reads
    read.outage("unknown")
    start = day_start(read, 1)
    plan(read, (start + 10 * HOUR, start + 12 * HOUR))
    rows = read.read("outages")["results"]
    assert sorted((row["status"], row["effect"]) for row in rows) == [
        ("active", "unknown"),
        ("planned", "plant_stopped"),
    ]


def test_what_was_known_before_a_plan_and_after_its_cancellation_stays_answerable(
    series_reads: SeriesReads, at: Clock
) -> None:
    read = series_reads
    start, end = day_start(read, 1), day_start(read, 2)
    [row] = plan(read, (start + 10 * HOUR, start + 12 * HOUR))
    at(NOW + HOUR)
    finish_incident(
        Member(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        incident_id=row.pk,
        expected_revision=1,
        cancel=True,
    )
    known = [
        [record.planned for record in overlay_records(read.plant.pk, start, end, moment)]
        for moment in (NOW - MINUTE, NOW, NOW + HOUR - MINUTE, NOW + HOUR)
    ]
    assert known == [[], [True], [True], []]


def stop_yesterday(read: SeriesReads, at: Clock) -> datetime:
    """A plan of 10:00-14:00 local yesterday, made the day before."""
    start = day_start(read, -1)
    at(start - 6 * HOUR)
    plan(read, (start + 10 * HOUR, start + 14 * HOUR))
    at(NOW)
    return start


def test_only_planned_hours_in_which_the_plant_stood_still_leave_the_error(
    series_reads: SeriesReads, at: Clock
) -> None:
    read = series_reads
    start = stop_yesterday(read, at)
    read.meter(-1, by_hour={10: 0, 11: 0.5}, energy_mwh=20)
    read.issue(-1, issued_at=start - 5 * HOUR, power_mw=40)

    configuration = read.plant.current_configuration
    assert configuration is not None

    [day] = read.compare(-1, -1)

    hours = {
        int((datetime.fromisoformat(hour["start"]) - start) / HOUR): hour for hour in day["hours"]
    }
    assert [index for index, hour in hours.items() if hour["outage"]] == [10, 11]
    assert [hours[index]["forecast_energy_mwh"] for index in (10, 11)] == [0, 0]
    for index in (12, 13):
        assert hours[index]["scored"]
        assert hours[index]["forecast_energy_mwh"] == 40
        assert hours[index]["forecast_error_mwh"] == hours[index]["forecast_energy_mwh"] - 20
    measured = select_measurements(configuration, start, start + 24 * HOUR, NOW)[0]
    usable = {int((row.starts_at - start) / HOUR) for row in measured if row.quality == "valid"}
    assert set(range(24)) - usable == {10, 11}


def test_every_past_view_and_the_accuracy_reports_agree_on_the_hours_that_stood_still(
    series_reads: SeriesReads, at: Clock
) -> None:
    read = series_reads
    start = stop_yesterday(read, at)
    read.meter(-1, by_hour={10: 0, 11: 0.5}, energy_mwh=20)
    read.issue(-1, issued_at=start - 5 * HOUR, power_mw=40)
    read.issue(1, power_mw=40)
    still = {start + 10 * HOUR, start + 11 * HOUR}

    page = read.forecast(-1)
    pairs = zip(
        page["result"]["intervals"], page["outage_scenario"]["result"]["intervals"], strict=True
    )
    assert {
        datetime.fromisoformat(normal["start"])
        for normal, stopped in pairs
        if normal["energy_mwh"] != stopped["energy_mwh"]
    } == still
    days = {day["date"]: day for day in read.read("days")["forecast"]}
    rows = days[local_day(-1).isoformat()]["rows"]
    assert {
        datetime.fromisoformat(row["start"]) for row in rows if row["affected_mwh"] != row["mwh"]
    } == still
    assert days[local_day(1).isoformat()]["affected"] is None
    metered = {start + hour * HOUR: 20.0 for hour in range(24)} | dict.fromkeys(still, 0.5)
    truth = replace(
        span_truth(read.plant, local_day(-1), local_day(-1), NOW),
        meters=MeterHoursBySource(settlement=metered, provisional={}),
    )
    assert truth.outage_hours(start + hour * HOUR for hour in range(24)) == still


def test_a_plan_that_did_not_happen_leaves_the_best_forecast_to_all_hours(
    series_reads: SeriesReads, at: Clock
) -> None:
    read = series_reads
    start = stop_yesterday(read, at)
    read.meter(-1, energy_mwh=20)
    usual = dict.fromkeys(range(24), 20.0)
    closer = read.issue(-1, issued_at=start - 5 * HOUR, by_hour=usual)
    read.issue(-1, issued_at=start - 4 * HOUR, by_hour=usual | dict.fromkeys(range(10, 14), 60.0))

    chosen = chosen_days(read.plant, local_day(-1), local_day(-1), now=NOW)[local_day(-1)].issue

    assert chosen is not None
    assert chosen.pk == closer.pk
    [day] = read.compare(-1, -1)
    assert not any(hour["outage"] for hour in day["hours"])


def test_a_quarter_hour_plant_leaves_out_only_the_quarters_without_production(
    series_reads: SeriesReads, at: Clock
) -> None:
    read = series_reads
    read.plant.forecast_interval_minutes = 15
    read.plant.save(update_fields=("forecast_interval_minutes",))
    start = stop_yesterday(read, at)
    quarter = 15 * MINUTE
    configuration = read.plant.current_configuration
    assert configuration is not None
    still = range(41, 56)
    ProductionObservation.objects.bulk_create(
        ProductionObservation(
            plant=read.plant,
            configuration=configuration,
            measurement_basis=configuration.measurement_basis,
            code_run=configuration.code_run,
            starts_at=start + index * quarter,
            ends_at=start + (index + 1) * quarter,
            energy_mwh=0 if index in still else 5,
            recorded_by=read.system.member,
            source="meter",
        )
        for index in range(96)
    )
    issue = read.issue(-1, issued_at=start - 5 * HOUR, power_mw=40)
    assert issue.payloads is not None
    hourly = issue.payloads["60"]
    quarters = [
        {
            **row,
            "start": (datetime.fromisoformat(row["start"]) + index * quarter).isoformat(),
            "end": (datetime.fromisoformat(row["start"]) + (index + 1) * quarter).isoformat(),
            "energy_mwh": row["energy_mwh"] / 4,
        }
        for row in hourly["intervals"]
        for index in range(4)
    ]
    fields = {
        field.attname: getattr(issue, field.attname)
        for field in MethodIssue._meta.concrete_fields
        if not field.primary_key and not field.generated
    }
    issue.delete()
    fields["payloads"] = {
        "60": hourly,
        "15": {**hourly, "resolution_minutes": 15, "intervals": quarters},
    }
    fields["outage_scenarios"] = {"60": None, "15": None}
    MethodIssue.objects.create(**fields)

    [day] = read.compare(-1, -1)

    outages = [datetime.fromisoformat(row["start"]) for row in day["hours"] if row["outage"]]
    assert outages == [start + index * quarter for index in still]


def plan_tomorrow(morning: Morning, moment: datetime) -> PlantIncident:
    """Tomorrow 10:00-11:00 local, the second of the forecast's two producing hours."""
    morning.at(moment)
    start = local_day_bounds(TOMORROW, "Europe/Istanbul")[0]
    [row] = create_incidents(
        Member(morning.system.member),
        morning.system.tenant.pk,
        morning.system.region.pk,
        morning.facts.plant_id,
        periods=[(start + 10 * HOUR, start + 11 * HOUR)],
        kind="price",
        title="",
        notes="",
        effect="plant_stopped",
        stations_out=[],
        available_dc_mw=None,
    )
    return row


@pytest.mark.parametrize(
    ("language", "words"),
    [
        ("en", "Includes the planned full outage. Without it: 100.00 MWh."),
        ("tr", "Planlı tam kesinti dahil. Tam kesinti olmasaydı: 100,00 MWh."),  # noqa: RUF001 -- Turkish copy.
    ],
)
def test_the_regular_mail_names_a_plan_made_before_it(
    morning: Morning, language: str, words: str
) -> None:
    morning.configure(NOW, language=language)
    plan_tomorrow(morning, NINE - 2 * HOUR)
    reconcile_forecast_updates(NINE - HOUR)
    morning.publish(NINE - HOUR)
    morning.sent()
    assert words in str(mail.outbox[-1].body)


def test_a_plan_after_the_mail_sends_one_update_and_its_start_sends_none(morning: Morning) -> None:
    morning.publish(NINE - HOUR)
    morning.sent()
    plan_tomorrow(morning, DUE - 15 * MINUTE)
    row = morning.update(DUE - 15 * MINUTE)
    morning.at(DUE)
    assert process_notification(row.pk, DUE)
    body = str(mail.outbox[-1].body)
    assert "50.00 MWh" in body
    assert "Includes the planned full outage. Without it: 100.00 MWh." in body
    for moment in (SALE + 5 * MINUTE, PLAN - HOUR):
        morning.at(moment)
        enqueue_due(moment)
    assert not NotificationDelivery.objects.filter(gate="plan").exists()


def test_a_plan_entered_a_minute_before_the_market_closes_is_shown_but_not_mailed(
    morning: Morning,
) -> None:
    morning.publish(NINE - HOUR)
    morning.sent()
    closing = PLAN + 5 * MINUTE
    plan_tomorrow(morning, closing - MINUTE)
    for moment in (closing - MINUTE, closing, closing + HOUR):
        morning.at(moment)
        enqueue_due(moment)
    assert len(mail.outbox) == 1
    start, end = local_day_bounds(TOMORROW, "Europe/Istanbul")
    plant = morning.facts.plant_id
    assert overlay_records(plant, start, end, closing)
    assert not overlay_records(plant, start, end, closing - 2 * MINUTE)


def test_a_stored_plan_flag_that_is_not_a_boolean_is_refused(series_reads: SeriesReads) -> None:
    start = day_start(series_reads, 1)
    [row] = plan(series_reads, (start, start + HOUR))
    revision = row.revisions.get()
    revision.snapshot["planned"] = "yes"
    with pytest.raises(DamagedStoredDataError):
        incident_evidence(revision)
