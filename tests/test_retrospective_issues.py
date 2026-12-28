import json
from datetime import datetime, time, timedelta
from io import StringIO
from zoneinfo import ZoneInfo

import pytest
from django.core.management import call_command
from django.db import IntegrityError, connection, transaction
from pytest_django.fixtures import DjangoAssertNumQueries

from pyracast.db import violated_constraint
from pyracast.local_time import local_day_bounds
from pyracast.plants.issue_choice import chosen_days
from pyracast.plants.issued_forecasts import issued_days
from pyracast.plants.models import (
    LicenceKind,
    MethodIssue,
    MethodIssueStatus,
    RegimeOrigin,
    SellerKind,
)
from pyracast.plants.regime import InitialRegime, declare_initial_regime
from tests.support.domain import NOW
from tests.support.method_issues import capacity_of, enroll
from tests.support.series_reads import SeriesReads, answers, local_day
from tests.support.series_reads import series_reads_fixture as series_reads_fixture
from tests.support.trash_operations import sibling_plant

pytestmark = pytest.mark.django_db(transaction=True)

EARLY = time(8, 50)
LATE = time(9, 50)


def _license(read: SeriesReads) -> None:
    declare_initial_regime(
        read.system.member,
        read.plant,
        read.system.region,
        InitialRegime(licence_kind=LicenceKind.LICENSED, seller=SellerKind.SELF),
        local_day(-10),
        origin=RegimeOrigin.WORKSPACE,
    )


@pytest.mark.parametrize(
    ("origin", "seconds", "mode", "status", "constraint"),
    [
        pytest.param("retrospective", 0, "paid", "issued", None, id="at-cutoff"),
        pytest.param("retrospective", 1, "paid", "issued", None, id="after-cutoff"),
        pytest.param("retrospective", 1, "free", "issued", None, id="free"),
        pytest.param("live", 1, "paid", "issued", None, id="late-live"),
        pytest.param(
            "retrospective",
            -1,
            "paid",
            "issued",
            "methodissue_retrospective_chk",
            id="before-cutoff",
        ),
        pytest.param(
            "retrospective",
            1,
            "paid",
            "too_few_members",
            "methodissue_retrospective_chk",
            id="refused",
        ),
        pytest.param("other", 1, "paid", "issued", "methodissue_origin_chk", id="unknown-origin"),
    ],
)
def test_storage_enforces_the_issue_origin(
    series_reads: SeriesReads,
    origin: str,
    seconds: int,
    mode: str,
    status: str,
    constraint: str | None,
) -> None:
    from pyracast.plants.models import MethodIssueOrigin

    live = series_reads.issue(-2)
    has_figures = status == MethodIssueStatus.ISSUED
    issue = MethodIssue(
        plant=live.plant,
        configuration=live.configuration,
        capacity=live.capacity,
        facts=live.facts,
        version=live.version,
        target_date=live.target_date,
        slot_at=live.slot_at + timedelta(minutes=1),
        reference_at=live.slot_at + timedelta(minutes=1),
        cutoff_at=live.cutoff_at,
        issued_at=live.cutoff_at + timedelta(seconds=seconds),
        mode=mode,
        origin=MethodIssueOrigin(origin) if origin != "other" else origin,
        status=status,
        payloads=live.payloads if has_figures else None,
        outage_scenarios=live.outage_scenarios if has_figures else None,
        steps=live.steps if has_figures else None,
    )
    if constraint is None:
        issue.save()
        issue.refresh_from_db()
        assert issue.origin == origin
        assert issue.issued_at == live.cutoff_at + timedelta(seconds=seconds)
    else:
        with pytest.raises(IntegrityError) as error, transaction.atomic():
            issue.save()
        assert violated_constraint(error.value) == constraint


def test_a_retrospective_issue_cannot_take_a_live_slot_for_the_same_day(
    series_reads: SeriesReads,
) -> None:
    from pyracast.plants.models import MethodIssueOrigin

    zone = ZoneInfo(series_reads.system.region.timezone)
    slot = datetime.combine(local_day(-3), EARLY, zone)
    live = series_reads.issue(-2, issued_at=slot)
    assert live.origin == MethodIssueOrigin.LIVE
    with pytest.raises(IntegrityError) as error, transaction.atomic():
        series_reads.retrospective(-2, EARLY)
    assert violated_constraint(error.value) == "methodissue_slot_day_uniq"


def test_the_origin_of_a_stored_issue_is_immutable(series_reads: SeriesReads) -> None:
    from pyracast.plants.models import MethodIssueOrigin

    issue = series_reads.retrospective(-2, EARLY)
    with pytest.raises(IntegrityError, match="immutable"), transaction.atomic():
        MethodIssue.objects.filter(pk=issue.pk).update(origin=MethodIssueOrigin.LIVE)
    with (
        pytest.raises(IntegrityError, match="immutable"),
        transaction.atomic(),
        connection.cursor() as cursor,
    ):
        cursor.execute("UPDATE plants_methodissue SET origin = 'live' WHERE id = %s", [issue.pk])
    issue.refresh_from_db()
    assert issue.origin == MethodIssueOrigin.RETROSPECTIVE


def test_live_selection_excludes_otherwise_eligible_retrospective_issues(
    series_reads: SeriesReads,
) -> None:
    from pyracast.plants.models import MethodIssueOrigin

    zone = series_reads.system.region.timezone
    first, last = local_day(-2), local_day(-1)
    older = datetime.combine(local_day(-3), time(8), ZoneInfo(zone))
    first_start, last_start = local_day_bounds(first, zone)
    live = series_reads.issue(-2, issued_at=older)

    with transaction.atomic():
        with connection.cursor() as cursor:
            cursor.execute(
                "ALTER TABLE plants_methodissue DROP CONSTRAINT methodissue_retrospective_chk"
            )
        newer = series_reads.retrospective(-2, LATE, calculated_at=first_start)
        only = series_reads.retrospective(-1, LATE, calculated_at=last_start)
        assert newer.origin == only.origin == MethodIssueOrigin.RETROSPECTIVE
        assert live.slot_at < newer.slot_at
        assert newer.issued_at < newer.cutoff_at < NOW
        assert only.issued_at < only.cutoff_at < NOW
        plant_id = series_reads.plant.pk
        issued = issued_days(plant_id, first, last, known_by=NOW)
        assert {day: row.issue for day, row in issued.items()} == {first: live}
        published = {}
        for day in (first, last):
            selection = chosen_days(series_reads.plant, day, day, now=NOW)[day]
            published[day] = selection.issue
        selections = chosen_days(series_reads.plant, first, last, now=NOW)
        ranged = {day: selection.issue for day, selection in selections.items()}
        expected = {first: live, last: None}
        assert (published, ranged) == (expected, expected)
        transaction.set_rollback(True)


def test_retrospective_selection_uses_the_newest_paid_calculation_of_each_past_day(
    series_reads: SeriesReads,
    django_assert_num_queries: DjangoAssertNumQueries,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.plants.issued_forecasts import issue_options
    from pyracast.plants.models import MethodIssueOrigin

    expected = {}
    for offset in (-6, -5):
        series_reads.retrospective(offset, LATE)
        expected[local_day(offset)] = series_reads.retrospective(
            offset, EARLY, calculated_at=NOW + timedelta(seconds=1)
        )
    series_reads.retrospective(-8, LATE)
    yesterday = series_reads.retrospective(-1, LATE)
    for offset in (0, 1):
        series_reads.retrospective(offset, LATE, calculated_at=NOW + timedelta(days=2))
    series_reads.issue(-3)
    series_reads.issue(-2, issued_at=NOW)

    series_reads.issue(-4)
    paid = expected[local_day(-6)]
    MethodIssue.objects.create(
        plant=paid.plant,
        capacity=capacity_of(paid.plant),
        configuration=paid.configuration,
        facts=paid.facts,
        version=paid.version,
        target_date=paid.target_date,
        slot_at=paid.slot_at + timedelta(minutes=1),
        reference_at=paid.slot_at + timedelta(minutes=1),
        cutoff_at=paid.cutoff_at,
        issued_at=NOW,
        mode="free",
        origin=MethodIssueOrigin.RETROSPECTIVE,
        status=MethodIssueStatus.ISSUED,
        payloads=paid.payloads,
        outage_scenarios=paid.outage_scenarios,
        steps=paid.steps,
    )
    sibling = sibling_plant(series_reads.system)
    sibling_reads = SeriesReads(
        series_reads.system,
        sibling,
        enroll(series_reads.system, sibling, monkeypatch),
        series_reads.client,
    )
    sibling_reads.retrospective(-7, LATE)

    plant_id = series_reads.plant.pk
    expected_ids = {day: row.pk for day, row in expected.items()}
    with django_assert_num_queries(1):
        found = issue_options(
            plant_id,
            [local_day(offset) for offset in range(-7, -1)],
            known_by=NOW + timedelta(days=3),
            today=local_day(0),
            include_retrospective=True,
            retrospective_only=True,
        ).by_day
        assert {day: opts[0].forecast_id for day, opts in found.items()} == expected_ids
    with django_assert_num_queries(1):
        found_wide = issue_options(
            plant_id,
            [local_day(offset) for offset in range(-7, 2)],
            known_by=NOW + timedelta(days=3),
            today=local_day(0),
            include_retrospective=True,
            retrospective_only=True,
        ).by_day
        assert {day: opts[0].forecast_id for day, opts in found_wide.items()} == {
            **expected_ids,
            local_day(-1): yesterday.pk,
        }
    with django_assert_num_queries(1):
        assert not issue_options(
            plant_id,
            [local_day(0), local_day(1)],
            known_by=NOW + timedelta(days=3),
            today=local_day(0),
            include_retrospective=True,
            retrospective_only=True,
        ).by_day


def test_status_lists_no_retrospective_issue_under_a_live_job(series_reads: SeriesReads) -> None:
    from pyracast.method_forecasts.models import MethodSlotJob, SlotStatus

    issue = series_reads.retrospective(-2, LATE)
    MethodSlotJob.objects.create(
        plant=series_reads.plant,
        slot_at=issue.slot_at,
        available_at=issue.slot_at,
        status=SlotStatus.STALE,
    )
    output = StringIO()
    call_command(
        "forecast_method_status",
        "--username",
        series_reads.system.admin.username,
        "--plant-id",
        str(series_reads.plant.pk),
        stdout=output,
    )
    slots = json.loads(output.getvalue())["slots"]
    assert len(slots) == 1
    assert slots[0]["status"] == "stale"
    assert slots[0]["issues"] == []


def test_retrospective_issues_fill_the_history_before_the_first_live_issue(
    series_reads: SeriesReads,
) -> None:
    for offset in (-4, -3, -2, -1):
        series_reads.meter(offset)
    for offset in range(-2, 3):
        series_reads.issue(offset)
    day = local_day(-3)
    selection = chosen_days(series_reads.plant, day, day, now=NOW)[day]
    assert selection.issue is None
    before = answers(series_reads)
    for offset in range(-10, 0):
        for clock in (EARLY, LATE):
            series_reads.retrospective(offset, clock)
    after = answers(series_reads)
    for resolution in (15, 60):
        key = f"-3/{resolution}/auto"
        value = after["forecast"][key]["retrospective"]
        assert value["resolution_minutes"] == 60
        assert after["forecast"][key]["figure_stamp"]
        assert before["forecast"][key]["figure_stamp"] is None
        after["forecast"][key]["figure_stamp"] = None
        after["forecast"][key]["retrospective"] = None
    assert after["forecast"] == before["forecast"]
    past, live = after["days"].pop("forecast")[:5], before["days"].pop("forecast")[5:]
    assert after["days"] == before["days"]
    assert [day["calculated_afterwards"] for day in past + live] == [True] * 5 + [False] * 5
    assert all(day["total_mwh"] for day in past)
    original = before["comparison"]["forecast"]
    compared = after["comparison"]["forecast"]
    assert original["compared_days"] == 2
    assert compared["compared_days"] == 4
    assert compared["days"][-2:] == original["days"][-2:]
    assert all(day["forecast_slot_at"] is not None for day in compared["days"][:-2])
    assert all(day["compared_intervals"] > 0 for day in compared["days"][-4:-2])


def test_an_estimate_from_after_the_plan_deadline_is_not_compared_with_a_licensed_plan_day(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    _license(read)
    read.issue(-1)
    for offset, clock in ((-3, time(15, 29)), (-2, time(15, 30))):
        read.meter(offset)
        read.retrospective(offset, clock)

    before_deadline, at_deadline = read.compare(-3, -2)
    assert before_deadline["compared_intervals"] > 0
    assert at_deadline["forecast_slot_at"] is None
    assert at_deadline["compared_intervals"] == 0


def test_a_licensed_plant_compares_one_unmarked_estimate_before_its_first_live_day(
    series_reads: SeriesReads,
) -> None:
    from io import BytesIO

    from openpyxl import load_workbook

    read = series_reads
    _license(read)
    # First live day is -1; day -2 is strictly before first_live_day.
    read.issue(-1)
    read.meter(-1, 0.0, by_hour=dict.fromkeys(range(7, 18), 20.0))
    read.meter(-2, 0.0, by_hour=dict.fromkeys(range(7, 18), 20.0))

    retro_0950 = read.retrospective(-2, time(9, 50), power_mw=23.0)
    read.retrospective(-2, time(12, 50), calculated_at=NOW - timedelta(hours=1), power_mw=20.5)

    [compared] = read.compare(-2, -2)
    assert datetime.fromisoformat(compared["forecast_slot_at"]) == retro_0950.slot_at
    assert compared["compared_intervals"] == 11
    assert compared["forecast_error_total_mwh"] == pytest.approx(33.0)
    assert compared["forecast_error_average_mwh"] == pytest.approx(3.0)
    assert "forecast_basis" not in compared
    # The stations a forecast counted on are named for days made in advance as well.
    assumed_state = compared.pop("assumed_state")
    assert assumed_state is None
    assert "simulated" not in str(compared).lower()
    assert "assumed" not in str(compared).lower()

    online = read.forecast(-2)
    assert online["issue"] is None
    assert online["retrospective"] is not None
    assert online["retrospective"]["daylight"]["energy_mwh"] == pytest.approx(23.0 * 11)
    assert all(
        row["energy_mwh"] == pytest.approx(23.0) for row in online["retrospective"]["intervals"]
    )

    export = read.client.get(
        read.path("performance/export"),
        {"start_date": local_day(-2).isoformat(), "end_date": local_day(-2).isoformat()},
    )
    assert export.status_code == 200
    wb = load_workbook(BytesIO(export.content))
    assert wb.sheetnames == ["Days", "Hours", "About"]
    text = " ".join(
        str(cell)
        for sheet in wb.worksheets
        for row in sheet.iter_rows(values_only=True)
        for cell in row
        if cell is not None
    ).lower()
    assert "simulated" not in text
    assert "assumed" not in text
