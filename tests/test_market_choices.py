from datetime import UTC, datetime, time, timedelta
from io import BytesIO
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from openpyxl import load_workbook

from pyracast.accounts.authorization import Member as WorkspaceMember
from pyracast.incidents.models import PlantIncident
from pyracast.incidents.operations import finish_incident, save_incident
from pyracast.plants import present_version
from pyracast.plants.api import OFFICIAL_PLAN_READ
from pyracast.plants.models import (
    LicenceKind,
    MeasurementBasis,
    MethodIssue,
    RegimeOrigin,
    SellerKind,
)
from pyracast.plants.performance import production_comparison
from pyracast.plants.regime import InitialRegime, declare_initial_regime
from pyracast.plants.standing_forecast import GATES, MarketChoice
from tests.support.domain import NOW
from tests.support.invariants import stored_again
from tests.support.plant_operations import make_plant
from tests.support.series_reads import SeriesReads, local_day, official_day, official_mapping
from tests.support.series_reads import series_reads_fixture as series_reads_fixture

pytestmark = pytest.mark.django_db(transaction=True)

ISTANBUL = ZoneInfo("Europe/Istanbul")
LIT = range(8, 17)
OUTPUT = dict.fromkeys(LIT, 8.0)
PLAN = dict.fromkeys(LIT, 9)


def at(offset: int, hour: int, minute: int = 0, *, microsecond: int = 0) -> datetime:
    return datetime.combine(local_day(offset), time(hour, minute), ISTANBUL) + timedelta(
        microseconds=microsecond
    )


def rounds(read: SeriesReads, offset: int, *made: tuple[datetime, float]) -> list[MethodIssue]:
    """Rounds whose every lit hour holds one figure, visible at the moment they are named by."""
    return [
        read.issue(
            offset,
            slot_at=moment.replace(second=0, microsecond=0),
            issued_at=moment,
            power_mw=0,
            by_hour=dict.fromkeys(LIT, energy),
        )
        for moment, energy in made
    ]


def market_day(read: SeriesReads, offset: int = -1) -> list[MethodIssue]:
    read.meter(offset, 0, by_hour=OUTPUT)
    return rounds(
        read,
        offset,
        (at(offset - 1, 11, 30), 10),
        (at(offset - 1, 22, 30), 12),
        (at(offset, 4, 10), 8),
        (at(offset, 9, 30), 9),
        (at(offset, 11, 40), 6),
    )


def compared(read: SeriesReads, first: int = -1, last: int = -1, **query: str) -> dict[str, Any]:
    return read.read(
        "performance",
        start_date=local_day(first).isoformat(),
        end_date=local_day(last).isoformat(),
        **query,
    )


def column(answer: dict[str, Any], field: str, day: int = 0) -> list[float | None]:
    return [
        hour[field]
        for hour in answer["days"][day]["hours"]
        if datetime.fromisoformat(hour["start"]).astimezone(ISTANBUL).hour in LIT
    ]


def licensed(read: SeriesReads, *, first: int = -30, schedule: bool = True) -> Any:
    declare_initial_regime(
        read.system.member,
        read.plant,
        read.system.region,
        InitialRegime(licence_kind=LicenceKind.LICENSED, seller=SellerKind.SELF),
        local_day(first),
        origin=RegimeOrigin.WORKSPACE,
    )
    return official_mapping(read, MeasurementBasis.NET_EXPORT) if schedule else None


def test_every_hour_of_the_intraday_view_has_the_last_forecast_before_its_own_gate(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    mapping = licensed(read)
    official_day(read, mapping, -1, energy=PLAN)
    market_day(read)

    shown = compared(read, gate="intraday")

    assert (shown["gate"], shown["gates"]) == ("intraday", ["plan", "intraday"])
    assert (shown["beside"], shown["forecast_name"]) == ("plan_forecast", "intraday")
    assert column(shown, "forecast_energy_mwh") == [8, 8, 8, 9, 9, 6, 6, 6, 6]
    assert column(shown, "planned_energy_mwh") == [10] * 9
    assert (shown["forecast_error_total_mwh"], shown["forecast_error_share"]) == (10, 0.139)
    assert (shown["plan_error_total_mwh"], shown["plan_error_share"]) == (18, 0.25)
    assert shown["lower_error"] == "forecast"
    [day] = shown["days"]
    assert (day["forecast_slot_at"], day["plan_matches_forecast"]) == (None, None)

    plan = compared(read)
    assert (plan["gate"], plan["gates"]) == ("plan", ["plan", "intraday"])
    assert (plan["beside"], plan["forecast_name"]) == ("plan", "plan")
    assert column(plan, "forecast_energy_mwh") == [10] * 9
    assert column(plan, "planned_energy_mwh") == [9] * 9
    assert (plan["forecast_error_total_mwh"], plan["plan_error_total_mwh"]) == (18, 9)
    assert compared(read, gate="plan") | {"evaluated_at": None} == plan | {"evaluated_at": None}


@pytest.mark.parametrize(
    ("microsecond", "error", "share"),
    [(-1, 10, 0.139), (0, 9, 0.125), (1, 9, 0.125)],
    ids=["before", "at", "after"],
)
def test_a_round_counts_only_for_hours_whose_gate_closed_after_customers_could_open_it(
    series_reads: SeriesReads, microsecond: int, error: float, share: float
) -> None:
    read = series_reads
    licensed(read, schedule=False)
    read.meter(-1, 0, by_hour=OUTPUT)
    rounds(
        read,
        -1,
        (at(-2, 11, 30), 10),
        (at(-2, 22, 30), 12),
        (at(-1, 4, 10), 8),
        (at(-1, 9, 30), 9),
        (at(-1, 12, 0, microsecond=microsecond), 6),
    )
    shown = compared(read, gate="intraday")
    assert (shown["forecast_error_total_mwh"], shown["forecast_error_share"]) == (error, share)


def test_an_older_forecast_stands_until_a_newer_one_comes(series_reads: SeriesReads) -> None:
    read = series_reads
    licensed(read, schedule=False)
    read.meter(-1, 0, by_hour=OUTPUT)
    rounds(
        read,
        -1,
        (at(-2, 11, 30), 10),
        (at(-2, 22, 30), 12),
        (at(-1, 9, 30), 9),
        (at(-1, 11, 40), 6),
    )
    shown = compared(read, gate="intraday")
    assert column(shown, "forecast_energy_mwh") == [12, 12, 12, 9, 9, 6, 6, 6, 6]
    assert (shown["forecast_error_total_mwh"], shown["forecast_error_share"]) == (22, 0.306)


@pytest.mark.parametrize(
    ("microsecond", "stands"), [(-1, True), (0, False), (1, False)], ids=["before", "at", "after"]
)
def test_the_day_ahead_view_ends_at_half_past_twelve(
    series_reads: SeriesReads, microsecond: int, stands: bool
) -> None:
    read = series_reads
    mapping = licensed(read)
    official_day(read, mapping, -1, energy=PLAN)
    read.meter(-1, 0, by_hour=OUTPUT)
    rounds(
        read,
        -1,
        (at(-2, 8, 40), 10),
        (at(-2, 12, 30, microsecond=microsecond), 12),
        (at(-2, 14, 0), 7),
    )

    shown = compared(read, gate="sale")

    assert shown["gates"] == ["sale", "plan", "intraday"]
    assert (shown["gate"], shown["beside"], shown["forecast_name"]) == ("sale", "plan", "sale")
    assert column(shown, "forecast_energy_mwh") == [12 if stands else 10] * 9
    assert column(shown, "planned_energy_mwh") == [9] * 9
    assert column(compared(read), "forecast_energy_mwh") == [7] * 9


def test_a_choice_is_offered_only_where_it_says_something_else(series_reads: SeriesReads) -> None:
    read = series_reads
    read.meter(-1, 0, by_hour=OUTPUT)
    [morning] = rounds(read, -1, (at(-2, 8, 40), 10))

    unlicensed = compared(read, gate="intraday")
    assert (unlicensed["gate"], unlicensed["gates"]) == (None, [])
    assert (unlicensed["forecast_name"], unlicensed["beside"]) == ("forecast", None)
    assert column(unlicensed, "forecast_energy_mwh") == [10] * 9

    licensed(read, schedule=False)
    assert compared(read)["gates"] == ["plan", "intraday"]
    # One forecast that stood at both gates has no view of its own for the first.
    assert compared(read, gate="sale")["gate"] == "plan"

    rounds(read, -1, (at(-2, 14, 0), 7))
    assert compared(read, gate="sale")["gates"] == ["sale", "plan", "intraday"]
    assert compared(read, gate="sale")["days"][0]["forecast_slot_at"] == (
        morning.slot_at.astimezone(UTC).isoformat().replace("+00:00", "Z")
    )


def test_the_latest_day_keeps_a_chosen_market_that_only_an_older_day_tells_apart(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    licensed(read, schedule=False)
    for offset in (-2, -1):
        read.meter(offset, 0, by_hour=OUTPUT)
        rounds(read, offset, (at(offset - 1, 8, 40), 10))
    rounds(read, -2, (at(-3, 14, 0), 7))

    latest = read.read("performance", gate="sale")

    assert [day["date"] for day in latest["days"]] == [local_day(-1).isoformat()]
    assert (latest["gate"], latest["gates"]) == ("sale", ["sale", "plan", "intraday"])
    assert column(latest, "forecast_energy_mwh") == [10] * 9
    assert compared(read, gate="sale")["gates"] == ["plan", "intraday"]


def calculated_day(read: SeriesReads) -> MethodIssue:
    read.meter(-1, 0, by_hour=OUTPUT)
    parent = read.retrospective(-1, time(8, 40), power_mw=10)
    assert not compared(read)["gates"]
    look = read.retrospective(-1, time(9), power_mw=8)
    parent.diagnostics["intraday"] = {
        "at": at(-1, 6, 35).isoformat(),
        "payloads": look.payloads,
        "steps": look.steps,
        "stages": look.stages,
        "inputs": look.inputs,
        "diagnostics": look.diagnostics,
        "outage_scenarios": look.outage_scenarios,
    }
    look.delete()
    stored_again(parent)
    return parent


@pytest.mark.parametrize("calculated", [False, True])
def test_outages_change_every_figure_of_a_day_and_never_its_rounds(
    series_reads: SeriesReads, calculated: bool
) -> None:
    read = series_reads
    mapping = licensed(read)
    official_day(read, mapping, -1, energy=PLAN)
    if calculated:
        calculated_day(read)
    else:
        market_day(read)
    scope = (
        WorkspaceMember(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
    )

    def stop(until: int, incident: PlantIncident | None = None) -> PlantIncident:
        return save_incident(
            *scope,
            incident_id=incident.pk if incident else None,
            expected_revision=incident.revision if incident else None,
            kind="grid",
            title="Outage",
            notes="",
            starts_at=at(-1, 10),
            ends_at=at(-1, until),
            effect="plant_stopped",
            stations_out=[],
            available_dc_mw=None,
        )

    def views() -> dict[str, dict[str, Any]]:
        return {
            gate: compared(read, gate=gate) | {"evaluated_at": None}
            for gate in ("plan", "intraday")
        }

    before = views()
    incident = stop(12)
    for until in (12, 15):
        if until == 15:
            incident = stop(until, incident)
        stopped = views()
        lit = [not 10 <= hour < until for hour in LIT]
        for gate, field, energies in (
            ("plan", "forecast_energy_mwh", [10] * 9),
            ("intraday", "planned_energy_mwh", [10] * 9),
            (
                "intraday",
                "forecast_energy_mwh",
                [8] * 9 if calculated else [8, 8, 8, 9, 9, 6, 6, 6, 6],
            ),
        ):
            assert column(stopped[gate], field) == [
                energy * runs for energy, runs in zip(energies, lit, strict=True)
            ]
        assert column(stopped["plan"], "planned_energy_mwh") == [9] * 9
        assert [
            (view["gates"], view["days"][0]["forecast_slot_at"]) for view in stopped.values()
        ] == [(view["gates"], view["days"][0]["forecast_slot_at"]) for view in before.values()]

    finish_incident(
        *scope, incident_id=incident.pk, expected_revision=incident.revision, cancel=True
    )
    assert views() == before


def test_a_round_that_cannot_be_read_leaves_its_hours_empty(series_reads: SeriesReads) -> None:
    read = series_reads
    licensed(read, schedule=False)
    read.meter(-1, 0, by_hour=OUTPUT)
    rounds(read, -1, (at(-2, 11, 30), 10), (at(-1, 4, 10), 8))
    read.issue(-1, issued_at=at(-1, 9, 30), power_mw=0, by_hour=OUTPUT, damage=True)
    rounds(read, -1, (at(-1, 11, 40), 6))

    shown = compared(read, gate="intraday")

    assert column(shown, "forecast_energy_mwh") == [8, 8, 8, None, None, 6, 6, 6, 6]
    assert shown["compared_intervals"] == sum(hour["scored"] for hour in shown["days"][0]["hours"])
    assert column(shown, "scored") == [True] * 3 + [False] * 2 + [True] * 4


def test_calculated_days_count_in_both_day_ahead_views_and_never_in_the_intraday_one(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    mapping = licensed(read)
    for offset in range(-5, 0):
        official_day(read, mapping, offset, energy=PLAN)
        if offset < -2:
            read.meter(offset, 0, by_hour=OUTPUT)
            read.retrospective(offset, time(8, 40))
        else:
            market_day(read, offset)
    rounds(read, -1, (at(-2, 14, 0), 7))

    plan, sale, intraday = (
        compared(read, -5, -1, gate=gate) for gate in ("plan", "sale", "intraday")
    )

    assert [answer["compared_days"] for answer in (plan, sale, intraday)] == [5, 5, 2]
    assert [answer["forecast_name"] for answer in (plan, sale, intraday)] == [
        "forecast",
        "forecast",
        "intraday",
    ]
    assert [day["forecast_name"] for day in plan["days"]] == ["model"] * 3 + ["plan"] * 2
    assert [day["reason"] for day in intraday["days"]] == ["forecast_not_available"] * 3 + [
        None
    ] * 2
    assert {day["forecast_name"] for day in intraday["days"]} == {"intraday"}
    models = compared(read, -5, -3)
    assert (models["gate"], models["gates"], models["forecast_name"]) == (None, [], "model")


def test_a_day_whose_first_forecast_came_after_the_gate_has_no_pair(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    mapping = licensed(read)
    for offset in (-2, -1):
        official_day(read, mapping, offset, energy=PLAN)
    market_day(read, -1)
    read.meter(-2, 0, by_hour=OUTPUT)
    rounds(read, -2, (at(-2, 4, 10), 7), (at(-2, 9, 30), 9))

    shown = compared(read, -2, -1, gate="intraday")

    assert column(shown, "forecast_energy_mwh") == [7, 7, 7, 9, 9, 9, 9, 9, 9]
    assert column(shown, "planned_energy_mwh") == [None] * 9
    assert [day["plan_state"] for day in shown["days"]] == ["missing", "paired"]
    assert (shown["compared_days"], shown["forecast_error_total_mwh"]) == (1, 10)


def test_a_licence_that_starts_in_the_period_gives_choices_from_its_first_day(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    licensed(read, first=-1, schedule=False)
    for offset in (-2, -1):
        market_day(read, offset)

    shown = compared(read, -2, -1, gate="intraday")
    assert [day["reason"] for day in shown["days"]] == ["forecast_not_available", None]
    assert (shown["compared_days"], shown["forecast_error_total_mwh"]) == (1, 10)
    both = compared(read, -2, -1)
    assert [day["forecast_name"] for day in both["days"]] == ["forecast", "plan"]
    assert (both["compared_days"], both["forecast_name"], both["gate"]) == (2, "forecast", "plan")


def test_the_first_hour_closes_on_the_evening_before(series_reads: SeriesReads) -> None:
    midnight = at(-1, 0)
    assert GATES["intraday"](local_day(-1))(midnight) == at(-2, 23)
    assert GATES["sale"](local_day(-1))(midnight) == at(-2, 12, 30)
    assert GATES["plan"](local_day(-1))(midnight) == at(-2, 15, 30)


@pytest.mark.parametrize("gate", ["plan", "sale", "intraday"])
def test_the_workbook_holds_the_view_on_the_screen(series_reads: SeriesReads, gate: str) -> None:
    read = series_reads
    mapping = licensed(read)
    official_day(read, mapping, -1, energy=PLAN)
    issues = market_day(read)
    rounds(read, -1, (at(-2, 14, 0), 7))
    shown = compared(read, gate=gate)
    day = local_day(-1).isoformat()
    export = read.client.get(
        read.path("performance/export"), {"start_date": day, "end_date": day, "gate": gate}
    )
    names = {"plan": "KGÜP forecast", "sale": "Day-ahead forecast", "intraday": "Intraday forecast"}
    until = {
        "plan": "until 15:30 the day before",
        "sale": "until 12:30 the day before",
        "intraday": "until 1 hour before each hour",
    }
    beside = "KGÜP forecast" if gate == "intraday" else "KGÜP"
    suffix = {"plan": "", "sale": "-gop", "intraday": "-gip"}[gate]
    assert f"-comparison{suffix}.xlsx" in export["Content-Disposition"]
    workbook = load_workbook(BytesIO(export.content))
    try:
        about = {
            str(label): value
            for label, value in workbook["About"].iter_rows(min_row=2, max_col=2, values_only=True)
        }
        day_title, day_row = workbook["Days"].iter_rows(values_only=True)
        title, *rows = workbook["Hours"].iter_rows(values_only=True)
    finally:
        workbook.close()
    assert about["Forecast"] == f"{names[gate]} ({until[gate]})"
    unit = shown["display_units"]["energy"]
    assert title[3:8] == (
        f"Output ({unit})",
        f"{names[gate]} ({unit})",
        f"Output \u2212 {names[gate]} ({unit})",
        f"{beside} ({unit})",
        f"Output \u2212 {beside} ({unit})",
    )
    assert [row[3:8] for row in rows] == [
        (
            hour["actual_energy_mwh"],
            hour["forecast_energy_mwh"],
            hour["forecast_error_mwh"],
            hour["planned_energy_mwh"],
            hour["plan_error_mwh"],
        )
        for hour in shown["days"][0]["hours"]
    ]
    gap = shown["evidence"]["gap_mwh"]
    side = names[gate] if shown["lower_error"] == "forecast" else beside
    verdict = f"{side} is closer by {gap:.2f} MWh." if gap else "Equal errors"
    assert (about["Result"], day_row[day_title.index("Result")]) == (verdict, verdict)
    assert {f"{name}, largest difference" for name in (names[gate], beside)} <= set(day_title)
    if gate == "intraday":
        times = {
            row[1].hour: row[title.index("Forecast time")]
            for row in rows
            if isinstance(row[1], (datetime, time))
        }
        local = [issue.slot_at.astimezone(ISTANBUL).replace(tzinfo=None) for issue in issues]
        assert (times[8], times[12], times[16]) == (local[2], local[3], local[4])


def test_the_cost_of_error_always_uses_the_forecast_of_the_plan(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    mapping = licensed(read)
    official_day(read, mapping, -1, energy=PLAN)
    market_day(read)
    month = f"{local_day(-1):%Y-%m}"
    before = read.read("error-cost", month=month)
    compared(read, gate="intraday")
    after = read.read("error-cost", month=month)
    assert after | {"evaluated_at": None} == before | {"evaluated_at": None}
    assert (
        read.client.get(read.path("error-cost"), {"month": month, "gate": "intraday"}).status_code
        == 400
    )


@pytest.mark.parametrize("gate", ["plan", "sale", "intraday"])
@pytest.mark.parametrize("route", ["performance", "performance/export"])
def test_no_choice_opens_the_plant_of_another_firm(
    series_reads: SeriesReads, monkeypatch: pytest.MonkeyPatch, gate: str, route: str
) -> None:
    read = series_reads
    licensed(read, schedule=False)
    market_day(read)
    other, foreign = make_plant(monkeypatch, label="second")
    stranger = Client()
    stranger.force_login(other.member)
    query = {
        "gate": gate,
        "start_date": local_day(-1).isoformat(),
        "end_date": local_day(-1).isoformat(),
    }

    refused = stranger.get(read.path(route), query)
    assert (refused.status_code, refused.json()["code"]) == (403, "membership_required")
    mixed = read.path(route).replace(f"/plants/{read.plant.pk}/", f"/plants/{foreign.pk}/")
    assert read.client.get(mixed, query).status_code == 404
    assert read.client.get(read.path(route), query).status_code == 200


@pytest.mark.parametrize("value", ["", "day", "PLAN", "plan,sale"])
def test_an_unknown_choice_is_refused(series_reads: SeriesReads, value: str) -> None:
    refusal = series_reads.client.get(series_reads.path("performance"), {"gate": value})
    assert refusal.status_code == 400
    assert set(refusal.json()["fields"]) == {"gate"}


@pytest.mark.parametrize("gate", ["plan", "sale", "intraday"])
def test_many_days_of_many_rounds_cost_no_more_queries_than_one(
    series_reads: SeriesReads, monkeypatch: pytest.MonkeyPatch, gate: MarketChoice
) -> None:
    monkeypatch.setattr(present_version, "ONE_REFERENCE_FROM", NOW - timedelta(days=400))
    read = series_reads
    mapping = licensed(read)
    counts = []
    for offsets in ((-1,), range(-20, -1)):
        for offset in offsets:
            official_day(read, mapping, offset, energy=PLAN)
            market_day(read, offset)
            rounds(read, offset, (at(offset - 1, 14, 0), 7))
        with CaptureQueriesContext(connection) as captured:
            shown = production_comparison(
                read.plant,
                official_plan_read=OFFICIAL_PLAN_READ,
                start_date=local_day(offsets[0]),
                end_date=local_day(-1),
                gate=gate,
            )
        assert (shown.gate, shown.compared_days) == (gate, -offsets[0])
        counts.append(len(captured))
    # A plant with a filed plan reads its links and its hours besides what every plant reads.
    assert counts[0] == counts[1] <= 9


def test_a_calculated_look_stands_beside_its_own_plan(series_reads: SeriesReads) -> None:
    read = series_reads
    mapping = licensed(read)
    official_day(read, mapping, -1, energy=PLAN)
    parent = calculated_day(read)
    assert compared(read)["gates"] == ["plan", "intraday"]
    shown = compared(read, gate="intraday")
    assert shown["days"][0]["forecast_calculated_afterwards"]
    assert shown["forecast_name"] == "intraday"
    assert column(shown, "forecast_energy_mwh") == [8] * 9
    assert column(shown, "planned_energy_mwh") == [10] * 9
    assert shown["forecast_error_total_mwh"] == 10 + 8
    hours = shown["days"][0]["hours"]
    assert [h["forecast_energy_mwh"] for h in hours][:2] == [10, 8]
    day = local_day(-1).isoformat()
    export = read.client.get(
        read.path("performance/export"), {"start_date": day, "end_date": day, "gate": "intraday"}
    )
    workbook = load_workbook(BytesIO(export.content))
    try:
        title, first, second, *_ = workbook["Hours"].iter_rows(values_only=True)
        assert (
            first[title.index("Forecast time")]
            == second[title.index("Forecast time")]
            == "Model forecast"
        )
        assert [row[4] for row in workbook["Hours"].iter_rows(min_row=2, values_only=True)] == [
            h["forecast_energy_mwh"] for h in hours
        ]
    finally:
        workbook.close()
    assert column(compared(read), "forecast_energy_mwh") == [10] * 9
    parent.delete()
    assert not compared(read)["gates"]


@pytest.mark.parametrize(("month", "day", "hour", "fold"), [(3, 29, 3, 0), (10, 25, 2, 1)])
def test_intraday_gate_counts_elapsed_hours(month: int, day: int, hour: int, fold: int) -> None:
    start = datetime(2026, month, day, hour, tzinfo=ZoneInfo("Europe/Berlin"), fold=fold)
    assert GATES["intraday"](start.date())(start).timestamp() == start.timestamp() - 3600


def test_all_quarters_take_the_decision_of_their_hour() -> None:
    from pyracast.plants.forecast_selection import ForecastOption
    from pyracast.plants.issue_choice import Judged, Source

    seven = at(-1, 7).astimezone(UTC)
    eight = seven + timedelta(hours=1)
    old = ForecastOption(1, at(-2, 12, 30))
    new = ForecastOption(1, at(-1, 6, 35))
    judged = Judged((Source(old, frozenset({seven})), Source(new, frozenset({eight}), True)))
    for minute in (0, 15, 30, 45):
        assert judged.source_of(seven + timedelta(minutes=minute)) == judged.sources[0]
        assert judged.source_of(eight + timedelta(minutes=minute)) == judged.sources[1]
