from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, time, timedelta
from itertools import product
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from django.contrib.auth.models import User
from django.db import connection
from django.test.utils import CaptureQueriesContext

from pyracast.accounts.models import Membership, WorkspaceRole
from pyracast.plants.models import MethodIssue, PlantConfiguration
from pyracast.shared_correction.centre_version import CENTRE_VERSIONS
from tests.support.domain import NOW
from tests.support.immutable_rows import replace_rows
from tests.support.invariants import stored_again
from tests.support.method_issues import enroll
from tests.support.series_reads import SeriesReads, local_day
from tests.support.series_reads import series_reads_fixture as series_reads_fixture
from tests.support.trash_operations import sibling_plant

pytestmark = pytest.mark.django_db(transaction=True)

EARLY = time(8, 50)
LATE = time(9, 50)
ENVELOPE = {
    "tenant_id",
    "workspace_name",
    "region_id",
    "plant_name",
    "reference",
    "plan_deadlines",
    "kgup_eligible",
    "inverter_capacity_mw",
    "actual_hours",
    "answered_at",
    "forecast_basis",
    "assumed_state",
    "provisional_record_days",
    "production_by_upload",
    "has_confirmed_file",
    "old_production_day",
    "forecasts_off_since",
    "last_mail",
    "readings_unavailable",
    "forecast_update",
    "refresh_state",
    "forecast_reasons",
    "plant_id",
    "date",
    "figure_stamp",
    "timezone",
    "as_of",
    "configuration_id",
    "freshness",
    "stale_reason",
    "unavailable_reason",
    "result",
    "selection",
    "issue",
    "other_figure",
    "return_hours_available",
    "day_outages",
    "outage_scenario",
    "price_awaited",
    "zero_price_hours",
    "retrospective",
}
FIGURE = {
    "forecast_basis",
    "assumed_state",
    "start",
    "end",
    "resolution_minutes",
    "energy_mwh",
    "partial_energy_mwh",
    "coverage_fraction",
    "complete",
    "daylight",
    "intervals",
}
DAYLIGHT = {
    "status",
    "sunrise",
    "sunset",
    "duration_seconds",
    "coverage_seconds",
    "valid_coverage_seconds",
    "coverage_fraction",
    "input_coverage_seconds",
    "input_coverage_fraction",
    "complete",
    "energy_mwh",
    "partial_energy_mwh",
    "windows",
}
INTERVAL = {
    "start",
    "end",
    "mean_power_mw",
    "energy_mwh",
    "partial_energy_mwh",
    "coverage_fraction",
    "complete",
}
PRIVATE = {
    "inputs",
    "diagnostics",
    "test_internal",
    "slot_at",
    "issued_at",
    "limit_mw",
    "quality_flags",
    "configuration",
    "provenance",
    "factor",
    "model_version",
    "version",
    "members",
    "series",
    "policy",
}


@pytest.fixture
def stored_days(series_reads: SeriesReads) -> dict[int, MethodIssue]:
    read = series_reads
    latest = {}
    for offset in range(-6, 0):
        if offset < -1:
            read.retrospective(
                offset, EARLY, calculated_at=NOW + timedelta(minutes=1), power_mw=26 / 24
            )
        latest[offset] = read.retrospective(offset, LATE, power_mw=22 / 24)
    latest[0] = read.retrospective(0, LATE)
    read.meter(-4, 26 / 24)
    cutoff = datetime.combine(local_day(-5), time(6), ZoneInfo(read.system.region.timezone))
    read.issue(-5, cutoff_at=cutoff, issued_at=cutoff)
    for offset in (-2, 0, 1):
        read.issue(offset)
    return latest


def assert_missing_issued_forecast(body: dict[str, Any]) -> None:
    assert body["forecast_basis"] is None
    assert body["freshness"] == "missing"
    assert body["unavailable_reason"] == "forecast_unavailable"
    assert datetime.fromisoformat(body["as_of"]) == NOW
    for key in ("result", "issue", "selection", "outage_scenario", "stale_reason"):
        assert body[key] is None, key


@pytest.mark.parametrize("resolution", [15, 60])
def test_past_estimates_and_issued_forecasts_have_separate_states(
    series_reads: SeriesReads,
    stored_days: dict[int, MethodIssue],
    resolution: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    read = series_reads
    other = sibling_plant(read.system)
    other_system = replace(read.system, region=other.region)
    sibling = replace(
        read, system=other_system, plant=other, facts=enroll(other_system, other, monkeypatch)
    )
    for offset in (-3, -2, -1):
        sibling.retrospective(offset, LATE)
    requests = [(read, offset) for offset in range(-7, 2)] + [
        (sibling, offset) for offset in (-3, -2, -1)
    ]
    admin = [plant.forecast(offset, resolution) for plant, offset in requests]
    viewer = User.objects.create_user("forecast-viewer")
    Membership.objects.create(user=viewer, tenant=read.system.tenant, role=WorkspaceRole.VIEWER)
    read.client.force_login(viewer)
    viewer_answers = [plant.forecast(offset, resolution) for plant, offset in requests]
    assert viewer_answers == admin

    for (plant, offset), body in zip(requests, admin, strict=True):
        value = body["retrospective"]
        assert set(body) == ENVELOPE
        if offset < 0:
            assert body["reference"] is None
            assert body["plan_deadlines"] is None
        assert body["tenant_id"] == plant.system.tenant.pk
        assert body["workspace_name"] == plant.system.tenant.name
        assert body["region_id"] == plant.plant.region_id
        assert body["plant_name"] == plant.plant.name
        assert body["assumed_state"] is None
        assert body["forecast_reasons"] == []
        if plant is sibling or -6 <= offset <= -3 or offset == -1:
            assert_missing_issued_forecast(body)
            assert set(value) == FIGURE
            assert value["resolution_minutes"] == 60
            assert value["assumed_state"] is None
            assert value["forecast_basis"]["simulated"] is True
        elif offset in (-2, 0, 1):
            assert body["forecast_basis"]["simulated"] is False
            assert body["result"] is not None
            assert body["issue"] is not None
            assert value is None
        else:
            assert_missing_issued_forecast(body)
            assert value is None


def test_the_newest_update_defines_the_estimate_even_when_an_older_one_matches_production(
    series_reads: SeriesReads, stored_days: dict[int, MethodIssue]
) -> None:
    value = series_reads.forecast(-4)["retrospective"]
    assert value["energy_mwh"] == pytest.approx(22)
    assert [row["energy_mwh"] for row in value["intervals"]] == pytest.approx([22 / 24] * 24)
    previous = series_reads.forecast(-5)
    assert previous["retrospective"]["energy_mwh"] == pytest.approx(22)


def test_an_estimate_cannot_be_picked_by_its_id(
    series_reads: SeriesReads, stored_days: dict[int, MethodIssue]
) -> None:
    automatic = series_reads.forecast(-4)
    assert automatic["selection"] is None
    response = series_reads.client.get(
        series_reads.path("forecast"),
        {"date": local_day(-4).isoformat(), "forecast_id": str(stored_days[-4].pk)},
    )
    assert response.status_code == 400, response.content
    assert set(response.json()["fields"]) == {"forecast_id"}
    assert automatic["retrospective"] is not None


def _assert_public_value(value: object, private_values: set[str]) -> None:
    if isinstance(value, dict):
        assert PRIVATE.isdisjoint(value)
        for child in value.values():
            _assert_public_value(child, private_values)
    elif isinstance(value, list):
        for child in value:
            _assert_public_value(child, private_values)
    elif isinstance(value, str):
        assert value not in private_values


def test_the_estimate_exposes_only_its_public_figures(
    series_reads: SeriesReads, stored_days: dict[int, MethodIssue]
) -> None:
    issue = stored_days[-4]
    value = series_reads.forecast(-4)["retrospective"]
    assert set(value) == FIGURE
    basis = value["forecast_basis"]
    assert basis["limit_mw"] == 76
    remaining_basis = {key: item for key, item in basis.items() if key != "limit_mw"}
    assert remaining_basis == {
        "panel_capacity_mwp": 92,
        "limit_kind": "export_limit",
        "measurement_basis": "net_export",
        "history_from": "2025-11-01",
        "history_through": "2026-11-03",
        "meter_days": None,
        "simulated": True,
        "configuration_assumed": None,
        "latest_usable_production_day": None,
    }
    assert set(value["daylight"]) == DAYLIGHT
    assert all(set(window) == {"start", "end"} for window in value["daylight"]["windows"])
    assert all(set(interval) == INTERVAL for interval in value["intervals"])
    private_values = set(CENTRE_VERSIONS)
    for instant, zone in product(
        (issue.slot_at, issue.issued_at), (UTC, ZoneInfo(series_reads.system.region.timezone))
    ):
        private_values.add(instant.astimezone(zone).isoformat())
    _assert_public_value({**value, "forecast_basis": remaining_basis}, private_values)


def test_a_damaged_newest_estimate_is_omitted_and_identified_once(
    series_reads: SeriesReads, caplog: pytest.LogCaptureFixture
) -> None:
    series_reads.retrospective(-3, EARLY)
    damaged = series_reads.retrospective(-3, LATE, damage=True)
    body = series_reads.forecast(-3)
    assert body["retrospective"] is None
    assert_missing_issued_forecast(body)
    prefix = f"forecast_read_fault plant {series_reads.plant.pk} day={local_day(-3)}"
    assert [
        message for message in caplog.messages if message.startswith("forecast_read_fault ")
    ] == [f"{prefix} step=retrospective record=method_issue:{damaged.pk} error=TypeError"]


@pytest.mark.parametrize(
    ("section", "field"),
    [
        ("interval", "mean_power_mw"),
        ("interval", "partial_energy_mwh"),
        ("interval", "coverage_fraction"),
        ("interval", "complete"),
        ("daylight", "complete"),
        ("result", "complete"),
    ],
)
def test_an_estimate_with_a_damaged_figure_is_omitted_without_using_an_older_one(
    series_reads: SeriesReads,
    caplog: pytest.LogCaptureFixture,
    section: str,
    field: str,
) -> None:
    def corrupt(result: dict[str, Any]) -> None:
        sections = {
            "result": result,
            "daylight": result["daylight"],
            "interval": result["intervals"][0],
        }
        sections[section][field] = {"model_version": "x"}

    series_reads.retrospective(-3, EARLY, power_mw=26 / 24)
    damaged = series_reads.retrospective(-3, LATE, power_mw=22 / 24, edit_hourly_result=corrupt)

    body = series_reads.forecast(-3)
    assert body["retrospective"] is None
    assert_missing_issued_forecast(body)
    prefix = f"forecast_read_fault plant {series_reads.plant.pk} day={local_day(-3)}"
    assert [
        message for message in caplog.messages if message.startswith("forecast_read_fault ")
    ] == [f"{prefix} step=retrospective record=method_issue:{damaged.pk} error=TypeError"]


def test_an_estimate_before_the_first_configuration_keeps_the_issued_forecast_missing(
    series_reads: SeriesReads,
) -> None:
    replace_rows(
        PlantConfiguration.objects.filter(plant=series_reads.plant),
        created_at=NOW - timedelta(days=1),
    )
    missing = series_reads.forecast(-3)
    assert missing["unavailable_reason"] == "configuration_unavailable"
    assert missing["configuration_id"] is None
    assert missing["retrospective"] is None

    series_reads.retrospective(-3, EARLY, power_mw=22 / 24)
    estimate = series_reads.forecast(-3)
    assert_missing_issued_forecast(estimate)
    assert estimate["configuration_id"] is None
    assert estimate["retrospective"]["energy_mwh"] == pytest.approx(22)

    series_reads.retrospective(-3, LATE, damage=True)
    after_damage = series_reads.forecast(-3)
    assert after_damage == missing


def test_a_missing_forecast_respects_the_cutoff_when_reading_readiness(
    series_reads: SeriesReads,
) -> None:
    plant = series_reads.plant
    replace_rows(PlantConfiguration.objects.filter(plant=plant), created_at=NOW)
    today = series_reads.forecast(0)
    assert today["configuration_id"] is None
    assert today["unavailable_reason"] == "configuration_unavailable"
    tomorrow = series_reads.forecast(1)
    assert tomorrow["configuration_id"] == plant.current_configuration_id
    assert tomorrow["unavailable_reason"] == "forecast_unavailable"


def test_only_an_automatic_past_read_without_an_issue_fetches_an_estimate(
    series_reads: SeriesReads, stored_days: dict[int, MethodIssue]
) -> None:
    series_reads.forecast(0)
    issued_id = series_reads.forecast(-2)["selection"]["forecast_id"]
    for offset, query, count in (
        (-4, {}, 2),
        (-2, {}, 2),
        # After 15:30 also the rounds of the day and the one that stood at the deadline.
        (0, {}, 4),
        (1, {}, 4),
        (-2, {"forecast_id": issued_id}, 2),
    ):
        with CaptureQueriesContext(connection) as queries:
            series_reads.forecast(offset, **query)
        issue_queries = [
            row["sql"]
            for row in queries.captured_queries
            if 'FROM "plants_methodissue"' in row["sql"]
            and 'FROM "plants_productionimportjob"' not in row["sql"]
        ]
        assert len(issue_queries) == count, (offset, query)
        if offset == -4 and not query:
            columns = issue_queries[-1].partition(' FROM "plants_methodissue"')[0]
            assert '"payloads"' in columns
            assert '"inputs"' in columns
            assert '"diagnostics"' in columns
            assert '"steps"' in columns
            assert '"stages"' in columns


def test_retrospective_read_falls_back_from_15_to_60_without_logging_damage(
    series_reads: SeriesReads, caplog: pytest.LogCaptureFixture
) -> None:
    issue = series_reads.retrospective(-3, LATE, power_mw=22 / 24)
    assert issue.payloads is not None
    assert issue.outage_scenarios is not None
    stored_again(
        issue,
        payloads={"60": deepcopy(issue.payloads["60"])},
        outage_scenarios={"60": deepcopy(issue.outage_scenarios["60"])},
    )
    viewer = User.objects.create_user("retro-interval-viewer")
    Membership.objects.create(
        user=viewer, tenant=series_reads.system.tenant, role=WorkspaceRole.VIEWER
    )
    for actor in (series_reads.system.member, viewer):
        series_reads.client.force_login(actor)
        caplog.clear()

        default_resp = series_reads.client.get(
            series_reads.path("forecast"), {"date": local_day(-3).isoformat()}
        )
        assert default_resp.status_code == 200, default_resp.content
        assert default_resp.json()["retrospective"]["resolution_minutes"] == 60

        refused = series_reads.client.get(
            series_reads.path("forecast"),
            {"date": local_day(-3).isoformat(), "resolution_minutes": "30"},
        )
        assert refused.status_code == 400

        fallback = series_reads.client.get(
            series_reads.path("forecast"),
            {"date": local_day(-3).isoformat(), "resolution_minutes": "15"},
        )
        assert fallback.status_code == 200, fallback.content
        retro = fallback.json()["retrospective"]
        assert retro["resolution_minutes"] == 60
        assert len(retro["intervals"]) == 24
        assert retro["energy_mwh"] == pytest.approx(22)
        assert not [r for r in caplog.records if "forecast_read_fault" in r.getMessage()]


def test_exhausted_replacement_applies_only_to_matching_inputs(series_reads: SeriesReads) -> None:
    from pyracast.accounts.authorization import Member
    from pyracast.incidents.operations import save_incident
    from pyracast.method_forecasts import retrospective
    from pyracast.method_forecasts.models import RetrospectiveRequest
    from pyracast.method_forecasts.retrospective_freshness import Slot, classify_slots
    from pyracast.method_forecasts.retrospective_runtime import deliver_retrospective_unit
    from tests.support.incidents import incident

    read = series_reads
    slots = []
    for offset in range(-12, -2):
        read.meter(offset)
        row = read.retrospective(offset, EARLY)
        slots.append(Slot(row.target_date, row.slot_at))
        noon = datetime.combine(row.target_date, time(12), ZoneInfo(read.system.region.timezone))

        save_incident(
            Member(read.system.member),
            read.system.tenant.pk,
            read.system.region.pk,
            read.plant.pk,
            kind="maintenance",
            title="",
            notes="",
            starts_at=noon,
            ends_at=noon + timedelta(hours=1),
            effect="grid_limit",
            grid_limit_mw=5,
            stations_out=[],
            available_dc_mw=None,
        )
    assert read.forecast(-3)["forecast_update"]["state"] == "updating"
    inputs = retrospective.latest_inputs(read.plant, NOW, automatic=True)
    assert inputs
    facts, capacity = inputs
    assessments = classify_slots(read.plant, facts, capacity, slots, NOW)
    request = RetrospectiveRequest(
        plant=read.plant,
        facts=facts,
        capacity=capacity,
        origin="automatic",
        first_day=slots[0].target_date,
        last_day=slots[-1].target_date,
        times=["08:50"],
        created_at=NOW,
    )
    retrospective.create_locked_request(request, assessments)
    request.units.update(attempts=3)
    for key in request.units.values_list("pk", flat=True):
        deliver_retrospective_unit(key)
    assert request.units.filter(reason="attempts_exhausted").count() == 10
    assert read.forecast(-3)["forecast_update"]["state"] == "failed"
    with CaptureQueriesContext(connection) as one:
        [single] = read.compare(-3, -3)
    with CaptureQueriesContext(connection) as ten:
        days = read.compare(-12, -3)
    assert len(ten) == len(one)
    assert single == days[-1]
    assert all(day["forecast_update_state"] == "failed" for day in days)
    assert all(day["compared_intervals"] > 0 for day in days)

    retry = RetrospectiveRequest(
        plant=read.plant,
        facts=facts,
        capacity=capacity,
        actor=read.system.member,
        first_day=slots[0].target_date,
        last_day=slots[0].target_date,
        times=["08:50"],
        created_at=NOW,
    )
    retrospective.create_locked_request(retry, assessments[:1])
    assert read.forecast(-12)["forecast_update"]["state"] == "updating"
    assert read.forecast(-3)["forecast_update"]["state"] == "failed"
    incident(read.system, read.plant, noon + timedelta(hours=2), noon + timedelta(hours=3))
    assert read.forecast(-3)["forecast_update"]["state"] == "updating"
    assert read.compare(-3, -3)[0]["forecast_update_state"] == "updating"
