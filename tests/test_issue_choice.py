from dataclasses import replace
from datetime import UTC, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from django.contrib.auth.models import User
from django.db import connection
from django.test.utils import CaptureQueriesContext

from pyracast.accounts.models import Membership, WorkspaceRole
from pyracast.forecasts.faults import DamagedStoredDataError
from pyracast.plants.models import ForecastSeries, MethodIssue, MethodIssueStatus, PublishedSeries
from tests.support.domain import NOW
from tests.support.invariants import stored_again
from tests.support.method_issues import enroll
from tests.support.series_reads import SeriesReads, days_by_date, local_day
from tests.support.series_reads import series_reads_fixture as series_reads_fixture
from tests.support.trash_operations import sibling_plant

pytestmark = pytest.mark.django_db(transaction=True)


def local_time(offset: int, hour: int, minute: int) -> datetime:
    return datetime.combine(local_day(offset), time(hour, minute), ZoneInfo("Europe/Istanbul"))


def forecast_query(read: SeriesReads, offset: int, **query: int | str) -> Any:
    return read.client.get(read.path("forecast"), {"date": local_day(offset).isoformat(), **query})


def issue_time(issue: MethodIssue) -> str:
    return issue.issued_at.astimezone(UTC).isoformat().replace("+00:00", "Z")


def selection(
    shown: dict[str, Any], mode: str, rule: str | None, pick: MethodIssue, *options: MethodIssue
) -> None:
    assert shown["selection"] == {
        "mode": mode,
        "rule": rule,
        "forecast_id": pick.pk,
        "options": [
            {
                "forecast_id": issue.pk,
                "fetched_at": issue_time(issue),
                "slot_at": issue.slot_at.astimezone(UTC).isoformat().replace("+00:00", "Z"),
            }
            for issue in options
        ],
    }
    assert shown["issue"]["issued_at"] == issue_time(pick)


def assert_refused(read: SeriesReads, offset: int, forecast_id: int) -> None:
    refusal = forecast_query(read, offset, forecast_id=forecast_id)
    assert refusal.status_code == 400, refusal.json()
    assert set(refusal.json()["fields"]) == {"forecast_id"}


@pytest.mark.parametrize("role", [WorkspaceRole.ADMIN, WorkspaceRole.VIEWER])
@pytest.mark.parametrize(
    "series",
    [None, ForecastSeries.OPEN_BLEND_V2, ForecastSeries.SOLCAST],
    ids=["no-record", "method-record", "later-legacy-record"],
)
def test_forecast_choices_follow_issued_options_for_every_plant(
    series_reads: SeriesReads, role: WorkspaceRole, series: ForecastSeries | None
) -> None:
    read = series_reads
    records = {
        None: (),
        ForecastSeries.OPEN_BLEND_V2: (ForecastSeries.OPEN_BLEND_V2,),
        ForecastSeries.SOLCAST: (ForecastSeries.OPEN_BLEND_V2, ForecastSeries.SOLCAST),
    }
    for order, recorded in enumerate(records[series]):
        PublishedSeries.objects.create(
            plant=read.plant,
            first_day=local_day(-1),
            series=recorded,
            actor=read.system.admin,
            recorded_at=NOW - timedelta(seconds=2 - order),
            reason="Record the forecast series",
        )
    if role == WorkspaceRole.VIEWER:
        viewer = User.objects.create_user("viewer")
        Membership.objects.create(user=viewer, tenant=read.system.tenant, role=role)
        read.client.force_login(viewer)
    read.meter(-1, 8)
    early = read.issue(-1, issued_at=local_time(-3, 8, 50), power_mw=20)
    older = read.issue(-1, issued_at=local_time(-2, 8, 50), power_mw=21)
    newer = read.issue(-1, issued_at=local_time(-2, 9, 50), power_mw=40)
    first_today = read.issue(0, issued_at=local_time(0, 8, 50))
    newest_today = read.issue(0, issued_at=local_time(0, 9, 50))
    options = (newer, older, early)

    automatic = read.forecast(-1)
    selection(automatic, "auto", "closest_to_production", older, *options)
    selection(
        read.forecast(-1, selection_mode="best"), "best", "closest_to_production", early, *options
    )
    manual = read.forecast(-1, forecast_id=newer.pk)
    selection(manual, "manual", None, newer, *options)
    selection(read.forecast(0), "auto", "latest", newest_today, newest_today, first_today)
    saved = days_by_date(read)[local_day(-1).isoformat()]
    assert saved["issue"] == automatic["issue"]
    assert saved["rule"] == automatic["selection"]["rule"]

    day = local_day(-1).isoformat()
    default = read.read("performance", start_date=day, end_date=day)
    timed = read.read("performance", start_date=day, end_date=day, forecast_time="09:50")
    assert default["forecast_times"] == timed["forecast_times"] == ["09:50", "08:50"]
    assert default["days"][0]["issue"] == automatic["issue"]
    assert timed["days"][0]["issue"] == manual["issue"]
    assert "rule" not in default["days"][0]
    assert timed["forecast_time"] == "09:50"


def test_past_options_observe_the_stored_cutoff(series_reads: SeriesReads) -> None:
    read = series_reads
    cutoff = local_time(-1, 6, 0)
    early, first, second = (
        read.issue(-1, issued_at=local_time(day, hour, 50), cutoff_at=cutoff)
        for day, hour in ((-3, 9), (-2, 8), (-2, 9))
    )
    overnight = read.issue(
        -1, slot_at=local_time(-2, 23, 50), issued_at=local_time(-1, 0, 10), cutoff_at=cutoff
    )
    same_day = read.issue(
        -1, slot_at=local_time(-1, 5, 0), issued_at=local_time(-1, 5, 10), cutoff_at=cutoff
    )
    late = [
        read.issue(-1, issued_at=instant, cutoff_at=cutoff)
        for instant in (cutoff, local_time(-1, 8, 50), local_time(-1, 9, 50))
    ]
    read.meter(-1, 0)
    available = (same_day, overnight, second, first, early)
    auto = read.forecast(-1)
    best = read.forecast(-1, selection_mode="best")
    selection(auto, "auto", "closest_to_production", same_day, *available)
    selection(best, "best", "closest_to_production", same_day, *available)
    assert days_by_date(read)[local_day(-1).isoformat()]["issue"] == auto["issue"]
    assert read.compare(-1, -1)[0]["issue"] == best["issue"]
    for issue in late:
        assert_refused(read, -1, issue.pk)
    read.system.region.timezone = "America/Los_Angeles"
    read.system.region.save(update_fields=("timezone",))
    assert read.forecast(-1)["selection"] == auto["selection"]
    assert read.forecast(-1, selection_mode="best")["selection"] == best["selection"]


def test_today_shows_the_newest_issue_after_its_cutoff(series_reads: SeriesReads) -> None:
    read = series_reads
    earlier, morning, newest = (
        read.issue(0, issued_at=local_time(day, hour, 50))
        for day, hour in ((-1, 9), (0, 8), (0, 9))
    )
    shown = read.forecast(0)
    assert shown["issue"]["issued_at"] == issue_time(newest)
    selection(shown, "auto", "latest", newest, newest, morning, earlier)


@pytest.mark.parametrize(
    ("meter", "older_power", "newer_power", "pick", "rule"),
    [
        (8, 21, 40, "older", "closest_to_production"),
        (None, 21, 40, "newer", "latest"),
        (20, 20.000000001, 20, "newer", "closest_to_production"),
        (0, 1, 40, "older", "closest_to_production"),
    ],
    ids=["day-ahead", "no-meter", "watt-hour-tie", "zero-meter"],
)
def test_automatic_picks_a_day_ahead_forecast(
    series_reads: SeriesReads,
    meter: float | None,
    older_power: float,
    newer_power: float,
    pick: str,
    rule: str,
) -> None:
    read = series_reads
    early = read.issue(-1, issued_at=local_time(-3, 9, 50), power_mw=0 if meter == 0 else 20)
    older = read.issue(
        -1, slot_at=local_time(-2, 8, 50), issued_at=local_time(-2, 10, 10), power_mw=older_power
    )
    newer = read.issue(-1, issued_at=local_time(-2, 9, 50), power_mw=newer_power)
    if meter is not None:
        read.meter(-1, meter)
    shown = read.forecast(-1)
    expected = older if pick == "older" else newer
    assert shown["issue"]["issued_at"] == issue_time(expected)
    assert datetime.fromisoformat(shown["issue"]["slot_at"]) == expected.slot_at
    selection(shown, "auto", rule, expected, newer, older, early)
    day = days_by_date(read)[local_day(-1).isoformat()]
    assert day["issue"] == shown["issue"]
    assert day["rule"] == rule
    assert older.payloads is not None
    provenance = older.payloads["60"]["provenance"]
    assert (provenance["slot_at"], provenance["issued_at"]) == (
        older.slot_at.isoformat(),
        older.issued_at.isoformat(),
    )


def test_automatic_uses_the_latest_option_without_day_ahead_forecasts(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    read.meter(-1, 20)
    close = read.issue(-1, issued_at=local_time(-3, 8, 50), power_mw=20)
    newest = read.issue(-1, issued_at=local_time(-3, 9, 50), power_mw=40)
    selection(read.forecast(-1), "auto", "latest", newest, newest, close)


def test_best_uses_the_newest_eligible_issue_without_a_meter_total(
    series_reads: SeriesReads,
) -> None:
    older = series_reads.issue(-1, issued_at=local_time(-2, 9, 50))
    newest = series_reads.issue(-1, issued_at=local_time(-1, 1, 50))
    series_reads.issue(-1, issued_at=local_time(-1, 6, 50))

    shown = series_reads.forecast(-1, selection_mode="best")

    assert shown["issue"]["issued_at"] == issue_time(newest)
    selection(shown, "best", "latest", newest, newest, older)


def test_manual_choice_does_not_read_production(
    series_reads: SeriesReads, monkeypatch: pytest.MonkeyPatch
) -> None:
    read = series_reads
    early = read.issue(-1, issued_at=local_time(-3, 9, 50))
    latest = read.issue(-1, issued_at=local_time(-2, 9, 50))
    read.meter(-1)
    with CaptureQueriesContext(connection) as captured:
        shown = read.forecast(-1, forecast_id=early.pk)
    selection(shown, "manual", None, early, latest, early)
    assert all("plants_productionobservation" not in query["sql"] for query in captured)

    def refuse(*args: object) -> None:
        raise DamagedStoredDataError("production_observation", 1, "ValueError")

    monkeypatch.setattr("pyracast.plants.production.select_production_measurements", refuse)
    selection(read.forecast(-1, forecast_id=latest.pk), "manual", None, latest, latest, early)
    refusal = forecast_query(read, -1)
    assert refusal.status_code == 400
    assert refusal.json()["code"] == "calculation_out_of_range"


@pytest.mark.parametrize("offset", [0, 1], ids=["today", "tomorrow"])
def test_manual_choice_can_show_an_older_live_issue(series_reads: SeriesReads, offset: int) -> None:
    read = series_reads
    old = read.issue(offset, issued_at=local_time(-1, 8, 50))
    newest = read.issue(offset, issued_at=local_time(0, 8, 50))
    selection(read.forecast(offset, forecast_id=old.pk), "manual", None, old, newest, old)
    refusal = forecast_query(read, offset, selection_mode="best")
    assert refusal.status_code == 400
    assert set(refusal.json()["fields"]) == {"selection_mode"}


def test_manual_choice_is_scoped_to_the_offered_issues(
    series_reads: SeriesReads, monkeypatch: pytest.MonkeyPatch
) -> None:
    read = series_reads
    own = read.issue(-1, issued_at=local_time(-2, 8, 50))
    another_day = read.issue(0)
    free = read.issue(-1, issued_at=local_time(-2, 9, 50), mode="free")
    failed = read.issue(
        -1, issued_at=local_time(-2, 10, 50), status=MethodIssueStatus.TOO_FEW_MEMBERS
    )
    retrospective = read.retrospective(-1, time(11, 50))
    sibling = sibling_plant(read.system)
    sibling_read = replace(read, plant=sibling, facts=enroll(read.system, sibling, monkeypatch))
    another_plant = sibling_read.issue(-1)
    for issue in (another_day, another_plant, free, failed, retrospective):
        assert_refused(read, -1, issue.pk)
    refusal = forecast_query(read, -1, forecast_id=own.pk, selection_mode="auto")
    assert refusal.status_code == 400
    assert set(refusal.json()["fields"]) == {"selection_mode"}
    selection(read.forecast(-1, forecast_id=own.pk), "manual", None, own, own)


def damage_summary(
    issue: MethodIssue, field: str = "energy_mwh", value: object = "damaged"
) -> None:
    assert issue.payloads is not None
    hourly = issue.payloads["60"]
    summary = hourly if field == "daylight" else hourly["daylight"]
    summary[field] = value
    stored_again(issue)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("energy_mwh", "damaged"),
        ("complete", "damaged"),
        ("status", False),
        ("daylight", "damaged"),
    ],
)
def test_a_damaged_summary_leaves_only_the_sound_option(
    series_reads: SeriesReads, caplog: pytest.LogCaptureFixture, field: str, value: object
) -> None:
    read = series_reads
    damaged = read.issue(-1, issued_at=local_time(-2, 8, 50))
    damage_summary(damaged, field, value)
    good = read.issue(-1, issued_at=local_time(-2, 9, 50))
    selection(read.forecast(-1), "auto", "latest", good, good)
    assert caplog.text.count(f"step=options record=method_issue:{damaged.pk}") == 1


def test_a_day_with_only_damaged_summaries_is_missing(series_reads: SeriesReads) -> None:
    read = series_reads
    damaged = read.issue(-2)
    damage_summary(damaged)
    good = read.issue(-1)
    shown = read.forecast(-2)
    assert shown["selection"] is None
    assert shown["issue"] is None
    assert shown["unavailable_reason"] == "forecast_unavailable"
    days = days_by_date(read)
    assert days[local_day(-2).isoformat()]["unavailable_reason"] == "forecast_unavailable"
    assert days[local_day(-1).isoformat()]["issue"]["issued_at"] == issue_time(good)
    assert_refused(read, -2, damaged.pk)


def test_comparison_omits_a_damaged_issue_before_an_available_day(
    series_reads: SeriesReads, caplog: pytest.LogCaptureFixture
) -> None:
    read = series_reads
    read.snapshot(-2)
    read.meter(-2)
    read.meter(-1)
    damaged = read.issue(-2)
    damage_summary(damaged)
    good = read.issue(-1)

    missing, matched = read.compare(-2, -1)

    assert missing["issue"] is None
    assert missing["reason"] == "forecast_not_available"
    assert matched["status"] == "matched"
    assert matched["issue"]["issued_at"] == issue_time(good)
    assert caplog.text.count(f"step=options record=method_issue:{damaged.pk} ") == 1


def test_comparison_omits_a_damaged_issue_between_available_days(
    series_reads: SeriesReads, caplog: pytest.LogCaptureFixture
) -> None:
    read = series_reads
    read.snapshot(-2)
    for offset in (-3, -2, -1):
        read.meter(offset)
    first = read.issue(-3)
    damaged = read.issue(-2)
    last = read.issue(-1)
    damage_summary(damaged)

    first_forecast, missing_forecast, last_forecast = (
        read.forecast(offset) for offset in (-3, -2, -1)
    )
    first_day, missing_day, last_day = read.compare(-3, -1)

    selection(first_forecast, "auto", "latest", first, first)
    selection(last_forecast, "auto", "latest", last, last)
    assert missing_forecast["issue"] is None
    assert missing_day["issue"] is None
    assert missing_day["reason"] == "forecast_not_available"
    assert first_day["status"] == last_day["status"] == "matched"
    assert first_day["issue"] == first_forecast["issue"]
    assert last_day["issue"] == last_forecast["issue"]
    assert caplog.text.count(f"step=options record=method_issue:{damaged.pk} ") == 2


def test_unreadable_intervals_on_the_pick_do_not_fall_back(
    series_reads: SeriesReads, caplog: pytest.LogCaptureFixture
) -> None:
    read = series_reads
    read.issue(-1, issued_at=local_time(-2, 8, 50))
    damaged = read.issue(-1, issued_at=local_time(-2, 9, 50), damage=True)
    read.meter(-1)
    refusal = forecast_query(read, -1, resolution_minutes=60)
    assert refusal.status_code == 400
    assert refusal.json()["code"] == "calculation_out_of_range"
    day = days_by_date(read)[local_day(-1).isoformat()]
    assert day["unavailable_reason"] == "calculation_out_of_range"
    assert day["issue"] is None
    assert read.compare(-1, -1)[0]["reason"] == "invalid_forecast_data"
    assert f"method_issue:{damaged.pk}" in caplog.text


def test_comparison_uses_the_estimate_before_the_first_live_issue(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    read.retrospective(-2, time(9, 50))
    retrospective = read.retrospective(-1, time(9, 50))
    live = read.issue(-1, issued_at=local_time(-2, 8, 50))
    read.meter(-2)
    read.meter(-1)
    assert_refused(read, -1, retrospective.pk)
    empty = read.forecast(-2)
    assert empty["issue"] is empty["selection"] is None
    estimate, scored = read.compare(-2, -1)
    assert estimate["issue"] is None
    assert estimate["status"] == "matched"
    assert scored["issue"]["issued_at"] == issue_time(live)
    selection(read.forecast(-1), "auto", "latest", live, live)
