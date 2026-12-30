from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest
from django.conf import LazySettings
from django.db import transaction

from pyracast.incidents.evidence import PRICE_CALL
from pyracast.incidents.models import IncidentRevision, PlantIncident
from pyracast.incidents.operations import settle_price_calls
from pyracast.incidents.price_calls import PriceCall
from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts.forecast_update_impact import incident_impact_for_write
from pyracast.method_forecasts.forecast_update_reconcile import reconcile_forecast_updates
from pyracast.method_forecasts.forecast_update_scope import assess_plant_calls
from pyracast.method_forecasts.other_figure import current_outage_figure
from pyracast.method_forecasts.runtime import lock_plant_for_forecast
from pyracast.plants.incident_forecasts import known_outages, overlay_records
from pyracast.plants.method_outlook import overlay_method_figure, result_to_act_on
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
        (10, 0, 14.0),  # stop ending at midnight (case 4)
        (15, 0, 19.0),  # stop today 15:00 to tomorrow 10:00 (case 12)
    ],
)
def test_a_stop_after_the_morning_forecast_starts_no_calculation(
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


def test_a_price_stop_of_the_system_leaves_every_round_as_issued_and_can_be_taken_out(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    rp = _seed(monkeypatch, settings)
    tomorrow = LIVE_SLOT.date() + timedelta(days=1)
    start, end = local_day_bounds(tomorrow, ZONE)
    hour = timedelta(hours=1)
    entered = LIVE_SLOT + timedelta(hours=2)
    prices = tuple((start + index * hour, Decimal(0)) for index in (10, 11))

    def rounds() -> list[tuple[object, ...]]:
        return list(MethodIssue.objects.filter(plant=rp.plant).order_by("pk").values_list())

    def figures(issue: MethodIssue, cut: datetime) -> list[list[float]]:
        """A round's hours with every stop known at the cut, then without the system's own."""
        known = known_outages(rp.plant.pk, start, end, cut)
        return [
            [row["energy_mwh"] for row in result_to_act_on(normal, scenario)["intervals"]]
            for stops in (known.stops, tuple(row for row in known.stops if not row.called))
            for normal, _, scenario in [
                overlay_method_figure(
                    rp.plant,
                    issue,
                    60,
                    cut,
                    stops,
                    replay=current_outage_figure,
                    losses=known.losses,
                )
            ]
        ]

    issued = rounds()
    first = rp.issue_on(tomorrow)
    [full, same] = figures(first, entered)
    assert full == same
    assert min(full[10:15]) > 0

    rp.at(entered)
    with transaction.atomic():
        plant = lock_plant_for_forecast(rp.system.tenant.pk, rp.system.region.pk, rp.plant.pk)
        assert plant is not None
        call = PriceCall("rule", Decimal(10), {"scheme": "market"}, prices)
        assert settle_price_calls(plant, (start, end), call)
    rp.outage(start + 14 * hour, start + 15 * hour, recorded_at=entered + hour)
    checked = entered + 2 * hour
    rp.at(checked)
    reconcile_forecast_updates(checked)
    assert not ForecastUpdateState.objects.filter(plant=rp.plant).exists()
    assert not MethodIssueVersion.objects.filter(plant=rp.plant).exists()

    # A round calculated while the stop is on record holds the same hours as the one before it.
    slot = LIVE_SLOT + timedelta(days=1)
    rp.morning(slot)
    second = MethodIssue.objects.get(plant=rp.plant, target_date=tomorrow, slot_at=slot)
    assert rounds()[: len(issued)] == issued
    cut = slot + hour
    for issue in (first, second):
        assert figures(issue, cut) == [
            [0 if index in (10, 11, 14) else value for index, value in enumerate(full)],
            [0 if index == 14 else value for index, value in enumerate(full)],
        ]
    assert figures(first, entered - timedelta(microseconds=1)) == [full, full]

    # The record alone tells the system's part and when it was written.
    [revision] = IncidentRevision.objects.filter(snapshot__has_key=PRICE_CALL)
    assert (revision.actor, revision.created_at) == (None, entered)
    [called] = [row for row in known_outages(rp.plant.pk, start, end, cut).stops if row.called]
    assert called.revision_id == revision.pk

    # What the firm says afterwards does not reach back over the cut.
    rp.cancel(PlantIncident.objects.get(automatic=True), cut + hour)
    assert figures(first, cut)[0][10:12] == [0, 0]
    assert figures(first, cut + hour)[0][10:12] == full[10:12]
