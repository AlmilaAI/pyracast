import json
import logging
from collections.abc import Callable
from datetime import date, datetime, time, timedelta
from io import StringIO
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.test.utils import CaptureQueriesContext

from pyracast.accounts.authorization import Member as WorkspaceMember
from pyracast.incidents.operations import save_incident
from pyracast.irradiance import local_day_bounds
from pyracast.metering.models import EpiasConnection, EpiasSnapshot, OfficialScheduleSnapshot
from pyracast.plants.compared_hours import rounded_sum
from pyracast.plants.models import (
    MeasurementBasis,
    MethodIssue,
    MethodIssueStatus,
    Plant,
    PlantConfiguration,
)
from pyracast.regions.models import Region
from pyracast.solar import daylight_window
from tests.support.domain import NOW
from tests.support.provisional_measurements import acquisition
from tests.support.series_reads import (
    TODAY,
    SeriesReads,
    company_plan,
    local_day,
    official_day,
    official_mapping,
)
from tests.support.series_reads import series_reads_fixture as series_reads_fixture

pytestmark = pytest.mark.django_db(transaction=True)

MARKET = ZoneInfo("Europe/Istanbul")
HOUR = timedelta(hours=1)
VARIANTS = (
    "settlement_all_hours",
    "settlement_without_outages",
    "provisional_all_hours",
    "provisional_without_outages",
)
FAULTS = "pyracast.forecasts.faults"


def local(offset: int, clock: time) -> datetime:
    return datetime.combine(local_day(offset), clock, MARKET)


def decision_time(offset: int) -> datetime:
    return local(offset - 1, time(12))


def fresh(read: SeriesReads) -> Plant:
    return Plant.objects.select_related("region").get(pk=read.plant.pk)


def configuration_of(read: SeriesReads) -> PlantConfiguration:
    return PlantConfiguration.objects.get(pk=read.plant.current_configuration_id)


def meter_connection(read: SeriesReads) -> tuple[PlantConfiguration, EpiasConnection]:
    linked = EpiasConnection.objects.create(
        plant=read.plant,
        provider_plant_id=2,
        settlement_plant_id=77,
        eic="EIC",
        name="Plant",
        connected_by=read.system.member,
    )
    return configuration_of(read), linked


def meters(
    source: tuple[PlantConfiguration, EpiasConnection],
    offset: int,
    *,
    provisional: str = "20",
    settlement: str = "19",
) -> None:
    acquisition(source, day=local_day(offset), values=[provisional] * 24)
    acquisition(source, "settlement_injection", day=local_day(offset), values=[settlement] * 24)


def daylight_hours(read: SeriesReads, offset: int) -> list[int]:
    configuration = configuration_of(read)
    day = local_day(offset)
    start, _ = local_day_bounds(day, MARKET.key)
    windows = daylight_window(
        day, MARKET.key, configuration.latitude, configuration.longitude
    ).windows
    return [
        hour
        for hour in range(24)
        if any(
            begin < start + (hour + 1) * HOUR and end > start + hour * HOUR
            for begin, end in windows
        )
    ]


def counted(read: SeriesReads, offset: int, **options: Any) -> MethodIssue:
    moment = decision_time(offset) - HOUR
    return read.issue(offset, issued_at=moment, slot_at=moment, **options)


def three_day_span(read: SeriesReads) -> tuple[date, date, date]:
    source = meter_connection(read)
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)
    for offset in (-3, -2, -1):
        meters(source, offset)
        official_day(read, mapping, offset, energy=dict.fromkeys(range(24), 10))
    counted(read, -3)
    read.retrospective(-2, time(8, 50))
    late = decision_time(-2) + timedelta(minutes=1)
    read.issue(-2, issued_at=late, slot_at=late)
    counted(read, -1)
    return local_day(-3), local_day(-2), local_day(-1)


def test_the_counted_issue_is_the_newest_live_paid_issue_made_by_the_decision_time(
    series_reads: SeriesReads,
    django_assert_num_queries: Callable[..., Any],
) -> None:
    from pyracast.plants.comparison_figure import issued_hourly_forecast
    from pyracast.plants.issued_forecasts import day_ahead_issues

    read = series_reads
    target = local_day(-1)
    a = read.issue(-1, issued_at=local(-3, time(8, 40)), slot_at=local(-3, time(8, 40)))
    b = read.issue(-1, issued_at=local(-2, time(8, 55)), slot_at=local(-2, time(8, 55)))
    c = read.issue(-1, issued_at=local(-2, time(12)), slot_at=local(-2, time(12)))
    after = local(-2, time(12)) + timedelta(seconds=1)
    read.issue(-1, issued_at=after, slot_at=after)
    read.issue(-1, issued_at=local(-2, time(11)), slot_at=local(-2, time(11)), mode="free")
    read.issue(
        -1,
        issued_at=local(-2, time(11, 30)),
        slot_at=local(-2, time(11, 30)),
        status=MethodIssueStatus.MISSING_HOURS,
    )
    read.retrospective(-1, time(8, 50))
    cutoffs = {target - timedelta(days=back): decision_time(-1 - back) for back in range(30)}

    with django_assert_num_queries(1):
        chosen = day_ahead_issues(read.plant.pk, cutoffs)
    assert {day: issue.pk for day, issue in chosen.items()} == {target: c.pk}
    with django_assert_num_queries(0):
        assert all(
            issued_hourly_forecast(issue, context="day_ahead_accuracy") for issue in chosen.values()
        )

    c.delete()
    assert {day: issue.pk for day, issue in day_ahead_issues(read.plant.pk, cutoffs).items()} == {
        target: b.pk
    }
    b.delete()
    assert {day: issue.pk for day, issue in day_ahead_issues(read.plant.pk, cutoffs).items()} == {
        target: a.pk
    }
    a.delete()
    assert day_ahead_issues(read.plant.pk, cutoffs) == {}
    with django_assert_num_queries(0):
        assert day_ahead_issues(read.plant.pk, {}) == {}


def test_a_day_without_a_counted_issue_is_listed_as_missed_not_skipped(
    series_reads: SeriesReads,
) -> None:
    from pyracast.method_forecasts.as_issued_reads import as_issued_report

    first, missed, last = three_day_span(series_reads)

    report = as_issued_report(fresh(series_reads), first, last, NOW)

    assert [day.day for day in report.days] == [first, missed, last]
    gap = report.days[1]
    assert gap.issue is None
    for key in VARIANTS:
        variant = gap.variants[key]
        assert "forecast" in variant.missing
        assert variant.meter_mwh is not None
        assert variant.plan_mwh is not None
        assert report.summary[key].scored.days == 2
    assert report.days[0].issue is not None
    assert report.days[2].issue is not None
    assert report.missed_days == (missed,)
    assert report.missed_count == 1
    assert report.days_in_span == 3


@pytest.mark.parametrize(
    ("basis", "matches"),
    [(MeasurementBasis.NET_EXPORT, True), (MeasurementBasis.AC_GENERATION, False)],
)
def test_the_plan_stands_beside_the_forecast_over_the_same_hours_only_when_it_matches(
    series_reads: SeriesReads, basis: MeasurementBasis, matches: bool
) -> None:
    from pyracast.method_forecasts.as_issued_reads import as_issued_report

    read = series_reads
    source = meter_connection(read)
    mapping = official_mapping(read, basis)
    energy = {hour: hour + 1 for hour in range(24)}
    official_day(read, mapping, -1, energy=energy)
    company_plan(read, -2, dict.fromkeys(range(24), 5))
    for offset in (-2, -1):
        meters(source, offset)
        counted(read, offset)
    start, _ = local_day_bounds(local_day(-1), MARKET.key)
    save_incident(
        WorkspaceMember(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        kind="grid",
        title="Export restriction",
        notes="",
        starts_at=start + 12 * HOUR,
        ends_at=start + 14 * HOUR,
        available_dc_mw=None,
        available_inverter_mw=None,
        available_export_mw=10,
    )
    daylight = daylight_hours(read, -1)
    assert 0 < len(daylight) < 24
    assert {12, 13} <= set(daylight)

    report = as_issued_report(fresh(read), local_day(-2), local_day(-1), NOW)

    whole = report.days[1].variants["settlement_all_hours"]
    screened = report.days[1].variants["settlement_without_outages"]
    assert whole.hours == len(daylight)
    assert screened.hours == len(daylight) - 2
    if matches:
        assert whole.plan_mwh == sum(energy[hour] for hour in daylight)
        assert screened.plan_mwh == sum(energy[hour] for hour in daylight if hour not in {12, 13})
        assert whole.missing == ()
    else:
        assert whole.plan_mwh is None
        assert screened.plan_mwh is None
        assert whole.missing == ("plan",)
    without_kgup = report.days[0].variants["settlement_all_hours"]
    assert without_kgup.plan_mwh is None
    assert without_kgup.missing == ("plan",)


def payload_energy(payload: dict[str, Any], start: datetime, hours: list[int]) -> float | None:
    values = {
        datetime.fromisoformat(interval["start"]): interval["energy_mwh"]
        for interval in payload["intervals"]
    }
    return rounded_sum([values[start + hour * HOUR] for hour in hours])


def test_the_forecast_is_the_issues_own_figure_and_a_damaged_issue_is_a_missing_forecast(
    series_reads: SeriesReads, caplog: pytest.LogCaptureFixture
) -> None:
    from pyracast.method_forecasts.as_issued_reads import as_issued_report

    read = series_reads
    source = meter_connection(read)
    for offset in (-4, -3, -2, -1):
        meters(source, offset)
    frozen = counted(read, -4, frozen=True)
    counted(read, -3, damage=True)
    counted(read, -2, repeated_hour=12)
    counted(read, -1)

    with caplog.at_level(logging.WARNING, logger=FAULTS):
        report = as_issued_report(fresh(read), local_day(-4), local_day(-1), NOW)

    start, _ = local_day_bounds(local_day(-4), MARKET.key)
    daylight = daylight_hours(read, -4)
    assert frozen.payloads is not None
    assert frozen.outage_scenarios is not None
    issued = payload_energy(frozen.payloads["60"], start, daylight)
    scenario = payload_energy(frozen.outage_scenarios["60"]["result"], start, daylight)
    assert issued != scenario
    assert report.days[0].variants["settlement_all_hours"].forecast_mwh == issued
    for damaged in report.days[1:3]:
        assert damaged.issue is not None
        for key in VARIANTS:
            assert "forecast" in damaged.variants[key].missing
            assert damaged.variants[key].meter_mwh is not None
    assert report.missed_days == ()
    assert report.summary["settlement_all_hours"].scored.days == 2
    faults = [
        message
        for name, _, message in caplog.record_tuples
        if name == FAULTS and "step=day_ahead_accuracy" in message
    ]
    assert any(f"day={local_day(-3)}" in message for message in faults)
    assert any(f"day={local_day(-2)}" in message for message in faults)


def accuracy(*arguments: str) -> str:
    out = StringIO()
    call_command("day_ahead_accuracy", *arguments, stdout=out)
    return out.getvalue()


def span_arguments(read: SeriesReads, first: date, last: date) -> list[str]:
    return [
        "--username",
        read.system.admin.username,
        "--plant-id",
        str(read.plant.pk),
        "--from",
        first.isoformat(),
        "--to",
        last.isoformat(),
    ]


def test_the_command_prints_the_report_as_text_or_json_and_writes_nothing(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    first, missed, last = three_day_span(read)
    counts = (
        MethodIssue.objects.count(),
        EpiasSnapshot.objects.count(),
        OfficialScheduleSnapshot.objects.count(),
    )

    text = accuracy(*span_arguments(read, first, last))
    with CaptureQueriesContext(connection) as captured:
        document = json.loads(accuracy(*span_arguments(read, first, last), "--json"))

    assert "Decision time: 12:00 Europe/Istanbul on the day before" in text
    assert f"Missed days (1): {missed.isoformat()}" in text
    for title in (
        "Settlement meter, all daylight hours",
        "Settlement meter, daylight hours without outages",
        "Provisional meter, all daylight hours",
        "Provisional meter, daylight hours without outages",
    ):
        assert text.count(title) == 1
    assert {
        "plant_id",
        "first_day",
        "last_day",
        "decision_rule",
        "plan_source",
        "read_at",
        "days",
        "summary",
        "missed_days",
        "missed_count",
        "days_in_span",
    } <= document.keys()
    assert document["decision_rule"] == "12:00 Europe/Istanbul on the day before"
    assert document["plan_source"] == "epias_first_kgup"
    assert document["read_at"] == NOW.isoformat()
    assert document["missed_days"] == [missed.isoformat()]
    assert [day["day"] for day in document["days"]] == [
        first.isoformat(),
        missed.isoformat(),
        last.isoformat(),
    ]
    assert all(day["variants"].keys() == set(VARIANTS) for day in document["days"])
    assert document["summary"].keys() == set(VARIANTS)
    statements = [query["sql"] for query in captured.captured_queries]
    snapshot = "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"
    assert sum(snapshot in statement for statement in statements) == 1
    assert not [
        statement
        for statement in statements
        if statement.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))
    ]
    assert counts == (
        MethodIssue.objects.count(),
        EpiasSnapshot.objects.count(),
        OfficialScheduleSnapshot.objects.count(),
    )


def refusal(*arguments: str) -> CommandError:
    with pytest.raises(CommandError) as refused:
        accuracy(*arguments)
    assert refused.value.returncode == 2
    return refused.value


def test_the_command_refuses_what_it_cannot_score(series_reads: SeriesReads) -> None:
    read = series_reads
    yesterday = local_day(-1)
    member = span_arguments(read, yesterday, yesterday)
    member[1] = read.system.member.username

    assert str(refusal(*member)) == "An active platform administrator is required."
    assert str(refusal(*span_arguments(read, yesterday, local_day(-2)))) == (
        "--from must not be after --to."
    )
    assert str(refusal(*span_arguments(read, local_day(-93), yesterday))) == (
        "The span must be between 1 and 92 days."
    )
    assert str(refusal(*span_arguments(read, yesterday, TODAY))) == "Choose days before today."
    zone_refusal = "The day-ahead decision time is defined only for plants in Europe/Istanbul."
    PlantConfiguration.objects.filter(pk=read.plant.current_configuration_id).update(
        timezone="Europe/Berlin"
    )
    assert str(refusal(*span_arguments(read, yesterday, yesterday))) == zone_refusal
    PlantConfiguration.objects.filter(pk=read.plant.current_configuration_id).update(
        timezone=MARKET.key
    )
    Region.objects.filter(pk=read.system.region.pk).update(timezone="Europe/Berlin")
    assert str(refusal(*span_arguments(read, yesterday, yesterday))) == zone_refusal
    Region.objects.filter(pk=read.system.region.pk).update(timezone=MARKET.key, deleted_at=NOW)
    assert str(refusal(*span_arguments(read, yesterday, yesterday))) == (
        f"Active plant {read.plant.pk} not found."
    )
