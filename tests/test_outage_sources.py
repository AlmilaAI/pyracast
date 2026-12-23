import json
from datetime import UTC, date, datetime, timedelta
from math import acos, atan2, cos, degrees, isfinite, radians, sin
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest
from astral import Observer, sun

from pyracast.connections.models import ProviderAccount, SiteBinding
from pyracast.incidents.capacity_in_service import capacity_in_service
from pyracast.incidents.detection_state import OutageReferenceSource
from pyracast.irradiance import local_day_bounds
from pyracast.method_forecasts.outage_sources import (
    PowerEvidence,
    ReferenceHours,
    comparable_day,
    measured_hours,
    satellite_request,
    solcast_hours,
)
from pyracast.openmeteo.access import access_for
from pyracast.openmeteo.satellite import SatelliteSeries, fetch_satellite
from pyracast.plants import tracking
from pyracast.plants.capacity import capacity_rows
from pyracast.plants.measurements import Measurement
from pyracast.plants.models import PlantConfiguration
from pyracast.plants.outage_signals import DetectionHour
from tests.support.domain import NOW
from tests.support.historical_reference_import import allow_import
from tests.support.method_issues import capacity_of
from tests.support.plant_operations import half_hours, make_plant, snapshot_for
from tests.support.satellite import GHI, Answer, satellite_provider

HOUR = timedelta(hours=1)
HALF_HOUR = HOUR / 2
START = datetime(2026, 5, 1, 8, tzinfo=UTC)
# Recorded provider radiation of the live tracking plant's satellite cell: per hour the provider
# stamp, GHI and the provider's tilt=nan GTI, Astral's apparent zenith and azimuth at the hour's
# midpoint and the gain of an independent pvlib chain; scripts/check_scientific.py recomputes it.
TRACKER = json.loads(
    (Path(__file__).parent / "fixtures" / "satellite_tracker_reference.json").read_text("utf-8")
)
DC_MW: float = TRACKER["dc_capacity_mw"]
LOCAL = ZoneInfo(TRACKER["timezone"])
RECORDED = {
    datetime.fromisoformat(row["stamp"]).replace(tzinfo=UTC): row for row in TRACKER["hours"]
}
FIXTURE_DAYS = sorted({(stamp - HOUR).astimezone(LOCAL).date() for stamp in RECORDED})
GAIN_TOLERANCE = 0.012


@pytest.mark.django_db(transaction=True)
def test_solcast_prefers_newer_native_intervals_and_drops_unrepresentable_plant_power(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    allow_import(system)
    ProviderAccount.objects.filter(pk=system.account.pk).update(
        authorization_reference="Test license", authorized_by=system.admin, authorized_at=NOW - HOUR
    )
    configuration = PlantConfiguration.objects.get(plant=plant)
    recent = half_hours(START, START + 2 * HOUR, 0.4)
    recent[2]["power_kw"] = 1e308
    snapshots = [
        snapshot_for(
            system,
            START.date(),
            normalized_intervals=rows,
            collected_at=collected,
            available_at=collected,
            source_kind="estimated_actuals",
        )
        for collected, rows in (
            (NOW - HOUR, half_hours(START, START + HOUR, 0.2)),
            (NOW, recent),
        )
    ]
    for snapshot in snapshots:
        snapshot.job.endpoint = "estimated_actuals"
        snapshot.job.status = "succeeded"
        snapshot.job.save(update_fields=("endpoint", "status"))

    rows = capacity_rows(capacity_of(configuration.plant))
    hours = solcast_hours(
        configuration,
        START,
        START + 2 * HOUR,
        NOW,
        capacity_in_service(rows, (), configuration.timezone),
        rows,
    )

    assert set(hours) == {START}
    assert [part.snapshot_id for part in hours[START]] == [snapshots[1].pk] * 2
    assert [part.power_mw for part in hours[START]] == [52, 52]


def test_meter_coverage_requires_contiguous_valid_values_and_keeps_measured_zero() -> None:
    rows = [
        Measurement(START, START + HALF_HOUR, 0, "valid", "operator", 10, START + HOUR),
        Measurement(START + HALF_HOUR, START + HOUR, 6, "valid", "operator", 11, START + HOUR),
        Measurement(
            START + HOUR, START + 2 * HOUR, 18, "invalid", "operator", 12, START + 2 * HOUR
        ),
        Measurement(
            START + 2 * HOUR,
            START + 3 * HOUR + HALF_HOUR,
            12,
            "valid",
            "operator",
            13,
            START + 4 * HOUR,
        ),
        Measurement(
            START + 4 * HOUR,
            START + 4 * HOUR + HALF_HOUR,
            0,
            "valid",
            "operator",
            14,
            START + 5 * HOUR,
        ),
        Measurement(
            START + 6 * HOUR, START + 7 * HOUR, 0, "valid", "operator", 15, START + 7 * HOUR
        ),
    ]
    hours = measured_hours(rows)
    assert hours[START] == PowerEvidence(6.0, ("manual",), (10, 11), ())
    assert hours[START + HOUR].value_mwh is None
    assert hours[START + 2 * HOUR].value_mwh is None
    assert hours[START + 3 * HOUR].value_mwh is None
    assert hours[START + 4 * HOUR].value_mwh is None
    assert START + 5 * HOUR not in hours
    assert hours[START + 6 * HOUR].value_mwh == 0


def test_satellite_request_respects_local_day_grid_and_archive_scope() -> None:
    plant = PlantConfiguration(
        latitude=35.7,
        longitude=51.4,
        timezone="Asia/Tehran",
    )
    day = date(2026, 5, 1)
    request = satellite_request(plant, *local_day_bounds(day, plant.timezone))
    assert request is not None
    assert request.start == datetime(2026, 4, 30, 21, tzinfo=UTC)
    assert request.end == datetime(2026, 5, 1, 20, tzinfo=UTC)

    assert satellite_request(plant, *local_day_bounds(day, plant.timezone)) == request
    assert satellite_request(plant, *local_day_bounds(date(2025, 5, 1), plant.timezone)) is None

    plant.latitude = 70
    assert satellite_request(plant, *local_day_bounds(day, plant.timezone)) is None


def recorded(variable: str, stamp: datetime) -> float | None:
    row = RECORDED.get(stamp)
    if row is None:
        return None
    return float(row["ghi_wm2"] if variable == GHI else row["gti_wm2"])


def _rows_for_mounting(mounting: str) -> tuple[Any, ...]:
    from pyracast.plants.capacity import Row, assumed_array_for_mounting

    return (Row(1, date(2026, 1, 1), DC_MW, DC_MW, arrays=(assumed_array_for_mounting(mounting),)),)


def tracker_site(mounting: str = "tracking", *, site: bool = True) -> PlantConfiguration:
    binding = (
        SiteBinding(
            capacity_kw=1000.0,
            dc_capacity_kw=1300.0,
            losses_percent=0.0,
            latitude=TRACKER["latitude"],
            longitude=TRACKER["longitude"],
            timezone=TRACKER["timezone"],
        )
        if site
        else None
    )
    cfg = PlantConfiguration(
        binding=binding,
        latitude=TRACKER["latitude"],
        longitude=TRACKER["longitude"],
        timezone=TRACKER["timezone"],
    )
    vars(cfg)["_test_mounting"] = mounting
    return cfg


def satellite_day(
    configuration: PlantConfiguration,
    day: date,
    answer: Answer = recorded,
    *,
    measured: dict[datetime, PowerEvidence] | None = None,
    requests: list[httpx.Request] | None = None,
) -> tuple[DetectionHour, ...]:
    request = satellite_request(configuration, *local_day_bounds(day, configuration.timezone))
    assert request is not None
    end = request.end
    series: SatelliteSeries = fetch_satellite(
        request,
        access_for("fake-paid-key", production=True),
        now=lambda: end,
        transport=satellite_provider(answer, requests, lambda: end),
    )
    return comparable_day(
        configuration,
        day,
        measured or {},
        ReferenceHours({}, series),
        source=OutageReferenceSource.SATELLITE,
        dc_capacity_mw=DC_MW,
        rows=_rows_for_mounting(vars(configuration).get("_test_mounting", "tracking")),
    )


def horizontal_mw(stamp: datetime) -> float:
    return DC_MW * float(RECORDED[stamp]["ghi_wm2"]) / 1000


def ideal_rotation(row: dict[str, Any]) -> float:
    zenith = radians(row["zenith"])
    return degrees(atan2(sin(zenith) * sin(radians(row["azimuth"] - 180)), cos(zenith)))


def stamp(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


def test_the_tracker_reference_follows_the_tracker() -> None:
    backtracking_from = degrees(acos(0.4))
    for text in ("2026-08-01T06:00", "2026-08-01T15:00", "2026-11-15T07:00"):
        assert 55 < abs(ideal_rotation(RECORDED[stamp(text)])) < backtracking_from
    for text in ("2026-08-01T05:00", "2026-12-06T07:00", "2026-12-07T07:00"):
        assert abs(ideal_rotation(RECORDED[stamp(text)])) > backtracking_from

    tracker = tracker_site()
    pieces = {
        hour.starts_at + HOUR: hour.reference
        for day in FIXTURE_DAYS
        for hour in satellite_day(tracker, day)
        if hour.reference
    }

    assert set(pieces) == set(RECORDED)
    for provider_stamp, row in RECORDED.items():
        [piece] = pieces[provider_stamp]
        assert piece.duration_hours == 1
        assert piece.power_mw / horizontal_mw(provider_stamp) == pytest.approx(
            row["gain"], abs=GAIN_TOLERANCE
        ), row["stamp"]


def test_the_satellite_hour_is_the_meter_hour() -> None:
    provider_stamp = stamp("2026-08-01T05:00")
    row = RECORDED[provider_stamp]
    meter_start = provider_stamp - HOUR
    observer = Observer(TRACKER["latitude"], TRACKER["longitude"], 0.0)
    assert row["ghi_wm2"] == 268.7
    assert row["zenith"] == pytest.approx(sun.zenith(observer, meter_start + HALF_HOUR), abs=1e-6)
    assert row["azimuth"] == pytest.approx(sun.azimuth(observer, meter_start + HALF_HOUR), abs=1e-6)
    meter = measured_hours(
        [Measurement(meter_start, provider_stamp, 50.0, "valid", "operator", 1, provider_stamp)]
    )

    hours = satellite_day(tracker_site(), date(2026, 8, 1), measured=meter)

    [paired] = [hour for hour in hours if hour.actual_mwh is not None]
    assert (paired.starts_at, paired.ends_at, paired.actual_mwh) == (
        meter_start,
        provider_stamp,
        50.0,
    )
    [piece] = paired.reference
    horizontal = horizontal_mw(provider_stamp)
    assert piece.power_mw / horizontal == pytest.approx(row["gain"], abs=GAIN_TOLERANCE)
    ghi = row["ghi_wm2"] / 1000
    fraction = tracking.REFERENCE_LINEAR * ghi + tracking.REFERENCE_QUADRATIC * ghi**2
    for later_start in (meter_start + HALF_HOUR, meter_start + HOUR):
        later = horizontal * tracking.interval_gain(
            later_start,
            later_start + HOUR,
            fraction,
            TRACKER["latitude"],
            TRACKER["longitude"],
            model=tracking.MODEL_V1,
        )
        assert abs(piece.power_mw - later) > 0.05 * later


def test_a_fixed_plant_stays_on_horizontal_radiation(monkeypatch: pytest.MonkeyPatch) -> None:
    fixed = tracker_site("fixed")
    monkeypatch.setattr(fixed, "surface_tilt_degrees", 30.0, raising=False)
    monkeypatch.setattr(fixed, "surface_azimuth_degrees", 225.0, raising=False)
    requests: list[httpx.Request] = []

    def tilted_brighter(variable: str, provider_stamp: datetime) -> float | None:
        ghi = recorded(GHI, provider_stamp)
        return None if ghi is None else ghi if variable == GHI else ghi + 50

    hours = satellite_day(fixed, date(2026, 8, 1), tilted_brighter, requests=requests)

    [request] = requests
    assert "tilt" not in request.url.params
    assert "azimuth" not in request.url.params
    compared = [hour for hour in hours if hour.reference]
    assert compared
    for hour in compared:
        [piece] = hour.reference
        assert piece.power_mw == DC_MW * RECORDED[hour.ends_at]["ghi_wm2"] / 1000


def test_zero_radiation_is_a_zero_reference_and_missing_or_low_sun_hours_are_not() -> None:
    zero, missing, low_sun = (
        stamp(text) for text in ("2026-08-01T09:00", "2026-08-01T12:00", "2026-08-01T04:00")
    )

    def answer(variable: str, provider_stamp: datetime) -> float | None:
        if provider_stamp == zero:
            return 0.0 if variable == GHI else 300.0
        if provider_stamp == missing:
            return None
        if provider_stamp == low_sun:
            return 67.0
        return recorded(variable, provider_stamp)

    hours = {hour.ends_at: hour for hour in satellite_day(tracker_site(), date(2026, 8, 1), answer)}

    [nothing] = hours[zero].reference
    assert nothing.power_mw == 0
    assert hours[missing].reference == ()
    assert low_sun not in hours


def test_every_tracker_reference_stays_within_the_tracker_gain_bounds() -> None:
    tracker = tracker_site()
    for day in FIXTURE_DAYS:
        for hour in satellite_day(tracker, day):
            ghi = RECORDED[hour.ends_at]["ghi_wm2"]
            if ghi <= 1:
                continue
            [piece] = hour.reference
            assert isfinite(piece.power_mw)
            assert 0.8 <= piece.power_mw / (DC_MW * ghi / 1000) <= 2.5, RECORDED[hour.ends_at][
                "stamp"
            ]


@pytest.mark.parametrize(
    ("mounting", "site", "gain"),
    [("tracking", True, 2.0553), ("tracking", False, 2.0553), ("fixed", True, None)],
    ids=["tracking_with_reference_site", "tracking_without_reference_site", "fixed"],
)
def test_each_configuration_builds_its_satellite_series_for_what_it_is(
    mounting: str, site: bool, gain: float | None
) -> None:
    provider_stamp = stamp("2026-08-01T05:00")

    hours = satellite_day(tracker_site(mounting, site=site), date(2026, 8, 1))

    [hour] = [hour for hour in hours if hour.ends_at == provider_stamp]
    [piece] = hour.reference
    horizontal = DC_MW * 268.7 / 1000
    if gain is None:
        assert piece.power_mw == horizontal
    else:
        assert piece.power_mw / horizontal == pytest.approx(gain, abs=GAIN_TOLERANCE)
