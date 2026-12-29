import json
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

import pytest
from django.contrib.auth.models import User
from django.core.serializers.json import DjangoJSONEncoder
from django.test import Client
from django.utils import timezone

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import Membership, WorkspaceRole
from pyracast.epias import TIMEZONE as MARKET_ZONE
from pyracast.incidents.models import IncidentKind, OutageEffect
from pyracast.incidents.operations import finish_incident, save_incident
from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts.models import MethodCheck, MethodSlotJob, SlotPhase, SlotStatus
from pyracast.method_forecasts.part_out import WHOLE_PLANT, DayWithoutLosses
from pyracast.plants.capacity import Row, Values, capacity_rows, latest_capacity, sync_stations
from pyracast.plants.incident_forecasts import MethodDayPower, incident_scenario
from pyracast.plants.models import (
    IssueVersionReason,
    MeasurementBasis,
    MethodIssue,
    MethodIssueOrigin,
    MethodIssueStatus,
    MethodIssueVersion,
    ObservationQuality,
    Plant,
    PlantCapacity,
    PlantConfiguration,
    PlantMethodFacts,
    ProductionObservation,
)
from pyracast.plants.numerics import PowerInterval
from pyracast.plants.operations import create_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.plants.present_version import PRESENT_VERSION
from pyracast.regions.models import Region
from pyracast.shared_correction.part_out import WholeHour, WholePlantDay
from pyracast.solar import Daylight, daylight_window
from pyracast.trash import trash_region
from tests.support.budgets import query_budget
from tests.support.domain import System, make_system
from tests.support.incidents import incident
from tests.support.method_issues import enrol_capacity
from tests.support.plant_operations import make_plant

pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])

_HOUR = timedelta(hours=1)
_DEFAULT_DAY = date(2026, 12, 30)
_MORNING_REF = datetime(2026, 12, 29, 5, 40, tzinfo=UTC)  # 08:40 Europe/Istanbul
_NOW_PRE_GOP = datetime(2026, 12, 29, 8, 15, tzinfo=UTC)  # 11:15 Europe/Istanbul


def _url(plant: Plant, query: Mapping[str, str] | None = None) -> str:
    base = (
        f"/api/tenants/{plant.region.tenant_id}/regions/{plant.region_id}"
        f"/plants/{plant.pk}/forecast/market-clock/"
    )
    if not query:
        return base
    params = "&".join(f"{key}={value}" for key, value in query.items())
    return f"{base}?{params}"


def _client_for(user: User) -> Client:
    client = Client()
    client.force_login(user)
    return client


def _ensure_facts(plant: Plant, actor: User) -> PlantMethodFacts:
    existing = PlantMethodFacts.objects.filter(plant=plant).order_by("-revision").first()
    if existing is not None:
        return existing
    return PlantMethodFacts.objects.create(
        plant=plant,
        revision=1,
        altitude_m=850.0,
        latitude=plant.region.latitude,
        longitude=plant.region.longitude,
        history_from=date(2025, 1, 1),
        recorded_at=datetime(2026, 1, 1, tzinfo=UTC),
        actor=actor,
        reason="Test site facts",
    )


def _hourly_slots(delivery_day: date, zone_name: str) -> list[tuple[datetime, datetime]]:
    start, end = local_day_bounds(delivery_day, zone_name)
    cursor = start.astimezone(UTC)
    end_utc = end.astimezone(UTC)
    slots: list[tuple[datetime, datetime]] = []
    while cursor < end_utc:
        slots.append((cursor, cursor + _HOUR))
        cursor += _HOUR
    return slots


def _build_payloads_and_steps(
    plant: Plant,
    configuration: PlantConfiguration,
    delivery_day: date,
    hourly_mwh: Mapping[int, float | None],
    *,
    daylight_windows: list[dict[str, str]] | None = None,
    include_windows_key: bool = True,
    limit_mw: float | None = 10.0,
    dc_capacity_mw: float = 10.0,
    export_limit_mw: float | None = 10.0,
    inverter_capacity_mw: float | None = 10.0,
    omitted_indices: frozenset[int] = frozenset(),
) -> tuple[dict[str, Any], list[dict[str, Any]], Daylight]:
    zone = configuration.timezone
    slots = _hourly_slots(delivery_day, zone)
    computed_daylight = daylight_window(
        delivery_day, zone, configuration.latitude, configuration.longitude
    )
    if daylight_windows is None:
        daylight_windows = [
            {"start": s.astimezone(UTC).isoformat(), "end": e.astimezone(UTC).isoformat()}
            for s, e in computed_daylight.windows
        ]
    intervals: list[dict[str, Any]] = []
    steps: list[dict[str, Any]] = []
    total = 0.0
    for index, (start, end) in enumerate(slots):
        energy = hourly_mwh.get(index, 0.0)
        step_mw = 0.0 if energy is None else float(energy)
        steps.append(
            {
                "start": start.isoformat(),
                "end": end.isoformat(),
                "power_mw": step_mw,
                "source": "blend",
            }
        )
        if index in omitted_indices:
            continue
        if energy is not None:
            total += float(energy)
        intervals.append(
            {
                "start": start.isoformat(),
                "end": end.isoformat(),
                "complete": energy is not None,
                "energy_mwh": energy,
                "mean_power_mw": energy,
                "quality_flags": [],
            }
        )
    daylight_dict: dict[str, Any] = {
        "status": "polar_night" if not daylight_windows else "normal",
        "sunrise": daylight_windows[0]["start"] if daylight_windows else None,
        "sunset": daylight_windows[-1]["end"] if daylight_windows else None,
        "complete": True,
        "energy_mwh": total,
        "duration_seconds": 36000.0 if daylight_windows else 0.0,
        "coverage_seconds": 36000.0 if daylight_windows else 0.0,
        "valid_coverage_seconds": 36000.0 if daylight_windows else 0.0,
        "coverage_fraction": 1.0 if daylight_windows else 0.0,
    }
    if include_windows_key:
        daylight_dict["windows"] = daylight_windows
    payload = {
        "60": {
            "start": slots[0][0].isoformat(),
            "end": slots[-1][1].isoformat(),
            "resolution_minutes": 60,
            "complete": True,
            "energy_mwh": total,
            "limit_mw": limit_mw,
            "quality_flags": [],
            "daylight": daylight_dict,
            "configuration": {
                "id": configuration.pk,
                "revision": configuration.revision,
                "dc_capacity_mw": dc_capacity_mw,
                "inverter_capacity_mw": inverter_capacity_mw,
                "export_limit_mw": export_limit_mw,
                "measurement_basis": configuration.measurement_basis,
            },
            "intervals": intervals,
        }
    }
    return payload, steps, computed_daylight


def _weather_inputs(
    run_id: int = 1001,
    run_start: str = "2026-12-29T00:00:00+00:00",
    *,
    meter_sha256: str = "a" * 64,
    age_hours_sha256: str = "b" * 64,
    corrected: bool = True,
    incident_revision_ids: list[int] | None = None,
    provisional_clock: dict[str, Any] | None = None,
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    data: dict[str, Any] = {
        "target_runs": {
            "ecmwf_ifs": {"id": run_id, "initialised_at": run_start},
        },
        "centre_runs": {
            "target": {
                "weathernext": {"id": run_id + 10, "starts_at": run_start},
            }
        },
        "meter_sha256": meter_sha256,
        "age_hours_sha256": age_hours_sha256,
        "calculation": {"corrected": corrected},
        "incident_revision_ids": list(incident_revision_ids or ()),
    }
    if provisional_clock is not None:
        data["provisional_clock"] = provisional_clock
    if extra:
        data.update(extra)
    return data


def _create_issue(
    plant: Plant,
    actor: User,
    delivery_day: date,
    hourly_mwh: Mapping[int, float | None],
    *,
    reference_at: datetime = _MORNING_REF,
    slot_at: datetime | None = None,
    issued_at: datetime | None = None,
    inputs: dict[str, Any] | None = None,
    version: str = PRESENT_VERSION,
    origin: MethodIssueOrigin = MethodIssueOrigin.LIVE,
    mode: str = "paid",
    capacity: PlantCapacity | None = None,
    configuration: PlantConfiguration | None = None,
    diagnostics: dict[str, Any] | None = None,
    stages: dict[str, Any] | None = None,
    daylight_windows: list[dict[str, str]] | None = None,
    include_windows_key: bool = True,
    frozen_incidents: tuple[Any, ...] = (),
    omitted_indices: frozenset[int] = frozenset(),
) -> MethodIssue:
    config = configuration or plant.current_configuration
    assert config is not None
    cap = capacity or latest_capacity(plant.pk)
    assert cap is not None
    cap_row = capacity_rows(cap)[0]
    facts = _ensure_facts(plant, actor)
    effective_slot = slot_at or reference_at
    effective_issued = issued_at or (effective_slot + timedelta(minutes=5))
    payloads, steps, daylight = _build_payloads_and_steps(
        plant,
        config,
        delivery_day,
        hourly_mwh,
        daylight_windows=daylight_windows,
        include_windows_key=include_windows_key,
        limit_mw=cap_row.export_limit_mw,
        dc_capacity_mw=cap_row.dc_capacity_mw,
        export_limit_mw=cap_row.export_limit_mw,
        inverter_capacity_mw=cap_row.inverter_capacity_mw,
        omitted_indices=omitted_indices,
    )
    scenario: dict[str, Any] | None = None
    if frozen_incidents:
        power_intervals = tuple(
            PowerInterval(
                datetime.fromisoformat(row["start"]),
                datetime.fromisoformat(row["end"]),
                float(row["power_mw"]),
            )
            for row in steps
        )
        scenario = json.loads(
            json.dumps(
                incident_scenario(
                    payloads["60"],
                    config,
                    MethodDayPower(power_intervals, daylight, cap_row),
                    frozen_incidents,
                    60,
                    effective_slot,
                ),
                cls=DjangoJSONEncoder,
            )
        )
    day_start, _ = local_day_bounds(delivery_day, config.timezone)
    cutoff_at = (
        daylight.windows[0][0].astimezone(UTC) if daylight.windows else day_start.astimezone(UTC)
    )
    return MethodIssue.objects.create(
        plant=plant,
        configuration=config,
        facts=facts,
        capacity=cap,
        version=version,
        slot_at=effective_slot,
        reference_at=reference_at,
        target_date=delivery_day,
        cutoff_at=cutoff_at,
        issued_at=effective_issued,
        mode=mode,
        origin=origin,
        status=MethodIssueStatus.ISSUED,
        payloads=payloads,
        outage_scenarios={"60": scenario},
        steps=steps,
        stages=stages,
        inputs=_weather_inputs() if inputs is None else inputs,
        diagnostics={"method": {"record_days": 60}} if diagnostics is None else diagnostics,
    )


def _create_version(
    issue: MethodIssue,
    hourly_mwh: Mapping[int, float | None],
    *,
    version_number: int,
    committed_at: datetime,
    reason: IssueVersionReason = IssueVersionReason.OUTAGE_RECORD,
    capacity: PlantCapacity | None = None,
    incident_revision_ids: list[int] | None = None,
    inputs: dict[str, Any] | None = None,
    stages: dict[str, Any] | None = None,
    diagnostics: dict[str, Any] | None = None,
) -> MethodIssueVersion:
    cap = capacity or issue.capacity
    cap_row = capacity_rows(cap)[0]
    config = issue.configuration
    assert config is not None
    payloads, steps, _daylight = _build_payloads_and_steps(
        issue.plant,
        config,
        issue.target_date,
        hourly_mwh,
        limit_mw=cap_row.export_limit_mw,
        dc_capacity_mw=cap_row.dc_capacity_mw,
        export_limit_mw=cap_row.export_limit_mw,
        inverter_capacity_mw=cap_row.inverter_capacity_mw,
    )
    fp = f"{version_number:064x}"
    rev_ids = list(incident_revision_ids or ())
    ver_inputs = dict(issue.inputs if inputs is None else inputs)
    ver_inputs["incident_revision_ids"] = rev_ids
    return MethodIssueVersion.objects.create(
        issue=issue,
        plant=issue.plant,
        capacity=cap,
        version_number=version_number,
        call_fingerprint=fp,
        day_fingerprint=fp,
        incident_revision_ids=rev_ids,
        reason=reason,
        calculated_at=committed_at - timedelta(seconds=5),
        committed_at=committed_at,
        inputs=ver_inputs,
        diagnostics=issue.diagnostics if diagnostics is None else diagnostics,
        payloads=payloads,
        steps=steps,
        stages=stages,
    )


def _whole_plant_stages(
    delivery_day: date,
    zone: str,
    whole_mwh: Mapping[int, float | None],
    *,
    cap_mw: float = 10.0,
) -> dict[str, Any]:
    slots = _hourly_slots(delivery_day, zone)
    hours = tuple(
        WholeHour(
            power_mw=whole_mwh.get(index, 0.0),
            uncapped_mw=(
                ()
                if whole_mwh.get(index, 0.0) in (None, 0.0)
                else (float(whole_mwh.get(index, 0.0) or 0.0),)
            ),
        )
        for index in range(len(slots))
    )
    day = DayWithoutLosses(WholePlantDay(cap_mw, hours), (), 850.0)
    return {WHOLE_PLANT: day.as_dict()}


def _setup_plant(
    monkeypatch: pytest.MonkeyPatch,
    *,
    now: datetime = _NOW_PRE_GOP,
    label: str = "clock",
    approved: bool = True,
) -> tuple[System, Plant]:
    if not approved:
        system = make_system(approved=False, label=label)
        plant = create_plant(
            Member(system.member),
            system.tenant.pk,
            system.region.pk,
            PlantParameters(production_start=date(2025, 1, 1), name=f"Plant {label}"),
            Values(10.0, 10.0),
        )
        monkeypatch.setattr(timezone, "now", lambda: now)
        return system, plant
    system, plant = make_plant(monkeypatch, label=label)
    enrol_capacity(
        plant,
        system.member,
        now - timedelta(days=30),
        (
            Row(
                1,
                date(2025, 1, 1),
                10.0,
                10.0,
                inverter_capacity_mw=10.0,
                inverter_station_count=4,
                stations=sync_stations((), 4, 10.0),
            ),
        ),
    )
    monkeypatch.setattr(timezone, "now", lambda: now)
    return system, plant


def test_tenant_isolation_approval_visibility_and_query_validation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system_a, plant_a = _setup_plant(monkeypatch, label="clock-a")
    system_b, plant_b = _setup_plant(monkeypatch, label="clock-b")
    viewer_a = User.objects.create_user(username="viewer-clock-a")
    Membership.objects.create(user=viewer_a, tenant=system_a.tenant, role=WorkspaceRole.VIEWER)

    assert Client().get(_url(plant_a)).status_code == 401
    assert _client_for(system_b.member).get(_url(plant_a)).status_code == 403
    wrong_region_url = (
        f"/api/tenants/{system_a.tenant.pk}/regions/{system_b.region.pk}"
        f"/plants/{plant_a.pk}/forecast/market-clock/"
    )
    assert _client_for(system_a.member).get(wrong_region_url).status_code == 404
    assert (
        _client_for(system_a.member)
        .get(_url(plant_a).replace(f"/plants/{plant_a.pk}/", f"/plants/{plant_b.pk}/"))
        .status_code
        == 404
    )

    # Approved plant with no live forecast yet -> 200 forecast_unavailable for admin & viewer
    for user in (system_a.member, viewer_a):
        resp = _client_for(user).get(_url(plant_a))
        assert resp.status_code == 200
        body = resp.json()
        assert body["date"] == _DEFAULT_DAY.isoformat()
        assert body["unavailable_reason"] == "forecast_unavailable"
        assert body["morning"] is None
        assert body["latest"] is None
        assert body["cause"] is None
        assert body["hours"] == []
        assert body["gates"]["gop"]["open"] is True
        assert body["gates"]["kgup"]["open"] is True
        assert body["gates"]["last_plan_update"]["open"] is True

    # Invalid query params & out-of-range dates
    client_a = _client_for(system_a.member)
    for bad_qs in ("date=", "date=not-a-date", "date=2026-12-30&date=2026-12-31", "extra=1"):
        bad = client_a.get(f"{_url(plant_a)}?{bad_qs}")
        assert bad.status_code == 400
        assert bad.json()["code"] == "invalid_request"
    too_far = client_a.get(_url(plant_a, {"date": "2027-01-05"}))
    assert too_far.status_code == 400
    assert too_far.json()["code"] == "date_out_of_range"

    # Unapproved plant -> 200 configuration_unavailable
    unapproved_sys, unapproved_plant = _setup_plant(
        monkeypatch, label="clock-unapproved", approved=False
    )
    unapproved_resp = _client_for(unapproved_sys.member).get(_url(unapproved_plant))
    assert unapproved_resp.status_code == 200
    assert unapproved_resp.json()["unavailable_reason"] == "configuration_unavailable"
    assert unapproved_resp.json()["hours"] == []

    # Delivery closed -> 200 forecasts_off
    Region.objects.filter(pk=plant_a.region_id).update(
        delivery_ends_at=datetime(2026, 12, 29, 0, 0, tzinfo=MARKET_ZONE),
    )
    off_resp = client_a.get(_url(plant_a))
    assert off_resp.status_code == 200
    assert off_resp.json()["unavailable_reason"] == "forecasts_off"
    assert off_resp.json()["forecasts_off_since"] == "2026-12-29"
    assert off_resp.json()["hours"] == []

    # Trashed region -> 404
    trash_region(Member(system_a.member), system_a.tenant.pk, system_a.region.pk)
    assert client_a.get(_url(plant_a)).status_code == 404


def test_default_delivery_day_uses_istanbul_midnight(monkeypatch: pytest.MonkeyPatch) -> None:
    # 2026-12-29 22:30 UTC == 2026-12-30 01:30 Europe/Istanbul -> tomorrow is 2026-12-31
    late_utc = datetime(2026, 12, 29, 22, 30, tzinfo=UTC)
    system, plant = _setup_plant(monkeypatch, now=late_utc, label="clock-midnight")
    resp = _client_for(system.member).get(_url(plant))
    assert resp.status_code == 200
    assert resp.json()["date"] == "2026-12-31"


def test_unchanged_weather_update_and_net_zero_day_deltas(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = _setup_plant(monkeypatch, label="clock-weather")
    morning_hours = {9: 4.0, 10: 5.0, 11: 6.0, 12: 5.5, 13: 4.5}
    _create_issue(
        plant,
        system.member,
        _DEFAULT_DAY,
        morning_hours,
        reference_at=_MORNING_REF,
        issued_at=datetime(2026, 12, 29, 6, 0, tzinfo=UTC),  # exact 09:00:00 Istanbul boundary
    )
    client = _client_for(system.member)

    # Identical morning and latest -> unchanged
    unchanged = client.get(_url(plant)).json()
    assert unchanged["unavailable_reason"] is None
    assert unchanged["cause"] == "unchanged"
    assert unchanged["morning"]["updated_at"] is None
    assert unchanged["latest"]["updated_at"] is None
    assert unchanged["morning"]["outage_adjusted"] is False
    assert unchanged["latest"]["outage_adjusted"] is False
    assert len(unchanged["hours"]) > 0
    assert all(
        row["cause"] == "unchanged" and row["delta_mwh"] == 0.0 for row in unchanged["hours"]
    )
    # Strictly no night hours (e.g. 00:00 or 23:00 Istanbul) and zero trade/position claims
    starts = [
        datetime.fromisoformat(row["start"]).astimezone(MARKET_ZONE).hour
        for row in unchanged["hours"]
    ]
    assert 0 not in starts
    assert 23 not in starts
    payload_text = str(unchanged).lower()
    for forbidden in ("sold", "position", "trade", "ecmwf", "weathernext"):
        assert forbidden not in payload_text

    # Later weather refresh where +1.0 and -1.0 sum to 0.0 -> still weather_update, never unchanged
    refreshed_hours = {9: 4.0, 10: 6.0, 11: 6.0, 12: 4.5, 13: 4.5}
    _create_issue(
        plant,
        system.member,
        _DEFAULT_DAY,
        refreshed_hours,
        reference_at=datetime(2026, 12, 29, 7, 30, tzinfo=UTC),
        slot_at=datetime(2026, 12, 29, 7, 30, tzinfo=UTC),
        issued_at=datetime(2026, 12, 29, 7, 35, tzinfo=UTC),
        inputs=_weather_inputs(run_id=2002, run_start="2026-12-29T06:00:00+00:00"),
    )
    updated = client.get(_url(plant)).json()
    assert updated["cause"] == "weather_update"
    by_hour = {
        datetime.fromisoformat(row["start"]).astimezone(MARKET_ZONE).hour: row
        for row in updated["hours"]
    }
    assert by_hour[10]["delta_mwh"] == 1.0
    assert by_hour[10]["cause"] == "weather_update"
    assert by_hour[12]["delta_mwh"] == -1.0
    assert by_hour[12]["cause"] == "weather_update"
    assert by_hour[11]["delta_mwh"] == 0.0
    assert by_hour[11]["cause"] == "unchanged"


def test_morning_cutoff_guards_and_missing_morning_cases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = _setup_plant(monkeypatch, label="clock-cutoff")
    client = _client_for(system.member)

    # D-2 morning issue must NOT count as D-1 morning, though latest still shows it
    d_minus_2 = datetime(2026, 12, 28, 5, 40, tzinfo=UTC)
    _create_issue(
        plant,
        system.member,
        _DEFAULT_DAY,
        {10: 4.0, 11: 5.0},
        reference_at=d_minus_2,
        issued_at=d_minus_2 + timedelta(minutes=5),
    )
    res_d2 = client.get(_url(plant)).json()
    assert res_d2["morning"] is None
    assert res_d2["latest"] is not None
    assert res_d2["cause"] == "missing_morning"
    assert all(
        row["morning_mwh"] is None
        and row["delta_mwh"] is None
        and row["cause"] == "missing_morning"
        for row in res_d2["hours"]
    )

    # D-1 morning issue whose MethodCheck finished AFTER 09:00 Istanbul (06:00 UTC) -> NOT morning
    late_check_issue = _create_issue(
        plant,
        system.member,
        _DEFAULT_DAY,
        {10: 4.5, 11: 5.5},
        reference_at=_MORNING_REF,
        slot_at=_MORNING_REF,
        issued_at=datetime(2026, 12, 29, 5, 55, tzinfo=UTC),
    )
    job = MethodSlotJob.objects.create(
        plant=plant,
        slot_at=_MORNING_REF,
        status=SlotStatus.SUCCEEDED,
        phase=SlotPhase.WINDOW,
        available_at=_MORNING_REF,
        finished_at=datetime(2026, 12, 29, 6, 2, tzinfo=UTC),
    )
    MethodCheck.objects.create(
        job=job,
        check_at=_MORNING_REF,
        started_at=_MORNING_REF,
        finished_at=datetime(2026, 12, 29, 6, 2, tzinfo=UTC),  # 09:02 Istanbul
        runs=[],
        issued=[{"label": _MORNING_REF.isoformat(), "day": _DEFAULT_DAY.isoformat()}],
        late_days=[],
        meter_day_complete=True,
    )
    res_late_check = client.get(_url(plant)).json()
    assert res_late_check["morning"] is None
    assert res_late_check["cause"] == "missing_morning"
    assert res_late_check["latest"]["issued_at"] == late_check_issue.issued_at.isoformat().replace(
        "+00:00", "Z"
    )


def test_pre_and_post_nine_versions_live_stops_and_cancelled_frozen_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = _setup_plant(monkeypatch, label="clock-versions")
    client = _client_for(system.member)
    day_10 = datetime(2026, 12, 30, 7, 0, tzinfo=UTC)  # 10:00 Istanbul
    day_12 = datetime(2026, 12, 30, 9, 0, tzinfo=UTC)  # 12:00 Istanbul
    day_13 = datetime(2026, 12, 30, 10, 0, tzinfo=UTC)  # 13:00 Istanbul

    # Pre-09:00 partial station outage (at 08:50 Istanbul -> version committed at 08:58 Istanbul)
    monkeypatch.setattr(timezone, "now", lambda: datetime(2026, 12, 29, 5, 50, tzinfo=UTC))
    early_outage = incident(
        system,
        plant,
        day_10,
        day_12,
        effect=OutageEffect.STATIONS_OUT,
        stations_out=[1],
        available_dc_mw=None,
    )
    early_rev = early_outage.revisions.get().pk

    morning_issue = _create_issue(
        plant,
        system.member,
        _DEFAULT_DAY,
        {10: 6.0, 11: 6.0, 12: 6.0},
        reference_at=_MORNING_REF,
        issued_at=datetime(2026, 12, 29, 5, 45, tzinfo=UTC),
    )
    v1 = _create_version(
        morning_issue,
        {10: 4.5, 11: 4.5, 12: 6.0},
        version_number=1,
        committed_at=datetime(2026, 12, 29, 5, 58, tzinfo=UTC),  # 08:58 Istanbul
        incident_revision_ids=[early_rev],
    )

    # Post-09:00 second outage (12:00-13:00 reduced capacity -> version committed at 11:00 Istanbul)
    monkeypatch.setattr(timezone, "now", lambda: datetime(2026, 12, 29, 7, 55, tzinfo=UTC))
    later_outage = incident(
        system,
        plant,
        day_12,
        day_13,
        effect=OutageEffect.REDUCED_CAPACITY,
        stations_out=[],
        available_dc_mw=5.0,
    )
    later_rev = later_outage.revisions.get().pk
    v2 = _create_version(
        morning_issue,
        {10: 4.5, 11: 4.5, 12: 3.0},
        version_number=2,
        committed_at=datetime(2026, 12, 29, 8, 0, tzinfo=UTC),  # 11:00 Istanbul
        incident_revision_ids=[early_rev, later_rev],
    )

    monkeypatch.setattr(timezone, "now", lambda: _NOW_PRE_GOP)
    body = client.get(_url(plant)).json()
    assert body["morning"]["updated_at"] == v1.committed_at.isoformat().replace("+00:00", "Z")
    assert body["latest"]["updated_at"] == v2.committed_at.isoformat().replace("+00:00", "Z")
    assert body["cause"] == "outage_edit"
    by_hour = {
        datetime.fromisoformat(row["start"]).astimezone(MARKET_ZONE).hour: row
        for row in body["hours"]
    }
    assert by_hour[10]["morning_mwh"] == 4.5
    assert by_hour[10]["latest_mwh"] == 4.5
    assert by_hour[10]["cause"] == "unchanged"
    assert by_hour[11]["cause"] == "unchanged"
    assert by_hour[12]["morning_mwh"] == 6.0
    assert by_hour[12]["latest_mwh"] == 3.0
    assert by_hour[12]["delta_mwh"] == -3.0
    assert by_hour[12]["cause"] == "outage_edit"

    # Now add a post-09:00 live full stop (11:00-12:00) without a new MethodIssueVersion
    monkeypatch.setattr(timezone, "now", lambda: datetime(2026, 12, 29, 8, 10, tzinfo=UTC))
    incident(system, plant, day_10 + _HOUR, day_12, effect=OutageEffect.PLANT_STOPPED)
    monkeypatch.setattr(timezone, "now", lambda: _NOW_PRE_GOP)
    with_stop = client.get(_url(plant)).json()
    by_hour_stop = {
        datetime.fromisoformat(row["start"]).astimezone(MARKET_ZONE).hour: row
        for row in with_stop["hours"]
    }
    assert by_hour_stop[11]["latest_mwh"] == 0.0
    assert by_hour_stop[11]["delta_mwh"] == -4.5
    assert by_hour_stop[11]["cause"] == "outage_edit"


def test_cancelled_frozen_morning_stop_attributes_positive_delta_to_outage_edit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = _setup_plant(monkeypatch, label="clock-frozen-stop")
    day_10 = datetime(2026, 12, 30, 7, 0, tzinfo=UTC)
    day_12 = datetime(2026, 12, 30, 9, 0, tzinfo=UTC)

    monkeypatch.setattr(timezone, "now", lambda: datetime(2026, 12, 29, 5, 30, tzinfo=UTC))
    stop = incident(system, plant, day_10, day_12, effect=OutageEffect.PLANT_STOPPED)
    from pyracast.incidents.evidence import select_incidents

    frozen = select_incidents(plant.pk, day_10, day_12, datetime(2026, 12, 29, 5, 40, tzinfo=UTC))
    _create_issue(
        plant,
        system.member,
        _DEFAULT_DAY,
        {10: 5.0, 11: 5.0, 12: 5.0},
        reference_at=_MORNING_REF,
        issued_at=datetime(2026, 12, 29, 5, 45, tzinfo=UTC),
        frozen_incidents=frozen,
    )
    # Cancel the stop after 09:00 Istanbul -> latest rises back to 5.0 MWh
    monkeypatch.setattr(timezone, "now", lambda: datetime(2026, 12, 29, 7, 30, tzinfo=UTC))
    finish_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        incident_id=stop.pk,
        expected_revision=stop.revision,
        cancel=True,
    )
    monkeypatch.setattr(timezone, "now", lambda: _NOW_PRE_GOP)
    body = _client_for(system.member).get(_url(plant)).json()
    assert body["morning"]["outage_adjusted"] is True
    assert body["latest"]["outage_adjusted"] is False
    assert body["cause"] == "outage_edit"
    by_hour = {
        datetime.fromisoformat(row["start"]).astimezone(MARKET_ZONE).hour: row
        for row in body["hours"]
    }
    assert by_hour[10]["morning_mwh"] == 0.0
    assert by_hour[10]["latest_mwh"] == 5.0
    assert by_hour[10]["delta_mwh"] == 5.0
    assert by_hour[10]["cause"] == "outage_edit"


def test_export_limit_grid_limit_and_combined_both_causes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = _setup_plant(monkeypatch, label="clock-limit")
    client = _client_for(system.member)
    day_9 = datetime(2026, 12, 30, 6, 0, tzinfo=UTC)  # 09:00 Istanbul
    day_13 = datetime(2026, 12, 30, 10, 0, tzinfo=UTC)  # 13:00 Istanbul
    day_14 = datetime(2026, 12, 30, 11, 0, tzinfo=UTC)  # 14:00 Istanbul

    morning_whole = {9: 2.0, 10: 7.0, 11: 8.0, 12: 6.0, 13: 5.0}
    _create_issue(
        plant,
        system.member,
        _DEFAULT_DAY,
        morning_whole,
        reference_at=_MORNING_REF,
        issued_at=datetime(2026, 12, 29, 5, 45, tzinfo=UTC),
        stages=_whole_plant_stages(_DEFAULT_DAY, plant.region.timezone, morning_whole),
    )

    # Zero-MW temporary grid limit at 12:00-13:00 (replayed live via whole_plant stages)
    monkeypatch.setattr(timezone, "now", lambda: datetime(2026, 12, 29, 7, 15, tzinfo=UTC))
    save_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        kind=IncidentKind.GRID,
        title="Grid curtailment",
        notes="",
        starts_at=day_13 - _HOUR,
        ends_at=day_13,
        effect=OutageEffect.GRID_LIMIT,
        stations_out=[],
        available_dc_mw=None,
        grid_limit_mw=0.0,
    )
    monkeypatch.setattr(timezone, "now", lambda: _NOW_PRE_GOP)
    limit_only = client.get(_url(plant)).json()
    assert limit_only["cause"] == "export_limit"
    by_hour = {
        datetime.fromisoformat(row["start"]).astimezone(MARKET_ZONE).hour: row
        for row in limit_only["hours"]
    }
    assert by_hour[12]["latest_mwh"] == 0.0
    assert by_hour[12]["delta_mwh"] == -6.0
    assert by_hour[12]["cause"] == "export_limit"

    # Add a non-binding 5 MW grid limit across 09:00-13:00 AND a weather refresh:
    # Hour 09 (2.0 -> 2.5 MW < 5.0) is weather_update; Hour 11 (8.0 -> 5.0) is both!
    monkeypatch.setattr(timezone, "now", lambda: datetime(2026, 12, 29, 7, 20, tzinfo=UTC))
    save_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        kind=IncidentKind.GRID,
        title="Grid cap 5 MW",
        notes="",
        starts_at=day_9,
        ends_at=day_13,
        effect=OutageEffect.GRID_LIMIT,
        stations_out=[],
        available_dc_mw=None,
        grid_limit_mw=5.0,
    )
    # Also add an outage edit on hour 13:00-14:00 so hour 13 is both (weather + outage)
    incident(system, plant, day_13, day_14, effect=OutageEffect.PLANT_STOPPED)
    latest_whole = {9: 2.5, 10: 7.5, 11: 8.5, 12: 6.5, 13: 5.5}
    _create_issue(
        plant,
        system.member,
        _DEFAULT_DAY,
        latest_whole,
        reference_at=datetime(2026, 12, 29, 7, 30, tzinfo=UTC),
        slot_at=datetime(2026, 12, 29, 7, 30, tzinfo=UTC),
        issued_at=datetime(2026, 12, 29, 7, 35, tzinfo=UTC),
        inputs=_weather_inputs(run_id=3003, run_start="2026-12-29T06:00:00+00:00"),
        stages=_whole_plant_stages(_DEFAULT_DAY, plant.region.timezone, latest_whole),
    )
    monkeypatch.setattr(timezone, "now", lambda: _NOW_PRE_GOP)
    combined = client.get(_url(plant)).json()
    assert combined["cause"] == "both"
    by_hour_both = {
        datetime.fromisoformat(row["start"]).astimezone(MARKET_ZONE).hour: row
        for row in combined["hours"]
    }
    assert by_hour_both[9]["cause"] == "weather_update"
    assert by_hour_both[11]["cause"] == "both"
    assert by_hour_both[13]["cause"] == "both"


def test_permanent_export_limit_vs_non_export_capacity_and_unexplained_causes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = _setup_plant(monkeypatch, label="clock-perm-limit")
    client = _client_for(system.member)
    morning_issue = _create_issue(
        plant,
        system.member,
        _DEFAULT_DAY,
        {10: 4.0, 11: 8.0, 12: 9.0},
        reference_at=_MORNING_REF,
        issued_at=datetime(2026, 12, 29, 5, 45, tzinfo=UTC),
    )
    # Lower permanent export_limit_mw from 10.0 to 6.0 (effective cap changes from 10 to 6)
    base_row = capacity_rows(latest_capacity(plant.pk))[0]  # type: ignore[arg-type]
    lowered_cap = enrol_capacity(
        plant,
        system.member,
        datetime(2026, 12, 29, 7, 0, tzinfo=UTC),
        (replace(base_row, export_limit_mw=6.0),),
    )
    _create_version(
        morning_issue,
        {10: 4.0, 11: 6.0, 12: 6.0},
        version_number=1,
        committed_at=datetime(2026, 12, 29, 7, 10, tzinfo=UTC),
        reason=IssueVersionReason.CAPACITY_RECORD,
        capacity=lowered_cap,
    )
    perm_body = client.get(_url(plant)).json()
    assert perm_body["cause"] == "export_limit"
    by_hour = {
        datetime.fromisoformat(row["start"]).astimezone(MARKET_ZONE).hour: row
        for row in perm_body["hours"]
    }
    assert by_hour[10]["cause"] == "unchanged"
    assert by_hour[11]["cause"] == "export_limit"
    assert by_hour[11]["delta_mwh"] == -2.0

    # Changing DC capacity (not export limit) -> unexplained -> cause is None
    dc_cap = enrol_capacity(
        plant,
        system.member,
        datetime(2026, 12, 29, 7, 20, tzinfo=UTC),
        (replace(base_row, dc_capacity_mw=12.0, export_limit_mw=10.0),),
    )
    _create_version(
        morning_issue,
        {10: 4.8, 11: 8.5, 12: 9.5},
        version_number=2,
        committed_at=datetime(2026, 12, 29, 7, 25, tzinfo=UTC),
        reason=IssueVersionReason.CAPACITY_RECORD,
        capacity=dc_cap,
    )
    dc_body = client.get(_url(plant)).json()
    assert dc_body["cause"] is None
    assert all(
        row["cause"] is None for row in dc_body["hours"] if row["delta_mwh"] not in (None, 0.0)
    )

    # New issue with identical weather runs but changed meter_sha256 -> NOT weather_update (None)
    _create_issue(
        plant,
        system.member,
        _DEFAULT_DAY,
        {10: 4.2, 11: 8.2, 12: 9.2},
        reference_at=datetime(2026, 12, 29, 7, 40, tzinfo=UTC),
        slot_at=datetime(2026, 12, 29, 7, 40, tzinfo=UTC),
        issued_at=datetime(2026, 12, 29, 7, 45, tzinfo=UTC),
        capacity=morning_issue.capacity,
        inputs=_weather_inputs(meter_sha256="c" * 64),
    )
    meter_body = client.get(_url(plant)).json()
    assert meter_body["cause"] is None


def test_unexplained_edge_cases_and_pending_outage_hours(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = _setup_plant(monkeypatch, label="clock-edges")
    client = _client_for(system.member)

    # Case 1: export_limit_mw changed while inverter_capacity_mw is lower (no effective cap change)
    base_row = capacity_rows(latest_capacity(plant.pk))[0]  # type: ignore[arg-type]
    low_inv_cap = enrol_capacity(
        plant,
        system.member,
        datetime(2026, 12, 28, 12, 0, tzinfo=UTC),
        (replace(base_row, inverter_capacity_mw=5.0, export_limit_mw=10.0),),
    )
    morning_issue = _create_issue(
        plant,
        system.member,
        _DEFAULT_DAY,
        {10: 4.0, 11: 5.0},
        reference_at=_MORNING_REF,
        issued_at=datetime(2026, 12, 29, 5, 45, tzinfo=UTC),
        capacity=low_inv_cap,
        inputs={
            "target_runs": {"ecmwf_ifs": {"id": 1, "initialised_at": "2026-12-29T00:00:00+00:00"}},
            "meter_snapshot_ids": [1],
        },
    )
    ineffective_cap = enrol_capacity(
        plant,
        system.member,
        datetime(2026, 12, 29, 7, 0, tzinfo=UTC),
        (replace(base_row, inverter_capacity_mw=5.0, export_limit_mw=8.0),),
    )
    _create_version(
        morning_issue,
        {10: 4.1, 11: 5.0},
        version_number=1,
        committed_at=datetime(2026, 12, 29, 7, 5, tzinfo=UTC),
        reason=IssueVersionReason.CAPACITY_RECORD,
        capacity=ineffective_cap,
        inputs=dict(morning_issue.inputs),
    )
    # No effective cap change & no weather/outage change -> delta cannot be blamed on export_limit
    ineff_body = client.get(_url(plant)).json()
    assert ineff_body["cause"] is None

    # Case 2: meter_snapshot_ids changed when meter_sha256 absent -> unexplained None
    _create_issue(
        plant,
        system.member,
        _DEFAULT_DAY,
        {10: 4.3, 11: 5.0},
        reference_at=datetime(2026, 12, 29, 7, 20, tzinfo=UTC),
        slot_at=datetime(2026, 12, 29, 7, 20, tzinfo=UTC),
        issued_at=datetime(2026, 12, 29, 7, 25, tzinfo=UTC),
        capacity=low_inv_cap,
        inputs={
            "target_runs": {"ecmwf_ifs": {"id": 2, "initialised_at": "2026-12-29T06:00:00+00:00"}},
            "meter_snapshot_ids": [1, 2],
        },
    )
    assert client.get(_url(plant)).json()["cause"] is None

    # Case 3: legacy issue (no whole_plant stages) with new partial outage -> pending hour is None
    day2 = date(2026, 12, 31)
    _create_issue(
        plant,
        system.member,
        day2,
        {10: 4.0, 11: 5.0},
        reference_at=datetime(2026, 12, 30, 5, 40, tzinfo=UTC),
        issued_at=datetime(2026, 12, 30, 5, 45, tzinfo=UTC),
        capacity=low_inv_cap,
    )
    monkeypatch.setattr(timezone, "now", lambda: datetime(2026, 12, 30, 8, 15, tzinfo=UTC))
    incident(
        system,
        plant,
        datetime(2026, 12, 31, 7, 0, tzinfo=UTC),
        datetime(2026, 12, 31, 8, 0, tzinfo=UTC),
        effect=OutageEffect.STATIONS_OUT,
        stations_out=[1],
        available_dc_mw=None,
    )
    pending_body = client.get(_url(plant, {"date": day2.isoformat()})).json()
    by_hour = {
        datetime.fromisoformat(row["start"]).astimezone(MARKET_ZONE).hour: row
        for row in pending_body["hours"]
    }
    assert by_hour[10]["latest_mwh"] is None
    assert by_hour[10]["delta_mwh"] is None
    assert by_hour[10]["cause"] is None
    assert pending_body["cause"] is None


def test_daylight_boundaries_legacy_windows_polar_night_dst_and_rounding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = _setup_plant(monkeypatch, label="clock-daylight")
    client = _client_for(system.member)

    # Exact sunrise 06:47 Istanbul includes 06:00-07:00; exact sunset 18:00 excludes 18:00-19:00.
    # Decimal rounding: 1.0004 -> 1.000, 1.0009 -> 1.001, diff = 0.0005 -> 0.001 (ROUND_HALF_UP),
    # 2.0004 -> 2.000, 2.0008 -> 2.001, diff = 0.0004 -> 0.000 (subtract before rounding).
    custom_windows = [{"start": "2026-12-30T03:47:00+00:00", "end": "2026-12-30T15:00:00+00:00"}]
    _create_issue(
        plant,
        system.member,
        _DEFAULT_DAY,
        {6: 0.1, 10: 1.0004, 11: 2.0004, 17: 0.2, 18: 0.5},
        reference_at=_MORNING_REF,
        issued_at=datetime(2026, 12, 29, 5, 45, tzinfo=UTC),
        daylight_windows=custom_windows,
        omitted_indices=frozenset({7}),  # missing morning hour 07:00
    )
    _create_issue(
        plant,
        system.member,
        _DEFAULT_DAY,
        {6: 0.1, 7: 0.5, 10: 1.0009, 11: 2.0008, 17: 0.2, 18: 0.5},
        reference_at=datetime(2026, 12, 29, 7, 30, tzinfo=UTC),
        slot_at=datetime(2026, 12, 29, 7, 30, tzinfo=UTC),
        issued_at=datetime(2026, 12, 29, 7, 35, tzinfo=UTC),
        inputs=_weather_inputs(run_id=4004, run_start="2026-12-29T06:00:00+00:00"),
        daylight_windows=custom_windows,
    )
    body = client.get(_url(plant)).json()
    by_hour = {
        datetime.fromisoformat(row["start"]).astimezone(MARKET_ZONE).hour: row
        for row in body["hours"]
    }
    assert 6 in by_hour
    assert 17 in by_hour
    assert 18 not in by_hour
    assert 5 not in by_hour
    assert by_hour[7]["morning_mwh"] is None
    assert by_hour[7]["cause"] == "missing_morning"
    assert by_hour[10]["morning_mwh"] == 1.0
    assert by_hour[10]["latest_mwh"] == 1.001
    assert by_hour[10]["delta_mwh"] == 0.001
    assert by_hour[11]["morning_mwh"] == 2.0
    assert by_hour[11]["latest_mwh"] == 2.001
    assert by_hour[11]["delta_mwh"] == 0.0  # 2.0008 - 2.0004 = 0.0004 -> rounds to 0.000!
    assert by_hour[11]["cause"] == "unchanged"

    # Legacy issue without "windows" key falls back to solar.daylight_window
    day2 = date(2026, 12, 31)
    _create_issue(
        plant,
        system.member,
        day2,
        {10: 3.0, 11: 4.0},
        reference_at=datetime(2026, 12, 30, 5, 40, tzinfo=UTC),
        issued_at=datetime(2026, 12, 30, 5, 45, tzinfo=UTC),
        include_windows_key=False,
    )
    monkeypatch.setattr(timezone, "now", lambda: datetime(2026, 12, 30, 8, 15, tzinfo=UTC))
    legacy_body = client.get(_url(plant, {"date": day2.isoformat()})).json()
    assert len(legacy_body["hours"]) > 0
    assert legacy_body["cause"] == "unchanged"

    # Polar night (empty windows) -> empty hours and cause None
    day3 = date(2027, 1, 1)
    _create_issue(
        plant,
        system.member,
        day3,
        {},
        reference_at=datetime(2026, 12, 31, 5, 40, tzinfo=UTC),
        issued_at=datetime(2026, 12, 31, 5, 45, tzinfo=UTC),
        daylight_windows=[],
    )
    monkeypatch.setattr(timezone, "now", lambda: datetime(2026, 12, 31, 8, 15, tzinfo=UTC))
    polar_body = client.get(_url(plant, {"date": day3.isoformat()})).json()
    assert polar_body["hours"] == []
    assert polar_body["cause"] is None

    # Morning missing one daylight hour while overlapping hours stay unchanged -> missing_morning
    day4 = date(2027, 1, 2)
    _create_issue(
        plant,
        system.member,
        day4,
        {10: 3.0, 11: 4.0},
        reference_at=datetime(2027, 1, 1, 5, 40, tzinfo=UTC),
        issued_at=datetime(2027, 1, 1, 5, 45, tzinfo=UTC),
        omitted_indices=frozenset({12}),
    )
    _create_issue(
        plant,
        system.member,
        day4,
        {10: 3.0, 11: 4.0, 12: 3.5},
        reference_at=datetime(2027, 1, 1, 7, 30, tzinfo=UTC),
        slot_at=datetime(2027, 1, 1, 7, 30, tzinfo=UTC),
        issued_at=datetime(2027, 1, 1, 7, 35, tzinfo=UTC),
        inputs=_weather_inputs(run_id=5005, run_start="2027-01-01T06:00:00+00:00"),
    )
    monkeypatch.setattr(timezone, "now", lambda: datetime(2027, 1, 1, 8, 15, tzinfo=UTC))
    gap_body = client.get(_url(plant, {"date": day4.isoformat()})).json()
    assert gap_body["cause"] == "missing_morning"


@pytest.mark.parametrize(
    ("dst_day", "expected_total_hours"),
    [
        (date(2026, 3, 29), 23),  # Europe/Berlin spring-forward (23h)
        (date(2026, 10, 25), 25),  # Europe/Berlin fall-back (25h)
    ],
)
def test_dst_transitions_preserve_unique_utc_daylight_hours(
    monkeypatch: pytest.MonkeyPatch, dst_day: date, expected_total_hours: int
) -> None:
    now = datetime.combine(dst_day - timedelta(days=1), time(8, 0), tzinfo=UTC)
    system, plant = _setup_plant(monkeypatch, now=now, label=f"clock-dst-{dst_day.isoformat()}")
    Region.objects.filter(pk=plant.region_id).update(
        latitude=52.52, longitude=13.405, timezone="Europe/Berlin"
    )
    assert plant.current_configuration_id is not None
    PlantConfiguration.objects.filter(pk=plant.current_configuration_id).update(
        latitude=52.52, longitude=13.405, timezone="Europe/Berlin"
    )
    plant.refresh_from_db()
    slots = _hourly_slots(dst_day, "Europe/Berlin")
    assert len(slots) == expected_total_hours

    morning_ref = datetime.combine(dst_day - timedelta(days=1), time(5, 40), tzinfo=UTC)
    _create_issue(
        plant,
        system.member,
        dst_day,
        {index: 1.0 for index in range(len(slots))},
        reference_at=morning_ref,
        issued_at=morning_ref + timedelta(minutes=5),
    )
    body = _client_for(system.member).get(_url(plant, {"date": dst_day.isoformat()})).json()
    starts = [row["start"] for row in body["hours"]]
    assert len(starts) == len(set(starts))
    assert len(starts) > 0
    for row in body["hours"]:
        start_dt = datetime.fromisoformat(row["start"])
        closes_dt = datetime.fromisoformat(row["plan_update_closes_at"])
        assert start_dt - closes_dt == timedelta(minutes=30)


def test_market_gates_boundaries_and_past_day_chronological_selection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = _setup_plant(monkeypatch, label="clock-gates")
    client = _client_for(system.member)

    _create_issue(
        plant,
        system.member,
        _DEFAULT_DAY,
        {10: 4.0, 11: 5.0, 12: 6.0},
        reference_at=_MORNING_REF,
        issued_at=datetime(2026, 12, 29, 5, 45, tzinfo=UTC),
    )

    # Exact 12:30 Istanbul -> gop closed, kgup open
    monkeypatch.setattr(timezone, "now", lambda: datetime(2026, 12, 29, 9, 30, tzinfo=UTC))
    at_gop = client.get(_url(plant, {"date": _DEFAULT_DAY.isoformat()})).json()
    assert at_gop["gates"]["gop"]["open"] is False
    assert at_gop["gates"]["kgup"]["open"] is True
    assert at_gop["gates"]["last_plan_update"]["open"] is True

    # Exact 15:30 Istanbul -> gop & kgup closed, last_plan_update open
    monkeypatch.setattr(timezone, "now", lambda: datetime(2026, 12, 29, 12, 30, tzinfo=UTC))
    at_kgup = client.get(_url(plant, {"date": _DEFAULT_DAY.isoformat()})).json()
    assert at_kgup["gates"]["gop"]["open"] is False
    assert at_kgup["gates"]["kgup"]["open"] is False
    assert at_kgup["gates"]["last_plan_update"]["open"] is True

    # On delivery day at 10:30 Istanbul (07:30 UTC):
    # 10:00 (H-30=09:30) closed, 11:00 (H-30=10:30 exact) closed, 12:00 (H-30=11:30) open
    monkeypatch.setattr(timezone, "now", lambda: datetime(2026, 12, 30, 7, 30, tzinfo=UTC))
    on_day = client.get(_url(plant, {"date": _DEFAULT_DAY.isoformat()})).json()
    by_hour = {
        datetime.fromisoformat(row["start"]).astimezone(MARKET_ZONE).hour: row
        for row in on_day["hours"]
    }
    assert by_hour[10]["plan_update_open"] is False
    assert by_hour[11]["plan_update_open"] is False
    assert by_hour[12]["plan_update_open"] is True

    # Add a planned stop on 10:00-11:00 AND production showing the plant actually ran at 10:00
    monkeypatch.setattr(timezone, "now", lambda: datetime(2026, 12, 29, 10, 0, tzinfo=UTC))
    incident(
        system,
        plant,
        datetime(2026, 12, 30, 7, 0, tzinfo=UTC),
        datetime(2026, 12, 30, 8, 0, tzinfo=UTC),
        effect=OutageEffect.PLANT_STOPPED,
    )
    assert plant.current_configuration is not None
    ProductionObservation.objects.create(
        plant=plant,
        configuration=plant.current_configuration,
        measurement_basis=MeasurementBasis.NET_EXPORT,
        starts_at=datetime(2026, 12, 30, 7, 0, tzinfo=UTC),
        ends_at=datetime(2026, 12, 30, 8, 0, tzinfo=UTC),
        energy_mwh=3.5,
        quality=ObservationQuality.VALID,
        source="meter",
        recorded_by=system.member,
    )

    # Past day (now = 2026-12-31 08:00 UTC): all gates/hours closed, planned stop answered by meter
    monkeypatch.setattr(timezone, "now", lambda: datetime(2026, 12, 31, 8, 0, tzinfo=UTC))
    past = client.get(_url(plant, {"date": _DEFAULT_DAY.isoformat()})).json()
    assert past["gates"]["gop"]["open"] is False
    assert past["gates"]["kgup"]["open"] is False
    assert past["gates"]["last_plan_update"]["open"] is False
    assert all(row["plan_update_open"] is False for row in past["hours"])
    by_hour_past = {
        datetime.fromisoformat(row["start"]).astimezone(MARKET_ZONE).hour: row
        for row in past["hours"]
    }
    assert by_hour_past[10]["latest_mwh"] == 4.0

    # Past day with no live forecast (only retrospective) -> forecast_unavailable
    past_empty_day = date(2026, 12, 20)
    _create_issue(
        plant,
        system.member,
        past_empty_day,
        {10: 3.0},
        reference_at=datetime(2026, 12, 19, 5, 40, tzinfo=UTC),
        issued_at=datetime(2026, 12, 20, 12, 0, tzinfo=UTC),
        origin=MethodIssueOrigin.RETROSPECTIVE,
    )
    past_empty = client.get(_url(plant, {"date": past_empty_day.isoformat()})).json()
    assert past_empty["unavailable_reason"] == "forecast_unavailable"

    # Past day with unplanned stop (skip planned-stop production read) and past day at old location
    unplanned_day = date(2026, 12, 21)
    _create_issue(
        plant,
        system.member,
        unplanned_day,
        {10: 4.0, 11: 5.0},
        reference_at=datetime(2026, 12, 20, 5, 40, tzinfo=UTC),
        issued_at=datetime(2026, 12, 20, 5, 45, tzinfo=UTC),
    )
    monkeypatch.setattr(timezone, "now", lambda: datetime(2026, 12, 21, 9, 0, tzinfo=UTC))
    incident(
        system,
        plant,
        datetime(2026, 12, 21, 7, 0, tzinfo=UTC),
        datetime(2026, 12, 21, 8, 0, tzinfo=UTC),
        effect=OutageEffect.PLANT_STOPPED,
    )
    monkeypatch.setattr(timezone, "now", lambda: datetime(2026, 12, 31, 8, 0, tzinfo=UTC))
    unplanned_past = client.get(_url(plant, {"date": unplanned_day.isoformat()})).json()
    assert unplanned_past["cause"] == "outage_edit"

    old_loc_day = date(2026, 12, 22)
    old_config = PlantConfiguration.objects.create(
        plant=plant,
        region=plant.region,
        revision=99,
        region_revision=1,
        latitude=38.0,
        longitude=30.0,
        timezone=plant.region.timezone,
        production_start=date(2025, 1, 1),
        measurement_basis=MeasurementBasis.NET_EXPORT,
        created_by=system.member,
    )
    _create_issue(
        plant,
        system.member,
        old_loc_day,
        {10: 4.0},
        reference_at=datetime(2026, 12, 21, 5, 40, tzinfo=UTC),
        issued_at=datetime(2026, 12, 21, 5, 45, tzinfo=UTC),
        configuration=old_config,
    )
    old_loc_body = client.get(_url(plant, {"date": old_loc_day.isoformat()})).json()
    assert old_loc_body["unavailable_reason"] == "forecast_unavailable"


def test_multi_plant_multi_version_query_budget_stays_bounded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, target_plant = _setup_plant(monkeypatch, label="clock-scale-target")
    base_issue = _create_issue(
        target_plant,
        system.member,
        _DEFAULT_DAY,
        {10: 5.0, 11: 6.0, 12: 5.5},
        reference_at=_MORNING_REF,
        issued_at=datetime(2026, 12, 29, 5, 45, tzinfo=UTC),
    )
    # Create 12 versions and 8 staggered incidents on target_plant + 5 sibling plants
    rev_ids: list[int] = []
    for idx in range(1, 9):
        monkeypatch.setattr(timezone, "now", lambda i=idx: datetime(2026, 12, 29, 6, i, tzinfo=UTC))
        start = datetime(2026, 12, 30, 6 + (idx - 1), 0, tzinfo=UTC)
        inc = incident(
            system,
            target_plant,
            start,
            start + _HOUR,
            effect=OutageEffect.STATIONS_OUT,
            stations_out=[(idx % 3) + 1],
            available_dc_mw=None,
        )
        rev_ids.append(inc.revisions.get().pk)
    for ver in range(1, 13):
        _create_version(
            base_issue,
            {10: 3.5, 11: 6.0, 12: 5.5},
            version_number=ver,
            committed_at=datetime(2026, 12, 29, 6, 10 + ver, tzinfo=UTC),
            incident_revision_ids=rev_ids,
        )
    for idx in range(5):
        other_sys, other_plant = _setup_plant(monkeypatch, label=f"clock-scale-other-{idx}")
        _create_issue(
            other_plant,
            other_sys.member,
            _DEFAULT_DAY,
            {10: 9.0, 11: 9.0},
            reference_at=_MORNING_REF,
            issued_at=datetime(2026, 12, 29, 5, 45, tzinfo=UTC),
        )

    monkeypatch.setattr(timezone, "now", lambda: _NOW_PRE_GOP)
    client = _client_for(system.member)
    # Warm the user session row once, then measure steady-state query count across both DB aliases.
    assert client.get("/api/session/").status_code == 200
    with query_budget(30):
        resp = client.get(_url(target_plant))
    assert resp.status_code == 200
    assert resp.json()["cause"] == "outage_edit"
