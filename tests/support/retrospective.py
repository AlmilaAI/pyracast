from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any

import pytest
from django.utils import timezone

from pyracast.forecast_method.contract import Member
from pyracast.hosted_weather.models import HostedRun
from pyracast.method_forecasts.models import RetrospectiveRequest, RetrospectiveUnit
from pyracast.plants.models import MethodIssue, MethodIssueOrigin, Plant, PlantMethodFacts
from tests.support.domain import System
from tests.support.hosted_weather import seed_hosted_run
from tests.support.method_issues import VERSION, capacity_of, enroll, neutral_plant

NOW = datetime(2026, 12, 1, 10, tzinfo=UTC)
DAY = date(2026, 11, 24)
TIMES = ("08:40",)
# Before the request moments the tests use, so the list pinned at a request is the enrolled one.
ENROLLED = NOW - timedelta(hours=1)
SLOT = datetime(2026, 11, 23, 5, 40, tzinfo=UTC)


def retrospective_plant(
    monkeypatch: pytest.MonkeyPatch, *, enrolled_at: datetime = ENROLLED
) -> tuple[System, Plant, PlantMethodFacts]:
    system, plant = neutral_plant(monkeypatch)
    facts = enroll(system, plant, monkeypatch, at=enrolled_at, with_feed=False)
    plant.refresh_from_db()
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    return system, plant, facts


def held_run(
    start: datetime,
    *,
    fetched_at: datetime,
    member: Member = Member.ICON_GLOBAL,
    fixed: bool = False,
    cell_latitude: float = 39,
    elevation_m: float = 1000,
    point: tuple[float | Decimal, float | Decimal] = (39, 35),
    version: int = 1,
) -> HostedRun:
    count = 24 if fixed else 72
    return seed_hosted_run(
        model=member,
        kind="fixed_24h" if fixed else "single_run",
        first_hour=start,
        run_time=None if fixed else start,
        hour_count=count,
        latitude=point[0],
        longitude=point[1],
        mode="paid",
        cell_latitude=cell_latitude,
        cell_longitude=35,
        elevation_m=elevation_m,
        ghi=[400.0] * count,
        dni=[500.0] * count,
        dhi=[100.0] * count,
        temperature_2m=[15.0] * count,
        wind_speed_10m=[2.0] * count,
        request={},
        fetched_at=fetched_at,
        sha256="f" * 64,
        version=version,
    )


def past_day_unit(
    plant: Plant, facts: PlantMethodFacts, *, day: date = DAY, **values: Any
) -> RetrospectiveUnit:
    """One day of an automatic calculation of its own."""
    request = RetrospectiveRequest.objects.create(
        plant=plant,
        capacity=capacity_of(plant),
        facts=facts,
        origin="automatic",
        status="finished" if "finished_at" in values else "open",
        finished_at=values.get("finished_at"),
        first_day=day,
        last_day=day,
        created_at=NOW,
        times=["08:40"],
    )
    return RetrospectiveUnit.objects.create(
        request=request,
        target_date=day,
        slot_at=datetime.combine(day - timedelta(days=1), time(5, 40), UTC),
        **{"available_at": NOW} | values,
    )


def held_inputs(issued_at: datetime = NOW) -> dict[str, object]:
    return {
        "as_of": issued_at.isoformat(),
        "meter_known_by": issued_at.isoformat(),
        "incident_revision_ids": [],
        "facts_sha256": "0" * 64,
    }


def held_issue(
    facts: PlantMethodFacts,
    *,
    day: date = DAY,
    slot: datetime = SLOT,
    origin: MethodIssueOrigin = MethodIssueOrigin.RETROSPECTIVE,
    inputs: dict[str, object] | None = None,
    issued_at: datetime = NOW,
    cutoff_at: datetime | None = None,
    reference_at: datetime | None = None,
    version: str = VERSION,
    diagnostics: dict[str, object] | None = None,
    status: str = "issued",
) -> MethodIssue:
    return MethodIssue.objects.create(
        plant=facts.plant,
        capacity=capacity_of(facts.plant),
        configuration=facts.plant.current_configuration,
        facts=facts,
        version=version,
        slot_at=slot,
        reference_at=reference_at if reference_at is not None else slot,
        target_date=day,
        cutoff_at=cutoff_at if cutoff_at is not None else slot + timedelta(days=1),
        issued_at=issued_at,
        mode="paid",
        origin=origin,
        status=status,
        inputs=held_inputs(issued_at) if inputs is None else inputs,
        diagnostics={} if diagnostics is None else diagnostics,
        payloads={"60": {}} if status == "issued" else None,
        outage_scenarios={"60": {}} if status == "issued" else None,
        steps=[{}] if status == "issued" else None,
    )
