import json
import logging
from collections.abc import Callable
from datetime import UTC, date, datetime, time, timedelta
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
from pyracast.local_time import local_day_bounds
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
from tests.support.meter_periods import meter_source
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
from tests.support.updated_forecast_mail import on_record_days

pytestmark = pytest.mark.django_db(transaction=True)

MARKET = ZoneInfo("Europe/Istanbul")
HOUR = timedelta(hours=1)
FAULTS = "pyracast.stored_data"


def local(offset: int, clock: time) -> datetime:
    return datetime.combine(local_day(offset), clock, MARKET)


def decision_time(offset: int) -> datetime:
    return local(offset - 1, time(12))


def fresh(read: SeriesReads) -> Plant:
    return Plant.objects.select_related("region").get(pk=read.plant.pk)


def configuration_of(read: SeriesReads) -> PlantConfiguration:
    configuration_id = read.plant.current_configuration_id
    assert configuration_id is not None
    return PlantConfiguration.objects.get(pk=configuration_id)


def meter_connection(read: SeriesReads) -> tuple[PlantConfiguration, EpiasConnection]:
    linked = meter_source(read.plant, read.system.member)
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
    moment = local(offset - 1, time(8, 50))
    return read.issue(offset, issued_at=moment, slot_at=moment, **options)


def three_day_span(read: SeriesReads) -> tuple[date, date, date]:
    source = meter_connection(read)
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)
    for offset in (-3, -2, -1):
        meters(source, offset)
        official_day(read, mapping, offset, energy=dict.fromkeys(range(24), 10))
    counted(read, -3)
    read.retrospective(-2, time(8, 50))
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
        title="Grid stopped",
        notes="",
        starts_at=start + 12 * HOUR,
        ends_at=start + 14 * HOUR,
        effect="plant_stopped",
        stations_out=[],
        available_dc_mw=None,
    )
    daylight = daylight_hours(read, -1)
    assert 0 < len(daylight) < 24
    assert {12, 13} <= set(daylight)

    report = as_issued_report(fresh(read), local_day(-2), local_day(-1), NOW)

    morning = report.decisions["09:00"]
    assert morning.forecast.days == 2
    assert morning.forecast.hours == len(daylight_hours(read, -2)) + len(daylight) - 2
    assert morning.kgup.days == int(matches)
    assert morning.kgup.hours == (len(daylight) - 2 if matches else 0)
    if matches:
        expected = [energy[hour] - 19 for hour in daylight if hour not in {12, 13}]
        assert morning.kgup.reference is not None
        assert morning.kgup.reference.mae_mwh == round(
            sum(abs(error) for error in expected) / len(expected), 4
        )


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
    morning = report.decisions["09:00"]
    frozen_result = as_issued_report(fresh(read), local_day(-4), local_day(-4), NOW)
    figures = frozen_result.decisions["09:00"].forecast.forecast
    assert figures is not None
    assert issued is not None
    assert figures.bias_mwh == round(issued / len(daylight) - 19, 4)
    assert morning.missing_days == {
        local_day(-3).isoformat(): "unusable_forecast",
        local_day(-2).isoformat(): "unusable_forecast",
    }
    assert morning.forecast.days == 2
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

    assert "prior day in Europe/Istanbul" in text
    assert text.count(f"{missed.isoformat()} (recalculated)") == 3
    assert document["plan_source"] == "epias_first_kgup"
    assert document["read_at"] == NOW.isoformat()
    assert document["first_day"] == first.isoformat()
    assert document["last_day"] == last.isoformat()
    assert list(document["decisions"]) == ["09:00", "12:30", "15:30"]
    for result in document["decisions"].values():
        assert result["missing_days"] == {missed.isoformat(): "recalculated"}
        assert result["forecast"]["days"] == 2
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


def test_the_text_report_groups_only_consecutive_days_with_the_same_reason(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    read.retrospective(-6, time(8, 50))
    meters(meter_connection(read), -4)
    counted(read, -4)
    text = accuracy(*span_arguments(read, local_day(-8), local_day(-3)))

    assert text.count(" · 5 missing") == 3
    assert (
        text.count(
            f"  Missing · {local_day(-8)} to {local_day(-7)} (no live forecast), "
            f"{local_day(-6)} (recalculated), {local_day(-5)} (no live forecast), "
            f"{local_day(-3)} (no live forecast)\n"
        )
        == 3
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
    current = PlantConfiguration.objects.filter(pk=configuration_of(read).pk)
    current.update(timezone="Europe/Berlin")
    assert str(refusal(*span_arguments(read, yesterday, yesterday))) == zone_refusal
    current.update(timezone=MARKET.key)
    Region.objects.filter(pk=read.system.region.pk).update(timezone="Europe/Berlin")
    assert str(refusal(*span_arguments(read, yesterday, yesterday))) == zone_refusal
    Region.objects.filter(pk=read.system.region.pk).update(timezone=MARKET.key, deleted_at=NOW)
    assert str(refusal(*span_arguments(read, yesterday, yesterday))) == (
        f"Active plant {read.plant.pk} not found."
    )


def example(read: SeriesReads) -> list[str]:
    source = meter_connection(read)
    day = local_day(-1)
    for kind, value in (("settlement_injection", "10"), ("realtime_generation", "20")):
        acquisition(
            source,
            kind,
            day=day,
            values=[value if hour in (12, 13) else None for hour in range(24)],
        )
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)
    official_day(read, mapping, -1, energy={12: 11, 13: 11})
    return span_arguments(read, day, day)


def example_issue(read: SeriesReads, at: time, noon: float, next_hour: float) -> MethodIssue:
    return read.issue(-1, issued_at=local(-2, at), by_hour={12: noon, 13: next_hour}, power_mw=10)


def test_opposite_hourly_errors_do_not_cancel_in_accuracy(series_reads: SeriesReads) -> None:
    read = series_reads
    arguments = example(read)
    example_issue(read, time(8, 50), 8, 12)

    morning = json.loads(accuracy(*arguments, "--json"))["decisions"]["09:00"]
    assert morning["forecast"] == {
        "hours": 2,
        "days": 1,
        "forecast": {
            "mae_mwh": 2.0,
            "mae_percent": 20.0,
            "bias_mwh": 0.0,
            "outside_percent": 100.0,
        },
        "reference": None,
    }
    assert morning["kgup"]["hours"] == 2
    assert morning["kgup"]["forecast"] == morning["forecast"]["forecast"]
    assert morning["kgup"]["reference"] == {
        "mae_mwh": 1.0,
        "mae_percent": 10.0,
        "bias_mwh": 1.0,
        "outside_percent": 100.0,
    }
    assert morning["missing_days"] == {}
    assert "09:00 · 2 h / 1 d · 0 missing" in accuracy(*arguments)


@pytest.mark.parametrize(
    ("decision", "mae", "newer_days"),
    [("09:00", 2.0, 0), ("12:30", 1.0, 1), ("15:30", 0.5, 1)],
    ids=["morning", "bid", "plan"],
)
def test_accuracy_uses_the_forecast_available_at_each_decision(
    series_reads: SeriesReads, decision: str, mae: float, newer_days: int
) -> None:
    read = series_reads
    arguments = example(read)
    example_issue(read, time(9), 8, 12)
    example_issue(read, time(9, 1), 10, 10)
    example_issue(read, time(12, 26), 9, 11)
    example_issue(read, time(12, 30), 10, 10)
    example_issue(read, time(15, 10), 9.5, 10.5)
    read.issue(-1, slot_at=local(-2, time(15, 20)), issued_at=local(-2, time(15, 31)), power_mw=10)

    result = json.loads(accuracy(*arguments, "--json"))["decisions"][decision]
    assert result["forecast"]["forecast"]["mae_mwh"] == mae
    if newer_days:
        assert result["newer_days"] == newer_days
        assert result["refresh"]["hours"] == 2
        assert result["refresh"]["forecast"]["mae_mwh"] == mae
        assert result["refresh"]["reference"]["mae_mwh"] == 2.0
        assert f"1 newer d · 2 paired h / 1 d · MAE 2 → {mae:g} MWh" in accuracy(*arguments)


def test_a_morning_on_a_short_record_is_missing_because_no_mail_carried_it(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    arguments = example(read)
    on_record_days(example_issue(read, time(8, 50), 8, 12), 5)

    decisions = json.loads(accuracy(*arguments, "--json"))["decisions"]
    assert decisions["09:00"]["missing_days"] == {local_day(-1).isoformat(): "provisional_forecast"}
    assert decisions["12:30"]["missing_days"] == {}


def test_a_plant_without_a_published_plan_is_scored_alone(series_reads: SeriesReads) -> None:
    read = series_reads
    source = meter_connection(read)
    meters(source, -1)
    counted(read, -1)
    day = local_day(-1)

    text = accuracy(*span_arguments(read, day, day))
    assert "09:00 · " in text
    assert text.count("First KGÜP · no paired hours") == 3


def test_recalculated_days_are_missing_at_every_decision(series_reads: SeriesReads) -> None:
    read = series_reads
    arguments = example(read)
    read.retrospective(-1, time(8, 50), power_mw=10)

    report = json.loads(accuracy(*arguments, "--json"))
    for result in report["decisions"].values():
        assert result["forecast"]["hours"] == 0
        assert result["missing_days"] == {local_day(-1).isoformat(): "recalculated"}


def test_when_no_refresh_is_visible_the_morning_still_counts(series_reads: SeriesReads) -> None:
    read = series_reads
    arguments = example(read)
    example_issue(read, time(8, 50), 8, 12)
    example_issue(read, time(15, 31), 10, 10)

    decisions = json.loads(accuracy(*arguments, "--json"))["decisions"]
    for clock in ("12:30", "15:30"):
        assert decisions[clock]["forecast"] == decisions["09:00"]["forecast"]
        assert decisions[clock]["missing_days"] == {}
        assert decisions[clock]["newer_days"] == 0
        assert decisions[clock]["refresh"]["hours"] == 0


def test_an_issue_written_after_the_bid_is_first_counted_at_the_plan(
    series_reads: SeriesReads,
) -> None:
    from pyracast.method_forecasts.models import MethodCheck
    from tests.support.method_issues import pending_slot

    read = series_reads
    arguments = example(read)
    example_issue(read, time(8, 50), 8, 12)
    issue = example_issue(read, time(12, 28), 10, 10)
    job = pending_slot(read.plant, issue.reference_at)
    MethodCheck.objects.create(
        job=job,
        check_at=issue.slot_at,
        started_at=issue.slot_at,
        finished_at=local(-2, time(12, 31)),
        meter_day_complete=True,
        runs=[],
        issued=[
            {
                "day": issue.target_date.isoformat(),
                "label": issue.slot_at.astimezone(UTC).isoformat(),
                "status": issue.status,
                "runs": {},
                "fallbacks": {},
            }
        ],
        late_days=[],
    )

    decisions = json.loads(accuracy(*arguments, "--json"))["decisions"]
    assert decisions["12:30"]["forecast"]["forecast"]["mae_mwh"] == 2
    assert decisions["15:30"]["forecast"]["forecast"]["mae_mwh"] == 0


def test_a_stored_version_counts_only_after_its_commit(series_reads: SeriesReads) -> None:
    from tests.support.updated_forecast_mail import lowered_version

    read = series_reads
    arguments = example(read)
    issue = example_issue(read, time(8, 50), 10, 10)
    lowered_version(issue, local(-2, time(12, 30)))
    lowered_version(issue, local(-2, time(15, 30)), number=2)

    decisions = json.loads(accuracy(*arguments, "--json"))["decisions"]
    assert decisions["09:00"]["forecast"]["forecast"]["mae_mwh"] == 0
    assert decisions["12:30"]["forecast"]["forecast"]["mae_mwh"] == 0
    assert decisions["15:30"]["forecast"]["forecast"]["mae_mwh"] == 1
    assert decisions["15:30"]["newer_days"] == 1


def test_ended_tolerance_fails_with_controlled_command_error(series_reads: SeriesReads) -> None:
    """Finding 9: ending kupst.tolerance.licensed turns LookupError into CommandError."""
    from pyracast.market_rules.models import MarketDecision
    from pyracast.market_rules.register import Entry, record, revision

    read = series_reads
    first, _, last = three_day_span(read)
    assert record(
        Entry(
            MarketDecision(
                first_day=last,
                title="End tolerance test",
                gazette_url="https://www.resmigazete.gov.tr/eskiler/2026/10/20261019-9.pdf",
                article="Test 9",
                is_final=True,
                read_on=last,
            ),
            {"kupst.tolerance.licensed": None},
        ),
        expected=revision(),
    )
    with pytest.raises(CommandError, match=last.isoformat()) as raised:
        call_command("day_ahead_accuracy", *span_arguments(read, first, last))
    assert raised.value.returncode == 2
