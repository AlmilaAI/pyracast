from collections.abc import Iterator
from datetime import date, datetime, timedelta
from io import BytesIO
from typing import Any
from unittest.mock import patch

import pytest
from django.conf import LazySettings
from django.test import Client
from openpyxl import load_workbook

from pyracast.epias import TIMEZONE as MARKET_ZONE
from pyracast.forecast_method.contract import Member
from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts.forecast_update_reconcile import reconcile_forecast_updates
from pyracast.method_forecasts.forecast_update_runtime import deliver_forecast_update
from pyracast.plants.issued_forecasts import issue_options
from pyracast.plants.models import (
    ForecastUpdateState,
    LicenceKind,
    MethodIssue,
    MethodIssueVersion,
    RegimeOrigin,
    SellerKind,
)
from pyracast.plants.regime import InitialRegime, declare_initial_regime
from tests.support.forecast_replay import (
    FIRST,
    ReplayPlant,
    hourly_method,
    replay_plant,
    without_reconcile_time_budget,
)
from tests.support.method_issues import LIVE_SLOT, VERSION
from tests.support.plant_capacity import CapacitySite

HISTORY_DAYS = (date(2026, 11, 25), date(2026, 11, 26), date(2026, 11, 27))

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture(autouse=True)
def _hold_reconcile_time_budget() -> Iterator[None]:
    with without_reconcile_time_budget():
        yield


def _make_two_candidates(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> tuple[ReplayPlant, date, MethodIssue, MethodIssue]:
    rp = replay_plant(monkeypatch, settings)
    rp.register()
    target = FIRST + timedelta(days=1)  # 2026-11-30
    slot_a = LIVE_SLOT  # 2026-11-28 05:40 UTC -> D+2 = target
    slot_b = LIVE_SLOT + timedelta(days=1)  # 2026-11-29 05:40 UTC -> D+1 = target
    for day in (*HISTORY_DAYS, date(2026, 11, 28)):
        rp.meters(
            day, kind="realtime_generation", value="20", collected_at=slot_a - timedelta(hours=1)
        )
    rp.named_runs(FIRST, (Member.ICON_GLOBAL, Member.GFS), slot_a - timedelta(hours=1))
    rp.named_runs(target, (Member.ICON_GLOBAL, Member.GFS), slot_a - timedelta(hours=1))
    rp.named_runs(
        target + timedelta(days=1), (Member.ICON_GLOBAL, Member.GFS), slot_b - timedelta(hours=1)
    )
    rp.morning(slot_a)
    rp.morning(slot_b)
    issue_a = MethodIssue.objects.get(plant=rp.plant, target_date=target, slot_at=slot_a)
    issue_b = MethodIssue.objects.get(plant=rp.plant, target_date=target, slot_at=slot_b)
    return rp, target, issue_a, issue_b


@pytest.mark.parametrize("failing", ["standing", "older"])
def test_a_failed_update_never_hands_the_day_to_another_forecast(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings, failing: str
) -> None:
    rp, target, older, standing = _make_two_candidates(monkeypatch, settings)
    rp.meters(target, kind="realtime_generation", value="25")
    now = LIVE_SLOT + timedelta(days=5)
    start, _ = local_day_bounds(FIRST, rp.system.region.timezone)
    rows = ForecastUpdateState.objects.filter(plant=rp.plant, call_scope="ahead")
    rp.outage(start, None, recorded_at=now, effect="reduced_capacity", panels_mw=60)
    reconcile_forecast_updates(now)
    for row in rows:
        deliver_forecast_update(row.pk, bypass_admission=True)
    assert MethodIssueVersion.objects.filter(issue__in=[older, standing]).count() == 2

    now += timedelta(minutes=1)
    rp.outage(start, None, recorded_at=now, effect="reduced_capacity", panels_mw=45)
    reconcile_forecast_updates(now)
    rp.issue_with(hourly_method(VERSION, None, share=0.25))
    done, left = (older, standing) if failing == "standing" else (standing, older)
    deliver_forecast_update(rows.get(slot_at=done.slot_at).pk, bypass_admission=True)
    exhausted = rows.get(slot_at=left.slot_at)
    with patch("pyracast.method_forecasts.issue.forecast", side_effect=TimeoutError):
        for _ in range(5):
            rp.at(now)
            deliver_forecast_update(exhausted.pk, bypass_admission=True)
            exhausted.refresh_from_db()
            now = exhausted.available_at
    assert exhausted.status == "failed"

    newest = {
        issue.pk: MethodIssueVersion.objects.filter(issue=issue).latest("version_number")
        for issue in (older, standing)
    }
    assert (newest[done.pk].version_number, newest[left.pk].version_number) == (2, 1)
    options = issue_options(rp.plant.pk, [target], known_by=now, today=now.date()).by_day[target]
    assert [(option.forecast_id, option.version_id) for option in options] == [
        (standing.pk, newest[standing.pk].pk),
        (older.pk, newest[older.pk].pk),
    ]

    client = Client()
    client.force_login(rp.system.member)
    base = f"/api/tenants/{rp.system.tenant.pk}/regions/{rp.system.region.pk}/plants/{rp.plant.pk}"
    query = {"start_date": target.isoformat(), "end_date": target.isoformat()}
    [day] = client.get(f"{base}/performance/", query).json()["days"]
    assert datetime.fromisoformat(day["forecast_slot_at"]) == standing.slot_at
    forecast = client.get(f"{base}/forecast/", {"date": target.isoformat()}).json()
    assert forecast["selection"]["forecast_id"] == standing.pk
    if failing == "standing":
        assert day["forecast_update_state"] == "failed"
        assert day["reason"] == "forecast_update_failed"
        assert all(hour["forecast_energy_mwh"] is None for hour in day["hours"])
        return

    payload = newest[standing.pk].payloads["60"]
    stored = {
        datetime.fromisoformat(row["start"]): row["energy_mwh"] for row in payload["intervals"]
    }
    assert forecast["result"]["energy_mwh"] == pytest.approx(payload["energy_mwh"])
    shown = {
        datetime.fromisoformat(hour["start"]): hour["forecast_energy_mwh"] for hour in day["hours"]
    }
    assert shown == {start: pytest.approx(stored[start], abs=1e-3) for start in shown}
    export = client.get(f"{base}/performance/export/", query)
    workbook = load_workbook(BytesIO(export.content))
    try:
        cells = [row[4] for row in workbook["Hours"].iter_rows(min_row=2, values_only=True)]
    finally:
        workbook.close()
    assert cells == [pytest.approx(energy, abs=1e-3) for energy in shown.values()]


@pytest.mark.parametrize("gate", ["plan", "intraday"])
def test_a_corrected_capacity_changes_the_figure_of_a_past_day_and_never_its_round(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings, gate: str
) -> None:
    rp, target, *_ = _make_two_candidates(monkeypatch, settings)
    in_daylight = LIVE_SLOT + timedelta(days=2)
    # Each round holds its own share of the plant's limit, before and after an update.
    share = {LIVE_SLOT: 0.75, LIVE_SLOT + timedelta(days=1): 1.0, in_daylight: 0.5}
    rp.named_runs(
        target + timedelta(days=2),
        (Member.ICON_GLOBAL, Member.GFS),
        in_daylight - timedelta(hours=1),
    )
    rp.issue_with(hourly_method(VERSION, None, share=share[in_daylight]))
    rp.morning(in_daylight)
    round_of_the_day = MethodIssue.objects.get(target_date=target, slot_at=in_daylight)
    assert round_of_the_day.issued_at >= round_of_the_day.cutoff_at
    declare_initial_regime(
        rp.system.member,
        rp.plant,
        rp.system.region,
        InitialRegime(licence_kind=LicenceKind.LICENSED, seller=SellerKind.SELF),
        target - timedelta(days=30),
        origin=RegimeOrigin.WORKSPACE,
    )
    rp.meters(target, kind="realtime_generation", value="25")
    client = Client()
    client.force_login(rp.system.member)
    now = LIVE_SLOT + timedelta(days=5)

    def shown() -> set[float | None]:
        answer = client.get(
            f"/api/tenants/{rp.system.tenant.pk}/regions/{rp.system.region.pk}"
            f"/plants/{rp.plant.pk}/performance/",
            {"start_date": target.isoformat(), "end_date": target.isoformat(), "gate": gate},
        ).json()
        assert answer["gate"] == gate
        return {
            hour["forecast_energy_mwh"]
            for hour in answer["days"][0]["hours"]
            if 10 <= datetime.fromisoformat(hour["start"]).astimezone(MARKET_ZONE).hour < 15
        }

    def save(operation: str, revision: int, first_day: date, limit: float, **entry: Any) -> None:
        nonlocal now
        now += timedelta(hours=1)
        rp.at(now)
        site = CapacitySite(rp.system, rp.plant, rp.facts, client)
        saved = site.save(
            operation,
            revision,
            first_day=first_day.isoformat(),
            export_limit_mw=limit,
            dc_capacity_mw=100,
            **entry,
        )
        assert saved.status_code == 200, saved.content
        reconcile_forecast_updates(now)
        for state in ForecastUpdateState.objects.filter(plant=rp.plant, status="pending"):
            rp.issue_with(hourly_method(VERSION, None, share=share[state.slot_at]))
            deliver_forecast_update(state.pk, bypass_admission=True)

    rp.at(now)
    stood = {"plan": 1.0, "intraday": 0.5}[gate]
    assert shown() == {76 * stood}
    save("add", 1, target + timedelta(days=1), 90)
    assert shown() == {76 * stood}
    save("correct", 2, target, 60, entry=2, inverter_station_count=None)
    assert shown() == {60 * stood}
