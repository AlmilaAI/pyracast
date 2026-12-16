from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from itertools import product
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from django.test import Client

from pyracast.accounts.authorization import Member as WorkspaceMember
from pyracast.forecast_method.contract import Member
from pyracast.forecasts.models import ForecastSnapshot
from pyracast.hosted_weather.models import HostedRun
from pyracast.hosted_weather.points import coordinate_decimal
from pyracast.incidents.models import PlantIncident
from pyracast.incidents.operations import save_incident
from pyracast.irradiance import local_day_bounds
from pyracast.metering.models import (
    OfficialScheduleHour,
    OfficialScheduleMapping,
    OfficialScheduleSnapshot,
    OfficialScheduleUnit,
)
from pyracast.metering.official_schedules import production_plant_code
from pyracast.method_forecasts.gate import gate_run
from pyracast.plants.capacity import Row, capacity_rows, in_force
from pyracast.plants.forecasting import configuration_payload
from pyracast.plants.models import (
    ForecastSeries,
    MeasurementBasis,
    MethodIssue,
    MethodIssueOrigin,
    MethodIssueStatus,
    Plant,
    PlantMethodFacts,
    PlantProductionPlan,
    PlantProductionPlanHour,
    ProductionObservation,
    ProductionPlanSource,
)
from pyracast.plants.numerics import PowerInterval, forecast
from pyracast.solar import daylight_window
from tests.support.domain import NOW, System
from tests.support.invariants import stored_again
from tests.support.method_issues import HISTORY_FROM, capacity_of, enroll, neutral_plant
from tests.support.performance_history import activated_calibration, estimated_actuals
from tests.support.plant_operations import publish_snapshot, snapshot_for
from tests.support.retrospective import held_run

TODAY = NOW.date()
HOUR = timedelta(hours=1)
METHOD = ForecastSeries.OPEN_BLEND_V2
MEMBERS = [member.value for member in Member]
# Every issued day of these reads caps exports at 76 MW, as its issued payloads do.
ROWS = (Row(1, HISTORY_FROM, 76, 92), Row(2, date(2026, 11, 30), 76, 100))


def plan_day_start(read: SeriesReads, offset: int) -> datetime:
    return local_day_bounds(local_day(offset), read.system.region.timezone)[0]


def company_plan(
    read: SeriesReads,
    offset: int,
    energy: Mapping[int, int],
    *,
    priced: bool = False,
) -> PlantProductionPlan:
    start = plan_day_start(read, offset)
    plan = PlantProductionPlan.objects.create(
        plant=read.plant,
        target_date=local_day(offset),
        decision_at=start - 12 * HOUR,
        measurement_basis=MeasurementBasis.NET_EXPORT,
        source=ProductionPlanSource.COMPANY,
        source_version="dispatch-sheet-1",
        recorded_by=read.system.member,
    )
    PlantProductionPlanHour.objects.bulk_create(
        PlantProductionPlanHour(
            plan=plan,
            starts_at=start + hour * HOUR,
            energy_mwh=Decimal(value),
            shortfall_cost_per_mwh=Decimal(10) if priced else None,
            surplus_cost_per_mwh=Decimal(4) if priced else None,
            currency="TRY" if priced else None,
            cost_recorded_at=NOW if priced else None,
            cost_recorded_by=read.system.member if priced else None,
        )
        for hour, value in energy.items()
    )
    return plan


def official_mapping(read: SeriesReads, basis: MeasurementBasis | None) -> OfficialScheduleMapping:
    mapping = OfficialScheduleMapping.objects.create(
        plant=read.plant,
        starts_on=local_day(-30),
        measurement_basis=basis,
        plant_eic=production_plant_code(read.plant.pk),
    )
    OfficialScheduleUnit.objects.create(
        mapping=mapping,
        organization_id=17,
        uevcb_id=29,
        uevcb_eic="40W0123456789ABC",
    )
    return mapping


def official_day(
    read: SeriesReads,
    mapping: OfficialScheduleMapping,
    offset: int,
    *,
    energy: Mapping[int, int | Decimal] | None = None,
) -> datetime:
    retrieved = NOW - HOUR
    snapshot = OfficialScheduleSnapshot.objects.create(
        mapping=mapping,
        target_date=local_day(offset),
        retrieved_at=retrieved,
        content_sha256="a" * 64,
    )
    start = plan_day_start(read, offset)
    amounts = {12: 12} if energy is None else energy
    OfficialScheduleHour.objects.bulk_create(
        OfficialScheduleHour(
            snapshot=snapshot,
            interval_start=start + index * HOUR,
            planned_mwh=Decimal(amounts.get(index, 0)),
        )
        for index in range(24)
    )
    return retrieved


def add_method_history(read: SeriesReads, offsets: Sequence[int], copies: range) -> None:
    for copy in copies:
        for offset in offsets:
            start, _ = local_day_bounds(local_day(offset), read.system.region.timezone)
            latest = min(NOW - HOUR, start - HOUR)
            older = latest - timedelta(minutes=copy + 1)
            read.issue(offset, slot_at=older, issued_at=older)
            skipped = older - HOUR
            read.issue(
                offset, slot_at=skipped, issued_at=skipped, status=MethodIssueStatus.MISSING_HOURS
            )
            if offset < 0:
                read.retrospective(offset, time(1, copy))


def local_day(offset: int) -> date:
    return TODAY + timedelta(days=offset)


@dataclass(frozen=True)
class SeriesReads:
    system: System
    plant: Plant
    facts: PlantMethodFacts
    client: Client

    def path(self, endpoint: str) -> str:
        return (
            f"/api/tenants/{self.system.tenant.pk}/regions/{self.system.region.pk}"
            f"/plants/{self.plant.pk}/{endpoint}/"
        )

    def read(self, endpoint: str, **query: str | int) -> dict[str, Any]:
        response = self.client.get(self.path(endpoint), query)
        assert response.status_code == 200, response.json()
        body: dict[str, Any] = response.json()
        return body

    def forecast(self, offset: int, resolution: int = 60, **query: str | int) -> dict[str, Any]:
        return self.read(
            "forecast", date=local_day(offset).isoformat(), resolution_minutes=resolution, **query
        )

    def compare(self, first: int, last: int, **query: str | int) -> list[dict[str, Any]]:
        days: list[dict[str, Any]] = self.read(
            "performance",
            start_date=local_day(first).isoformat(),
            end_date=local_day(last).isoformat(),
            **query,
        )["days"]
        return days

    def snapshot(self, offset: int) -> ForecastSnapshot:
        day = local_day(offset)
        start, _ = local_day_bounds(day, self.system.binding.timezone)
        return publish_snapshot(
            snapshot_for(self.system, day, power_kw=0.4, collected_at=min(NOW, start) - 12 * HOUR)
        )

    def outage(self, effect: str = "plant_stopped") -> PlantIncident:
        return save_incident(
            WorkspaceMember(self.system.member),
            self.system.tenant.pk,
            self.system.region.pk,
            self.plant.pk,
            kind="grid",
            title="Export restriction",
            notes="",
            starts_at=NOW - timedelta(days=4),
            ends_at=None,
            effect=effect,
            stations_out=[],
            available_dc_mw=None,
        )

    def seed_readings(self) -> None:
        for offset in (-2, -1, 0, 1, 2):
            self.snapshot(offset)
        configuration = self.plant.current_configuration
        assert configuration is not None
        activated_calibration(
            self.system, configuration, 0.8, local_day(-20), NOW - timedelta(days=10)
        )
        estimated_actuals(self.system, local_day(-1), 0.25, NOW - HOUR)
        for offset in (-4, -3, -2, -1):
            self.meter(offset)

    def meter(
        self, offset: int, energy_mwh: float = 20, *, by_hour: Mapping[int, float] | None = None
    ) -> None:
        configuration = self.plant.current_configuration
        assert configuration is not None
        start, _ = local_day_bounds(local_day(offset), configuration.timezone)
        ProductionObservation.objects.bulk_create(
            ProductionObservation(
                plant=self.plant,
                configuration=configuration,
                measurement_basis=configuration.measurement_basis,
                code_run=configuration.code_run,
                starts_at=start + hour * HOUR,
                ends_at=start + (hour + 1) * HOUR,
                energy_mwh=by_hour.get(hour, energy_mwh) if by_hour is not None else energy_mwh,
                recorded_by=self.system.member,
                source="meter",
            )
            for hour in range(24)
        )

    def issue(
        self,
        offset: int,
        *,
        pk: int | None = None,
        issued_at: datetime | None = None,
        slot_at: datetime | None = None,
        cutoff_at: datetime | None = None,
        power_mw: float = 120,
        by_hour: Mapping[int, float] | None = None,
        mode: str = "paid",
        status: MethodIssueStatus = MethodIssueStatus.ISSUED,
        damage: bool = False,
        missing_interval_start: bool = False,
        repeated_hour: int | None = None,
        missing_hour_energy: int | None = None,
        partial: bool = False,
        frozen: bool = False,
        stages: dict[str, object] | None = None,
    ) -> MethodIssue:
        day = local_day(offset)
        configuration = self.plant.current_configuration
        assert configuration is not None
        start, _ = local_day_bounds(day, configuration.timezone)
        declared_at = issued_at or min(NOW - HOUR, start - HOUR)
        scheduled_at = slot_at or declared_at
        payloads, scenarios, steps = (
            self._payloads(
                day,
                slot_at=scheduled_at,
                issued_at=declared_at,
                damage=damage,
                partial=partial,
                frozen=frozen,
                power_mw=power_mw,
                by_hour=by_hour,
            )
            if status is MethodIssueStatus.ISSUED
            else (None, None, None)
        )
        if missing_interval_start:
            assert payloads is not None
            del payloads["60"]["intervals"][0]["start"]
        if repeated_hour is not None:
            assert payloads is not None
            intervals = payloads["60"]["intervals"]
            intervals.append(intervals[repeated_hour].copy())
        if missing_hour_energy is not None:
            assert payloads is not None
            payloads["60"]["intervals"][missing_hour_energy]["energy_mwh"] = None
        return MethodIssue.objects.create(
            pk=pk,
            plant=self.plant,
            capacity=capacity_of(self.plant),
            facts=self.facts,
            configuration=configuration,
            version=METHOD,
            target_date=day,
            slot_at=scheduled_at,
            reference_at=scheduled_at,
            issued_at=declared_at,
            cutoff_at=cutoff_at or start + 6 * HOUR,
            mode=mode,
            status=status,
            payloads=payloads,
            outage_scenarios=scenarios,
            steps=steps,
            inputs={
                "test_internal": "private",
                "site": {
                    "latitude": float(configuration.latitude),
                    "longitude": float(configuration.longitude),
                    "timezone": configuration.timezone,
                },
                "weather_ids": [],
                "meter_snapshot_ids": [],
                "as_of": declared_at.isoformat(),
            },
            diagnostics={"members": MEMBERS, "test_internal": "private"},
            **({"stages": stages} if stages is not None else {}),
        )

    def retrospective(
        self,
        offset: int,
        clock: time,
        *,
        calculated_at: datetime | None = None,
        power_mw: float = 120,
        damage: bool = False,
        edit_hourly_result: Callable[[dict[str, Any]], None] | None = None,
        stages: dict[str, object] | None = None,
    ) -> MethodIssue:
        day = local_day(offset)
        configuration = self.plant.current_configuration
        assert configuration is not None
        zone = configuration.timezone
        slot = datetime.combine(day - timedelta(days=1), clock, ZoneInfo(zone))
        start, _ = local_day_bounds(day, zone)
        issued_at = calculated_at or NOW
        payloads, scenarios, steps = self._payloads(
            day,
            slot_at=slot,
            issued_at=issued_at,
            damage=damage,
            partial=False,
            frozen=False,
            power_mw=power_mw,
        )
        if edit_hourly_result is not None:
            edit_hourly_result(payloads["60"])
        return MethodIssue.objects.create(
            plant=self.plant,
            capacity=capacity_of(self.plant),
            facts=self.facts,
            configuration=configuration,
            version=METHOD,
            target_date=day,
            slot_at=slot,
            reference_at=slot,
            issued_at=issued_at,
            cutoff_at=start + 6 * HOUR,
            mode="paid",
            origin=MethodIssueOrigin.RETROSPECTIVE,
            status=MethodIssueStatus.ISSUED,
            payloads=payloads,
            outage_scenarios=scenarios,
            steps=steps,
            stages=stages,
            inputs={
                "test_internal": "private",
                "site": {
                    "latitude": float(configuration.latitude),
                    "longitude": float(configuration.longitude),
                    "timezone": configuration.timezone,
                },
                "weather_ids": [],
                "meter_snapshot_ids": [],
                "as_of": issued_at.isoformat(),
                "meter_known_by": slot.isoformat(),
            },
            diagnostics={"members": MEMBERS, "test_internal": "private"},
        )

    def _payloads(
        self,
        day: date,
        *,
        slot_at: datetime,
        issued_at: datetime,
        damage: bool,
        partial: bool,
        frozen: bool,
        power_mw: float = 120,
        by_hour: Mapping[int, float] | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, object]]]:
        configuration = self.plant.current_configuration
        assert configuration is not None
        start, end = local_day_bounds(day, configuration.timezone)
        daylight = daylight_window(
            day, configuration.timezone, configuration.latitude, configuration.longitude
        )
        steps = tuple(
            PowerInterval(
                start + hour * HOUR,
                start + (hour + 1) * HOUR,
                by_hour.get(hour, power_mw) if by_hour is not None else power_mw,
            )
            for hour in range((end - start) // HOUR)
        )
        capacity = in_force(capacity_rows(capacity_of(self.plant)), day)
        assert capacity is not None
        common = {
            "configuration": configuration_payload(configuration, capacity),
            "model_version": METHOD.value,
            "provenance": {
                "series": METHOD.value,
                "slot_at": slot_at.isoformat(),
                "issued_at": issued_at.isoformat(),
                "members": MEMBERS,
            },
        }

        def result(resolution: int, limit: float) -> dict[str, Any]:
            return (
                forecast(
                    steps if not partial else steps[:2],
                    start=start,
                    end=end,
                    resolution_minutes=resolution,
                    limit_mw=limit,
                    daylight=daylight,
                )
                | common
            )

        assert capacity.export_limit_mw is not None
        payloads: dict[str, Any] = {
            str(resolution): result(resolution, capacity.export_limit_mw) for resolution in (30, 60)
        }
        if damage:
            payloads["60"]["intervals"] = "damaged"
        scenarios = {
            str(resolution): (
                {
                    "status": "estimated",
                    "evaluated_at": issued_at.isoformat(),
                    "incident_revision_ids": [],
                    "incidents": [],
                    "result": result(resolution, 35),
                }
                if frozen
                else None
            )
            for resolution in (30, 60)
        }
        return (
            payloads,
            scenarios,
            [
                {
                    "start": step.start.isoformat(),
                    "end": step.end.isoformat(),
                    "power_mw": step.power_mw,
                    "source": "blend",
                }
                for step in steps
            ],
        )


@pytest.fixture(name="series_reads")
def series_reads_fixture(monkeypatch: pytest.MonkeyPatch) -> SeriesReads:
    system, plant = neutral_plant(monkeypatch)
    facts = enroll(system, plant, monkeypatch, at=NOW - timedelta(days=10), rows=ROWS)
    client = Client()
    client.force_login(system.member)
    return SeriesReads(system, plant, facts, client)


def retrospective_plan_issue(
    read: SeriesReads,
    offset: int,
    clock: time,
    *,
    power_mw: float = 120,
    assumed: bool = True,
    stages: dict[str, object] | None = None,
) -> MethodIssue:
    issue = read.retrospective(offset, clock, power_mw=power_mw, stages=stages)
    site = (float(read.system.region.latitude), float(read.system.region.longitude))
    point = (coordinate_decimal(site[0]), coordinate_decimal(site[1]))
    runs = {}
    for member in (Member.ICON_GLOBAL, Member.GFS):
        cycle = gate_run(member, issue.reference_at)
        row = HostedRun.objects.filter(
            model=member, run_time=cycle, latitude=point[0], longitude=point[1], mode="paid"
        ).first() or held_run(cycle, member=member, fetched_at=issue.issued_at, point=point)
        runs[member.value] = {
            "id": row.pk,
            "kind": row.kind,
            "initialised_at": row.first_hour.isoformat(),
            "sha256": row.sha256,
        }
    return stored_again(
        issue,
        inputs={
            **issue.inputs,
            "as_of": issue.issued_at.isoformat(),
            "site": {
                "latitude": site[0],
                "longitude": site[1],
                "timezone": read.system.region.timezone,
            },
            "target_runs": runs,
            "weather_ids": [run["id"] for run in runs.values()],
        },
        diagnostics={**issue.diagnostics, "configuration_assumed": assumed},
    )


def days_by_date(read: SeriesReads) -> dict[str, dict[str, Any]]:
    return {day["date"]: day for day in read.read("days")["forecast"]}


def answers(read: SeriesReads) -> dict[str, Any]:
    forecast_answers = {
        f"{offset}/{resolution}/{mode}": read.forecast(
            offset, resolution, **({"selection_mode": mode} if mode == "best" else {})
        )
        for offset, resolution in product((-3, -1, 0, 1, 2), (30, 60))
        for mode in (("auto", "best") if offset < 0 else ("auto",))
    }
    tomorrow = forecast_answers["1/60/auto"]["selection"]
    if tomorrow is not None and tomorrow["options"]:
        forecast_answers["1/60/selected"] = read.forecast(
            1, forecast_id=tomorrow["options"][0]["forecast_id"]
        )
    return {
        "forecast": forecast_answers,
        "days": read.read("days"),
        "comparison": {
            "forecast": read.read(
                "performance",
                start_date=local_day(-10).isoformat(),
                end_date=local_day(-1).isoformat(),
            ),
        },
    }
