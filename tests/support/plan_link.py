import json
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from io import BytesIO
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.utils import timezone
from dramatiq import Actor
from dramatiq.brokers.stub import StubBroker
from openpyxl import load_workbook

from pyracast import epias
from pyracast.accounts.authorization import Member, Platform
from pyracast.accounts.models import Membership, WorkspaceRole
from pyracast.epias import AUTH_URL, EpiasClient
from pyracast.metering import client as market_client
from pyracast.metering.lookup import current_eic_lookup
from pyracast.metering.models import (
    EpiasConnection,
    MarketAccount,
    OfficialScheduleMapping,
)
from pyracast.metering.official_schedules import confirm_official_schedule_basis
from pyracast.metering.operations import connect_epias, disconnect_epias, reconnect_epias
from pyracast.orchestration.dispatcher import phases
from pyracast.orchestration.kinds import register_actors
from pyracast.orchestration.onboarding import reconcile_production
from pyracast.plants.capacity import Values
from pyracast.plants.models import MeasurementBasis, Plant
from pyracast.plants.operations import create_plant
from pyracast.plants.parameters import PlantParameters, declaration
from tests.support.domain import NOW, System
from tests.support.epias import PASSWORD, TICKET, USERNAME
from tests.support.method_issues import enroll, neutral_plant
from tests.support.notification_groups import second_workspace
from tests.support.series_reads import ROWS
from tests.support.settlement_calibration import settlement

MARKET_ZONE = ZoneInfo("Europe/Istanbul")
PLANT_CODE = "40W000000000788Y"
OTHER_CODE = "40W000000000799K"
MISTYPED_CODE = "40W000000000777Q"
REALTIME_ID = 788
OTHER_REALTIME_ID = 799
ORGANIZATION = 502
UNIT = (841, "40W000000000841Z")
SECOND_UNIT = (842, "40W000000000842Z")
OTHER_UNIT = (851, "40W000000000851Z")
CATALOGUE_CALLS = frozenset(
    {
        "power-plant-list-by-organization-id",
        "uevcb-list-by-power-plant-id",
        "organization-list",
        "uevcb-list-bulk",
    }
)
DISCOVERY = "discover_first_kgup"
PLAN = "collect_first_kgup"
LOOKUP = "look_up_eic"
TODAY = NOW.date()
RECONNECT_DAY = TODAY - timedelta(days=2)
FIRST_DAY = RECONNECT_DAY - timedelta(days=1)
LAST_DAY = RECONNECT_DAY + timedelta(days=1)
DAYS = (FIRST_DAY, RECONNECT_DAY, LAST_DAY)


def market_time(day: date, hour: int = 16) -> datetime:
    return datetime.combine(day, time(hour), MARKET_ZONE).astimezone(UTC)


def planned_noon(day: date, unit_id: int = UNIT[0]) -> int:
    return 10 + (day - FIRST_DAY).days + (20 if unit_id == OTHER_UNIT[0] else 0)


def measured_noon(day: date, realtime_id: int = REALTIME_ID) -> int:
    return 4 + 2 * (day - FIRST_DAY).days + (realtime_id != REALTIME_ID)


def expected_differences(
    days: tuple[date, ...] = DAYS, realtime_id: int = REALTIME_ID
) -> dict[date, float]:
    return {day: float(planned_noon(day) - measured_noon(day, realtime_id)) for day in days}


@dataclass
class CataloguePlant:
    pms_id: int
    units: list[tuple[int, int, str]]


@dataclass
class MarketServer:
    realtime: dict[int, str] = field(
        default_factory=lambda: {REALTIME_ID: PLANT_CODE, OTHER_REALTIME_ID: OTHER_CODE}
    )
    catalogue: dict[str, CataloguePlant] = field(
        default_factory=lambda: {
            PLANT_CODE: CataloguePlant(71, [(ORGANIZATION, *UNIT)]),
            OTHER_CODE: CataloguePlant(72, [(ORGANIZATION, *OTHER_UNIT)]),
        }
    )
    calls: list[str] = field(default_factory=list)
    before_plan: Callable[[], object] = lambda: None
    before_directory: Callable[[], object] = lambda: None

    def respond(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == AUTH_URL:
            return httpx.Response(201, text=TICKET)
        endpoint = url.rsplit("/", 1)[-1]
        self.calls.append(endpoint)
        body: dict[str, Any] = json.loads(request.content) if request.content else {}
        if endpoint in ("powerplant-list", "injection-quantity-powerplant-list"):
            directory = self.realtime if endpoint == "powerplant-list" else {}
            return _items(
                [
                    {"id": key, "eic": code, "name": f"Plant {key}", "shortName": str(key)}
                    for key, code in directory.items()
                ]
            )
        if endpoint in ("realtime-generation", "injection-quantity"):
            page = {"number": 1, "size": body["page"]["size"], "total": 0}
            return httpx.Response(200, json={"items": [], "page": page})
        if endpoint == "power-plant-list-by-organization-id":
            return _items(
                [
                    {"id": plant.pms_id, "eic": code, "name": "Catalogue plant"}
                    for code, plant in self.catalogue.items()
                ]
            )
        units = [unit for plant in self.catalogue.values() for unit in plant.units]
        if endpoint == "uevcb-list-by-power-plant-id":
            (plant,) = [
                row for row in self.catalogue.values() if row.pms_id == body["powerPlantId"]
            ]
            return _items([{"id": key, "eic": code} for _, key, code in plant.units])
        if endpoint == "organization-list":
            self.before_directory()
            return _items([{"organizationId": key} for key in sorted({row[0] for row in units})])
        if endpoint == "uevcb-list-bulk":
            return _items(
                [
                    {"orgId": owner, "id": key, "eic": code, "name": "Market unit"}
                    for owner, key, code in units
                    if owner in body["organizationIds"]
                ]
            )
        if endpoint == "uevcb-list":
            return _items(
                [
                    {"id": key, "eic": code, "name": "Market unit"}
                    for owner, key, code in units
                    if owner == body["organizationId"]
                ]
            )
        assert endpoint == "dpp-first-version", endpoint
        self.before_plan()
        day = date.fromisoformat(body["startDate"][:10])
        page = {"number": 1, "size": body["page"]["size"], "total": 24}
        return httpx.Response(
            200, json={"items": _plan_items(day, int(body["uevcbId"])), "page": page}
        )

    def catalogue_calls(self) -> list[str]:
        return [call for call in self.calls if call in CATALOGUE_CALLS]

    def plant_units(self, code: str, *units: tuple[int, int, str], pms_id: int = 71) -> None:
        self.catalogue[code] = CataloguePlant(pms_id, list(units))


def _plan_items(day: date, unit_id: int) -> list[dict[str, object]]:
    noon = planned_noon(day, unit_id)
    return [
        {
            "date": f"{day.isoformat()}T{hour:02d}:00:00+03:00",
            "time": f"{hour:02d}:00",
            "gunes": noon if hour == 12 else 0,
            "toplam": noon if hour == 12 else 0,
        }
        for hour in range(24)
    ]


def _items(items: list[dict[str, object]]) -> httpx.Response:
    return httpx.Response(200, json={"items": items})


class MarketClock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def at(self, moment: datetime) -> None:
        self.now = moment


@dataclass(frozen=True)
class WorkbookPlanDay:
    planned: float | None
    difference: float | None
    hourly_differences: tuple[float, ...]


def _sheet_rows(sheet: Any) -> list[dict[str, Any]]:
    header = [cell.value for cell in sheet[1]]
    return [
        dict(zip(header, row, strict=True)) for row in sheet.iter_rows(min_row=2, values_only=True)
    ]


def _day_of(value: object) -> date:
    assert isinstance(value, datetime | date), value
    return value.date() if isinstance(value, datetime) else value


@dataclass
class PlanLinkWorld:
    system: System
    plant: Plant
    viewer: User
    server: MarketServer
    clock: MarketClock
    actors: dict[str, Actor[[int], None]]

    @property
    def operator(self) -> User:
        return self.system.admin

    def connection(self, plant: Plant | None = None) -> EpiasConnection:
        return EpiasConnection.objects.get(plant=plant or self.plant)

    def step_phase(self) -> None:
        outcome = dict(phases(self.actors, self.clock.now))["metering"]()
        assert not outcome.error, outcome.error

    def step(self) -> tuple[str, int] | None:
        self.step_phase()
        account = MarketAccount.objects.filter(pk=1).first()
        if account is None or account.reserved_until is None or account.work_id is None:
            return None
        kind, work_id = account.kind, account.work_id
        self.actors[kind](work_id)
        return kind, work_id

    def run(self, kind: str, *, limit: int = 12) -> int:
        for _ in range(limit):
            delivered = self.step()
            assert delivered is not None, f"No {kind} work was reserved."
            if delivered[0] == kind:
                return delivered[1]
        raise AssertionError(f"No {kind} work within {limit} cycles.")

    def settle(self, *, limit: int = 12) -> list[str]:
        delivered: list[str] = []
        for _ in range(limit):
            work = self.step()
            if work is None:
                return delivered
            delivered.append(work[0])
        raise AssertionError(f"Market work kept arriving: {delivered}")

    def look_up(self) -> None:
        self.run(LOOKUP)
        reconcile_production()

    def connect(self) -> EpiasConnection:
        self.look_up()
        return self.connection()

    def discover(self) -> None:
        self.run(DISCOVERY)

    def collect(self, day: date) -> None:
        self.clock.at(market_time(day))
        self.run(PLAN)

    def disconnect(self, plant: Plant | None = None) -> None:
        target = Plant.objects.get(pk=(plant or self.plant).pk)
        assert disconnect_epias(
            target.pk,
            access=Platform(self.operator),
            parameters_revision=target.parameters_revision,
            connection_revision=self.connection(target).revision,
        )

    def operator_reconnect(self, hour: int = 11, day: date = RECONNECT_DAY) -> None:
        self.clock.at(market_time(day, hour))
        self.disconnect()
        self.reconnect()

    def reconnect(self) -> None:
        self.plant.refresh_from_db()
        assert reconnect_epias(
            self.plant.pk,
            access=Platform(self.operator),
            parameters_revision=self.plant.parameters_revision,
            connection_revision=self.connection().revision,
        )
        self.run(LOOKUP)

    def connect_verified(self, plant: Plant, realtime_id: int, code: str) -> None:
        plant.refresh_from_db()
        current = EpiasConnection.objects.filter(plant=plant).values_list("revision", flat=True)
        assert connect_epias(
            plant.pk,
            access=Platform(self.operator),
            provider_plant_id=realtime_id,
            expected_eic=code,
            parameters_revision=plant.parameters_revision,
            connection_revision=current.first(),
        )
        self.run(LOOKUP)

    def save_code(self, code: str) -> None:
        self.plant.refresh_from_db()
        record = declaration(self.plant)
        assert record is not None
        client = Client()
        client.force_login(self.system.member)
        response = client.put(
            f"/api/tenants/{self.system.tenant.pk}/regions/{self.system.region.pk}"
            f"/plants/{self.plant.pk}/",
            {
                "name": self.plant.name,
                "expected_revision": self.plant.parameters_revision,
                "production_start": record.production_start,
                "mounting_type": record.mounting_type,
                "eic": code,
            },
            content_type="application/json",
        )
        assert response.status_code == 200, response.content
        self.plant.refresh_from_db()
        assert current_eic_lookup(self.plant) is not None

    def confirm_basis(self, mapping: OfficialScheduleMapping) -> None:
        confirm_official_schedule_basis(
            mapping.pk,
            actor=self.operator,
            starts_on=None,
            measurement_basis=MeasurementBasis.NET_EXPORT,
        )

    def confirmed_link(self) -> OfficialScheduleMapping:
        self.connect()
        self.discover()
        mapping = OfficialScheduleMapping.objects.get(plant=self.plant)
        self.clock.at(market_time(FIRST_DAY, 10))
        self.confirm_basis(mapping)
        self.collect(FIRST_DAY)
        return mapping

    def meter_readings(self, days: tuple[date, ...] = DAYS) -> None:
        self.plant.refresh_from_db()
        connection = self.connection()
        configuration = self.plant.current_configuration
        assert configuration is not None
        for day in days:
            settlement(
                connection,
                configuration,
                day,
                source_kind="realtime_generation",
                identity={
                    "id": connection.provider_plant_id,
                    "eic": connection.eic,
                    "name": connection.name,
                },
                by_hour={12: measured_noon(day, connection.provider_plant_id)},
            )

    def performance_path(self, endpoint: str = "performance") -> str:
        return (
            f"/api/tenants/{self.system.tenant.pk}/regions/{self.system.region.pk}"
            f"/plants/{self.plant.pk}/{endpoint}/"
        )

    def comparison(
        self,
        member: User,
        *,
        headers: dict[str, str] | None = None,
        client: Client | None = None,
        first: date = FIRST_DAY,
        last: date = LAST_DAY,
    ) -> dict[date, dict[str, Any] | None]:
        reader = client or _signed_in(member)
        moment = self.clock.now
        self.clock.at(NOW)
        response = reader.get(
            self.performance_path(),
            {
                "plan_source": "first_kgup",
                "start_date": first.isoformat(),
                "end_date": last.isoformat(),
            },
            headers=headers or {},
        )
        self.clock.at(moment)
        assert response.status_code == 200, response.content
        return {
            date.fromisoformat(day["date"]): day["plan_comparison"]
            for day in response.json()["days"]
        }

    def plan_differences(
        self,
        member: User,
        *,
        headers: dict[str, str] | None = None,
        client: Client | None = None,
        first: date = FIRST_DAY,
        last: date = LAST_DAY,
    ) -> dict[date, float | None]:
        answer = self.comparison(member, headers=headers, client=client, first=first, last=last)
        return {day: plan["plan_error_mwh"] if plan else None for day, plan in answer.items()}

    def workbook_plans(self, member: User) -> dict[date, WorkbookPlanDay]:
        moment = self.clock.now
        self.clock.at(NOW)
        response = _signed_in(member).get(
            self.performance_path("performance/export"),
            {
                "plan_mode": "automatic",
                "start_date": FIRST_DAY.isoformat(),
                "end_date": LAST_DAY.isoformat(),
            },
            headers={"Accept-Language": "en"},
        )
        self.clock.at(moment)
        assert response.status_code == 200, response.content
        workbook = load_workbook(BytesIO(response.content))
        plan, difference = "Plant plan (KGÜP), MWh", "Plan \u2212 actual (MWh)"
        hourly: dict[date, list[float]] = {}
        for row in _sheet_rows(workbook["Hourly comparison"]):
            if row[difference] is not None:
                hourly.setdefault(_day_of(row["Start"]), []).append(float(row[difference]))
        return {
            _day_of(row["Date"]): WorkbookPlanDay(
                row[plan], row[difference], tuple(hourly.get(_day_of(row["Date"]), ()))
            )
            for row in _sheet_rows(workbook["Daily comparison"])
        }

    def other_workspace_plant(self, code: str) -> Plant:
        other = second_workspace(self.system)
        return create_plant(
            Member(other.member),
            other.tenant.pk,
            other.region.pk,
            PlantParameters(
                production_start=date(2025, 10, 23),
                mounting_type="fixed",
                name="Other plant",
                eic=code,
            ),
            Values(100, 130, date(2025, 10, 23)),
        )


def _signed_in(member: User) -> Client:
    client = Client()
    client.force_login(member)
    return client


class FrozenMarketDateTime(datetime):
    clock: MarketClock

    @classmethod
    def now(cls, tz: Any = None) -> FrozenMarketDateTime:
        return cls.fromtimestamp(cls.clock.now.timestamp(), tz)


@pytest.fixture
def plan_link_world(monkeypatch: pytest.MonkeyPatch) -> PlanLinkWorld:
    system, plant = neutral_plant(monkeypatch, eic=PLANT_CODE)
    enroll(system, plant, monkeypatch, at=NOW - timedelta(days=10), rows=ROWS)
    viewer = User.objects.create(username="viewer")
    Membership.objects.create(user=viewer, tenant=system.tenant, role=WorkspaceRole.VIEWER)
    clock = MarketClock(market_time(FIRST_DAY, 8))
    monkeypatch.setattr(timezone, "now", lambda: clock.now)
    FrozenMarketDateTime.clock = clock
    monkeypatch.setattr(epias, "datetime", FrozenMarketDateTime)
    server = MarketServer()
    provider = EpiasClient(
        httpx.Client(transport=httpx.MockTransport(server.respond)),
        username=USERNAME,
        password=PASSWORD,
    )
    monkeypatch.setattr(market_client, "_cached_client", lambda: provider)
    plant.refresh_from_db()
    return PlanLinkWorld(system, plant, viewer, server, clock, register_actors(StubBroker()))
