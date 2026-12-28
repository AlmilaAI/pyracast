from dataclasses import replace
from datetime import UTC, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from django.contrib.auth.models import User
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from pyracast.accounts.models import Membership, WorkspaceRole
from pyracast.plants import issued_forecasts, present_version
from pyracast.plants.models import (
    ForecastUpdateCallScope,
    ForecastUpdateLane,
    ForecastUpdateState,
    ForecastUpdateStatus,
    MeasurementBasis,
    MethodIssue,
    MethodIssueStatus,
)
from pyracast.regions.zones import ISTANBUL_ZONE
from pyracast.stored_data import DamagedStoredDataError
from tests.support.domain import NOW
from tests.support.invariants import stored_again
from tests.support.method_issues import enroll
from tests.support.series_reads import SeriesReads, days_by_date, local_day, official_mapping
from tests.support.series_reads import series_reads_fixture as series_reads_fixture
from tests.support.trash_operations import sibling_plant
from tests.support.updated_forecast_mail import lowered_version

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
def test_forecast_choices_follow_issued_options_for_every_plant(
    series_reads: SeriesReads, role: WorkspaceRole
) -> None:
    read = series_reads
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
        read.forecast(-1, selection_mode="best"), "best", "closest_to_production", older, *options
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
    assert datetime.fromisoformat(default["days"][0]["forecast_slot_at"]) == datetime.fromisoformat(
        automatic["issue"]["slot_at"]
    )
    assert datetime.fromisoformat(timed["days"][0]["forecast_slot_at"]) == datetime.fromisoformat(
        manual["issue"]["slot_at"]
    )
    assert "issue" not in default["days"][0]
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
    assert datetime.fromisoformat(read.compare(-1, -1)[0]["forecast_slot_at"]) == (
        datetime.fromisoformat(best["issue"]["slot_at"])
    )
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
    # A D-2 update slot delayed onto D-1 still belongs to D-2 and is ineligible.
    delayed_d2 = read.issue(
        -1, slot_at=local_time(-3, 23, 50), issued_at=local_time(-2, 8, 50), power_mw=20
    )
    newest = read.issue(-1, issued_at=local_time(-3, 9, 50), power_mw=40)

    auto = read.forecast(-1)
    assert auto["issue"] is None
    assert auto["result"] is None
    assert auto["unavailable_reason"] == "forecast_unavailable"
    assert auto["selection"]["forecast_id"] is None
    assert [opt["forecast_id"] for opt in auto["selection"]["options"]] == [
        delayed_d2.pk,
        newest.pk,
        close.pk,
    ]
    best = read.forecast(-1, selection_mode="best")
    assert best["issue"] is None
    assert best["selection"]["forecast_id"] is None
    saved = days_by_date(read)[local_day(-1).isoformat()]
    assert saved["freshness"] == "missing"
    assert saved["issue"] is None
    [comp] = read.compare(-1, -1)
    assert comp["forecast_slot_at"] is None
    assert comp["compared_intervals"] == 0
    assert comp["reason"] == "forecast_not_available"
    # Explicit manual reads still serve any offered option including D-2.
    selection(
        read.forecast(-1, forecast_id=newest.pk), "manual", None, newest, delayed_d2, newest, close
    )

    # A D-1 slot even before D-1 sunrise is eligible and wins across all three readers.
    early_d1 = read.issue(-1, issued_at=local_time(-2, 5, 0), power_mw=21)
    assert read.forecast(-1)["selection"]["forecast_id"] == early_d1.pk
    assert read.forecast(-1, selection_mode="best")["selection"]["forecast_id"] == early_d1.pk
    assert datetime.fromisoformat(read.compare(-1, -1)[0]["forecast_slot_at"]) == early_d1.slot_at
    assert datetime.fromisoformat(
        days_by_date(read)[local_day(-1).isoformat()]["issue"]["slot_at"]
    ) == (early_d1.slot_at)


def test_quarter_plant_uses_eligible_day_ahead_candidates_for_selection_resolution(
    series_reads: SeriesReads,
) -> None:
    from copy import deepcopy
    from decimal import Decimal

    from pyracast.local_time import local_day_bounds
    from pyracast.plants.models import ProductionObservation

    read = series_reads
    read.plant.forecast_interval_minutes = 15
    read.plant.save(update_fields=("forecast_interval_minutes",))
    config = read.plant.current_configuration
    assert config is not None
    day = local_day(-1)
    day_start, _ = local_day_bounds(day, config.timezone)
    quarter = timedelta(minutes=15)
    ProductionObservation.objects.bulk_create(
        ProductionObservation(
            plant=read.plant,
            configuration=config,
            measurement_basis=config.measurement_basis,
            code_run=config.code_run,
            starts_at=day_start + idx * quarter,
            ends_at=day_start + (idx + 1) * quarter,
            energy_mwh=Decimal("5.000000") if 7 <= (idx // 4) < 18 else Decimal("0.000000"),
            quality="valid",
            source="meter",
            recorded_by=read.system.member,
        )
        for idx in range(96)
    )

    # Older D-2 issue carries a "15" payload; eligible D-1 issue carries ONLY a "60" payload.
    d2_quarter = read.issue(-1, issued_at=local_time(-3, 9, 50), power_mw=20.0)
    assert d2_quarter.payloads is not None
    hourly_d2 = deepcopy(d2_quarter.payloads["60"])
    q_payload = deepcopy(hourly_d2)
    q_payload["resolution_minutes"] = 15
    q_payload["intervals"] = [
        {
            "start": (day_start + idx * quarter).isoformat(),
            "end": (day_start + (idx + 1) * quarter).isoformat(),
            "mean_power_mw": 20.0 if 7 <= (idx // 4) < 18 else 0.0,
            "energy_mwh": 5.0 if 7 <= (idx // 4) < 18 else 0.0,
            "partial_energy_mwh": 5.0 if 7 <= (idx // 4) < 18 else 0.0,
            "coverage_fraction": 1.0,
            "complete": True,
            "quality_flags": [],
        }
        for idx in range(96)
    ]
    stored_again(
        d2_quarter,
        payloads={"15": q_payload, "60": hourly_d2},
        outage_scenarios={"15": None, "60": None},
    )

    d1_hourly = read.issue(-1, issued_at=local_time(-2, 9, 50), power_mw=21.0)
    assert d1_hourly.payloads is not None
    stored_again(
        d1_hourly,
        payloads={"60": deepcopy(d1_hourly.payloads["60"])},
        outage_scenarios={"60": None},
    )

    # Resolution must inspect only the eligible D-1 pool -> 60m, picking d1_hourly everywhere.
    comp = read.read("performance", start_date=day.isoformat(), end_date=day.isoformat())
    assert comp["comparison_interval_minutes"] == 60
    [comp_day] = comp["days"]
    assert comp_day["reason"] is None
    assert comp_day["compared_intervals"] == 11
    assert datetime.fromisoformat(comp_day["forecast_slot_at"]) == d1_hourly.slot_at

    online = read.forecast(-1, resolution=15)
    assert online["selection"]["forecast_id"] == d1_hourly.pk
    saved = days_by_date(read)[day.isoformat()]
    assert datetime.fromisoformat(saved["issue"]["slot_at"]) == d1_hourly.slot_at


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
    read.meter(-2)
    read.meter(-1)
    damaged = read.issue(-2)
    damage_summary(damaged)
    good = read.issue(-1)

    missing, matched = read.compare(-2, -1)

    assert missing["forecast_slot_at"] is None
    assert missing["reason"] == "forecast_not_available"
    assert matched["reason"] is None
    assert datetime.fromisoformat(matched["forecast_slot_at"]) == good.slot_at
    assert caplog.text.count(f"step=options record=method_issue:{damaged.pk} ") == 1


def test_comparison_omits_a_damaged_issue_between_available_days(
    series_reads: SeriesReads, caplog: pytest.LogCaptureFixture
) -> None:
    read = series_reads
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
    assert missing_day["forecast_slot_at"] is None
    assert missing_day["reason"] == "forecast_not_available"
    assert first_day["reason"] is None
    assert last_day["reason"] is None
    assert datetime.fromisoformat(first_day["forecast_slot_at"]) == datetime.fromisoformat(
        first_forecast["issue"]["slot_at"]
    )
    assert datetime.fromisoformat(last_day["forecast_slot_at"]) == datetime.fromisoformat(
        last_forecast["issue"]["slot_at"]
    )
    assert caplog.text.count(f"step=options record=method_issue:{damaged.pk} ") == 2


def test_unreadable_intervals_on_the_pick_do_not_fall_back(
    series_reads: SeriesReads, caplog: pytest.LogCaptureFixture
) -> None:
    read = series_reads
    good = read.issue(-1, issued_at=local_time(-2, 8, 50))
    damaged = read.issue(-1, issued_at=local_time(-2, 9, 50), damage=True)
    # Without actuals, automatic picks newest (damaged) and does not fall back to the older issue.
    refusal = forecast_query(read, -1, resolution_minutes=60)
    assert refusal.status_code == 400
    assert refusal.json()["code"] == "calculation_out_of_range"
    day = days_by_date(read)[local_day(-1).isoformat()]
    assert day["unavailable_reason"] == "calculation_out_of_range"
    assert day["issue"] is None
    assert f"method_issue:{damaged.pk}" in caplog.text

    # Once metered, the damaged candidate has unusable intervals so the sound sibling competes;
    # a day with only a damaged candidate returns invalid_forecast_data instead of falling back.
    read.meter(-1)
    assert read.forecast(-1)["selection"]["forecast_id"] == good.pk
    manual_refusal = forecast_query(read, -1, forecast_id=damaged.pk, resolution_minutes=60)
    assert manual_refusal.status_code == 400
    assert manual_refusal.json()["code"] == "calculation_out_of_range"

    read.meter(-2)
    read.issue(-2, issued_at=local_time(-3, 9, 50), damage=True)
    assert read.compare(-2, -2)[0]["reason"] == "invalid_forecast_data"


def test_comparison_uses_the_estimate_before_the_first_live_issue(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    retro = read.retrospective(-2, time(9, 50))
    retrospective = read.retrospective(-1, time(9, 50))
    live = read.issue(-1, issued_at=local_time(-2, 8, 50))
    read.meter(-2)
    read.meter(-1)
    assert_refused(read, -1, retrospective.pk)
    empty = read.forecast(-2)
    assert empty["issue"] is empty["selection"] is None
    assert empty["retrospective"] is not None
    estimate, scored = read.compare(-2, -1)
    assert estimate["reason"] is None
    assert datetime.fromisoformat(estimate["forecast_slot_at"]) == retro.slot_at
    assert scored["reason"] is None
    assert datetime.fromisoformat(scored["forecast_slot_at"]) == live.slot_at
    selection(read.forecast(-1), "auto", "latest", live, live)


def test_forecast_saved_days_and_comparison_parity_across_plan_and_mixed_quarter_range(
    series_reads: SeriesReads,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from copy import deepcopy
    from decimal import Decimal

    from pyracast.local_time import local_day_bounds
    from pyracast.plants.models import (
        LicenceKind,
        MeasurementBasis,
        ProductionObservation,
        RegimeOrigin,
        SellerKind,
    )
    from pyracast.plants.regime import InitialRegime, declare_initial_regime
    from tests.support.series_reads import official_mapping

    read = series_reads
    zone = ZoneInfo(read.system.region.timezone)
    daylight = dict.fromkeys(range(7, 18), 20.0)

    # (a) Plan day: 09:50 has worse day total (+2) but better hourly L1 (2) than 12:50 (day total 0,
    # hourly L1 10), while 17:50 (hourly L1 0) is after 15:30 -> Comparison, Forecast online & saved
    # days all pick 09:50.
    declare_initial_regime(
        read.system.member,
        read.plant,
        read.system.region,
        InitialRegime(licence_kind=LicenceKind.LICENSED, seller=SellerKind.SELF),
        local_day(-10),
        origin=RegimeOrigin.WORKSPACE,
    )
    official_mapping(read, MeasurementBasis.NET_EXPORT)
    read.meter(-1, 0.0, by_hour=daylight)
    slot_0950 = local_time(-2, 9, 50)
    issue_0950 = read.issue(
        -1, issued_at=slot_0950, power_mw=0.0, by_hour=daylight | {10: 21.0, 11: 21.0}
    )
    read.issue(
        -1,
        issued_at=local_time(-2, 12, 50),
        power_mw=0.0,
        by_hour=daylight | {10: 25.0, 11: 15.0},
    )
    read.issue(-1, issued_at=local_time(-2, 17, 50), power_mw=0.0, by_hour=daylight)

    [comp_a] = read.compare(-1, -1)
    online_a = read.forecast(-1)
    saved_a = days_by_date(read)[local_day(-1).isoformat()]
    assert datetime.fromisoformat(comp_a["forecast_slot_at"]) == slot_0950
    assert online_a["selection"]["forecast_id"] == issue_0950.pk
    assert datetime.fromisoformat(saved_a["issue"]["slot_at"]) == slot_0950

    # Today and tomorrow on the same licensed + linked plant keep live_selection over
    # post-15:30 and intraday updates on Forecast online and saved days.
    read.issue(0, issued_at=local_time(-1, 9, 50), power_mw=10.0)
    today_post_1530 = read.issue(0, issued_at=local_time(-1, 17, 50), power_mw=15.0)
    today_intraday = read.issue(0, issued_at=local_time(0, 8, 50), power_mw=18.0)
    read.issue(1, issued_at=local_time(-1, 9, 50), power_mw=11.0)
    tomorrow_post_1530 = read.issue(1, issued_at=local_time(0, 11, 50), power_mw=16.0)

    today_online = read.forecast(0)
    tomorrow_online = read.forecast(1)
    all_saved = days_by_date(read)
    assert today_online["selection"]["forecast_id"] == today_intraday.pk
    assert [opt["forecast_id"] for opt in today_online["selection"]["options"]] == [
        today_intraday.pk,
        today_post_1530.pk,
        *[
            opt["forecast_id"]
            for opt in today_online["selection"]["options"]
            if opt["forecast_id"] not in {today_intraday.pk, today_post_1530.pk}
        ],
    ]
    assert datetime.fromisoformat(all_saved[local_day(0).isoformat()]["issue"]["slot_at"]) == (
        today_intraday.slot_at
    )
    assert tomorrow_online["selection"]["forecast_id"] == tomorrow_post_1530.pk
    assert datetime.fromisoformat(all_saved[local_day(1).isoformat()]["issue"]["slot_at"]) == (
        tomorrow_post_1530.slot_at
    )

    # (b) 15-minute unlicensed sibling plant without a plan on a mixed 7-day range (-7..-1)
    # where -1 is pending (forcing range to 60m): day -2 ranks at 15m everywhere (12:50 wins).
    sib_plant = sibling_plant(read.system)
    sib = replace(
        read,
        system=replace(read.system, region=sib_plant.region),
        plant=sib_plant,
        facts=enroll(read.system, sib_plant, monkeypatch),
    )
    sib.plant.forecast_interval_minutes = 15
    sib.plant.save(update_fields=("forecast_interval_minutes",))
    declare_initial_regime(
        sib.system.member,
        sib.plant,
        sib.system.region,
        InitialRegime(
            licence_kind=LicenceKind.UNLICENSED,
            seller=SellerKind.INCUMBENT_SUPPLIER,
            feeds_consumer_at_connection_point=False,
        ),
        local_day(-10),
        origin=RegimeOrigin.WORKSPACE,
    )
    config = sib.plant.current_configuration
    assert config is not None
    day_m2 = local_day(-2)
    start_m2, _ = local_day_bounds(day_m2, config.timezone)
    quarter = timedelta(minutes=15)
    rows = []
    for idx in range(96):
        hour_idx = idx // 4
        val = Decimal("0.002000") if 7 <= hour_idx < 18 else Decimal("0.000000")
        rows.append(
            ProductionObservation(
                plant=sib.plant,
                configuration=config,
                measurement_basis=config.measurement_basis,
                code_run=config.code_run,
                starts_at=start_m2 + idx * quarter,
                ends_at=start_m2 + (idx + 1) * quarter,
                energy_mwh=val,
                quality="valid",
                source="meter",
                recorded_by=sib.system.member,
            )
        )
    ProductionObservation.objects.bulk_create(rows)

    def make_q_issue(clock: time, pattern_kwh: tuple[float, float, float, float]) -> MethodIssue:
        slot = datetime.combine(local_day(-3), clock, zone)
        hourly_mwh = sum(pattern_kwh) / 1000.0
        issue = sib.issue(
            -2, issued_at=slot, power_mw=0.0, by_hour=dict.fromkeys(range(7, 18), hourly_mwh)
        )
        assert issue.payloads is not None
        hourly = deepcopy(issue.payloads["60"])
        q_payload = deepcopy(hourly)
        q_payload["resolution_minutes"] = 15
        q_payload["intervals"] = [
            {
                "start": (start_m2 + idx * quarter).isoformat(),
                "end": (start_m2 + (idx + 1) * quarter).isoformat(),
                "mean_power_mw": ((pattern_kwh[idx % 4] / 1000.0) * 4.0)
                if 7 <= (idx // 4) < 18
                else 0.0,
                "energy_mwh": (pattern_kwh[idx % 4] / 1000.0) if 7 <= (idx // 4) < 18 else 0.0,
                "partial_energy_mwh": (pattern_kwh[idx % 4] / 1000.0)
                if 7 <= (idx // 4) < 18
                else 0.0,
                "coverage_fraction": 1.0,
                "complete": True,
                "quality_flags": [],
            }
            for idx in range(96)
        ]
        stored_again(
            issue,
            payloads={"15": q_payload, "60": hourly},
            outage_scenarios={"15": None, "60": None},
        )
        return issue

    # 09:50: [3, 1, 3, 1] kWh -> quarter L1 = 4 kWh/h, hourly/day-total error = 0.
    make_q_issue(time(9, 50), (3.0, 1.0, 3.0, 1.0))
    # 12:50: [2.5, 2.5, 2.5, 2.5] kWh -> quarter L1 = 2 kWh/h, hourly/day-total error = 2 kWh/h.
    issue_1250 = make_q_issue(time(12, 50), (2.5, 2.5, 2.5, 2.5))

    online_m2 = sib.forecast(-2, resolution=15)
    saved_m2 = days_by_date(sib)[day_m2.isoformat()]
    single_m2 = sib.read("performance", start_date=day_m2.isoformat(), end_date=day_m2.isoformat())
    mixed_7d = sib.read(
        "performance",
        start_date=local_day(-7).isoformat(),
        end_date=local_day(-1).isoformat(),
    )
    assert single_m2["comparison_interval_minutes"] == 15
    assert mixed_7d["comparison_interval_minutes"] == 60
    [mixed_m2] = [d for d in mixed_7d["days"] if d["date"] == day_m2.isoformat()]
    assert online_m2["selection"]["forecast_id"] == issue_1250.pk
    assert datetime.fromisoformat(saved_m2["issue"]["slot_at"]) == issue_1250.slot_at
    assert datetime.fromisoformat(single_m2["days"][0]["forecast_slot_at"]) == issue_1250.slot_at
    assert datetime.fromisoformat(mixed_m2["forecast_slot_at"]) == issue_1250.slot_at
    # Mixed 60m display aggregates chosen 12:50 forecast to 60m (10 vs 8 kWh/h -> 2 kWh/h).
    assert mixed_m2["compared_intervals"] == 11
    assert mixed_m2["forecast_error_total_mwh"] == pytest.approx(0.022, abs=0.002)


def test_chosen_days_and_retrospective_day_edges(series_reads: SeriesReads) -> None:
    from pyracast.plants.issue_choice import (
        chosen_days,
        scored_day_actuals,
    )
    from pyracast.plants.production import NativeProductionDay

    read = series_reads
    today = local_day(0)
    yesterday = local_day(-1)
    assert chosen_days(read.plant, today, yesterday, now=NOW) == {}
    assert (
        chosen_days(read.plant, today, today, now=NOW, include_retrospective=True)[today].issue
        is None
    )
    assert (
        scored_day_actuals(
            NativeProductionDay(yesterday, (), None, False, ()),
            (),
            zone_name="Europe/Istanbul",
            resolution_minutes=60,
        )
        == {}
    )


def test_a_later_round_moves_the_page_and_never_what_scores_the_day(
    series_reads: SeriesReads, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(present_version, "ONE_REFERENCE_FROM", local_time(-10, 0, 0))
    read = series_reads
    for offset in (-2, -1):
        read.meter(offset, 40)
    morning = read.issue(-1, issued_at=local_time(-2, 8, 40), power_mw=20)
    later = read.issue(-1, issued_at=local_time(-2, 10, 45), power_mw=40)
    alone = read.issue(-2, issued_at=local_time(-3, 10, 45), power_mw=40)
    today = [read.issue(0, issued_at=local_time(-1, *clock)) for clock in ((8, 40), (10, 45))]

    assert read.forecast(0)["selection"]["forecast_id"] == today[1].pk
    for mode in ("auto", "best"):
        shown = read.forecast(-1, selection_mode=mode)["selection"]
        assert shown["forecast_id"] == morning.pk
        assert [option["forecast_id"] for option in shown["options"]] == [later.pk, morning.pk]
    assert read.forecast(-1, forecast_id=later.pk)["selection"]["forecast_id"] == later.pk
    assert read.forecast(-2)["selection"]["forecast_id"] is None

    missing, scored = read.compare(-2, -1)
    assert missing["reason"] == "forecast_not_available"
    assert datetime.fromisoformat(scored["forecast_slot_at"]) == morning.slot_at
    chosen = read.compare(-2, -1, forecast_time="10:45")
    assert [datetime.fromisoformat(day["forecast_slot_at"]) for day in chosen] == [
        alone.slot_at,
        later.slot_at,
    ]

    noon = {local_day(offset): local_time(offset - 1, 12, 0) for offset in (-2, -1)}
    for zone in ("UTC", ISTANBUL_ZONE):
        with timezone.override(zone):
            counted = issued_forecasts.day_ahead_issues(read.plant.pk, noon)
            offered = issued_forecasts.issue_options(
                read.plant.pk, list(noon), known_by=NOW, today=local_day(0)
            )
        assert {day: row.pk for day, row in counted.items()} == {local_day(-1): morning.pk}
        assert [option.of_the_morning for option in offered.by_day[local_day(-1)]] == [False, True]


def test_an_unfinished_update_of_a_later_round_leaves_the_morning_its_own(
    series_reads: SeriesReads, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(present_version, "ONE_REFERENCE_FROM", local_time(-10, 0, 0))
    read = series_reads
    read.meter(-1, 40)
    morning = read.issue(-1, issued_at=local_time(-2, 8, 40), power_mw=20)
    later = read.issue(-1, issued_at=local_time(-2, 10, 45), power_mw=40)
    updated = lowered_version(morning, local_time(-1, 9, 0))
    ForecastUpdateState.objects.create(
        plant=read.plant,
        reference_at=later.reference_at,
        slot_at=later.slot_at,
        call_scope=ForecastUpdateCallScope.AHEAD,
        lane=ForecastUpdateLane.BACKGROUND,
        priority_band=2,
        focus_date=later.target_date,
        automatic_candidate=True,
        target_call_fingerprint=updated.call_fingerprint,
        due_since=updated.committed_at,
        status=ForecastUpdateStatus.PENDING,
        available_at=updated.committed_at,
    )

    options = issued_forecasts.issue_options(
        read.plant.pk, [local_day(-1)], known_by=NOW, today=local_day(0)
    ).by_day[local_day(-1)]

    assert [(option.forecast_id, option.version_id) for option in options] == [
        (later.pk, None),
        (morning.pk, updated.pk),
    ]


def test_a_plan_day_with_only_a_later_round_has_no_forecast_before_the_deadline(
    series_reads: SeriesReads, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(present_version, "ONE_REFERENCE_FROM", local_time(-10, 0, 0))
    read = series_reads
    official_mapping(read, MeasurementBasis.NET_EXPORT)
    read.meter(-1, 40)
    read.issue(-1, issued_at=local_time(-2, 10, 45))
    read.issue(-1, slot_at=local_time(-2, 8, 40), issued_at=local_time(-2, 16, 0))

    [day] = read.compare(-1, -1)

    assert day["reason"] == "no_forecast_before_1530"
