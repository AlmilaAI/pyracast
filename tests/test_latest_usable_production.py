from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from django.conf import LazySettings
from django.contrib.auth.models import User
from django.db import connection
from django.test import Client

from pyracast.accounts.models import Membership, Tenant, WorkspaceRole
from pyracast.forecast_method.contract import Member
from pyracast.forecast_method.levels import METER_LAG_DAYS
from pyracast.hosted_weather.models import HostedRun
from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts import issue_basis
from pyracast.method_forecasts.forecast_update_reconcile import reconcile_forecast_updates
from pyracast.method_forecasts.forecast_update_runtime import deliver_forecast_update
from pyracast.plants.models import (
    ForecastUpdateState,
    MethodIssueVersion,
    ProductionObservation,
)
from tests.support.forecast_replay import (
    DAY,
    FIRST,
    HOUR,
    ReplayPlant,
    fixed_history,
    local_hour,
    replay_plant,
    without_reconcile_time_budget,
)
from tests.support.hosted_weather import seed_hosted_runs
from tests.support.method_issues import LIVE_SLOT
from tests.support.production_changes import edit, revert_token, write

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture(autouse=True)
def _hold_reconcile_time_budget() -> Iterator[None]:
    with without_reconcile_time_budget():
        yield


def _api_get(
    rp: ReplayPlant, path: str, query: dict[str, str] | None = None, *, user: User | None = None
) -> tuple[int, dict[str, Any]]:
    client = Client()
    client.force_login(user or rp.system.member)
    base = f"/api/tenants/{rp.system.tenant.pk}/regions/{rp.system.region.pk}/plants/{rp.plant.pk}"
    response = client.get(f"{base}/{path}", query or {})
    return response.status_code, dict(response.json()) if response.content else {}


def _manual_hours(
    rp: ReplayPlant,
    day: date,
    hours: tuple[int, ...],
    *,
    recorded_at: datetime,
    duration_minutes: int = 60,
    energy_mwh: Decimal = Decimal("15.0"),
) -> None:
    start, _ = local_day_bounds(day, rp.configuration.timezone)
    length = timedelta(minutes=duration_minutes)
    ProductionObservation.objects.bulk_create(
        ProductionObservation(
            plant=rp.plant,
            configuration=rp.configuration,
            measurement_basis=rp.configuration.measurement_basis,
            code_run=rp.configuration.code_run,
            starts_at=start + hour * HOUR,
            ends_at=start + hour * HOUR + length,
            energy_mwh=energy_mwh,
            recorded_by=rp.system.member,
            source="manual",
            created_at=recorded_at,
        )
        for hour in hours
    )


def _zero_irradiance_day(day: date, *, fetched_at: datetime | None = None) -> None:
    seed_hosted_runs(
        HostedRun(
            model=member.value,
            kind="fixed_24h",
            first_hour=datetime.combine(day, datetime.min.time(), UTC),
            hour_count=24,
            latitude=39,
            longitude=35,
            mode="paid",
            cell_latitude=39,
            cell_longitude=35,
            elevation_m=1000,
            ghi=[0.0] * 24,
            dni=[0.0] * 24,
            dhi=[0.0] * 24,
            temperature_2m=[15.0] * 24,
            wind_speed_10m=[2.0] * 24,
            request={},
            fetched_at=fetched_at
            or datetime.combine(day, datetime.min.time(), UTC) + timedelta(hours=1),
            sha256=f"{day.toordinal():064x}",
        )
        for member in Member
    )


def _sparse_irradiance_day(day: date) -> None:
    # Only two daylight hours carry finite irradiance (< MIN_DAY_HOURS=3), so RunSummary.usable()
    # filters the member out before loading HostedRun value arrays.
    ghi: list[float | None] = [None] * 24
    dni: list[float | None] = [None] * 24
    dhi: list[float | None] = [None] * 24
    temp: list[float | None] = [None] * 24
    wind: list[float | None] = [None] * 24
    for hour in (8, 9):
        ghi[hour] = 400.0
        dni[hour] = 500.0
        dhi[hour] = 100.0
        temp[hour] = 15.0
        wind[hour] = 2.0
    seed_hosted_runs(
        HostedRun(
            model=member.value,
            kind="fixed_24h",
            first_hour=datetime.combine(day, datetime.min.time(), UTC),
            hour_count=24,
            latitude=39,
            longitude=35,
            mode="paid",
            cell_latitude=39,
            cell_longitude=35,
            elevation_m=1000,
            ghi=ghi,
            dni=dni,
            dhi=dhi,
            temperature_2m=temp,
            wind_speed_10m=wind,
            request={},
            fetched_at=datetime.combine(day, datetime.min.time(), UTC) + timedelta(hours=1),
            sha256=f"{day.toordinal() + 10000:064x}",
        )
        for member in Member
    )


def test_warning_threshold_matches_levels_meter_lag_plus_three_days() -> None:
    assert METER_LAG_DAYS == 2
    assert METER_LAG_DAYS + 3 == 5


def test_forecast_and_saved_days_report_latest_usable_production_day_from_issue_inputs(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    rp = replay_plant(monkeypatch, settings)
    rp.register()
    fixed_history(date(2026, 11, 20), 8)
    for day in (date(2026, 11, 24), date(2026, 11, 25)):
        rp.meters(day, kind="realtime_generation", value="20")
    rp.morning(LIVE_SLOT)

    rp.at(LIVE_SLOT + timedelta(hours=1))
    status, forecast = _api_get(rp, "forecast/", {"date": FIRST.isoformat()})
    assert status == 200
    assert forecast["forecast_basis"] is not None
    assert forecast["forecast_basis"]["history_through"] == "2026-11-27"
    assert forecast["forecast_basis"]["latest_usable_production_day"] == "2026-11-25"

    status, days = _api_get(rp, "days/")
    assert status == 200
    saved = next(day for day in days["forecast"] if day["date"] == FIRST.isoformat())
    assert saved["forecast_basis"] is not None
    assert saved["forecast_basis"]["latest_usable_production_day"] == "2026-11-25"

    # Uploading a full valid day AFTER the forecast was issued must NOT change the displayed issue.
    _manual_hours(
        rp,
        date(2026, 11, 27),
        tuple(range(24)),
        recorded_at=LIVE_SLOT + timedelta(minutes=30),
    )
    status, after_upload = _api_get(rp, "forecast/", {"date": FIRST.isoformat()})
    assert status == 200
    assert after_upload["forecast_basis"]["latest_usable_production_day"] == "2026-11-25"

    status, days_after = _api_get(rp, "days/")
    assert status == 200
    saved_after = next(day for day in days_after["forecast"] if day["date"] == FIRST.isoformat())
    assert saved_after["forecast_basis"]["latest_usable_production_day"] == "2026-11-25"


def test_incomplete_subthreshold_excluded_and_zero_power_days_are_skipped(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    rp = replay_plant(monkeypatch, settings)
    rp.register()
    # 2026-11-23..2026-11-26 have positive irradiance; 2026-11-27 has zero irradiance (zero power).
    fixed_history(date(2026, 11, 23), 4)
    _zero_irradiance_day(date(2026, 11, 27))
    before_slot = LIVE_SLOT - timedelta(hours=2)

    # 2026-11-23: valid usable day (5 midday hours) -> must be chosen.
    _manual_hours(rp, date(2026, 11, 23), (9, 10, 11, 12, 13), recorded_at=before_slot)
    # 2026-11-24: one 15-minute interval only (incomplete UTC hour) -> ignored.
    _manual_hours(rp, date(2026, 11, 24), (11,), recorded_at=before_slot, duration_minutes=15)
    # 2026-11-25: only 2 complete daylight hours (< MIN_DAY_HOURS=3) -> ignored.
    _manual_hours(rp, date(2026, 11, 25), (11, 12), recorded_at=before_slot)
    # 2026-11-26: 4 night hours + 3 daylight hours covered by a full stop -> ignored.
    _manual_hours(rp, date(2026, 11, 26), (0, 1, 2, 3, 10, 11, 12), recorded_at=before_slot)
    rp.outage(
        local_hour(date(2026, 11, 26), 9),
        local_hour(date(2026, 11, 26), 14),
        recorded_at=before_slot,
        effect="plant_stopped",
    )
    # 2026-11-27: 5 complete daylight meter hours, but modeled weather power is 0 -> ignored.
    _manual_hours(rp, date(2026, 11, 27), (9, 10, 11, 12, 13), recorded_at=before_slot)

    rp.morning(LIVE_SLOT)
    rp.at(LIVE_SLOT + timedelta(hours=1))
    status, forecast = _api_get(rp, "forecast/", {"date": FIRST.isoformat()})
    assert status == 200
    assert forecast["forecast_basis"] is not None
    assert forecast["forecast_basis"]["latest_usable_production_day"] == "2026-11-23"


def test_issue_version_uses_its_own_recorded_inputs_for_latest_usable_production_day(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    rp = replay_plant(monkeypatch, settings)
    rp.register()
    fixed_history(date(2026, 11, 23), 5)
    before_slot = LIVE_SLOT - timedelta(hours=2)
    _manual_hours(rp, date(2026, 11, 25), (9, 10, 11, 12, 13), recorded_at=before_slot)
    _manual_hours(rp, date(2026, 11, 26), (9, 10, 11, 12, 13), recorded_at=before_slot)
    rp.morning(LIVE_SLOT)

    # Record a full stop covering 2026-11-26 AFTER the morning issue so the updated version
    # excludes 2026-11-26 from its meter inputs while the as-issued issue still includes it.
    after_slot = LIVE_SLOT + timedelta(hours=1)
    rp.outage(
        local_hour(date(2026, 11, 26), 0),
        local_hour(date(2026, 11, 27), 0),
        recorded_at=after_slot,
        effect="plant_stopped",
    )
    rp.at(after_slot + timedelta(seconds=10))
    reconcile_forecast_updates(now=after_slot + timedelta(seconds=10))
    for state in ForecastUpdateState.objects.filter(plant=rp.plant):
        deliver_forecast_update(state.pk, bypass_admission=True)

    assert MethodIssueVersion.objects.filter(plant=rp.plant, issue__target_date=FIRST).exists()

    rp.at(after_slot + timedelta(minutes=5))
    status, current = _api_get(rp, "forecast/", {"date": FIRST.isoformat()})
    assert status == 200
    assert current["forecast_basis"]["latest_usable_production_day"] == "2026-11-25"

    status, as_issued = _api_get(rp, "forecast/", {"date": FIRST.isoformat(), "as_issued": "true"})
    assert status == 200
    assert as_issued["forecast_basis"]["latest_usable_production_day"] == "2026-11-26"

    # Legacy issues without a complete pre-exclusion meter pin must merge original stop revisions
    # when reading a MethodIssueVersion (even when the version's own revision list is empty).
    from copy import copy

    from pyracast.method_forecasts.latest_production import latest_usable_production_day
    from pyracast.plants.capacity import capacity_rows
    from pyracast.plants.measurement_policy import LEGACY_MEASUREMENT_POLICY

    issue = rp.issue_on(FIRST)
    version = MethodIssueVersion.objects.get(plant=rp.plant, issue=issue)
    legacy_issue = copy(issue)
    legacy_issue.inputs = {
        **issue.inputs,
        "measurement_selection_policy": LEGACY_MEASUREMENT_POLICY,
        "incident_revision_ids": list(version.incident_revision_ids),
    }
    legacy_version = copy(version)
    legacy_version.incident_revision_ids = []
    assert latest_usable_production_day(
        legacy_issue, version=legacy_version, rows=capacity_rows(version.capacity)
    ) == date(2026, 11, 25)


def test_latest_usable_production_respects_roles_and_tenant_isolation(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    rp = replay_plant(monkeypatch, settings)
    rp.register()
    fixed_history(date(2026, 11, 24), 4)
    rp.meters(date(2026, 11, 25), kind="realtime_generation", value="20")
    rp.morning(LIVE_SLOT)

    viewer = User.objects.create_user(username="viewer_latest_prod")
    Membership.objects.create(user=viewer, tenant=rp.system.tenant, role=WorkspaceRole.VIEWER)
    other_tenant = Tenant.objects.create(name="Other Workspace")
    outsider = User.objects.create_user(username="outsider_latest_prod")
    Membership.objects.create(user=outsider, tenant=other_tenant, role=WorkspaceRole.ADMIN)

    rp.at(LIVE_SLOT + timedelta(hours=1))
    status, viewer_forecast = _api_get(rp, "forecast/", {"date": FIRST.isoformat()}, user=viewer)
    assert status == 200
    assert viewer_forecast["forecast_basis"]["latest_usable_production_day"] == "2026-11-25"

    outsider_status, _ = _api_get(rp, "forecast/", {"date": FIRST.isoformat()}, user=outsider)
    assert outsider_status == 403


def test_single_run_target_day_legacy_and_edge_cases_for_latest_usable_production(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    from dataclasses import replace

    from pyracast.method_forecasts.latest_production import (
        LatestProductionCache,
        _used_members,
        latest_usable_production_day,
    )
    from pyracast.plants.capacity import capacity_rows

    assert _used_members("not-a-dict") == ()
    assert _used_members({"members": ["unknown_member", 123, Member.ICON_GLOBAL.value]}) == (
        Member.ICON_GLOBAL,
    )

    rp = replay_plant(monkeypatch, settings)
    rp.register()
    # Named single_run covering 2026-11-20 (multi-window step), sparse weather on 2026-11-25,
    # and zero-power day on 2026-11-27.
    rp.named_runs(date(2026, 11, 20), (Member.ICON_GLOBAL,), LIVE_SLOT - timedelta(days=9))
    _sparse_irradiance_day(date(2026, 11, 25))
    _zero_irradiance_day(date(2026, 11, 27))
    before_slot = LIVE_SLOT - timedelta(hours=2)
    _manual_hours(rp, date(2026, 11, 20), (9, 10, 11, 12), recorded_at=before_slot)
    _manual_hours(rp, date(2026, 11, 25), (9, 10, 11, 12), recorded_at=before_slot)
    _manual_hours(rp, date(2026, 11, 27), (9, 10, 11, 12), recorded_at=before_slot)
    rp.morning(LIVE_SLOT)

    issue = rp.issue_on(FIRST)
    rows = capacity_rows(issue.capacity)
    cache = LatestProductionCache()
    # First call populates cache across multiple windows; second call hits cache (single_run path).
    assert latest_usable_production_day(issue, rows=rows, cache=cache) == date(2026, 11, 20)
    assert latest_usable_production_day(issue, rows=rows, cache=cache) == date(2026, 11, 20)

    # Legacy capacity rows without declared arrays fall back to OPEN_BLEND_V2_TRACKER.
    legacy_rows = tuple(replace(row, arrays=()) for row in rows)
    assert latest_usable_production_day(issue, rows=legacy_rows) == date(2026, 11, 20)

    # Cutoff before history start (FIRST - 1 > FIRST - 2) and empty window (FIRST + 5) return None.
    issue.facts.history_from = FIRST - DAY
    assert latest_usable_production_day(issue, rows=rows) is None
    issue.facts.history_from = FIRST
    assert latest_usable_production_day(issue, rows=rows) is None
    issue.facts.history_from = date(2025, 11, 1)

    # D+2 issue with observations present before issuance reports one exact day, and rows
    # inserted after issuance do not change the recorded answer.
    d2_issue = rp.issue_on(FIRST + DAY)
    assert latest_usable_production_day(d2_issue, rows=rows) == date(2026, 11, 20)
    fixed_history(date(2026, 11, 26), 1)
    _manual_hours(
        rp, date(2026, 11, 26), (9, 10, 11, 12), recorded_at=LIVE_SLOT + timedelta(minutes=1)
    )
    assert latest_usable_production_day(d2_issue, rows=rows) == date(2026, 11, 20)

    # All candidate days unusable (zero irradiance and missing weather) returns None.
    only_zero_rp = replay_plant(monkeypatch, settings, label="zero")
    only_zero_rp.register()
    _zero_irradiance_day(date(2026, 11, 24))
    _manual_hours(only_zero_rp, date(2026, 11, 24), (9, 10, 11), recorded_at=before_slot)
    only_zero_rp.morning(LIVE_SLOT)
    empty_issue = only_zero_rp.issue_on(FIRST)
    assert (
        latest_usable_production_day(empty_issue, rows=capacity_rows(empty_issue.capacity)) is None
    )


def _count_weather_queries(
    run: Callable[[], tuple[int, dict[str, Any]]],
) -> tuple[int, dict[str, Any], int]:
    weather_queries = 0

    def watch(
        execute: Callable[..., Any],
        sql: str,
        params: Any,
        many: bool,
        context: dict[str, Any],
    ) -> Any:
        nonlocal weather_queries
        if "hosted_weather_hostedrun" in sql:
            weather_queries += 1
        return execute(sql, params, many, context)

    with connection.execute_wrapper(watch):
        status, payload = run()
    return status, payload, weather_queries


def test_kept_day_is_what_a_new_calculation_gives_after_readings_change(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    rp = replay_plant(monkeypatch, settings)
    rp.register()
    fixed_history(date(2026, 11, 20), 8)
    before_slot = LIVE_SLOT - timedelta(hours=2)
    rp.at(before_slot)

    rp.meters(date(2026, 11, 23), kind="realtime_generation", value="18", collected_at=before_slot)
    corrected_slots = tuple(local_hour(date(2026, 11, 24), hour) for hour in (9, 10, 11, 12))
    corrected_ids = write(
        rp.system,
        rp.plant,
        [edit(slot, Decimal("15.0")) for slot in corrected_slots],
    )["ids"]
    withdrawn_slots = tuple(local_hour(date(2026, 11, 25), hour) for hour in (9, 10, 11, 12))
    withdrawn_ids = write(
        rp.system,
        rp.plant,
        [edit(slot, Decimal("16.0")) for slot in withdrawn_slots],
    )["ids"]

    rp.morning(LIVE_SLOT)

    rp.at(LIVE_SLOT + timedelta(hours=1))
    status, first_days, first_weather_queries = _count_weather_queries(
        lambda: _api_get(rp, "days/")
    )
    assert status == 200
    assert first_weather_queries > 0
    first_latest = {
        day["date"]: day["forecast_basis"]["latest_usable_production_day"]
        for day in first_days["forecast"]
        if day["forecast_basis"] is not None
    }
    assert first_latest[FIRST.isoformat()] == "2026-11-25"

    # After the first read: withdraw 2026-11-25 manual readings, correct 2026-11-24 manual readings,
    # add late manual readings on 2026-11-26, and land better settlement snapshots late.
    after_read = LIVE_SLOT + timedelta(hours=2)
    rp.at(after_read)
    write(
        rp.system,
        rp.plant,
        [
            edit(
                slot,
                revision_id=rev,
                action="revert",
                expected_revert_token=revert_token(rp.plant, slot),
            )
            for slot, rev in zip(withdrawn_slots, withdrawn_ids, strict=True)
        ],
    )
    write(
        rp.system,
        rp.plant,
        [
            edit(slot, Decimal("18.5"), revision_id=rev)
            for slot, rev in zip(corrected_slots, corrected_ids, strict=True)
        ],
    )
    write(
        rp.system,
        rp.plant,
        [edit(local_hour(date(2026, 11, 26), hour), Decimal("17.0")) for hour in (9, 10, 11, 12)],
    )
    rp.meters(date(2026, 11, 23), kind="settlement_injection", value="20", collected_at=after_read)
    rp.meters(date(2026, 11, 26), kind="settlement_injection", value="21", collected_at=after_read)

    status, cached_days, cached_weather_queries = _count_weather_queries(
        lambda: _api_get(rp, "days/")
    )
    assert status == 200
    assert cached_weather_queries == 0
    assert cached_days["forecast"] == first_days["forecast"]

    # The forecast page shares the same kept answer without touching weather runs.
    status, cached_forecast, forecast_weather_queries = _count_weather_queries(
        lambda: _api_get(rp, "forecast/", {"date": FIRST.isoformat()})
    )
    assert status == 200
    assert forecast_weather_queries == 0
    assert cached_forecast["forecast_basis"]["latest_usable_production_day"] == "2026-11-25"

    issue_basis._latest_days.clear()
    status, recalculated_days, recalc_weather_queries = _count_weather_queries(
        lambda: _api_get(rp, "days/")
    )
    assert status == 200
    assert recalc_weather_queries > 0
    assert recalculated_days["forecast"] == first_days["forecast"]


def test_kept_days_stop_at_their_limit(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    rp = replay_plant(monkeypatch, settings)
    rp.register()
    fixed_history(date(2026, 11, 20), 8)
    rp.meters(date(2026, 11, 25), kind="realtime_generation", value="20")
    rp.morning(LIVE_SLOT)
    rp.at(LIVE_SLOT + timedelta(hours=1))
    monkeypatch.setattr(issue_basis, "_KEPT_LATEST_DAYS", 2)

    status, days = _api_get(rp, "days/")

    assert status == 200
    assert sum(day["forecast_basis"] is not None for day in days["forecast"]) > 2
    assert len(issue_basis._latest_days) == 2


def test_saved_days_read_bounds_queries_and_rows_with_year_of_quarter_hour_production(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    rp = replay_plant(monkeypatch, settings)
    rp.register()
    first_history_day = date(2025, 11, 28)
    fixed_history(first_history_day, 365)

    # Seed a full year (365 days x 96 = 35,040 rows) of 15-minute manual production observations
    # recorded before the issued mornings so every morning call has a full year of history.
    recorded_at = LIVE_SLOT - 10 * DAY
    quarter = timedelta(minutes=15)
    start_utc, _ = local_day_bounds(first_history_day, rp.configuration.timezone)
    observations = [
        ProductionObservation(
            plant=rp.plant,
            configuration=rp.configuration,
            measurement_basis=rp.configuration.measurement_basis,
            code_run=rp.configuration.code_run,
            starts_at=start_utc + index * quarter,
            ends_at=start_utc + (index + 1) * quarter,
            energy_mwh=Decimal("3.75"),
            recorded_by=rp.system.member,
            source="manual",
            created_at=recorded_at,
        )
        for index in range(365 * 96)
    ]
    ProductionObservation.objects.bulk_create(observations, batch_size=5000)
    assert ProductionObservation.objects.filter(plant=rp.plant).count() == 365 * 96

    # Issue four consecutive mornings so GET /days/ spans multiple saved days with distinct cutoffs
    # and realistic pinned weather_ids across the full year.
    for offset in (3, 2, 1, 0):
        rp.morning(LIVE_SLOT - offset * DAY)

    rp.at(LIVE_SLOT + timedelta(hours=1))
    query_count = 0
    observation_rows = 0
    weather_rows = 0

    def count_reads(
        execute: Callable[..., Any],
        sql: str,
        params: Any,
        many: bool,
        context: dict[str, Any],
    ) -> Any:
        nonlocal query_count, observation_rows, weather_rows
        result = execute(sql, params, many, context)
        cursor = context["cursor"]
        rows = max(cursor.rowcount, 0)
        query_count += 1
        if "plants_productionobservation" in sql:
            observation_rows += rows
        if "hosted_weather_hostedrun" in sql:
            weather_rows += rows
        return result

    with connection.execute_wrapper(count_reads):
        status, days = _api_get(rp, "days/")

    assert status == 200
    saved_by_date = {day["date"]: day for day in days["forecast"]}
    assert saved_by_date[FIRST.isoformat()]["forecast_basis"]["latest_usable_production_day"] == (
        "2026-11-27"
    )
    assert (
        saved_by_date[(FIRST - DAY).isoformat()]["forecast_basis"]["latest_usable_production_day"]
        == "2026-11-26"
    )
    assert query_count <= 95
    # Four distinct cutoffs x bounded newest-first windows plus plant_days' 30-day production slice
    # (2,880 rows) stays far below even one full-year scan (35,040 rows; 177,504 before bounding).
    assert observation_rows <= 4_500
    assert weather_rows <= 250
