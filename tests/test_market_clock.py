import json
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.utils import timezone

from pyracast.accounts.authorization import Member as WorkspaceMember
from pyracast.accounts.models import Membership, WorkspaceRole
from pyracast.epias import TIMEZONE as MARKET_ZONE
from pyracast.forecast_method.contract import Member as WeatherMember
from pyracast.incidents.capacity_timeline import PartialOutage
from pyracast.incidents.models import IncidentKind, OutageEffect
from pyracast.incidents.operations import finish_incident, save_incident
from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts.models import MethodCheck, MethodSlotJob, SlotPhase, SlotStatus
from pyracast.method_forecasts.part_out import WHOLE_PLANT, DayWithoutLosses
from pyracast.plants.capacity import Row, Values, capacity_rows, latest_capacity, sync_stations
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
from pyracast.plants.operations import create_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.plants.present_version import PRESENT_VERSION
from pyracast.regions.models import Region
from pyracast.shared_correction.part_out import WholeHour, WholePlantDay
from pyracast.solar import Daylight, daylight_window
from pyracast.trash import trash_region
from tests.support.budgets import assert_scale_invariant, query_budget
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
    model_version: str = PRESENT_VERSION,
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
            "model_version": model_version,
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
    target_id: int = 1001,
    target_start: str = "2026-12-29T00:00:00+00:00",
    *,
    centre_id: int = 1011,
    centre_start: str = "2026-12-29T00:00:00+00:00",
    meter_sha256: str = "a" * 64,
    age_hours_sha256: str = "b" * 64,
    facts_sha256: str = "c" * 64,
    layout_sha256: str = "d" * 64,
    calculation: Mapping[str, Any] | None = None,
    incident_revision_ids: list[int] | None = None,
    provisional_clock: dict[str, Any] | None = None,
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    data: dict[str, Any] = {
        "target_runs": {
            WeatherMember.IFS025.value: {"id": target_id, "initialised_at": target_start},
        },
        "centre_runs": {
            "target": {
                "weathernext": {"id": centre_id, "starts_at": centre_start},
            }
        },
        "meter_sha256": meter_sha256,
        "age_hours_sha256": age_hours_sha256,
        "facts_sha256": facts_sha256,
        "layout_sha256": layout_sha256,
        "calculation": {"corrected": True, "fit": "v7-fit-1"}
        if calculation is None
        else dict(calculation),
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
    model_version: str | None = None,
    origin: MethodIssueOrigin = MethodIssueOrigin.LIVE,
    mode: str = "paid",
    capacity: PlantCapacity | None = None,
    configuration: PlantConfiguration | None = None,
    diagnostics: dict[str, Any] | None = None,
    stages: dict[str, Any] | None = None,
    daylight_windows: list[dict[str, str]] | None = None,
    include_windows_key: bool = True,
    omitted_indices: frozenset[int] = frozenset(),
) -> MethodIssue:
    config = configuration or plant.current_configuration
    assert config is not None
    cap = capacity or latest_capacity(plant.pk)
    assert cap is not None
    cap_row = capacity_rows(cap)[-1]
    facts = _ensure_facts(plant, actor)
    effective_slot = slot_at or reference_at
    effective_issued = issued_at or (effective_slot + timedelta(minutes=5))
    payloads, steps, daylight = _build_payloads_and_steps(
        config,
        delivery_day,
        hourly_mwh,
        daylight_windows=daylight_windows,
        include_windows_key=include_windows_key,
        limit_mw=cap_row.export_limit_mw,
        dc_capacity_mw=cap_row.dc_capacity_mw,
        export_limit_mw=cap_row.export_limit_mw,
        inverter_capacity_mw=cap_row.inverter_capacity_mw,
        model_version=model_version or version,
        omitted_indices=omitted_indices,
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
        outage_scenarios={"60": None},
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
    model_version: str | None = None,
) -> MethodIssueVersion:
    cap = capacity or issue.capacity
    cap_row = capacity_rows(cap)[-1]
    config = issue.configuration
    assert config is not None
    payloads, steps, _daylight = _build_payloads_and_steps(
        config,
        issue.target_date,
        hourly_mwh,
        limit_mw=cap_row.export_limit_mw,
        dc_capacity_mw=cap_row.dc_capacity_mw,
        export_limit_mw=cap_row.export_limit_mw,
        inverter_capacity_mw=cap_row.inverter_capacity_mw,
        model_version=model_version or issue.version,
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
    losses: tuple[PartialOutage, ...] = (),
    uncapped_by_hour: Mapping[int, tuple[float, ...]] | None = None,
) -> dict[str, Any]:
    slots = _hourly_slots(delivery_day, zone)
    hours = tuple(
        WholeHour(
            power_mw=whole_mwh.get(index, 0.0),
            uncapped_mw=(
                uncapped_by_hour[index]
                if uncapped_by_hour and index in uncapped_by_hour
                else (
                    ()
                    if whole_mwh.get(index, 0.0) in (None, 0.0)
                    else (float(whole_mwh.get(index, 0.0) or 0.0),)
                )
            ),
        )
        for index in range(len(slots))
    )
    day = DayWithoutLosses(WholePlantDay(cap_mw, hours), losses, 850.0)
    return {WHOLE_PLANT: day.as_dict()}


def _setup_plant(
    monkeypatch: pytest.MonkeyPatch,
    *,
    now: datetime = _NOW_PRE_GOP,
    label: str = "clock",
    approved: bool = True,
    measurement_basis: MeasurementBasis = MeasurementBasis.NET_EXPORT,
) -> tuple[System, Plant]:
    if not approved:
        system = make_system(approved=False, label=label)
        plant = create_plant(
            WorkspaceMember(system.member),
            system.tenant.pk,
            system.region.pk,
            PlantParameters(production_start=date(2025, 1, 1), name=f"Plant {label}"),
            Values(10.0, 10.0),
        )
        monkeypatch.setattr(timezone, "now", lambda: now)
        return system, plant
    system, plant = make_plant(monkeypatch, label=label)
    if measurement_basis != MeasurementBasis.NET_EXPORT:
        assert plant.current_configuration_id is not None
        PlantConfiguration.objects.filter(pk=plant.current_configuration_id).update(
            measurement_basis=measurement_basis
        )
        plant.refresh_from_db()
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


def _grid_limit(
    system: System,
    plant: Plant,
    starts_at: datetime,
    ends_at: datetime,
    limit_mw: float,
    *,
    title: str = "Grid limit",
) -> Any:
    return save_incident(
        WorkspaceMember(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        kind=IncidentKind.GRID,
        title=title,
        notes="",
        starts_at=starts_at,
        ends_at=ends_at,
        effect=OutageEffect.GRID_LIMIT,
        stations_out=[],
        available_dc_mw=None,
        grid_limit_mw=limit_mw,
    )


def _by_istanbul_hour(body: Mapping[str, Any]) -> dict[int, dict[str, Any]]:
    return {
        datetime.fromisoformat(row["start"]).astimezone(MARKET_ZONE).hour: row
        for row in body["hours"]
    }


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

    client_a = _client_for(system_a.member)
    for bad_qs in ("date=", "date=not-a-date", "date=2026-12-30&date=2026-12-31", "extra=1"):
        bad = client_a.get(f"{_url(plant_a)}?{bad_qs}")
        assert bad.status_code == 400
        assert bad.json()["code"] == "invalid_request"
    too_far = client_a.get(_url(plant_a, {"date": "2027-01-05"}))
    assert too_far.status_code == 400
    assert too_far.json()["code"] == "date_out_of_range"

    unapproved_sys, unapproved_plant = _setup_plant(
        monkeypatch, label="clock-unapproved", approved=False
    )
    unapproved_resp = _client_for(unapproved_sys.member).get(_url(unapproved_plant))
    assert unapproved_resp.status_code == 200
    assert unapproved_resp.json()["unavailable_reason"] == "configuration_unavailable"
    assert unapproved_resp.json()["hours"] == []

    Region.objects.filter(pk=plant_a.region_id).update(
        delivery_ends_at=datetime(2026, 12, 29, 0, 0, tzinfo=MARKET_ZONE),
    )
    off_resp = client_a.get(_url(plant_a))
    assert off_resp.status_code == 200
    assert off_resp.json()["unavailable_reason"] == "forecasts_off"
    assert off_resp.json()["forecasts_off_since"] == "2026-12-29"
    assert off_resp.json()["gates"] is None
    assert off_resp.json()["hours"] == []

    trash_region(WorkspaceMember(system_a.member), system_a.tenant.pk, system_a.region.pk)
    assert client_a.get(_url(plant_a)).status_code == 404


def test_default_delivery_day_uses_istanbul_midnight(monkeypatch: pytest.MonkeyPatch) -> None:
    late_utc = datetime(2026, 12, 29, 22, 30, tzinfo=UTC)
    system, plant = _setup_plant(monkeypatch, now=late_utc, label="clock-midnight")
    resp = _client_for(system.member).get(_url(plant))
    assert resp.status_code == 200
    assert resp.json()["date"] == "2026-12-31"


def test_weather_sources_net_zero_day_and_no_private_trade_claims(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = _setup_plant(monkeypatch, label="clock-weather")
    client = _client_for(system.member)
    morning_hours = {9: 4.0, 10: 5.0, 11: 6.0, 12: 5.5, 13: 4.5}
    _create_issue(
        plant,
        system.member,
        _DEFAULT_DAY,
        morning_hours,
        reference_at=_MORNING_REF,
        issued_at=datetime(2026, 12, 29, 6, 0, tzinfo=UTC),
    )

    unchanged = client.get(_url(plant)).json()
    assert unchanged["unavailable_reason"] is None
    assert unchanged["cause"] == "unchanged"
    assert unchanged["morning"]["outage_adjusted"] is False
    assert unchanged["latest"]["outage_adjusted"] is False
    starts = [
        datetime.fromisoformat(row["start"]).astimezone(MARKET_ZONE).hour
        for row in unchanged["hours"]
    ]
    assert 0 not in starts
    assert 23 not in starts
    payload_text = json.dumps(unchanged).lower()
    for forbidden in ("sold", "position", "trade", "ecmwf", "weathernext"):
        assert forbidden not in payload_text

    # 1) target_runs-only change (using real Member.IFS025.value) + net-zero day delta (+1 / -1)
    _create_issue(
        plant,
        system.member,
        _DEFAULT_DAY,
        {9: 4.0, 10: 6.0, 11: 6.0, 12: 4.5, 13: 4.5},
        reference_at=datetime(2026, 12, 29, 7, 0, tzinfo=UTC),
        slot_at=datetime(2026, 12, 29, 7, 0, tzinfo=UTC),
        issued_at=datetime(2026, 12, 29, 7, 5, tzinfo=UTC),
        inputs=_weather_inputs(target_id=2002, target_start="2026-12-29T06:00:00+00:00"),
    )
    target_only = client.get(_url(plant)).json()
    assert target_only["cause"] == "weather_update"
    by_h = _by_istanbul_hour(target_only)
    assert by_h[10]["delta_mwh"] == 1.0
    assert by_h[10]["cause"] == "weather_update"
    assert by_h[12]["delta_mwh"] == -1.0
    assert by_h[12]["cause"] == "weather_update"
    assert by_h[11]["cause"] == "unchanged"

    # 2) centre_runs-only change with same start time but different run id
    _create_issue(
        plant,
        system.member,
        _DEFAULT_DAY,
        {9: 4.0, 10: 5.5, 11: 6.0, 12: 5.5, 13: 4.5},
        reference_at=datetime(2026, 12, 29, 7, 30, tzinfo=UTC),
        slot_at=datetime(2026, 12, 29, 7, 30, tzinfo=UTC),
        issued_at=datetime(2026, 12, 29, 7, 35, tzinfo=UTC),
        inputs=_weather_inputs(centre_id=9999),
    )
    centre_only = client.get(_url(plant)).json()
    assert centre_only["cause"] == "weather_update"
    assert _by_istanbul_hour(centre_only)[10]["cause"] == "weather_update"

    # 3) Identical weather runs on a second issue -> delta cannot be blamed on weather_update
    _create_issue(
        plant,
        system.member,
        _DEFAULT_DAY,
        {9: 4.0, 10: 5.2, 11: 6.0, 12: 5.5, 13: 4.5},
        reference_at=datetime(2026, 12, 29, 8, 0, tzinfo=UTC),
        slot_at=datetime(2026, 12, 29, 8, 0, tzinfo=UTC),
        issued_at=datetime(2026, 12, 29, 8, 5, tzinfo=UTC),
        inputs=_weather_inputs(),
    )
    same_runs = client.get(_url(plant)).json()
    assert same_runs["cause"] is None


def test_morning_cutoff_d2_rejection_and_method_check_visibility_stability(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = _setup_plant(monkeypatch, label="clock-cutoff")
    client = _client_for(system.member)

    # D-2 morning issue must NOT count as D-1 morning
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
    assert res_d2["cause"] == "missing_morning"

    # H6: issue stored at 08:58 Istanbul remains morning even after MethodCheck finishes at 09:02
    published = _create_issue(
        plant,
        system.member,
        _DEFAULT_DAY,
        {10: 4.5, 11: 5.5},
        reference_at=_MORNING_REF,
        slot_at=_MORNING_REF,
        issued_at=datetime(2026, 12, 29, 5, 58, tzinfo=UTC),
    )
    before_check = client.get(_url(plant)).json()
    assert before_check["morning"] is not None
    assert before_check["morning"]["issued_at"] == published.issued_at.isoformat().replace(
        "+00:00", "Z"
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
        finished_at=datetime(2026, 12, 29, 6, 2, tzinfo=UTC),
        runs=[],
        issued=[{"label": _MORNING_REF.isoformat(), "day": _DEFAULT_DAY.isoformat()}],
        late_days=[],
        meter_day_complete=True,
    )
    after_check = client.get(_url(plant)).json()
    assert after_check["morning"] == before_check["morning"]
    assert after_check["cause"] == "unchanged"


def test_unified_morning_outage_policy_versions_and_cancelled_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = _setup_plant(monkeypatch, label="clock-m1")
    client = _client_for(system.member)
    day_10 = datetime(2026, 12, 30, 7, 0, tzinfo=UTC)
    day_11 = datetime(2026, 12, 30, 8, 0, tzinfo=UTC)
    day_12 = datetime(2026, 12, 30, 9, 0, tzinfo=UTC)
    day_13 = datetime(2026, 12, 30, 10, 0, tzinfo=UTC)

    # M1: issue at 08:45; stop added at 08:55 (before 09:00) applies to morning even without version
    whole = {10: 6.0, 11: 6.0, 12: 6.0}
    morning_issue = _create_issue(
        plant,
        system.member,
        _DEFAULT_DAY,
        whole,
        reference_at=_MORNING_REF,
        issued_at=datetime(2026, 12, 29, 5, 45, tzinfo=UTC),
        stages=_whole_plant_stages(_DEFAULT_DAY, plant.region.timezone, whole),
    )
    monkeypatch.setattr(timezone, "now", lambda: datetime(2026, 12, 29, 5, 55, tzinfo=UTC))
    early_stop = incident(system, plant, day_10, day_11, effect=OutageEffect.PLANT_STOPPED)
    early_partial = incident(
        system,
        plant,
        day_11,
        day_12,
        effect=OutageEffect.STATIONS_OUT,
        stations_out=[1],
        available_dc_mw=None,
    )

    monkeypatch.setattr(timezone, "now", lambda: _NOW_PRE_GOP)
    without_ver = client.get(_url(plant)).json()
    assert without_ver["morning"]["outage_adjusted"] is True
    assert without_ver["cause"] == "unchanged"
    by_h0 = _by_istanbul_hour(without_ver)
    assert by_h0[10]["morning_mwh"] == 0.0
    assert by_h0[11]["morning_mwh"] == 4.5

    # Now add a pre-09:00 version at 08:58 -> morning remains consistent (08:55 stop still applied)
    v1 = _create_version(
        morning_issue,
        {10: 6.0, 11: 4.5, 12: 6.0},
        version_number=1,
        committed_at=datetime(2026, 12, 29, 5, 58, tzinfo=UTC),
        incident_revision_ids=[early_partial.revisions.get().pk],
        stages=_whole_plant_stages(
            _DEFAULT_DAY,
            plant.region.timezone,
            whole,
            losses=(PartialOutage(day_11, day_12, frozenset({1}), None),),
        ),
    )
    # Post-09:00: cancel early_stop at 10:30 and add reduced_capacity at 12:00-13:00 (v2 at 11:00)
    monkeypatch.setattr(timezone, "now", lambda: datetime(2026, 12, 29, 7, 30, tzinfo=UTC))
    finish_incident(
        WorkspaceMember(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        incident_id=early_stop.pk,
        expected_revision=early_stop.revision,
        cancel=True,
    )
    later_outage = incident(
        system,
        plant,
        day_12,
        day_13,
        effect=OutageEffect.REDUCED_CAPACITY,
        stations_out=[],
        available_dc_mw=5.0,
    )
    v2 = _create_version(
        morning_issue,
        {10: 6.0, 11: 4.5, 12: 3.0},
        version_number=2,
        committed_at=datetime(2026, 12, 29, 8, 0, tzinfo=UTC),
        incident_revision_ids=[early_partial.revisions.get().pk, later_outage.revisions.get().pk],
        stages=_whole_plant_stages(
            _DEFAULT_DAY,
            plant.region.timezone,
            whole,
            losses=(
                PartialOutage(day_11, day_12, frozenset({1}), None),
                PartialOutage(day_12, day_13, frozenset(), 5.0),
            ),
        ),
    )
    monkeypatch.setattr(timezone, "now", lambda: _NOW_PRE_GOP)
    body = client.get(_url(plant)).json()
    assert body["morning"]["updated_at"] == v1.committed_at.isoformat().replace("+00:00", "Z")
    assert body["latest"]["updated_at"] == v2.committed_at.isoformat().replace("+00:00", "Z")
    assert body["cause"] == "outage_edit"
    by_h = _by_istanbul_hour(body)
    assert by_h[10]["morning_mwh"] == 0.0
    assert by_h[10]["latest_mwh"] == 6.0
    assert by_h[10]["delta_mwh"] == 6.0
    assert by_h[10]["cause"] == "outage_edit"
    assert by_h[11]["cause"] == "unchanged"
    assert by_h[12]["delta_mwh"] == -3.0
    assert by_h[12]["cause"] == "outage_edit"


def test_h1_h2_m3_m4_exact_counterfactual_grid_limit_and_weather_attribution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = _setup_plant(monkeypatch, label="clock-counterfactual")
    client = _client_for(system.member)
    # Delivery day hours in Istanbul:
    # Hour 9 (06:00-07:00 UTC): rising sun, quarter-hour profile rises across hour -> H2!
    # Hour 11 (08:00-09:00 UTC): morning=8.0, latest=2.0, ineffective 5 MW grid limit -> H1!
    # Hour 12 (09:00-10:00 UTC): morning=8.0, latest unrestricted=8.0, station loss -> M4!
    # Hour 13 (10:00-11:00 UTC): morning=8.0, latest=6.0 (station loss) + ineffective 9 MW -> H1b!
    h9_start = datetime(2026, 12, 30, 6, 0, tzinfo=UTC)
    h11_start = datetime(2026, 12, 30, 8, 0, tzinfo=UTC)
    h12_start = datetime(2026, 12, 30, 9, 0, tzinfo=UTC)
    h13_start = datetime(2026, 12, 30, 10, 0, tzinfo=UTC)
    yesterday_loss = PartialOutage(
        datetime(2026, 12, 29, 7, 0, tzinfo=UTC),
        datetime(2026, 12, 29, 9, 0, tzinfo=UTC),
        frozenset({1}),
        None,
    )

    morning_whole = {9: 1.2, 11: 8.0, 12: 8.0, 13: 8.0}
    _create_issue(
        plant,
        system.member,
        _DEFAULT_DAY,
        morning_whole,
        reference_at=_MORNING_REF,
        issued_at=datetime(2026, 12, 29, 5, 45, tzinfo=UTC),
        stages=_whole_plant_stages(
            _DEFAULT_DAY,
            plant.region.timezone,
            morning_whole,
            losses=(yesterday_loss,),  # M3: yesterday's loss must NOT set outage_adjusted=True!
        ),
    )

    # First check M3 before adding any delivery-day outages
    m3_body = client.get(_url(plant)).json()
    assert m3_body["morning"]["outage_adjusted"] is False
    assert m3_body["latest"]["outage_adjusted"] is False

    # Standalone temporary grid limit (sole lever, no weather/outage change) -> export_limit
    gl_sole_day = date(2026, 12, 23)
    gl_sole_ref = datetime(2026, 12, 22, 5, 40, tzinfo=UTC)
    _create_issue(
        plant,
        system.member,
        gl_sole_day,
        {10: 6.0, 11: 6.0},
        reference_at=gl_sole_ref,
        issued_at=gl_sole_ref + timedelta(minutes=5),
        stages=_whole_plant_stages(gl_sole_day, plant.region.timezone, {10: 6.0, 11: 6.0}),
    )
    monkeypatch.setattr(timezone, "now", lambda: gl_sole_ref + timedelta(hours=1))
    _grid_limit(
        system,
        plant,
        datetime(2026, 12, 23, 7, 0, tzinfo=UTC),
        datetime(2026, 12, 23, 8, 0, tzinfo=UTC),
        2.0,
        title="Sole 2 MW limit",
    )
    monkeypatch.setattr(timezone, "now", lambda: _NOW_PRE_GOP)
    gl_sole_body = client.get(_url(plant, {"date": gl_sole_day.isoformat()})).json()
    assert gl_sole_body["cause"] == "export_limit"
    assert _by_istanbul_hour(gl_sole_body)[10]["cause"] == "export_limit"
    assert _by_istanbul_hour(gl_sole_body)[10]["latest_mwh"] == 2.0

    # H1b: station loss cuts 8 -> 6 MWh at hour 13 while ineffective 9 MW grid limit is also added
    monkeypatch.setattr(timezone, "now", lambda: datetime(2026, 12, 29, 7, 0, tzinfo=UTC))
    incident(
        system,
        plant,
        h13_start,
        h13_start + _HOUR,
        effect=OutageEffect.STATIONS_OUT,
        stations_out=[1],
        available_dc_mw=None,
    )
    _grid_limit(system, plant, h13_start, h13_start + _HOUR, 9.0, title="Ineffective 9 MW")
    monkeypatch.setattr(timezone, "now", lambda: _NOW_PRE_GOP)
    h1b = client.get(_url(plant)).json()
    assert _by_istanbul_hour(h1b)[13]["cause"] == "outage_edit"
    assert h1b["cause"] == "outage_edit"

    # Now add weather refresh + H1 (ineffective 5 MW on 2 MW hour 11) +
    # H2 (quarter-binding 2.3 MW on 2.0 MWh rising hour 9) + M4 (unchanged 8 MW whole on hour 12)
    monkeypatch.setattr(timezone, "now", lambda: datetime(2026, 12, 29, 7, 15, tzinfo=UTC))
    _grid_limit(system, plant, h9_start, h9_start + _HOUR, 2.3, title="Quarter-binding 2.3 MW")
    _grid_limit(system, plant, h11_start, h11_start + _HOUR, 5.0, title="Ineffective 5 MW")
    incident(
        system,
        plant,
        h12_start,
        h12_start + _HOUR,
        effect=OutageEffect.STATIONS_OUT,
        stations_out=[1],
        available_dc_mw=None,
    )
    latest_whole = {9: 2.0, 11: 2.0, 12: 8.0, 13: 8.0}
    _create_issue(
        plant,
        system.member,
        _DEFAULT_DAY,
        latest_whole,
        reference_at=datetime(2026, 12, 29, 7, 30, tzinfo=UTC),
        slot_at=datetime(2026, 12, 29, 7, 30, tzinfo=UTC),
        issued_at=datetime(2026, 12, 29, 7, 35, tzinfo=UTC),
        inputs=_weather_inputs(target_id=2020, target_start="2026-12-29T06:00:00+00:00"),
        stages=_whole_plant_stages(_DEFAULT_DAY, plant.region.timezone, latest_whole),
    )
    monkeypatch.setattr(timezone, "now", lambda: _NOW_PRE_GOP)
    combined = client.get(_url(plant)).json()
    by_h = _by_istanbul_hour(combined)
    # H2: quarter-hour peak in rising hour 9 exceeds 2.3 MW -> clips energy < 2.0 -> both!
    assert by_h[9]["latest_mwh"] < 2.0
    assert by_h[9]["cause"] == "both"
    # H1: 5 MW grid limit does not bind 2.0 MWh hour 11 -> weather_update (not both)!
    assert by_h[11]["latest_mwh"] == 2.0
    assert by_h[11]["cause"] == "weather_update"
    # M4: hour 12 unrestricted stayed 8.0 MWh -> station loss only -> outage_edit (not both)!
    assert by_h[12]["latest_mwh"] == 6.0
    assert by_h[12]["cause"] == "outage_edit"
    # Day cause across mixed weather/outage/both hours -> both
    assert combined["cause"] == "both"


def test_edited_and_removed_outages_and_grid_limits_with_weather(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = _setup_plant(monkeypatch, label="clock-edit-rm")
    client = _client_for(system.member)
    h10 = datetime(2026, 12, 30, 7, 0, tzinfo=UTC)
    h11 = datetime(2026, 12, 30, 8, 0, tzinfo=UTC)
    h12 = datetime(2026, 12, 30, 9, 0, tzinfo=UTC)
    h13 = datetime(2026, 12, 30, 10, 0, tzinfo=UTC)

    # Before 09:00: grid limit 4 MW on h10, grid limit 4 MW on h11, station out on h12 & h13
    monkeypatch.setattr(timezone, "now", lambda: datetime(2026, 12, 29, 5, 30, tzinfo=UTC))
    gl_remove = _grid_limit(system, plant, h10, h11, 4.0, title="Removed grid limit")
    gl_edit = _grid_limit(system, plant, h11, h12, 4.0, title="Edited grid limit")
    out_remove = incident(
        system,
        plant,
        h12,
        h13,
        effect=OutageEffect.STATIONS_OUT,
        stations_out=[1],
        available_dc_mw=None,
    )
    out_edit = incident(
        system,
        plant,
        h13,
        h13 + _HOUR,
        effect=OutageEffect.STATIONS_OUT,
        stations_out=[1],
        available_dc_mw=None,
    )
    morning_whole = {10: 6.0, 11: 6.0, 12: 6.0, 13: 6.0}
    morning_losses = (
        PartialOutage(h10, h11, frozenset(), None, grid_limit_mw=4.0),
        PartialOutage(h11, h12, frozenset(), None, grid_limit_mw=4.0),
        PartialOutage(h12, h13, frozenset({1}), None),
        PartialOutage(h13, h13 + _HOUR, frozenset({1}), None),
    )
    _create_issue(
        plant,
        system.member,
        _DEFAULT_DAY,
        {10: 4.0, 11: 4.0, 12: 4.5, 13: 4.5},
        reference_at=_MORNING_REF,
        issued_at=datetime(2026, 12, 29, 5, 45, tzinfo=UTC),
        stages=_whole_plant_stages(
            _DEFAULT_DAY, plant.region.timezone, morning_whole, losses=morning_losses
        ),
    )

    # After 09:00: cancel gl_remove & out_remove; replace gl_edit (3 MW) & out_edit (2 stations);
    # plus a weather refresh on all four hours.
    monkeypatch.setattr(timezone, "now", lambda: datetime(2026, 12, 29, 7, 10, tzinfo=UTC))
    for inc in (gl_remove, gl_edit, out_remove, out_edit):
        finish_incident(
            WorkspaceMember(system.member),
            system.tenant.pk,
            system.region.pk,
            plant.pk,
            incident_id=inc.pk,
            expected_revision=inc.revision,
            cancel=True,
        )
    _grid_limit(system, plant, h11, h12, 3.0, title="Tighter 3 MW")
    incident(
        system,
        plant,
        h13,
        h13 + _HOUR,
        effect=OutageEffect.STATIONS_OUT,
        stations_out=[1, 2],
        available_dc_mw=None,
    )
    latest_whole = {10: 7.0, 11: 7.0, 12: 7.0, 13: 7.0}
    _create_issue(
        plant,
        system.member,
        _DEFAULT_DAY,
        latest_whole,
        reference_at=datetime(2026, 12, 29, 7, 30, tzinfo=UTC),
        slot_at=datetime(2026, 12, 29, 7, 30, tzinfo=UTC),
        issued_at=datetime(2026, 12, 29, 7, 35, tzinfo=UTC),
        inputs=_weather_inputs(target_id=3030, target_start="2026-12-29T06:00:00+00:00"),
        stages=_whole_plant_stages(_DEFAULT_DAY, plant.region.timezone, latest_whole),
    )
    monkeypatch.setattr(timezone, "now", lambda: _NOW_PRE_GOP)
    body = client.get(_url(plant)).json()
    by_h = _by_istanbul_hour(body)
    assert by_h[10]["cause"] == "both"
    assert by_h[11]["cause"] == "both"
    assert by_h[12]["cause"] == "both"
    assert by_h[13]["cause"] == "both"
    assert body["cause"] == "both"


def test_permanent_export_limit_ac_generation_and_h5_unexplained_inputs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = _setup_plant(monkeypatch, label="clock-h5")
    client = _client_for(system.member)
    base_row = capacity_rows(latest_capacity(plant.pk))[0]  # type: ignore[arg-type]
    whole = {10: 4.0, 11: 8.0, 12: 9.0}
    morning_issue = _create_issue(
        plant,
        system.member,
        _DEFAULT_DAY,
        whole,
        reference_at=_MORNING_REF,
        issued_at=datetime(2026, 12, 29, 5, 45, tzinfo=UTC),
        stages=_whole_plant_stages(_DEFAULT_DAY, plant.region.timezone, whole),
    )

    # Permanent export_limit_mw lowered 10 -> 6 (sole change) -> export_limit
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
        committed_at=datetime(2026, 12, 29, 7, 5, tzinfo=UTC),
        reason=IssueVersionReason.CAPACITY_RECORD,
        capacity=lowered_cap,
        stages=_whole_plant_stages(_DEFAULT_DAY, plant.region.timezone, whole, cap_mw=6.0),
    )
    perm_only = client.get(_url(plant)).json()
    assert perm_only["cause"] == "export_limit"
    assert _by_istanbul_hour(perm_only)[10]["cause"] == "unchanged"
    assert _by_istanbul_hour(perm_only)[11]["cause"] == "export_limit"

    # Permanent export_limit_mw + weather: hour 10 (below 6 MW) -> weather_update; hour 11 -> both
    latest_whole = {10: 4.5, 11: 8.5, 12: 9.0}
    _create_issue(
        plant,
        system.member,
        _DEFAULT_DAY,
        {10: 4.5, 11: 6.0, 12: 6.0},
        reference_at=datetime(2026, 12, 29, 7, 10, tzinfo=UTC),
        slot_at=datetime(2026, 12, 29, 7, 10, tzinfo=UTC),
        issued_at=datetime(2026, 12, 29, 7, 12, tzinfo=UTC),
        capacity=lowered_cap,
        inputs=_weather_inputs(target_id=4040, target_start="2026-12-29T06:00:00+00:00"),
        stages=_whole_plant_stages(_DEFAULT_DAY, plant.region.timezone, latest_whole, cap_mw=6.0),
    )
    perm_and_weather = client.get(_url(plant)).json()
    assert _by_istanbul_hour(perm_and_weather)[10]["cause"] == "weather_update"
    assert _by_istanbul_hour(perm_and_weather)[11]["cause"] == "both"

    # H5 checks on separate days: model_version, calculation.fit, facts_sha256, provisional_clock
    h5_cases: list[tuple[int, dict[str, Any]]] = [
        (1, {"model_version": "open-blend-v6"}),
        (2, {"inputs": _weather_inputs(calculation={"corrected": True, "fit": "v7-fit-2"})}),
        (3, {"inputs": _weather_inputs(facts_sha256="f" * 64)}),
        (4, {"inputs": _weather_inputs(provisional_clock={"applied": True})}),
    ]
    for offset, kwargs in h5_cases:
        day = _DEFAULT_DAY - timedelta(days=offset)
        ref = datetime.combine(day - timedelta(days=1), time(5, 40), tzinfo=UTC)
        iss = _create_issue(
            plant,
            system.member,
            day,
            {10: 4.0},
            reference_at=ref,
            issued_at=ref + timedelta(minutes=5),
            capacity=morning_issue.capacity,
        )
        _create_version(
            iss,
            {10: 4.5},
            version_number=1,
            committed_at=ref + timedelta(hours=2),
            capacity=morning_issue.capacity,
            **kwargs,
        )
        res = client.get(_url(plant, {"date": day.isoformat()})).json()
        assert res["cause"] is None

    # H5: historical capacity row changed (2 rows vs 1 row, and earlier row changed) -> None
    hist_day = _DEFAULT_DAY - timedelta(days=5)
    hist_ref = datetime.combine(hist_day - timedelta(days=1), time(5, 40), tzinfo=UTC)
    two_row_cap = enrol_capacity(
        plant,
        system.member,
        datetime(2026, 12, 20, tzinfo=UTC),
        (
            replace(base_row, entry=1, first_day=date(2025, 1, 1), dc_capacity_mw=9.0),
            replace(base_row, entry=2, first_day=date(2026, 1, 1), dc_capacity_mw=10.0),
        ),
    )
    two_row_changed = enrol_capacity(
        plant,
        system.member,
        datetime(2026, 12, 21, tzinfo=UTC),
        (
            replace(base_row, entry=1, first_day=date(2025, 1, 1), dc_capacity_mw=9.5),
            replace(base_row, entry=2, first_day=date(2026, 1, 1), dc_capacity_mw=10.0),
        ),
    )
    iss_hist = _create_issue(
        plant,
        system.member,
        hist_day,
        {10: 4.0},
        reference_at=hist_ref,
        issued_at=hist_ref + timedelta(minutes=5),
        capacity=two_row_cap,
    )
    _create_version(
        iss_hist,
        {10: 4.2},
        version_number=1,
        committed_at=hist_ref + timedelta(hours=2),
        reason=IssueVersionReason.CAPACITY_RECORD,
        capacity=two_row_changed,
    )
    assert client.get(_url(plant, {"date": hist_day.isoformat()})).json()["cause"] is None

    # Multi-row capacity with unchanged history and lowered active export_limit_mw -> export_limit
    multi_day = _DEFAULT_DAY - timedelta(days=8)
    multi_ref = datetime.combine(multi_day - timedelta(days=1), time(5, 40), tzinfo=UTC)
    two_row_lower_exp = enrol_capacity(
        plant,
        system.member,
        datetime(2026, 12, 21, 6, 0, tzinfo=UTC),
        (
            replace(base_row, entry=1, first_day=date(2025, 1, 1), dc_capacity_mw=9.0),
            replace(
                base_row,
                entry=2,
                first_day=date(2026, 1, 1),
                dc_capacity_mw=10.0,
                export_limit_mw=6.0,
            ),
        ),
    )
    iss_multi = _create_issue(
        plant,
        system.member,
        multi_day,
        {10: 8.0},
        reference_at=multi_ref,
        issued_at=multi_ref + timedelta(minutes=5),
        capacity=two_row_cap,
    )
    _create_version(
        iss_multi,
        {10: 6.0},
        version_number=1,
        committed_at=multi_ref + timedelta(hours=2),
        reason=IssueVersionReason.CAPACITY_RECORD,
        capacity=two_row_lower_exp,
    )
    assert (
        client.get(_url(plant, {"date": multi_day.isoformat()})).json()["cause"] == "export_limit"
    )

    # Different capacity row count (1 row -> 2 rows) -> None
    count_day = _DEFAULT_DAY - timedelta(days=6)
    count_ref = datetime.combine(count_day - timedelta(days=1), time(5, 40), tzinfo=UTC)
    iss_cnt = _create_issue(
        plant,
        system.member,
        count_day,
        {10: 4.0},
        reference_at=count_ref,
        issued_at=count_ref + timedelta(minutes=5),
        capacity=morning_issue.capacity,
    )
    _create_version(
        iss_cnt,
        {10: 4.2},
        version_number=1,
        committed_at=count_ref + timedelta(hours=2),
        reason=IssueVersionReason.CAPACITY_RECORD,
        capacity=two_row_cap,
    )
    assert client.get(_url(plant, {"date": count_day.isoformat()})).json()["cause"] is None

    # DC capacity change on active row -> None
    dc_day = _DEFAULT_DAY - timedelta(days=7)
    dc_ref = datetime.combine(dc_day - timedelta(days=1), time(5, 40), tzinfo=UTC)
    dc_cap = enrol_capacity(
        plant,
        system.member,
        datetime(2026, 12, 22, tzinfo=UTC),
        (replace(base_row, dc_capacity_mw=12.0),),
    )
    iss_dc = _create_issue(
        plant,
        system.member,
        dc_day,
        {10: 4.0},
        reference_at=dc_ref,
        issued_at=dc_ref + timedelta(minutes=5),
        capacity=morning_issue.capacity,
    )
    _create_version(
        iss_dc,
        {10: 4.8},
        version_number=1,
        committed_at=dc_ref + timedelta(hours=2),
        reason=IssueVersionReason.CAPACITY_RECORD,
        capacity=dc_cap,
    )
    assert client.get(_url(plant, {"date": dc_day.isoformat()})).json()["cause"] is None

    # L3: AC_GENERATION plant ignores a historical GRID_LIMIT recorded before basis switch
    ac_sys, ac_plant = _setup_plant(monkeypatch, label="clock-ac")
    monkeypatch.setattr(timezone, "now", lambda: datetime(2026, 12, 29, 7, 0, tzinfo=UTC))
    _grid_limit(
        ac_sys,
        ac_plant,
        datetime(2026, 12, 30, 7, 0, tzinfo=UTC),
        datetime(2026, 12, 30, 8, 0, tzinfo=UTC),
        2.0,
    )
    assert ac_plant.current_configuration_id is not None
    PlantConfiguration.objects.filter(pk=ac_plant.current_configuration_id).update(
        measurement_basis=MeasurementBasis.AC_GENERATION
    )
    ac_plant.refresh_from_db()
    _create_issue(
        ac_plant,
        ac_sys.member,
        _DEFAULT_DAY,
        {10: 6.0},
        reference_at=_MORNING_REF,
        issued_at=datetime(2026, 12, 29, 5, 45, tzinfo=UTC),
    )
    monkeypatch.setattr(timezone, "now", lambda: _NOW_PRE_GOP)
    ac_body = _client_for(ac_sys.member).get(_url(ac_plant)).json()
    assert ac_body["cause"] == "unchanged"
    assert _by_istanbul_hour(ac_body)[10]["latest_mwh"] == 6.0


def test_legacy_unprovable_counterfactuals_m2_pending_and_m5_corrupt_data(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = _setup_plant(monkeypatch, label="clock-legacy")
    client = _client_for(system.member)
    base_row = capacity_rows(latest_capacity(plant.pk))[0]  # type: ignore[arg-type]

    # Legacy issue (no whole_plant) + zero export limit + weather update -> zero limit proven!
    # Legacy issue + non-zero grid limit + weather update -> unprovable -> None!
    # Legacy issue + removed/edited grid limit + weather -> unprovable -> None!
    # Legacy issue + outage + weather -> unprovable -> None!
    # Legacy issue + permanent export limit + weather -> unprovable -> None!
    h10 = datetime(2026, 12, 30, 7, 0, tzinfo=UTC)
    h11 = datetime(2026, 12, 30, 8, 0, tzinfo=UTC)
    h12 = datetime(2026, 12, 30, 9, 0, tzinfo=UTC)
    h13 = datetime(2026, 12, 30, 10, 0, tzinfo=UTC)
    h14 = datetime(2026, 12, 30, 11, 0, tzinfo=UTC)

    monkeypatch.setattr(timezone, "now", lambda: datetime(2026, 12, 29, 5, 30, tzinfo=UTC))
    gl_morning = _grid_limit(system, plant, h11, h12, 4.0, title="Morning legacy limit")
    gl_edit_m = _grid_limit(system, plant, h12, h13, 4.0, title="Morning legacy edit limit")
    out_morning = incident(
        system,
        plant,
        h13,
        h14,
        effect=OutageEffect.STATIONS_OUT,
        stations_out=[1],
        available_dc_mw=None,
    )
    out_edit_m = incident(
        system,
        plant,
        h14,
        h14 + _HOUR,
        effect=OutageEffect.STATIONS_OUT,
        stations_out=[1],
        available_dc_mw=None,
    )
    m_revs = [
        gl_morning.revisions.get().pk,
        gl_edit_m.revisions.get().pk,
        out_morning.revisions.get().pk,
        out_edit_m.revisions.get().pk,
    ]
    _create_issue(
        plant,
        system.member,
        _DEFAULT_DAY,
        {10: 5.0, 11: 4.0, 12: 4.0, 13: 4.5, 14: 4.5, 15: 5.0},
        reference_at=_MORNING_REF,
        issued_at=datetime(2026, 12, 29, 5, 45, tzinfo=UTC),
        inputs=_weather_inputs(incident_revision_ids=m_revs),
    )
    monkeypatch.setattr(timezone, "now", lambda: datetime(2026, 12, 29, 7, 10, tzinfo=UTC))
    for inc in (gl_morning, gl_edit_m, out_morning, out_edit_m):
        finish_incident(
            WorkspaceMember(system.member),
            system.tenant.pk,
            system.region.pk,
            plant.pk,
            incident_id=inc.pk,
            expected_revision=inc.revision,
            cancel=True,
        )
    gl_zero = _grid_limit(system, plant, h10, h11, 0.0, title="Zero limit")
    gl_edit_l = _grid_limit(system, plant, h12, h13, 3.0, title="Edited legacy limit")
    out_edit_l = incident(
        system,
        plant,
        h14,
        h14 + _HOUR,
        effect=OutageEffect.STATIONS_OUT,
        stations_out=[1, 2],
        available_dc_mw=None,
    )
    out_new = incident(
        system,
        plant,
        h14 + _HOUR,
        h14 + 2 * _HOUR,
        effect=OutageEffect.STATIONS_OUT,
        stations_out=[1],
        available_dc_mw=None,
    )
    l_revs = [
        gl_zero.revisions.get().pk,
        gl_edit_l.revisions.get().pk,
        out_edit_l.revisions.get().pk,
        out_new.revisions.get().pk,
    ]
    _create_issue(
        plant,
        system.member,
        _DEFAULT_DAY,
        {10: 0.0, 11: 5.5, 12: 3.0, 13: 5.5, 14: 3.0, 15: 3.5},
        reference_at=datetime(2026, 12, 29, 7, 30, tzinfo=UTC),
        slot_at=datetime(2026, 12, 29, 7, 30, tzinfo=UTC),
        issued_at=datetime(2026, 12, 29, 7, 35, tzinfo=UTC),
        inputs=_weather_inputs(
            target_id=5050,
            target_start="2026-12-29T06:00:00+00:00",
            incident_revision_ids=l_revs,
        ),
    )
    monkeypatch.setattr(timezone, "now", lambda: _NOW_PRE_GOP)
    legacy = client.get(_url(plant)).json()
    by_h = _by_istanbul_hour(legacy)
    assert legacy["morning"]["outage_adjusted"] is True
    assert by_h[11]["cause"] is None
    assert by_h[12]["cause"] is None
    assert by_h[13]["cause"] is None
    assert by_h[14]["cause"] is None
    assert by_h[15]["cause"] is None
    assert legacy["cause"] is None

    # Legacy added non-zero grid limit + weather -> None, and legacy permanent cap + weather -> None
    day_leg2 = _DEFAULT_DAY - timedelta(days=1)
    ref_leg2 = datetime.combine(day_leg2 - timedelta(days=1), time(5, 40), tzinfo=UTC)
    _create_issue(
        plant,
        system.member,
        day_leg2,
        {10: 6.0, 11: 6.0, 12: 6.0},
        reference_at=ref_leg2,
        issued_at=ref_leg2 + timedelta(minutes=5),
    )
    monkeypatch.setattr(timezone, "now", lambda: ref_leg2 + timedelta(hours=1))
    gl_nz = _grid_limit(
        system,
        plant,
        datetime(2026, 12, 29, 7, 0, tzinfo=UTC),
        datetime(2026, 12, 29, 8, 0, tzinfo=UTC),
        4.0,
        title="Legacy nonzero",
    )
    gl_z = _grid_limit(
        system,
        plant,
        datetime(2026, 12, 29, 8, 0, tzinfo=UTC),
        datetime(2026, 12, 29, 9, 0, tzinfo=UTC),
        0.0,
        title="Legacy zero",
    )
    low_cap = enrol_capacity(
        plant,
        system.member,
        ref_leg2 + timedelta(hours=1),
        (replace(base_row, export_limit_mw=5.0),),
    )
    _create_issue(
        plant,
        system.member,
        day_leg2,
        {10: 4.0, 11: 0.0, 12: 5.0},
        reference_at=ref_leg2 + timedelta(hours=2),
        slot_at=ref_leg2 + timedelta(hours=2),
        issued_at=ref_leg2 + timedelta(hours=2, minutes=5),
        capacity=low_cap,
        inputs=_weather_inputs(
            target_id=5051,
            target_start="2026-12-28T06:00:00+00:00",
            incident_revision_ids=[gl_nz.revisions.get().pk, gl_z.revisions.get().pk],
        ),
    )
    monkeypatch.setattr(timezone, "now", lambda: _NOW_PRE_GOP)
    leg2 = client.get(_url(plant, {"date": day_leg2.isoformat()})).json()
    assert _by_istanbul_hour(leg2)[10]["cause"] is None
    assert _by_istanbul_hour(leg2)[12]["cause"] is None
    # Also cover zero-limit branch when only weather + zero-limit changed without permanent cap
    day_z = _DEFAULT_DAY - timedelta(days=2)
    ref_z = datetime.combine(day_z - timedelta(days=1), time(5, 40), tzinfo=UTC)
    _create_issue(
        plant,
        system.member,
        day_z,
        {10: 6.0},
        reference_at=ref_z,
        issued_at=ref_z + timedelta(minutes=5),
        capacity=low_cap,
    )
    monkeypatch.setattr(timezone, "now", lambda: ref_z + timedelta(hours=1))
    gl_z2 = _grid_limit(
        system,
        plant,
        datetime(2026, 12, 28, 7, 0, tzinfo=UTC),
        datetime(2026, 12, 28, 8, 0, tzinfo=UTC),
        0.0,
        title="Legacy zero only",
    )
    _create_issue(
        plant,
        system.member,
        day_z,
        {10: 0.0},
        reference_at=ref_z + timedelta(hours=2),
        slot_at=ref_z + timedelta(hours=2),
        issued_at=ref_z + timedelta(hours=2, minutes=5),
        capacity=low_cap,
        inputs=_weather_inputs(
            target_id=5052,
            target_start="2026-12-27T06:00:00+00:00",
            incident_revision_ids=[gl_z2.revisions.get().pk],
        ),
    )
    monkeypatch.setattr(timezone, "now", lambda: _NOW_PRE_GOP)
    assert (
        _by_istanbul_hour(client.get(_url(plant, {"date": day_z.isoformat()})).json())[10]["cause"]
        is None
    )

    # M2: weather_update + pending outage hour -> day cause None (not weather_update!)
    day_m2 = date(2026, 12, 31)
    ref_m2 = datetime(2026, 12, 30, 5, 40, tzinfo=UTC)
    _create_issue(
        plant,
        system.member,
        day_m2,
        {10: 4.0, 11: 5.0},
        reference_at=ref_m2,
        issued_at=ref_m2 + timedelta(minutes=5),
        capacity=low_cap,
    )
    _create_issue(
        plant,
        system.member,
        day_m2,
        {10: 4.0, 11: 5.5},
        reference_at=ref_m2 + timedelta(hours=2),
        slot_at=ref_m2 + timedelta(hours=2),
        issued_at=ref_m2 + timedelta(hours=2, minutes=5),
        capacity=low_cap,
        inputs=_weather_inputs(target_id=5060, target_start="2026-12-30T06:00:00+00:00"),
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
    m2_pending = client.get(_url(plant, {"date": day_m2.isoformat()})).json()
    assert _by_istanbul_hour(m2_pending)[10]["latest_mwh"] is None
    assert _by_istanbul_hour(m2_pending)[11]["cause"] == "weather_update"
    assert m2_pending["cause"] is None

    # Ineffective export_limit_mw change (masked by lower inverter_capacity_mw) + meter_snapshot_ids
    day_mask = date(2027, 1, 1)
    ref_mask = datetime(2026, 12, 31, 5, 40, tzinfo=UTC)
    inv_cap = enrol_capacity(
        plant,
        system.member,
        datetime(2026, 12, 30, 12, 0, tzinfo=UTC),
        (replace(base_row, inverter_capacity_mw=5.0, export_limit_mw=10.0),),
    )
    inv_cap_2 = enrol_capacity(
        plant,
        system.member,
        datetime(2026, 12, 31, 6, 30, tzinfo=UTC),
        (replace(base_row, inverter_capacity_mw=5.0, export_limit_mw=8.0),),
    )
    iss_mask = _create_issue(
        plant,
        system.member,
        day_mask,
        {10: 4.0},
        reference_at=ref_mask,
        issued_at=ref_mask + timedelta(minutes=5),
        capacity=inv_cap,
        inputs={"target_runs": {}, "meter_snapshot_ids": [1]},
    )
    _create_version(
        iss_mask,
        {10: 4.2},
        version_number=1,
        committed_at=ref_mask + timedelta(hours=2),
        reason=IssueVersionReason.CAPACITY_RECORD,
        capacity=inv_cap_2,
        inputs={"target_runs": {}, "meter_snapshot_ids": [1]},
    )
    monkeypatch.setattr(timezone, "now", lambda: datetime(2026, 12, 31, 8, 15, tzinfo=UTC))
    assert client.get(_url(plant, {"date": day_mask.isoformat()})).json()["cause"] is None

    # M5: corrupt whole_plant length mismatch -> 400 calculation_out_of_range (never 500)
    bad_day1 = date(2026, 12, 18)
    bad_ref1 = datetime(2026, 12, 17, 5, 40, tzinfo=UTC)
    bad_stages = _whole_plant_stages(bad_day1, plant.region.timezone, {10: 4.0})
    bad_stages[WHOLE_PLANT]["whole_mw"] = bad_stages[WHOLE_PLANT]["whole_mw"][:3]
    bad_stages[WHOLE_PLANT]["uncapped_mw"] = bad_stages[WHOLE_PLANT]["uncapped_mw"][:3]
    _create_issue(
        plant,
        system.member,
        bad_day1,
        {10: 4.0},
        reference_at=bad_ref1,
        issued_at=bad_ref1 + timedelta(minutes=5),
        capacity=inv_cap,
        stages=bad_stages,
    )
    r_bad1 = client.get(_url(plant, {"date": bad_day1.isoformat()}))
    assert r_bad1.status_code == 400
    assert r_bad1.json()["code"] == "calculation_out_of_range"

    # M5: corrupt centre_runs missing starts_at -> 400 calculation_out_of_range (never 500)
    bad_day2 = date(2026, 12, 19)
    bad_ref2 = datetime(2026, 12, 18, 5, 40, tzinfo=UTC)
    _create_issue(
        plant,
        system.member,
        bad_day2,
        {10: 4.0},
        reference_at=bad_ref2,
        issued_at=bad_ref2 + timedelta(minutes=5),
        capacity=inv_cap,
    )
    _create_issue(
        plant,
        system.member,
        bad_day2,
        {10: 4.5},
        reference_at=bad_ref2 + timedelta(hours=2),
        slot_at=bad_ref2 + timedelta(hours=2),
        issued_at=bad_ref2 + timedelta(hours=2, minutes=5),
        capacity=inv_cap,
        inputs={"centre_runs": {"target": {"weathernext": {"id": 99}}}},
    )
    r_bad2 = client.get(_url(plant, {"date": bad_day2.isoformat()}))
    assert r_bad2.status_code == 400
    assert r_bad2.json()["code"] == "calculation_out_of_range"


def test_daylight_boundaries_m2_gap_legacy_windows_polar_night_and_rounding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = _setup_plant(monkeypatch, label="clock-daylight")
    client = _client_for(system.member)

    # Sunrise 06:47 includes 06:00-07:00; sunset 18:00 excludes 18:00-19:00.
    # Decimal rounding: 1.0009 - 1.0004 = 0.0005 -> 0.001; 2.0008 - 2.0004 = 0.0004 -> 0.000.
    # M2: weather_update + missing_morning hour 7 -> day cause must be None!
    custom_windows = [{"start": "2026-12-30T03:47:00+00:00", "end": "2026-12-30T15:00:00+00:00"}]
    _create_issue(
        plant,
        system.member,
        _DEFAULT_DAY,
        {6: 0.1, 10: 1.0004, 11: 2.0004, 17: 0.2, 18: 0.5},
        reference_at=_MORNING_REF,
        issued_at=datetime(2026, 12, 29, 5, 45, tzinfo=UTC),
        daylight_windows=custom_windows,
        omitted_indices=frozenset({7}),
    )
    _create_issue(
        plant,
        system.member,
        _DEFAULT_DAY,
        {6: 0.1, 7: 0.5, 10: 1.0009, 11: 2.0008, 17: 0.2, 18: 0.5},
        reference_at=datetime(2026, 12, 29, 7, 30, tzinfo=UTC),
        slot_at=datetime(2026, 12, 29, 7, 30, tzinfo=UTC),
        issued_at=datetime(2026, 12, 29, 7, 35, tzinfo=UTC),
        inputs=_weather_inputs(target_id=4004, target_start="2026-12-29T06:00:00+00:00"),
        daylight_windows=custom_windows,
    )
    body = client.get(_url(plant)).json()
    by_h = _by_istanbul_hour(body)
    assert 6 in by_h
    assert 17 in by_h
    assert 18 not in by_h
    assert 5 not in by_h
    assert by_h[7]["morning_mwh"] is None
    assert by_h[7]["cause"] == "missing_morning"
    assert by_h[10]["morning_mwh"] == 1.0
    assert by_h[10]["latest_mwh"] == 1.001
    assert by_h[10]["delta_mwh"] == 0.001
    assert by_h[11]["delta_mwh"] == 0.0
    assert by_h[11]["cause"] == "unchanged"
    assert body["cause"] is None  # M2: missing morning hour + changed hour -> None!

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
        inputs=_weather_inputs(target_id=5005, target_start="2027-01-01T06:00:00+00:00"),
    )
    monkeypatch.setattr(timezone, "now", lambda: datetime(2027, 1, 1, 8, 15, tzinfo=UTC))
    gap_body = client.get(_url(plant, {"date": day4.isoformat()})).json()
    assert gap_body["cause"] == "missing_morning"


@pytest.mark.parametrize(
    ("dst_day", "expected_total_hours"),
    [
        (date(2026, 3, 29), 23),
        (date(2026, 10, 25), 25),
    ],
)
def test_dst_transitions_match_exact_expected_utc_daylight_hours(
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
    expected_windows = daylight_window(dst_day, "Europe/Berlin", 52.52, 13.405).windows
    expected_starts = [
        s
        for s, e in slots
        if any(w_s.astimezone(UTC) < e and w_e.astimezone(UTC) > s for w_s, w_e in expected_windows)
    ]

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
    actual_starts = [datetime.fromisoformat(row["start"]).astimezone(UTC) for row in body["hours"]]
    assert actual_starts == expected_starts
    for row in body["hours"]:
        start_dt = datetime.fromisoformat(row["start"])
        closes_dt = datetime.fromisoformat(row["plan_update_closes_at"])
        assert start_dt - closes_dt == timedelta(minutes=30)


def test_gates_d_plus_2_past_chronological_h3_and_meter_overridden_stop_h4(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = _setup_plant(monkeypatch, label="clock-gates-h3-h4")
    client = _client_for(system.member)

    _create_issue(
        plant,
        system.member,
        _DEFAULT_DAY,
        {10: 4.0, 11: 5.0, 12: 6.0},
        reference_at=_MORNING_REF,
        issued_at=datetime(2026, 12, 29, 5, 45, tzinfo=UTC),
    )

    # D+2: all gates open
    d_plus_2 = client.get(_url(plant, {"date": "2026-12-31"})).json()
    assert d_plus_2["gates"]["gop"]["open"] is True
    assert d_plus_2["gates"]["kgup"]["open"] is True
    assert d_plus_2["gates"]["last_plan_update"]["open"] is True

    # Exact 12:30 Istanbul -> gop closed, kgup open
    monkeypatch.setattr(timezone, "now", lambda: datetime(2026, 12, 29, 9, 30, tzinfo=UTC))
    at_gop = client.get(_url(plant, {"date": _DEFAULT_DAY.isoformat()})).json()
    assert at_gop["gates"]["gop"]["open"] is False
    assert at_gop["gates"]["kgup"]["open"] is True

    # Exact 15:30 Istanbul -> gop & kgup closed, last_plan_update open
    monkeypatch.setattr(timezone, "now", lambda: datetime(2026, 12, 29, 12, 30, tzinfo=UTC))
    at_kgup = client.get(_url(plant, {"date": _DEFAULT_DAY.isoformat()})).json()
    assert at_kgup["gates"]["kgup"]["open"] is False
    assert at_kgup["gates"]["last_plan_update"]["open"] is True

    # Exact last_plan_update boundary: 22:29:59 Istanbul open, 22:30:00 Istanbul closed
    monkeypatch.setattr(timezone, "now", lambda: datetime(2026, 12, 30, 19, 29, 59, tzinfo=UTC))
    assert (
        client.get(_url(plant, {"date": _DEFAULT_DAY.isoformat()})).json()["gates"][
            "last_plan_update"
        ]["open"]
        is True
    )
    monkeypatch.setattr(timezone, "now", lambda: datetime(2026, 12, 30, 19, 30, 0, tzinfo=UTC))
    assert (
        client.get(_url(plant, {"date": _DEFAULT_DAY.isoformat()})).json()["gates"][
            "last_plan_update"
        ]["open"]
        is False
    )

    # On delivery day at 10:30 Istanbul: 10:00 closed, 11:00 (exact H-30) closed, 12:00 open
    monkeypatch.setattr(timezone, "now", lambda: datetime(2026, 12, 30, 7, 30, tzinfo=UTC))
    by_h_day = _by_istanbul_hour(client.get(_url(plant, {"date": _DEFAULT_DAY.isoformat()})).json())
    assert by_h_day[10]["plan_update_open"] is False
    assert by_h_day[11]["plan_update_open"] is False
    assert by_h_day[12]["plan_update_open"] is True

    # H4: planned stop recorded BEFORE 09:00 on 10:00-11:00, never edited, overridden by meter!
    monkeypatch.setattr(timezone, "now", lambda: datetime(2026, 12, 29, 5, 30, tzinfo=UTC))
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
    monkeypatch.setattr(timezone, "now", lambda: datetime(2026, 12, 31, 8, 0, tzinfo=UTC))
    h4_past = client.get(_url(plant, {"date": _DEFAULT_DAY.isoformat()})).json()
    assert h4_past["gates"]["last_plan_update"]["open"] is False
    assert all(row["plan_update_open"] is False for row in h4_past["hours"])
    assert _by_istanbul_hour(h4_past)[10]["morning_mwh"] == 0.0
    assert _by_istanbul_hour(h4_past)[10]["latest_mwh"] == 4.0
    assert _by_istanbul_hour(h4_past)[10]["delta_mwh"] == 4.0
    assert _by_istanbul_hour(h4_past)[10]["cause"] is None  # Meter override, NOT outage_edit!
    assert h4_past["cause"] is None

    # H3: past day with 2 competing live issues (D-1 08:45 + D 14:00 post-sunrise) + retrospective
    h3_day = date(2026, 12, 25)
    _create_issue(
        plant,
        system.member,
        h3_day,
        {10: 3.0, 14: 4.0},
        reference_at=datetime(2026, 12, 24, 5, 40, tzinfo=UTC),
        issued_at=datetime(2026, 12, 24, 5, 45, tzinfo=UTC),
    )
    afternoon_live = _create_issue(
        plant,
        system.member,
        h3_day,
        {10: 3.0, 14: 5.5},
        reference_at=datetime(2026, 12, 25, 11, 0, tzinfo=UTC),
        slot_at=datetime(2026, 12, 25, 11, 0, tzinfo=UTC),
        issued_at=datetime(2026, 12, 25, 11, 5, tzinfo=UTC),  # 14:05 Istanbul (after sunrise!)
        inputs=_weather_inputs(target_id=7777, target_start="2026-12-25T06:00:00+00:00"),
    )
    _create_issue(
        plant,
        system.member,
        h3_day,
        {10: 9.0, 14: 9.0},
        reference_at=datetime(2026, 12, 24, 5, 40, tzinfo=UTC),
        slot_at=datetime(2026, 12, 24, 5, 50, tzinfo=UTC),
        issued_at=datetime(2026, 12, 26, 12, 0, tzinfo=UTC),
        origin=MethodIssueOrigin.RETROSPECTIVE,
    )
    h3_past = client.get(_url(plant, {"date": h3_day.isoformat()})).json()
    assert h3_past["latest"]["issued_at"] == afternoon_live.issued_at.isoformat().replace(
        "+00:00", "Z"
    )
    assert _by_istanbul_hour(h3_past)[14]["delta_mwh"] == 1.5
    assert h3_past["cause"] == "weather_update"


def test_scale_invariance_and_query_budget_for_forward_and_past_days(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = _setup_plant(monkeypatch, label="clock-scale")
    client = _client_for(system.member)
    assert client.get("/api/session/").status_code == 200

    forward_day = _DEFAULT_DAY
    past_day = date(2026, 12, 27)

    def seed_batch(start_idx: int, count: int) -> None:
        for i in range(start_idx, start_idx + count):
            ref_f = datetime(2026, 12, 29, 5, 40, tzinfo=UTC) + timedelta(minutes=i)
            iss_f = _create_issue(
                plant,
                system.member,
                forward_day,
                {10: 5.0, 11: 6.0},
                reference_at=ref_f,
                slot_at=ref_f,
                issued_at=ref_f + timedelta(seconds=30),
                inputs=_weather_inputs(target_id=8000 + i),
            )
            _create_version(
                iss_f,
                {10: 4.5, 11: 6.0},
                version_number=1,
                committed_at=ref_f + timedelta(minutes=1),
            )
            ref_p = datetime(2026, 12, 26, 5, 40, tzinfo=UTC) + timedelta(minutes=i)
            iss_p = _create_issue(
                plant,
                system.member,
                past_day,
                {10: 5.0, 11: 6.0},
                reference_at=ref_p,
                slot_at=ref_p,
                issued_at=ref_p + timedelta(seconds=30),
                inputs=_weather_inputs(target_id=9000 + i),
            )
            _create_version(
                iss_p,
                {10: 4.5, 11: 6.0},
                version_number=1,
                committed_at=ref_p + timedelta(minutes=1),
            )

    def read_both() -> None:
        with query_budget(30):
            assert client.get(_url(plant, {"date": forward_day.isoformat()})).status_code == 200
        with query_budget(30):
            assert client.get(_url(plant, {"date": past_day.isoformat()})).status_code == 200

    seeded = 0

    def seed_more(count: int) -> None:
        nonlocal seeded
        seed_batch(seeded, count)
        seeded += count

    assert_scale_invariant(seed_more, read_both, small=1, large=11)
