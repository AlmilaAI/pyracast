from collections.abc import Callable
from dataclasses import replace
from datetime import date, datetime, timedelta
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from django.contrib.auth.models import User
from django.core import mail
from django.utils import timezone

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import Membership
from pyracast.change_requests.operations import submit_incident
from pyracast.change_requests.queries import request_detail
from pyracast.errors import ForbiddenError
from pyracast.incidents.evidence import IncidentEvidence, incident_evidence, producing_line
from pyracast.incidents.models import IncidentRevision, PlantIncident
from pyracast.incidents.operations import create_incidents, finish_incident, save_incident
from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts.as_issued_reads import span_truth
from pyracast.method_forecasts.forecast_update_reconcile import reconcile_forecast_updates
from pyracast.method_forecasts.forecast_update_scope import (
    clipped_meter_exclusions,
    effective_changed_spans,
)
from pyracast.notifications.jobs import process_notification
from pyracast.notifications.models import NotificationDelivery
from pyracast.notifications.scheduler import enqueue_due
from pyracast.plants.capacity import Row
from pyracast.plants.incident_forecasts import overlay_records
from pyracast.plants.issue_choice import chosen_days
from pyracast.plants.measurements import (
    MeterHoursBySource,
    RevertPreviewIndex,
    select_measurements,
    select_plant_meter,
)
from pyracast.plants.meter_outages import NO_OUTAGES, MeterOutages
from pyracast.plants.models import MethodIssue, ProductionObservation
from pyracast.regions.models import Region
from pyracast.stored_data import DamagedStoredDataError
from tests.support.change_request_boundaries import approve, incident_values, make_request_case
from tests.support.domain import NOW
from tests.support.forecast_replay import without_reconcile_time_budget
from tests.support.method_email import TODAY, TOMORROW
from tests.support.method_email import issue as mail_issue
from tests.support.method_email import local_mail as local_mail
from tests.support.notifications import SLOT, attached_sheet
from tests.support.series_reads import HOUR, SeriesReads, local_day
from tests.support.series_reads import series_reads_fixture as series_reads_fixture
from tests.support.updated_forecast_mail import CHANGE, DUE, MINUTE, PLAN, SALE, Morning
from tests.support.updated_forecast_mail import morning as morning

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
    more = {"starts_at": start + 17 * HOUR, "ends_at": start + 18 * HOUR}
    for periods in ([], [*body["further_periods"], more]):
        changed = send(read, {**body, "further_periods": periods})
        assert (changed.status_code, changed.json()["code"]) == (409, "idempotency_key_reused")
    assert PlantIncident.objects.count() == 2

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


def test_every_separate_hour_of_a_day_fits_one_request(series_reads: SeriesReads) -> None:
    start = day_start(series_reads, 1)
    first, *further = [
        {"starts_at": start + hour * HOUR, "ends_at": start + (hour + 1) * HOUR}
        for hour in range(0, 24, 2)
    ]
    body = planned(first["starts_at"], first["ends_at"], further_periods=further)
    assert send(series_reads, body).status_code == 201
    assert PlantIncident.objects.count() == 12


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
        (15 * 24 + 1, 15 * 24 + 3, {}, "starts_at"),
        (24, 370 * 24, {}, "ends_at"),
        (24, 26, {"effect": "unknown", "title": "Loss"}, "effect"),
    ],
    ids=["no end", "half hour", "quarter hour", "fifteenth day", "over a year", "not a stop"],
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


def test_a_running_plan_ends_early_over_an_open_loss_and_stays_a_plan(
    series_reads: SeriesReads, at: Clock
) -> None:
    read = series_reads
    read.outage("unknown")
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
    assert (ended.json()["status"], ended.json()["planned"]) == ("resolved", True)


@pytest.mark.parametrize("approved_after", [HOUR, 5 * HOUR], ids=["before it", "after its end"])
def test_a_viewer_proposes_a_plan_that_an_administrator_records(
    monkeypatch: pytest.MonkeyPatch, at: Clock, approved_after: timedelta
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
    at(NOW + approved_after)
    approve(case, request)
    assert PlantIncident.objects.get().planned


def test_a_proposed_plan_reviewed_after_its_end_still_shows_what_it_changes(
    series_reads: SeriesReads, at: Clock
) -> None:
    read = series_reads
    read.issue(1, power_mw=40)
    read.outage("unknown")
    viewer = User.objects.create_user("plan-proposer")
    Membership.objects.create(user=viewer, tenant=read.system.tenant)
    start = day_start(read, 1) + 10 * HOUR
    values = incident_values() | {"title": "", "effect": "plant_stopped"}
    values |= {"starts_at": start, "ends_at": start + 2 * HOUR}
    scope = read.system.tenant.pk, read.system.region.pk, read.plant.pk
    request = submit_incident(
        Member(viewer), *scope, action="create", idempotency_key=uuid4(), values=values
    )
    at(start + 3 * HOUR)

    detail = request_detail(Member(read.system.member), read.system.tenant.pk, request.pk)

    assert detail["conflict"] is None
    impact = detail["forecast_update_impact"]
    assert impact is not None
    assert (impact["changed_days"], impact["first_date"]) == (1, local_day(1))


def test_a_plan_beside_an_open_loss_counts_and_leaves_the_loss_open(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    read.issue(1, power_mw=40)
    read.outage("unknown")
    start = day_start(read, 1)
    plan(read, (start + 10 * HOUR, start + 12 * HOUR))
    rows = read.read("outages")["results"]
    assert sorted((row["status"], row["effect"]) for row in rows) == [
        ("active", "unknown"),
        ("planned", "plant_stopped"),
    ]
    scenario = read.forecast(1)["outage_scenario"]
    assert scenario["status"] == "planned"
    assert scenario["result"]["energy_mwh"] == 22 * 40
    assert "unknown_outage_impact" in scenario["result"]["quality_flags"]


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
    read.issue(-1, issued_at=start - 10 * HOUR, power_mw=40)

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
        assert hours[index]["forecast_error_mwh"] == 20 - hours[index]["forecast_energy_mwh"]
    measured = select_measurements(configuration, start, start + 24 * HOUR, NOW)[0]
    usable = {int((row.starts_at - start) / HOUR) for row in measured if row.quality == "valid"}
    assert set(range(24)) - usable == {10, 11}


def test_every_past_view_and_the_accuracy_reports_agree_on_the_hours_that_stood_still(
    series_reads: SeriesReads, at: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    read = series_reads
    start = stop_yesterday(read, at)
    read.meter(-1, by_hour={10: 0, 11: 0.5}, energy_mwh=20)
    read.issue(-1, issued_at=start - 10 * HOUR, power_mw=40)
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
    missing_an_hour = {hour: 0.0 for hour in metered if hour != start + 12 * HOUR}
    monkeypatch.setattr(
        "pyracast.method_forecasts.as_issued_reads.meter_hours_by_source",
        lambda *_args: MeterHoursBySource(settlement=metered, provisional=missing_an_hour),
    )
    truth = span_truth(read.plant, local_day(-1), local_day(-1), NOW)
    assert truth.outage_hours([start + hour * HOUR for hour in range(24)]) == {
        "settlement": still,
        "provisional": still | {start + 13 * HOUR},
    }


def test_a_plan_that_did_not_happen_leaves_the_standing_forecast_to_all_hours(
    series_reads: SeriesReads, at: Clock
) -> None:
    read = series_reads
    start = stop_yesterday(read, at)
    read.meter(-1, energy_mwh=20)
    usual = dict.fromkeys(range(24), 20.0)
    read.issue(-1, issued_at=start - 11 * HOUR, by_hour=usual)
    standing = read.issue(
        -1, issued_at=start - 10 * HOUR, by_hour=usual | dict.fromkeys(range(10, 14), 60.0)
    )

    chosen = chosen_days(read.plant, local_day(-1), local_day(-1), now=NOW)[local_day(-1)].issue

    assert chosen is not None
    assert chosen.pk == standing.pk
    [day] = read.compare(-1, -1)
    assert not any(hour["outage"] for hour in day["hours"])
    assert day["forecast_error_total_mwh"] == 4 * 40


def test_a_planned_hour_that_produced_in_one_quarter_counts_as_a_whole(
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
    issue = read.issue(-1, issued_at=start - 10 * HOUR, power_mw=40)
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
    assert outages == [start + index * quarter for index in range(44, 56)]
    hours, _dropped = select_plant_meter(read.plant, start, start + 24 * HOUR, NOW)
    trained = {int((row.starts_at - start) / HOUR) for row in hours}
    assert set(range(24)) - trained == {11, 12, 13}


# The second is less than 2 % of the whole plant and 9 % of what the panels in service can give.
@pytest.mark.parametrize("power_mw", [5, 0.7])
def test_a_planned_hour_that_produced_during_a_partial_loss_is_scored(
    series_reads: SeriesReads, at: Clock, power_mw: float
) -> None:
    from tests.support.invariants import stored_again

    read = series_reads
    start = stop_yesterday(read, at)
    panels = save_incident(
        Member(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        kind="panels",
        title="Panels out",
        notes="",
        starts_at=start,
        ends_at=None,
        effect="reduced_capacity",
        stations_out=[],
        available_dc_mw=10,
    )
    read.meter(-1, by_hour={10: 0}, energy_mwh=power_mw)
    issue = read.issue(-1, issued_at=start - 10 * HOUR, power_mw=7)
    revision = IncidentRevision.objects.get(incident=panels).pk
    stored_again(issue, inputs={**issue.inputs, "incident_revision_ids": [revision]})

    [day] = read.compare(-1, -1)

    hours = {
        int((datetime.fromisoformat(hour["start"]) - start) / HOUR): hour for hour in day["hours"]
    }
    assert all(hour["outage"] for hour in hours.values())
    assert hours[10]["forecast_energy_mwh"] == 0
    for index in (11, 12, 13):
        assert hours[index]["scored"]
        assert hours[index]["forecast_energy_mwh"] == 7


@pytest.mark.parametrize("recorded", ["running", "planned", "afterwards"])
def test_a_stop_with_corrected_times_leaves_out_its_partly_stopped_hours(
    series_reads: SeriesReads, at: Clock, recorded: str
) -> None:
    """The plant runs at 60 MW, stands still from 10:20 (or 10:00) to 13:40 and runs again."""
    read = series_reads
    day = day_start(read, -1)
    trip, back = day + 10 * HOUR, day + 13 * HOUR + 40 * MINUTE
    if recorded != "planned":
        trip += 20 * MINUTE
    if recorded == "afterwards":
        at(back + 5 * MINUTE)
        answer = send(read, planned(trip, back))
        assert answer.status_code == 201, answer.json()
    else:
        at(trip + 20 * MINUTE if recorded == "running" else day - 6 * HOUR)
        answer = send(read, planned(trip, day + 14 * HOUR))
        assert answer.status_code == 201, answer.json()
        at(back + 5 * MINUTE)
        corrected = send(
            read, planned(trip, back, expected_revision=1), f"outages/{answer.json()['id']}", "put"
        )
        assert corrected.status_code == 200, corrected.json()
        assert corrected.json()["status"] == "resolved"
    at(NOW)
    before_the_trip = (trip - day - 10 * HOUR) / HOUR * 60
    read.meter(-1, by_hour={10: before_the_trip, 11: 0, 12: 0, 13: 20}, energy_mwh=60)
    read.issue(-1, issued_at=day - 5 * HOUR, power_mw=60)

    [compared] = read.compare(-1, -1)
    hours, _dropped = select_plant_meter(read.plant, day, day + 24 * HOUR, NOW)

    marked = {
        int((datetime.fromisoformat(row["start"]) - day) / HOUR)
        for row in compared["hours"]
        if row["outage"]
    }
    errors = {
        int((datetime.fromisoformat(row["start"]) - day) / HOUR): row["forecast_error_mwh"]
        for row in compared["hours"]
        if row["scored"] and row["forecast_error_mwh"]
    }
    trained = {int((row.starts_at - day) / HOUR) for row in hours}
    left_out = set(range(24)) - trained
    assert (marked, errors, left_out) == ({10, 11, 12, 13}, {}, {10, 11, 12, 13})


def planned_evidence(read: SeriesReads, start: datetime, end: datetime) -> IncidentEvidence:
    [row] = plan(read, (start, end))
    return incident_evidence(row.revisions.get())


def test_the_capacity_of_its_own_day_tells_whether_a_planned_hour_produced(
    series_reads: SeriesReads,
) -> None:
    start = day_start(series_reads, 1) + 10 * HOUR
    stop = planned_evidence(series_reads, start, start + 2 * HOUR)
    readings = [(start, start + HOUR, 0.5), (start + HOUR, start + 2 * HOUR, 0.1)]
    zone = ZoneInfo(series_reads.system.region.timezone)
    small, large = Row(1, date(2020, 1, 1), 10, 12), Row(2, local_day(2), 50, 60)

    def judged_by(*rows: Row) -> MeterOutages:
        return MeterOutages((stop,), producing_line(rows, (), zone.key), zone)

    [still] = judged_by(small, large).answered_by(readings)
    assert (still.starts_at, still.ends_at) == (start + HOUR, start + 2 * HOUR)
    [enlarged] = judged_by(replace(large, first_day=local_day(1))).answered_by(readings)
    assert enlarged.starts_at == start
    assert judged_by().answered_by(readings) == ()


def test_undoing_one_quarter_judges_its_planned_hour_by_the_other_quarters(
    series_reads: SeriesReads,
) -> None:
    start = day_start(series_reads, 1) + 10 * HOUR
    stop = planned_evidence(series_reads, start, start + HOUR)
    outages = replace(
        NO_OUTAGES, incidents=(stop,), zone=ZoneInfo(series_reads.system.region.timezone)
    )
    quarter = 15 * MINUTE
    entered = [
        ProductionObservation(
            pk=pk,
            code_run=run,
            starts_at=start + index * quarter,
            ends_at=start + (index + 1) * quarter,
            energy_mwh=energy,
            quality="valid",
            created_at=NOW,
        )
        for pk, (run, index, energy) in enumerate(((0, 0, 0), (1, 0, 1), (1, 1, 5)), 1)
    ]

    alone, beside = (
        RevertPreviewIndex(rows, (), outages).overlapping_after_revert(2, start, start + quarter)
        for rows in (entered[:2], entered)
    )

    assert [(row.pk, row.quality) for row in alone] == [(1, "outage")]
    assert [(row.pk, row.quality) for row in beside] == [(1, "valid")]


def test_an_outage_recorded_inside_a_plan_changes_what_training_leaves_out(
    series_reads: SeriesReads,
) -> None:
    start = day_start(series_reads, 1) + 10 * HOUR
    stop = planned_evidence(series_reads, start, start + 4 * HOUR)
    recorded = replace(stop, planned=False, ends_at=start + HOUR)
    window = (start - 24 * HOUR, start + 24 * HOUR)

    before = clipped_meter_exclusions([stop], *window)
    after = clipped_meter_exclusions([stop, recorded], *window)

    assert before.as_json() != after.as_json()
    assert clipped_meter_exclusions([recorded], *window).as_json().keys() == {"exclusions"}
    changed = effective_changed_spans(
        before_layouts=(),
        after_layouts=(),
        before_facts=(),
        after_facts=(),
        before_exclusions=before,
        after_exclusions=after,
        first_day=local_day(0),
        last_day=local_day(2),
        zone=series_reads.system.region.timezone,
    )
    assert changed == ([], [], [(local_day(1), local_day(1))])


def test_the_mail_keeps_a_producing_hour_inside_todays_planned_stop(morning: Morning) -> None:
    morning.configure(SLOT - 3 * HOUR)
    today = mail_issue(morning.facts, TODAY, SLOT - 24 * HOUR, 30, daylight_hours=(8, 10))
    morning.outage(SLOT - 2 * HOUR, since=SLOT - HOUR, until=SLOT + HOUR, kind="maintenance")
    morning.publish(SLOT - 15 * MINUTE)
    configuration = today.configuration
    assert configuration is not None
    ProductionObservation.objects.create(
        plant_id=today.plant_id,
        configuration=configuration,
        measurement_basis=configuration.measurement_basis,
        code_run=configuration.code_run,
        starts_at=SLOT - HOUR,
        ends_at=SLOT,
        energy_mwh=20,
        recorded_by=morning.system.member,
        source="meter",
    )

    delivery = morning.sent()

    assert delivery.prepared_message is not None
    hours = delivery.prepared_message["report_context"]["days"][0]["outage"]["intervals"]
    assert [hours[index]["energy_mwh"] for index in (8, 9)] == [30, 0]


def plan_tomorrow(
    morning: Morning, moment: datetime, *, hours: tuple[int, int] = (10, 11)
) -> PlantIncident:
    """The forecast's two producing hours are 09:00 and 10:00 local."""
    morning.at(moment)
    start = local_day_bounds(TOMORROW, "Europe/Istanbul")[0]
    [row] = create_incidents(
        Member(morning.system.member),
        morning.system.tenant.pk,
        morning.system.region.pk,
        morning.facts.plant_id,
        periods=[(start + hours[0] * HOUR, start + hours[1] * HOUR)],
        kind="maintenance",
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
        ("en", "Includes the planned full outage.\nWithout an outage: 100.00 MWh"),
        ("tr", "Planlı tam kesinti dahil.\nKesintisiz: 100,00 MWh"),  # noqa: RUF001 -- Turkish copy.
    ],
)
def test_the_regular_mail_names_a_plan_made_before_it(
    morning: Morning, language: str, words: str
) -> None:
    morning.configure(NOW, language=language)
    plan_tomorrow(morning, SLOT - 2 * HOUR)
    with without_reconcile_time_budget():
        reconcile_forecast_updates(SLOT - HOUR)
    morning.publish(SLOT - HOUR)
    morning.sent()
    assert words in str(mail.outbox[-1].body)


@pytest.mark.parametrize(
    ("language", "words", "note"),
    [
        (
            "en",
            "An outage of unknown effect is not included.",
            "an outage of unknown effect is not included.",
        ),
        (
            "tr",
            "Etkisi bilinmeyen kesinti dahil değildir.",
            "etkisi bilinmeyen kesinti dahil değildir.",
        ),
    ],
)
def test_the_mail_counts_a_plan_beside_a_loss_of_unknown_effect(
    morning: Morning, language: str, words: str, note: str
) -> None:
    morning.configure(NOW, language=language)
    morning.outage(SLOT - 3 * HOUR, effect="unknown")
    plan_tomorrow(morning, SLOT - 2 * HOUR)
    with without_reconcile_time_budget():
        reconcile_forecast_updates(SLOT - HOUR)
    morning.publish(SLOT - HOUR)
    morning.sent()
    message = mail.outbox[-1]
    assert "50" in str(message.body)
    assert words in str(message.body)
    cells = [cell.value for row in attached_sheet(message).iter_rows() for cell in row]
    assert sum(str(cell).endswith(note) for cell in cells) == 1


PLANNED = "Includes the planned full outage.\nWithout an outage: 100.00 MWh"


def test_a_plan_a_minute_before_the_mail_is_in_it_and_sends_no_update(morning: Morning) -> None:
    morning.publish(SLOT - HOUR)
    plan_tomorrow(morning, SLOT - MINUTE)
    morning.sent()
    assert PLANNED in str(mail.outbox[-1].body)
    for moment in (DUE, SALE + 5 * MINUTE, PLAN - HOUR):
        morning.at(moment)
        enqueue_due(moment)
    assert NotificationDelivery.objects.count() == len(mail.outbox) == 1


def test_a_plan_a_minute_after_the_mail_sends_one_update_and_its_start_sends_none(
    morning: Morning,
) -> None:
    morning.publish(SLOT - HOUR)
    morning.sent()
    assert PLANNED not in str(mail.outbox[-1].body)
    plan_tomorrow(morning, SLOT + MINUTE)
    row = morning.update(SLOT + MINUTE)
    assert row.scheduled_for == SLOT + 16 * MINUTE
    morning.at(row.scheduled_for)
    assert process_notification(row.pk, row.scheduled_for)
    body = str(mail.outbox[-1].body)
    assert "50.00 MWh" in body
    assert PLANNED in body
    for moment in (SALE + 5 * MINUTE, PLAN - HOUR):
        morning.at(moment)
        enqueue_due(moment)
    assert not NotificationDelivery.objects.filter(gate="plan").exists()


def updated_mails(morning: Morning, *moments: datetime) -> list[str]:
    before = len(mail.outbox)
    for moment in moments:
        morning.at(moment)
        for pk in enqueue_due(moment):
            process_notification(pk, moment)
    return [str(message.body) for message in mail.outbox[before:]]


BEFORE_BIDS = (CHANGE, CHANGE + 5 * MINUTE, DUE + 5 * MINUTE)
BEFORE_PLAN = (SALE + 5 * MINUTE, PLAN - MINUTE)


def test_a_plan_over_dark_hours_and_its_cancellation_send_nothing(morning: Morning) -> None:
    morning.publish(SLOT - HOUR)
    morning.sent()
    row = plan_tomorrow(morning, CHANGE, hours=(20, 23))
    assert updated_mails(morning, *BEFORE_BIDS) == []
    morning.cancel(row, SALE - HOUR)
    assert updated_mails(morning, SALE - HOUR, *BEFORE_PLAN) == []


def test_a_plan_cancelled_and_entered_again_is_mailed_once(morning: Morning) -> None:
    morning.publish(SLOT - HOUR)
    morning.sent()
    row = plan_tomorrow(morning, CHANGE)
    assert len(updated_mails(morning, *BEFORE_BIDS)) == 1
    morning.cancel(row, SALE - HOUR)
    plan_tomorrow(morning, SALE - 50 * MINUTE)
    assert updated_mails(morning, SALE - 50 * MINUTE, *BEFORE_PLAN) == []


@pytest.mark.parametrize("beside_unknown", [False, True])
def test_one_small_daylight_hour_is_mailed_when_planned_and_when_cancelled(
    morning: Morning, beside_unknown: bool
) -> None:
    if beside_unknown:
        morning.outage(SLOT - 2 * HOUR, effect="unknown")
        with without_reconcile_time_budget():
            reconcile_forecast_updates(SLOT - HOUR)
    morning.publish(SLOT - HOUR, hours=(98, 2))
    morning.sent()
    row = plan_tomorrow(morning, CHANGE)
    [planned_body] = updated_mails(morning, *BEFORE_BIDS)
    assert "98.00 MWh" in planned_body
    morning.cancel(row, SALE - HOUR)
    [cancelled_body] = updated_mails(morning, SALE - HOUR, *BEFORE_PLAN)
    assert "100.00 MWh" in cancelled_body
    assert "planned full outage" not in cancelled_body


def test_a_plan_withdrawn_before_its_mail_leaves_sends_nothing(morning: Morning) -> None:
    morning.publish(SLOT - HOUR)
    morning.sent()
    row = plan_tomorrow(morning, CHANGE)
    assert updated_mails(morning, CHANGE) == []
    morning.cancel(row, CHANGE + 5 * MINUTE)
    assert updated_mails(morning, CHANGE + 5 * MINUTE, DUE + 5 * MINUTE, *BEFORE_PLAN) == []


def test_a_loss_of_unknown_effect_changes_no_figure_and_sends_nothing(morning: Morning) -> None:
    morning.publish(SLOT - HOUR)
    morning.sent()
    row = morning.outage(CHANGE, effect="unknown")
    assert updated_mails(morning, *BEFORE_BIDS) == []
    morning.cancel(row, SALE - HOUR)
    assert updated_mails(morning, SALE - HOUR, *BEFORE_PLAN) == []


def test_a_plan_entered_a_minute_before_the_market_closes_is_shown_but_not_mailed(
    morning: Morning,
) -> None:
    morning.publish(SLOT - HOUR)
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
