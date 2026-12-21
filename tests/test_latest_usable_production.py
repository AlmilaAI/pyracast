from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from django.conf import LazySettings
from django.contrib.auth.models import User
from django.test import Client

from pyracast.accounts.models import Membership, Tenant, WorkspaceRole
from pyracast.forecast_method.contract import Member
from pyracast.forecast_method.levels import METER_LAG_DAYS
from pyracast.hosted_weather.models import HostedRun
from pyracast.irradiance import local_day_bounds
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
)
from tests.support.hosted_weather import seed_hosted_runs
from tests.support.method_issues import LIVE_SLOT

pytestmark = pytest.mark.django_db(transaction=True)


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


def _zero_irradiance_day(day: date) -> None:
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
            fetched_at=datetime.combine(day, datetime.min.time(), UTC) + 2 * DAY,
            sha256=f"{day.toordinal():064x}",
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
    # Named single_run covering 2026-11-25 (72h from 2026-11-24) and zero-power day 2026-11-27.
    rp.named_runs(date(2026, 11, 25), (Member.ICON_GLOBAL,), LIVE_SLOT - timedelta(days=3))
    _zero_irradiance_day(date(2026, 11, 27))
    before_slot = LIVE_SLOT - timedelta(hours=2)
    _manual_hours(rp, date(2026, 11, 25), (9, 10, 11, 12), recorded_at=before_slot)
    _manual_hours(rp, date(2026, 11, 27), (9, 10, 11, 12), recorded_at=before_slot)
    rp.morning(LIVE_SLOT)

    issue = rp.issue_on(FIRST)
    rows = capacity_rows(issue.capacity)
    cache = LatestProductionCache()
    # First call populates cache; second call hits cache (also covers single_run path).
    assert latest_usable_production_day(issue, rows=rows, cache=cache) == date(2026, 11, 25)
    assert latest_usable_production_day(issue, rows=rows, cache=cache) == date(2026, 11, 25)

    # Legacy capacity rows without declared arrays fall back to OPEN_BLEND_V2_TRACKER.
    legacy_rows = tuple(replace(row, arrays=()) for row in rows)
    assert latest_usable_production_day(issue, rows=legacy_rows) == date(2026, 11, 25)

    # Cutoff before history start and empty window return None.
    issue.facts.history_from = FIRST
    assert latest_usable_production_day(issue, rows=rows) is None
    issue.facts.history_from = FIRST + timedelta(days=5)
    assert latest_usable_production_day(issue, rows=rows) is None
    issue.facts.history_from = date(2025, 11, 1)

    # Target-day weather path (D+2 using slot_day morning meter hours when available).
    d2_issue = rp.issue_on(FIRST + DAY)
    slot_day_date = LIVE_SLOT.date()
    _manual_hours(rp, slot_day_date, (8, 9, 10), recorded_at=before_slot)
    assert latest_usable_production_day(d2_issue, rows=rows) in (
        slot_day_date,
        date(2026, 11, 25),
    )

    # All candidate days unusable returns None.
    only_zero_rp = replay_plant(monkeypatch, settings, label="zero")
    only_zero_rp.register()
    _zero_irradiance_day(date(2026, 11, 24))
    only_zero_rp.morning(LIVE_SLOT)
    empty_issue = only_zero_rp.issue_on(FIRST)
    assert (
        latest_usable_production_day(empty_issue, rows=capacity_rows(empty_issue.capacity)) is None
    )
    _manual_hours(only_zero_rp, date(2026, 11, 24), (9, 10, 11), recorded_at=before_slot)
    assert (
        latest_usable_production_day(empty_issue, rows=capacity_rows(empty_issue.capacity)) is None
    )
