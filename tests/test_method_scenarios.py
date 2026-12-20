from datetime import timedelta

import pytest
from django.utils import timezone

from pyracast.accounts.authorization import Member
from pyracast.incidents.operations import save_incident
from pyracast.irradiance import local_day_bounds
from pyracast.plants.capacity import Row
from pyracast.plants.incident_forecasts import MethodDayPower, incident_scenario
from pyracast.plants.numerics import PowerInterval
from pyracast.solar import daylight_window
from tests.support.method_issues import SLOT, VERSION, count_stations, neutral_plant

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.mark.parametrize(
    ("effect", "recorded_before", "status", "expected"),
    [
        ("plant_stopped", True, "estimated", 0.0),
        ("reduced_capacity", True, None, None),
        ("stations_out", True, None, None),
        ("unknown", True, "unknown_impact", None),
        ("plant_stopped", False, None, None),
    ],
)
def test_outage_scenario_uses_the_method_steps_and_slot_vintage_and_skips_partial_records(
    monkeypatch: pytest.MonkeyPatch,
    effect: str,
    recorded_before: bool,
    status: str | None,
    expected: float | None,
) -> None:
    from pyracast.plants.models import MethodIssue

    system, plant = neutral_plant(monkeypatch)
    day = SLOT.date() + timedelta(days=1)
    start, _ = local_day_bounds(day, system.region.timezone)
    recorded_at = SLOT + timedelta(minutes=-1 if recorded_before else 1)
    count_stations(plant, system.admin, recorded_at - timedelta(minutes=1))
    monkeypatch.setattr(timezone, "now", lambda: recorded_at)
    partial = effect in ("reduced_capacity", "stations_out")
    save_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        kind="grid",
        title="Grid outage",
        notes="",
        starts_at=local_day_bounds(SLOT.date(), system.region.timezone)[0]
        if partial
        else SLOT - timedelta(hours=1),
        ends_at=None,
        effect=effect,
        stations_out=[3, 7] if effect == "stations_out" else [],
        available_dc_mw=1 if effect == "reduced_capacity" else None,
    )
    steps = tuple(
        PowerInterval(
            start + timedelta(hours=index),
            start + timedelta(hours=index + 1),
            70.0 if 9 <= index < 15 else 0.0,
        )
        for index in range(24)
    )
    result = incident_scenario(
        {
            "plant_id": plant.pk,
            "configuration_id": plant.current_configuration_id,
            "calibration_id": None,
            "result": {
                "model_version": VERSION,
                "factor": 1.0,
                "configuration": {},
                "limit_mw": 70.0,
                "quality_flags": [],
                "provenance": {"series": VERSION},
            },
        },
        day,
        60,
        SLOT,
        method_day=MethodDayPower(
            steps,
            daylight_window(
                day, system.region.timezone, system.region.latitude, system.region.longitude
            ),
            Row(1, day, 70.0, 130.0),
        ),
    )
    assert not MethodIssue.objects.filter(plant=plant).exists()
    assert result.evidence_changed is False
    if status is None:
        assert result.scenario is None
    else:
        assert result.scenario is not None
        assert result.scenario["status"] == status
        assert result.scenario["evaluated_at"] == SLOT.isoformat()
        forecast = result.scenario["result"]
        assert isinstance(forecast, dict)
        assert forecast["intervals"][12]["mean_power_mw"] == expected
        if status == "unknown_impact":
            assert forecast["complete"] is False
            assert forecast["energy_mwh"] is None
            assert "incomplete" in forecast["quality_flags"]


def test_live_method_outlook_15m_scenario_uses_asymmetric_quarter_powers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from copy import deepcopy
    from datetime import date

    from pyracast.plants.method_outlook import method_outlook
    from pyracast.plants.models import MethodIssue, MethodIssueOrigin, MethodIssueStatus
    from pyracast.plants.numerics import forecast
    from tests.support.method_issues import capacity_of, enroll

    system, plant = neutral_plant(monkeypatch)
    facts = enroll(system, plant, monkeypatch)
    configuration = plant.current_configuration
    assert configuration is not None
    day = date(2026, 11, 29)
    start, end = local_day_bounds(day, configuration.timezone)
    daylight = daylight_window(
        day, configuration.timezone, configuration.latitude, configuration.longitude
    )

    # Hour 11 has hourly mean 8.0 MW with asymmetric quarters [2.0, 6.0, 10.0, 14.0] MW.
    asymmetric_mw = (2.0, 6.0, 10.0, 14.0)
    hourly_intervals = tuple(
        PowerInterval(
            start + timedelta(hours=h),
            start + timedelta(hours=h + 1),
            8.0 if h == 11 else 0.0,
        )
        for h in range(24)
    )
    quarter_intervals = tuple(
        PowerInterval(
            start + timedelta(hours=h, minutes=15 * q),
            start + timedelta(hours=h, minutes=15 * (q + 1)),
            asymmetric_mw[q] if h == 11 else 0.0,
        )
        for h in range(24)
        for q in range(4)
    )
    payload_60 = forecast(
        hourly_intervals,
        start=start,
        end=end,
        resolution_minutes=60,
        limit_mw=70.0,
        daylight=daylight,
    )
    payload_60["configuration"] = {
        "id": configuration.pk,
        "revision": configuration.revision,
        "dc_capacity_mw": 92.0,
        "inverter_capacity_mw": None,
        "export_limit_mw": 70.0,
        "measurement_basis": str(configuration.measurement_basis),
    }
    payload_60["provenance"] = {"series": VERSION}
    payload_60["quality_flags"] = []
    payload_15 = forecast(
        quarter_intervals,
        start=start,
        end=end,
        resolution_minutes=15,
        limit_mw=70.0,
        daylight=daylight,
    )
    payload_15["configuration"] = deepcopy(payload_60["configuration"])
    payload_15["provenance"] = {"series": VERSION}
    payload_15["quality_flags"] = []
    steps = [
        {
            "start": item.start.isoformat(),
            "end": item.end.isoformat(),
            "power_mw": item.power_mw,
            "source": "blend",
        }
        for item in hourly_intervals
    ]
    row = MethodIssue.objects.create(
        plant=plant,
        configuration=configuration,
        facts=facts,
        capacity=capacity_of(plant),
        version=VERSION,
        slot_at=SLOT,
        reference_at=SLOT,
        target_date=day,
        cutoff_at=start + timedelta(hours=5),
        issued_at=SLOT,
        mode="paid",
        origin=MethodIssueOrigin.LIVE,
        status=MethodIssueStatus.ISSUED,
        payloads={"15": payload_15, "60": payload_60},
        outage_scenarios={"15": None, "60": None},
        steps=steps,
        inputs={"target_runs": {}},
        diagnostics={},
    )

    # Full stop ending +5 minutes into Q3 of hour 11 ([11:30, 11:35) stopped, [11:35, 11:45) open).
    stop_start = start + timedelta(hours=11)
    stop_end = start + timedelta(hours=11, minutes=35)
    monkeypatch.setattr(timezone, "now", lambda: end)
    save_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        kind="grid",
        title="Mid-quarter stop",
        notes="",
        starts_at=stop_start,
        ends_at=stop_end,
        effect="plant_stopped",
        stations_out=[],
        available_dc_mw=None,
    )

    outlook = method_outlook(
        plant, row, day, end, resolution_minutes=15, past=False, selection=None
    )
    scenario = outlook["outage_scenario"]
    assert scenario is not None
    result = scenario["result"]
    assert result["resolution_minutes"] == 15
    q3 = result["intervals"][4 * 11 + 2]
    q4 = result["intervals"][4 * 11 + 3]
    expected_q3 = (10.0 / 15.0) * (10.0 * 0.25)
    expected_q4 = 14.0 * 0.25
    assert q3["energy_mwh"] == pytest.approx(expected_q3, rel=0, abs=1e-12)
    assert q4["energy_mwh"] == pytest.approx(expected_q4, rel=0, abs=1e-12)
    assert "uniform_mean_proration" not in result["quality_flags"]


@pytest.mark.parametrize(
    ("effect", "start_min", "end_min", "expected_complete", "expected_daylight_mwh"),
    [
        ("plant_stopped", 20, None, True, 0.0),
        ("unknown", 0, 20, True, 8.0),
    ],
    ids=["pre_sunrise_mid_hour_stop", "pre_sunrise_unknown_effect"],
)
def test_twilight_mid_hour_incident_preserves_hourly_daylight_windows(
    monkeypatch: pytest.MonkeyPatch,
    effect: str,
    start_min: int,
    end_min: int | None,
    expected_complete: bool,
    expected_daylight_mwh: float,
) -> None:
    from datetime import date

    from pyracast.forecast_method.contract import (
        DatedFacts,
        DatedLayout,
        DayDiagnostics,
        DayForecast,
        HourForecast,
        PlantFacts,
        Site,
    )
    from pyracast.forecast_method.contract import (
        Member as WeatherMember,
    )
    from pyracast.forecast_method.method import OPEN_BLEND_V2_TRACKER
    from pyracast.method_forecasts.payloads import figures
    from pyracast.plants.method_outlook import method_outlook
    from pyracast.plants.models import MethodIssue, MethodIssueOrigin, MethodIssueStatus
    from tests.support.method_issues import capacity_of, enroll

    system, plant = neutral_plant(monkeypatch)
    facts = enroll(system, plant, monkeypatch)
    plant.refresh_from_db()
    configuration = plant.current_configuration
    assert configuration is not None

    # On 2026-11-27 at (39N, 35E, Europe/Istanbul), Astral sunrise is 07:35:50 local.
    day = date(2026, 11, 27)
    start, end = local_day_bounds(day, configuration.timezone)
    daylight = daylight_window(
        day, configuration.timezone, configuration.latitude, configuration.longitude
    )
    assert daylight.sunrise is not None
    assert start + timedelta(hours=7, minutes=30) < daylight.sunrise < start + timedelta(hours=8)

    # Hour 7 ([07:00, 08:00) local) carries 12.0 MW; all other hours 0.0 MW.
    inc_start = start + timedelta(hours=7, minutes=start_min)
    inc_end = start + timedelta(hours=7, minutes=end_min) if end_min is not None else None
    known_at = inc_start + timedelta(minutes=5) if inc_end is None else end
    monkeypatch.setattr(timezone, "now", lambda: known_at - timedelta(minutes=1))
    save_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        kind="grid",
        title="Twilight incident",
        notes="",
        starts_at=inc_start,
        ends_at=inc_end,
        effect=effect,
        stations_out=[],
        available_dc_mw=None,
    )

    hour_forecasts = tuple(
        HourForecast(start + timedelta(hours=h), 12.0 if h == 7 else 0.0, "blend")
        for h in range(24)
    )
    day_forecast = DayForecast(
        day=day,
        status="issued",
        members_used=(WeatherMember.ICON_GLOBAL, WeatherMember.GFS),
        hours=hour_forecasts,
        diagnostics=DayDiagnostics({}, {}, 12.0, 400, 30),
        stages=None,
    )
    plant_facts = PlantFacts(
        Site(configuration.latitude, configuration.longitude, 1000.0),
        configuration.timezone,
        (DatedFacts(date(2025, 11, 1), 92.0, 70.0),),
        (DatedLayout(date(2025, 11, 1), (OPEN_BLEND_V2_TRACKER,)),),
    )
    cap_row = Row(1, date(2025, 11, 1), 70.0, 92.0)
    built = figures(
        day_forecast,
        plant_facts,
        cap_row,
        configuration,
        VERSION,
        known_at,
        known_at,
        label=known_at,
    )
    outage_scenarios = built["outage_scenarios"]
    assert isinstance(outage_scenarios, dict)
    frozen_60 = outage_scenarios["60"]
    assert frozen_60 is not None
    assert frozen_60["result"]["daylight"]["complete"] is expected_complete
    assert frozen_60["result"]["daylight"]["energy_mwh"] == pytest.approx(
        expected_daylight_mwh, rel=0, abs=1e-12
    )

    # Live method_outlook at 60 matches frozen "60" daylight invariance identically.
    issue_row = MethodIssue.objects.create(
        plant=plant,
        configuration=configuration,
        facts=facts,
        capacity=capacity_of(plant),
        version=VERSION,
        slot_at=known_at,
        reference_at=known_at,
        target_date=day,
        cutoff_at=start + timedelta(hours=5),
        issued_at=known_at,
        mode="paid",
        origin=MethodIssueOrigin.LIVE,
        status=MethodIssueStatus.ISSUED,
        payloads=built["payloads"],
        outage_scenarios=outage_scenarios,
        steps=built["steps"],
        inputs={"target_runs": {}},
        diagnostics={},
    )
    live_60 = method_outlook(
        plant, issue_row, day, known_at, resolution_minutes=60, past=False, selection=None
    )
    assert live_60["outage_scenario"] is not None
    assert live_60["outage_scenario"]["result"]["daylight"] == frozen_60["result"]["daylight"]
    if "15" in outage_scenarios and outage_scenarios["15"] is not None:
        frozen_15 = outage_scenarios["15"]
        assert frozen_15["result"]["daylight"]["complete"] is expected_complete
        live_15 = method_outlook(
            plant, issue_row, day, known_at, resolution_minutes=15, past=False, selection=None
        )
        assert live_15["outage_scenario"] is not None
        assert live_15["outage_scenario"]["result"]["daylight"] == frozen_15["result"]["daylight"]


def test_issue_power_intervals_and_preloaded_configuration_validate_inputs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import UTC, date, datetime

    from pyracast.plants.incident_forecasts import issue_power_intervals

    start = datetime(2026, 6, 15, 0, 0, tzinfo=UTC)
    end = start + timedelta(minutes=30)
    q1_end = start + timedelta(minutes=15)
    valid_q1 = {
        "start": start.isoformat(),
        "end": q1_end.isoformat(),
        "complete": True,
        "energy_mwh": 1.0,
        "mean_power_mw": 4.0,
    }
    valid_q2 = {
        "start": q1_end.isoformat(),
        "end": end.isoformat(),
        "complete": True,
        "energy_mwh": 0.5,
    }

    with pytest.raises(ValueError, match="Hourly steps are required"):
        issue_power_intervals({}, 60, hourly_steps=None)

    with pytest.raises(KeyError):
        issue_power_intervals({"intervals": []}, 15)

    with pytest.raises(TypeError, match="not text"):
        issue_power_intervals({"start": 123, "end": end.isoformat(), "intervals": []}, 15)

    with pytest.raises(ValueError, match="no UTC offset"):
        issue_power_intervals(
            {"start": "2026-06-15T00:00:00", "end": end.isoformat(), "intervals": []}, 15
        )

    with pytest.raises(ValueError, match="end must follow start"):
        issue_power_intervals(
            {"start": end.isoformat(), "end": start.isoformat(), "intervals": []}, 15
        )

    with pytest.raises(TypeError, match="not an object"):
        issue_power_intervals(
            {"start": start.isoformat(), "end": end.isoformat(), "intervals": ["bad"]}, 15
        )

    with pytest.raises(ValueError, match="must be complete"):
        issue_power_intervals(
            {
                "start": start.isoformat(),
                "end": end.isoformat(),
                "intervals": [{**valid_q1, "complete": False}, valid_q2],
            },
            15,
        )

    with pytest.raises(ValueError, match="must not carry energy"):
        issue_power_intervals(
            {
                "start": start.isoformat(),
                "end": end.isoformat(),
                "intervals": [{**valid_q1, "complete": False}, valid_q2],
            },
            15,
            allow_incomplete=True,
        )

    with pytest.raises(ValueError, match="must not carry energy"):
        issue_power_intervals(
            {
                "start": start.isoformat(),
                "end": end.isoformat(),
                "intervals": [
                    {**valid_q1, "complete": False, "energy_mwh": None, "mean_power_mw": 4.0},
                    valid_q2,
                ],
            },
            15,
            allow_incomplete=True,
        )

    steps = issue_power_intervals(
        {
            "start": start.isoformat(),
            "end": end.isoformat(),
            "intervals": [
                {
                    "start": start.isoformat(),
                    "end": q1_end.isoformat(),
                    "complete": False,
                    "energy_mwh": None,
                    "mean_power_mw": None,
                },
                valid_q2,
            ],
        },
        15,
        allow_incomplete=True,
    )
    assert steps == (PowerInterval(start, q1_end, None), PowerInterval(q1_end, end, 2.0))

    _system, plant = neutral_plant(monkeypatch)
    configuration = plant.current_configuration
    assert configuration is not None
    with pytest.raises(ValueError, match="Preloaded configuration does not match outlook"):
        incident_scenario(
            {"result": {}, "configuration_id": configuration.pk + 999, "plant_id": plant.pk},
            date(2026, 6, 15),
            60,
            start,
            configuration=configuration,
        )
    with pytest.raises(ValueError, match="Preloaded configuration does not match outlook"):
        incident_scenario(
            {"result": {}, "configuration_id": configuration.pk, "plant_id": plant.pk + 999},
            date(2026, 6, 15),
            60,
            start,
            configuration=configuration,
        )
