import json
from collections.abc import Collection
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from io import BytesIO, StringIO
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from django.core.management import call_command
from django.db import connection
from django.test.utils import CaptureQueriesContext
from openpyxl import load_workbook

from pyracast.accounts.authorization import Member as WorkspaceMember
from pyracast.incidents.candidates import RejectCandidate, review_candidate, take_back_refusal
from pyracast.incidents.evidence import FalseZeros
from pyracast.incidents.models import OutageCandidate, StopDecision
from pyracast.incidents.operations import save_incident
from pyracast.plants.capacity import with_latest_capacity
from pyracast.plants.false_zeros import without_false_zeros
from pyracast.plants.history import plant_outlook
from pyracast.plants.issue_choice import chosen_days
from pyracast.plants.models import (
    MeasurementBasis,
    MethodIssueOrigin,
    Plant,
    ProductionObservation,
)
from pyracast.plants.performance import production_comparison
from pyracast.plants.production import NativeProductionDay, NativeSlot
from pyracast.plants.regime import with_latest_regime
from tests.support.domain import NOW
from tests.support.meter_periods import meter_source
from tests.support.provisional_measurements import acquisition
from tests.support.series_reads import (
    HOUR,
    SeriesReads,
    local_day,
    official_day,
    official_mapping,
    plan_day_start,
)
from tests.support.series_reads import series_reads_fixture as series_reads_fixture
from tests.support.stop_questions import asked_stop

pytestmark = pytest.mark.django_db(transaction=True)

ISTANBUL = ZoneInfo("Europe/Istanbul")
QUARTER = timedelta(minutes=15)
ZEROS = (10, 11, 12)


def _at(read: SeriesReads, offset: int, hour: int) -> datetime:
    return plan_day_start(read, offset) + hour * HOUR


def _said_running(
    read: SeriesReads, asked_from: datetime, asked_until: datetime, *, back: bool = True
) -> OutageCandidate:
    """The plant was running; `back` once a judgement has found production after the zeros."""
    card = asked_stop(read.plant, asked_from, asked_until)
    review_candidate(
        WorkspaceMember(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        candidate_id=card.pk,
        expected_revision=card.revision,
        decision=RejectCandidate(""),
    )
    StopDecision.objects.filter(candidate=card).update(still_standing=not back)
    card.refresh_from_db()
    return card


def _issued(
    read: SeriesReads, offset: int, clock: time, power_mw: float = 70, noon: float = 70
) -> int:
    at = datetime.combine(local_day(offset - 1), clock, ISTANBUL)
    return read.issue(
        offset, issued_at=at, power_mw=power_mw, by_hour=dict.fromkeys(ZEROS, noon)
    ).pk


def _plan(read: SeriesReads) -> None:
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)
    official_day(read, mapping, -1, energy=dict.fromkeys(range(24), Decimal(65)))


def _hours(day: dict[str, Any], among: Collection[int]) -> list[dict[str, Any]]:
    return [
        hour
        for hour in day["hours"]
        if datetime.fromisoformat(hour["start"]).astimezone(ISTANBUL).hour in among
    ]


def _outage(read: SeriesReads, starts_at: datetime, ends_at: datetime) -> None:
    save_incident(
        WorkspaceMember(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        kind="grid",
        title="Outage",
        notes="",
        starts_at=starts_at,
        ends_at=ends_at,
        effect="plant_stopped",
        stations_out=[],
        available_dc_mw=None,
    )


@pytest.mark.parametrize("planned", [False, True])
def test_false_zeros_leave_every_error_figure_until_the_answer_is_taken_back(
    series_reads: SeriesReads, planned: bool
) -> None:
    read = series_reads
    read.meter(-1, 70, by_hour=dict.fromkeys(ZEROS, 0))
    _issued(read, -1, time(9, 50))
    if planned:
        _plan(read)
    [counted] = read.compare(-1, -1)
    assert counted["forecast_error_total_mwh"] == 3 * 70

    card = _said_running(read, _at(read, -1, 10), _at(read, -1, 13))
    [day] = read.compare(-1, -1)
    false = _hours(day, ZEROS)
    assert [hour["actual_energy_mwh"] for hour in false] == [None] * 3
    assert {hour["forecast_error_mwh"] for hour in false} == {None}
    assert {hour["plan_error_mwh"] for hour in false} == {None}
    assert not any(hour["scored"] or hour["outage"] or hour["curtailed"] for hour in false)
    assert day["compared_intervals"] == len(day["hours"]) - 3
    assert day["forecast_error_total_mwh"] == 0
    assert day["plan_error_average_mwh"] == (5 if planned else None)

    take_back_refusal(
        WorkspaceMember(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        candidate_id=card.pk,
        expected_revision=card.revision,
    )
    assert read.compare(-1, -1) == [counted]


def test_the_excel_file_shows_no_production_and_no_error_in_false_zeros(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    read.meter(-1, 70, by_hour=dict.fromkeys(ZEROS, 0))
    _issued(read, -1, time(9, 50))
    _said_running(read, _at(read, -1, 10), _at(read, -1, 13))

    day = local_day(-1).isoformat()
    response = read.client.get(
        read.path("performance/export"),
        {"start_date": day, "end_date": day},
        headers={"Accept-Language": "en"},
    )
    book = load_workbook(BytesIO(response.content))
    try:
        header, *rows = book["Hours"].iter_rows(values_only=True)
    finally:
        book.close()
    actual = next(at for at, name in enumerate(header) if str(name).startswith("Actual"))
    empty = {row[0].hour for row in rows if isinstance(row[0], datetime) and row[actual] is None}
    assert empty == set(ZEROS)


def test_a_days_forecast_is_not_chosen_by_its_false_zeros(series_reads: SeriesReads) -> None:
    read = series_reads
    read.meter(-1, 70, by_hour=dict.fromkeys(ZEROS, 0))
    right = _issued(read, -1, time(9, 50))
    wrong = _issued(read, -1, time(12, 50), power_mw=69, noon=40)

    def chosen() -> int:
        day = local_day(-1)
        issue = chosen_days(read.plant, day, day, now=NOW)[day].issue
        assert issue is not None
        return issue.pk

    assert chosen() == wrong
    _said_running(read, _at(read, -1, 10), _at(read, -1, 13))
    assert chosen() == right


def test_a_run_that_goes_on_reaches_later_days_until_the_plant_produces(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    read.meter(-3, 70, by_hour=dict.fromkeys(range(12, 24), 0))
    read.meter(-2, 0)
    read.meter(-1, 70, by_hour=dict.fromkeys(range(10), 0))
    for offset in (-3, -2, -1):
        _issued(read, offset, time(9, 50))
    _said_running(read, _at(read, -3, 12), _at(read, -3, 17), back=False)

    first, dark, last = read.compare(-3, -1)
    assert first["forecast_error_total_mwh"] == last["forecast_error_total_mwh"] == 0
    assert dark["reason"] == "incomplete_or_invalid_day"
    assert dark["compared_intervals"] == 0
    assert {hour["scored"] for hour in _hours(last, range(8, 10))} == {False}
    assert {hour["scored"] for hour in _hours(last, range(10, 16))} == {True}
    assert read.compare(-2, -2) == [dark]


def test_a_recorded_outage_outweighs_the_answer(series_reads: SeriesReads) -> None:
    read = series_reads
    read.meter(-1, 70, by_hour=dict.fromkeys(ZEROS, 0))
    _issued(read, -1, time(9, 50))
    _said_running(read, _at(read, -1, 10), _at(read, -1, 13))
    _outage(read, _at(read, -1, 10), _at(read, -1, 12))

    [day] = read.compare(-1, -1)
    assert [
        (hour["outage"], hour["actual_energy_mwh"], hour["scored"]) for hour in _hours(day, ZEROS)
    ] == [(True, 0, False), (True, 0, False), (False, None, False)]


def test_quarters_are_left_out_by_whole_hours_but_not_a_curtailed_one(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    day, start = local_day(-1), _at(read, -1, 0)

    def quarter(index: int) -> NativeSlot:
        zero, curtailed = 42 <= index < 48, index == 45
        begin = start + index * QUARTER
        return NativeSlot(
            begin,
            begin + QUARTER,
            {"energy_mwh": 0 if zero else 10, "quality": "curtailed" if curtailed else "valid"},
        )

    production = NativeProductionDay(day, (), None, True, tuple(map(quarter, range(96))))
    run = FalseZeros((start + 42 * QUARTER, start + 48 * QUARTER), start + 48 * QUARTER, False)

    kept = without_false_zeros(read.plant, {day: production}, [run], {})[day]
    qualities = [slot.effective["quality"] for slot in kept.slots if slot.effective]
    assert {index for index, quality in enumerate(qualities) if quality == "invalid"} == {
        *range(40, 45),
        46,
        47,
    }
    assert qualities[45] == "curtailed"


def test_comparison_with_false_zeros_keeps_its_query_limit(series_reads: SeriesReads) -> None:
    read = series_reads
    read.meter(-1, 70, by_hour=dict.fromkeys(ZEROS, 0))
    _issued(read, -1, time(9, 50))
    _said_running(read, _at(read, -1, 10), _at(read, -1, 13))
    plant = (
        with_latest_regime(with_latest_capacity(Plant.objects.all()))
        .select_related("region", "current_configuration")
        .get(pk=read.plant.pk)
    )
    with CaptureQueriesContext(connection) as queries:
        found = production_comparison(plant, start_date=local_day(-1), end_date=local_day(-1))
    assert found.forecast_error_total_mwh == 0
    assert len(queries) <= 8


@pytest.mark.parametrize("offset", [-1, 0])
def test_an_answer_costs_the_forecast_screen_no_capacity_query(
    series_reads: SeriesReads, offset: int
) -> None:
    read = series_reads
    read.meter(-1, 70, by_hour=dict.fromkeys(ZEROS, 0))
    _issued(read, offset, time(9, 50))
    _said_running(read, _at(read, -1, 10), _at(read, -1, 13))

    with CaptureQueriesContext(connection) as queries:
        outlook = plant_outlook(
            WorkspaceMember(read.system.member),
            read.system.tenant.pk,
            read.system.region.pk,
            read.plant.pk,
            target_date=local_day(offset),
        )
    assert outlook["result"] is not None
    assert not [
        query["sql"] for query in queries if query["sql"].startswith('SELECT "plants_plantcapacity')
    ]


def _metered(
    read: SeriesReads, kinds: Collection[str] = ("realtime_generation", "settlement_injection")
) -> None:
    """The meters send zeros at 10-13 and a limited 20 MWh at 13, which only an entry marks."""
    source = meter_source(read.plant, read.system.member)
    read.plant.refresh_from_db()
    configuration = read.plant.current_configuration
    assert configuration is not None
    values: list[str | None] = ["70"] * 24
    values[10:14] = ["0", "0", "0", "20"]
    for kind in kinds:
        acquisition((configuration, source), kind, day=local_day(-1), values=values)
    ProductionObservation.objects.create(
        plant=read.plant,
        configuration=configuration,
        measurement_basis=configuration.measurement_basis,
        code_run=configuration.code_run,
        starts_at=_at(read, -1, 13),
        ends_at=_at(read, -1, 14),
        energy_mwh=20,
        quality="curtailed",
        recorded_by=read.system.member,
        source="entered",
    )


def _report(read: SeriesReads, command: str, day: date, *options: str) -> str:
    out = StringIO()
    call_command(
        command,
        "--username",
        read.system.admin.username,
        "--plant-id",
        str(read.plant.pk),
        "--from",
        day.isoformat(),
        "--to",
        day.isoformat(),
        *options,
        stdout=out,
    )
    return out.getvalue()


def test_day_ahead_accuracy_names_the_hours_it_leaves_out(series_reads: SeriesReads) -> None:
    read, day = series_reads, local_day(-1)
    _metered(read)
    _issued(read, -1, time(9, 50))
    _said_running(read, _at(read, -1, 10), _at(read, -1, 13))
    _outage(read, _at(read, -1, 10), _at(read, -1, 11))

    report = json.loads(_report(read, "day_ahead_accuracy", day, "--json"))
    [scores] = report["days"]
    every = scores["variants"]["settlement_all_hours"]
    for meter in ("settlement", "provisional"):
        left = scores["variants"][f"{meter}_without_outages"]
        assert left["hours"] == every["hours"] - 4
        assert left["forecast_error_mwh"] == 0
    assert every["forecast_error_mwh"] == 3 * 70 + 50
    assert report["hours_left_out"] == {
        f"{meter}_without_outages": {"outage": 1, "curtailed": 1, "false_zero": 2}
        for meter in ("settlement", "provisional")
    }
    text = _report(read, "day_ahead_accuracy", day)
    assert text.count("Hours left out: 1 outage, 1 curtailed, 2 false zero") == 2


def test_an_hour_that_no_figure_could_count_is_not_named_as_left_out(
    series_reads: SeriesReads,
) -> None:
    read, day = series_reads, local_day(-1)
    _metered(read, ["realtime_generation"])
    _said_running(read, _at(read, -1, 10), _at(read, -1, 13))
    assert "left out" not in _report(read, "day_ahead_accuracy", day)

    _issued(read, -1, time(9, 50))
    report = json.loads(_report(read, "day_ahead_accuracy", day, "--json"))
    assert report["hours_left_out"] == {
        "provisional_without_outages": {"curtailed": 1, "false_zero": 3}
    }


def test_intraday_accuracy_names_the_hours_it_leaves_out(series_reads: SeriesReads) -> None:
    read, day = series_reads, local_day(-1)
    _metered(read)
    morning = datetime.combine(day - timedelta(days=1), time(5, 40), UTC)
    read.issue(-1, issued_at=morning, power_mw=70)
    update = morning + 5 * HOUR
    shadow = read.issue(-1, issued_at=update, power_mw=71)
    shadow.delete()
    shadow.origin = MethodIssueOrigin.SHADOW
    shadow.save(force_insert=True)
    _said_running(read, _at(read, -1, 10), _at(read, -1, 13))

    report = json.loads(_report(read, "intraday_accuracy", day, "--json"))
    left = report["variants"]["settlement_without_outages"]
    assert left["pairs"] == report["variants"]["settlement_all_hours"]["pairs"] - 4
    [bucket] = left["by_month_update"]
    assert (bucket["morning_mae_mw"], bucket["shadow_mae_mw"]) == (0, 1)
    assert report["hours_left_out"]["settlement_without_outages"] == {
        "curtailed": 1,
        "false_zero": 3,
    }
    text = _report(read, "intraday_accuracy", day)
    assert text.count("Hours left out: 1 curtailed, 3 false zero") == 2

    half_past_noon = (_at(read, -1, 12) + HOUR / 2 - update) // timedelta(minutes=1)
    lead = ("--lead-minutes", str(half_past_noon))
    late = json.loads(_report(read, "intraday_accuracy", day, "--json", *lead))
    assert late["hours_left_out"]["settlement_without_outages"] == {"curtailed": 1}


@pytest.mark.parametrize("command", ["day_ahead_accuracy", "intraday_accuracy"])
def test_a_report_that_leaves_no_hour_out_says_nothing_of_it(
    series_reads: SeriesReads, command: str
) -> None:
    _issued(series_reads, -1, time(9, 50))
    assert "left out" not in _report(series_reads, command, local_day(-1))
    assert "hours_left_out" not in _report(series_reads, command, local_day(-1), "--json")
# Run once beside this change.
