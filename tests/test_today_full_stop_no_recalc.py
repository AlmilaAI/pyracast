from datetime import date, timedelta

import pytest
from django.conf import LazySettings

from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts.forecast_update_impact import incident_impact_for_write
from pyracast.method_forecasts.forecast_update_reconcile import reconcile_forecast_updates
from pyracast.method_forecasts.forecast_update_scope import assess_plant_calls
from pyracast.plants.incident_forecasts import overlay_records
from pyracast.plants.method_outlook import overlay_method_figure
from pyracast.plants.models import (
    ForecastUpdateState,
    MethodIssue,
    MethodIssueVersion,
    ProductionObservation,
)
from tests.support.forecast_replay import ReplayPlant, replay_plant
from tests.support.method_issues import LIVE_SLOT

HISTORY_DAYS = (date(2026, 11, 25), date(2026, 11, 26), date(2026, 11, 27))
ZONE = "Europe/Istanbul"

pytestmark = pytest.mark.django_db(transaction=True)


def _seed(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings, *, with_today_meter: bool = False
) -> ReplayPlant:
    rp = replay_plant(monkeypatch, settings)
    rp.register()
    today = LIVE_SLOT.date()
    today_start, _ = local_day_bounds(today, ZONE)
    for day in HISTORY_DAYS:
        rp.meters(
            day,
            kind="realtime_generation",
            value="20",
            collected_at=LIVE_SLOT - timedelta(hours=2),
        )
    if with_today_meter:
        rp.at(LIVE_SLOT - timedelta(minutes=20))
        for hour in (6, 7):
            ProductionObservation.objects.create(
                plant=rp.plant,
                configuration=rp.configuration,
                measurement_basis=rp.configuration.measurement_basis,
                starts_at=today_start + timedelta(hours=hour),
                ends_at=today_start + timedelta(hours=hour + 1),
                energy_mwh=12.0,
                quality="valid",
                source="manual",
                recorded_by=rp.system.member,
            )
    rp.morning(LIVE_SLOT)
    return rp


@pytest.mark.parametrize(
    ("start_hour", "start_minute", "end_offset_hours"),
    [
        (10, 0, None),  # open stop after morning slot
        (7, 30, None),  # open stop before morning slot when today has no readings
        (7, 30, 16.5),  # stop ending at midnight (case 4)
        (15, 0, 19.0),  # stop today 15:00 to tomorrow 10:00 (case 12)
    ],
)
def test_full_stop_touching_today_starts_no_calculation_without_today_readings(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
    start_hour: int,
    start_minute: int,
    end_offset_hours: float | None,
) -> None:
    rp = _seed(monkeypatch, settings)
    today = LIVE_SLOT.date()
    today_start, _ = local_day_bounds(today, ZONE)
    starts_at = today_start + timedelta(hours=start_hour, minutes=start_minute)
    ends_at = None if end_offset_hours is None else starts_at + timedelta(hours=end_offset_hours)
    recorded_at = LIVE_SLOT + timedelta(hours=2)

    inc = rp.outage(starts_at, ends_at, recorded_at=recorded_at, effect="plant_stopped")
    check_at = recorded_at + timedelta(minutes=1)

    assessment = assess_plant_calls(rp.plant, check_at)
    assert assessment.due == ()
    assert assessment.refused == ()

    rp.at(check_at)
    reconcile_forecast_updates(check_at)
    assert ForecastUpdateState.objects.filter(plant=rp.plant).count() == 0
    assert MethodIssueVersion.objects.filter(plant=rp.plant).count() == 0

    impact = incident_impact_for_write(rp.plant, inc, check_at)
    assert impact.updating_days == 0

    tomorrow = today + timedelta(days=1)
    tomorrow_issue = MethodIssue.objects.get(
        plant=rp.plant, target_date=tomorrow, slot_at=LIVE_SLOT
    )
    t_start, t_end = local_day_bounds(tomorrow, ZONE)
    overlays = overlay_records(rp.plant.pk, t_start, t_end, check_at)
    normal, _, scenario = overlay_method_figure(rp.plant, tomorrow_issue, 60, check_at, overlays)
    if ends_at is None or ends_at > t_start:
        assert scenario is not None
        assert scenario["result"]["energy_mwh"] < normal["energy_mwh"]


def test_full_stop_overlapping_today_readings_before_cutoff_still_calculates_d2(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    rp = _seed(monkeypatch, settings, with_today_meter=True)
    today = LIVE_SLOT.date()
    today_start, _ = local_day_bounds(today, ZONE)
    recorded_at = LIVE_SLOT + timedelta(hours=2)

    # A stop starting after today's 06:00-08:00 readings starts no calculation.
    rp.outage(
        today_start + timedelta(hours=10),
        today_start + timedelta(hours=14),
        recorded_at=recorded_at,
        effect="plant_stopped",
    )
    assert assess_plant_calls(rp.plant, recorded_at + timedelta(minutes=1)).due == ()

    # A stop overlapping today's 06:00-08:00 readings (which D+2 can learn from) still calculates.
    rp.outage(
        today_start + timedelta(hours=6),
        today_start + timedelta(hours=9),
        recorded_at=recorded_at + timedelta(minutes=2),
        effect="plant_stopped",
    )
    check_at = recorded_at + timedelta(minutes=3)
    assessment = assess_plant_calls(rp.plant, check_at)
    assert {call.call_key.call_scope for call in assessment.due} == {"ahead"}


def test_full_stop_yesterday_calculates_ahead_but_not_today(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    rp = _seed(monkeypatch, settings)
    yesterday = LIVE_SLOT.date() - timedelta(days=1)
    y_start, _ = local_day_bounds(yesterday, ZONE)
    recorded_at = LIVE_SLOT + timedelta(hours=2)

    rp.outage(
        y_start + timedelta(hours=10),
        y_start + timedelta(hours=14),
        recorded_at=recorded_at,
        effect="plant_stopped",
    )
    check_at = recorded_at + timedelta(minutes=1)
    assessment = assess_plant_calls(rp.plant, check_at)
    assert {call.call_key.call_scope for call in assessment.due} == {"ahead"}


def test_partial_outage_touching_today_still_calculates(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    rp = _seed(monkeypatch, settings)
    today = LIVE_SLOT.date()
    today_start, _ = local_day_bounds(today, ZONE)
    recorded_at = LIVE_SLOT + timedelta(hours=2)

    rp.outage(
        today_start,
        None,
        recorded_at=recorded_at,
        effect="reduced_capacity",
        panels_mw=60.0,
    )
    check_at = recorded_at + timedelta(minutes=1)
    assessment = assess_plant_calls(rp.plant, check_at)
    assert {call.call_key.call_scope for call in assessment.due} == {"today", "ahead"}


def test_effective_meter_window_end_uses_epias_snapshot_and_cache(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    from pyracast.metering.models import EpiasSnapshot
    from pyracast.method_forecasts.forecast_update_scope import effective_meter_window_end
    from pyracast.plants.models import MeasurementBasis

    rp = _seed(monkeypatch, settings)
    today = LIVE_SLOT.date()
    tomorrow = today + timedelta(days=1)
    day_after = today + timedelta(days=2)
    today_start, _ = local_day_bounds(today, ZONE)
    rp.meters(
        today,
        kind="realtime_generation",
        value="20",
        collected_at=LIVE_SLOT - timedelta(minutes=10),
    )
    base = EpiasSnapshot.objects.filter(target_date=today).latest("pk")
    snapshot = EpiasSnapshot.objects.create(
        job=base.job,
        attempt=base.attempt + 1,
        connection=base.connection,
        configuration=base.configuration,
        target_date=today,
        source_kind=base.source_kind,
        collected_at=LIVE_SLOT - timedelta(minutes=10),
        available_at=LIVE_SLOT - timedelta(minutes=10),
        raw_payload={},
        readings=[{"bad": True}, *base.readings[:10]],
        content_sha256="a" * 64,
    )
    inputs: dict[str, object] = {
        "meter_cutoff": LIVE_SLOT.isoformat(),
        "meter_known_by": None,
    }
    cache: dict[tuple[object, ...], object] = {}
    end1 = effective_meter_window_end(
        rp.plant.pk,
        MeasurementBasis.NET_EXPORT,
        LIVE_SLOT,
        inputs,
        (tomorrow, day_after),
        ZONE,
        snapshot_ids=(snapshot.pk,),
        slot_day_cache=cache,  # type: ignore[arg-type]
    )
    assert end1 == today_start + timedelta(hours=8)
    # Second call with same cache returns cached value; call without cache also succeeds.
    end2 = effective_meter_window_end(
        rp.plant.pk,
        MeasurementBasis.NET_EXPORT,
        LIVE_SLOT,
        inputs,
        (tomorrow, day_after),
        ZONE,
        snapshot_ids=(snapshot.pk,),
        slot_day_cache=cache,  # type: ignore[arg-type]
    )
    assert end2 == end1
    end3 = effective_meter_window_end(
        rp.plant.pk,
        MeasurementBasis.NET_EXPORT,
        LIVE_SLOT,
        inputs,
        (tomorrow, day_after),
        ZONE,
        snapshot_ids=None,
    )
    assert end3 == today_start
