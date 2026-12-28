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
from pyracast.metering.code_state import FoundProposal, plant_code_state, workspace_code_state
from pyracast.metering.market_admission import reserve
from pyracast.metering.market_priority import METER, due_directory_refreshes
from pyracast.metering.models import (
    EpiasConnection,
    LookupOutcome,
    MarketAccount,
    MeterRequirement,
    OfficialScheduleMapping,
    PlantCodeProposal,
)
from pyracast.metering.official_schedules import confirm_official_schedule_basis
from pyracast.metering.operations import connect_epias, disconnect_epias, reconnect_epias
from pyracast.metering.plant_codes import connect_proposal, propose_code, remove_code
from pyracast.orchestration.dispatcher import phases
from pyracast.orchestration.kinds import register_actors
from pyracast.orchestration.onboarding import reconcile_production
from pyracast.plants.capacity import Values
from pyracast.plants.models import MeasurementBasis, Plant
from pyracast.plants.operations import create_plant
from pyracast.plants.parameters import PlantParameters
from tests.support.domain import NOW, System
from tests.support.epias import PASSWORD, TICKET, USERNAME
from tests.support.market_prices import leave_out_prices
from tests.support.method_issues import enroll, neutral_plant
from tests.support.notification_groups import second_workspace
from tests.support.prepared_rows import prepared
from tests.support.series_reads import ROWS
from tests.support.settlement_snapshots import settlement

MARKET_ZONE = ZoneInfo("Europe/Istanbul")
PLANT_CODE = "40W000000000788C"
OTHER_CODE = "40W0000000007997"
MISTYPED_CODE = "40W000000000777H"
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
LOOKUP = "refresh_market_directory"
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
            directory = (
                self.realtime if endpoint == "powerplant-list" else {90567: "40W000000000788C"}
            )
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
    noon: tuple[float | None, float | None] | None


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
            if (
                work[0] == METER
                and MeterRequirement.objects.filter(pk=work[1], background=True).exists()
            ):
                return delivered
        raise AssertionError(f"Market work kept arriving: {delivered}")

    def verify_directory(self) -> None:
        from pyracast.metering.directory_reconcile import reconcile_market_directory

        for _ in range(3):
            reconcile_market_directory(self.clock.now)
            work = reserve(self.clock.now, LOOKUP)
            if work is None:
                if not due_directory_refreshes(self.clock.now).exists():
                    return
                self.run(LOOKUP)
            else:
                self.actors[LOOKUP](work[1])
        pytest.fail("Directory work did not drain.")

    def look_up(self) -> None:
        self.verify_directory()
        reconcile_production()
        self.plant.refresh_from_db()
        state = workspace_code_state(self.plant)
        if isinstance(state.proposal, FoundProposal):
            connect_proposal(
                Member(self.system.member),
                self.system.tenant.pk,
                self.system.region.pk,
                self.plant.pk,
                proposal_id=state.proposal.id,
                expected_version=state.version,
            )
            reconcile_production()
            self.plant.refresh_from_db()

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
            expected_version=plant_code_state(target).version,
        )

    def remove_code(self, plant: Plant | None = None) -> None:
        target = Plant.objects.select_related("region").get(pk=(plant or self.plant).pk)
        owner = (
            self.system.member
            if target.region.tenant_id == self.system.tenant.pk
            else Membership.objects.get(
                tenant_id=target.region.tenant_id, role=WorkspaceRole.ADMIN
            ).user
        )
        remove_code(
            Member(owner),
            target.region.tenant_id,
            target.region_id,
            target.pk,
            code=self.connection(target).eic,
            expected_version=workspace_code_state(target).version,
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
            expected_version=plant_code_state(self.plant).version,
        )
        self.verify_directory()
        proposal = PlantCodeProposal.objects.open().filter(plant=self.plant).first()
        if (
            proposal is not None
            and proposal.manual_error == ""
            and proposal.outcome == LookupOutcome.MATCHED
        ):
            connect_proposal(
                Platform(self.operator),
                self.system.tenant.pk,
                self.system.region.pk,
                self.plant.pk,
                proposal_id=proposal.pk,
                expected_version=plant_code_state(self.plant).version,
            )

    def connect_verified(self, plant: Plant, realtime_id: int, code: str) -> None:
        plant = Plant.objects.select_related("region").get(pk=plant.pk)
        open_proposal = PlantCodeProposal.objects.open().filter(plant=plant).first()
        if (
            open_proposal is not None
            and open_proposal.outcome == LookupOutcome.PENDING
            and not open_proposal.manual_only
        ):
            open_proposal.outcome = LookupOutcome.NOT_FOUND
            open_proposal.looked_up_at = timezone.now()
            open_proposal.save(update_fields=("outcome", "looked_up_at"))
        assert connect_epias(
            plant.pk,
            access=Platform(self.operator),
            provider_plant_id=realtime_id,
            proposal_id=open_proposal.pk if open_proposal is not None else None,
            expected_version=plant_code_state(plant).version,
        )
        self.verify_directory()
        proposal = PlantCodeProposal.objects.open().filter(plant=plant).first()
        assert proposal is not None
        assert proposal.eic == code
        connect_proposal(
            Platform(self.operator),
            plant.region.tenant_id,
            plant.region_id,
            plant.pk,
            proposal_id=proposal.pk,
            expected_version=plant_code_state(plant).version,
        )

    def save_code(self, code: str) -> None:
        self.plant.refresh_from_db()
        client = Client()
        client.force_login(self.system.member)
        url = (
            f"/api/tenants/{self.system.tenant.pk}/regions/{self.system.region.pk}"
            f"/plants/{self.plant.pk}/code/"
        )
        version = client.get(url).json()["version"]
        response = client.post(
            url,
            {"operation": "propose", "code": code, "expected_version": version},
            content_type="application/json",
        )
        assert response.status_code == 200, response.content
        self.plant.refresh_from_db()

    def confirm_basis(self, mapping: OfficialScheduleMapping) -> None:
        confirm_official_schedule_basis(
            mapping.pk,
            actor=self.operator,
            starts_on=None,
            measurement_basis=MeasurementBasis.NET_EXPORT,
        )

    def add_unit(self) -> None:
        self.server.plant_units(PLANT_CODE, (ORGANIZATION, *UNIT), (ORGANIZATION, *SECOND_UNIT))

    def only_link(self) -> OfficialScheduleMapping:
        return OfficialScheduleMapping.objects.get(plant=self.plant)

    def confirmed_link(self) -> OfficialScheduleMapping:
        self.connect()
        self.discover()
        mapping = self.only_link()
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
                "start_date": first.isoformat(),
                "end_date": last.isoformat(),
            },
            headers=headers or {},
        )
        self.clock.at(moment)
        assert response.status_code == 200, response.content
        result: dict[date, dict[str, Any] | None] = {}
        for day in response.json()["days"]:
            day_date = date.fromisoformat(day["date"])
            noon = next(
                (
                    row
                    for row in day["hours"]
                    if datetime.fromisoformat(row["start"]).astimezone(MARKET_ZONE).hour == 12
                ),
                None,
            )
            if noon is None or noon["planned_energy_mwh"] is None:
                result[day_date] = None
            else:
                planned = noon["planned_energy_mwh"]
                actual = noon["actual_energy_mwh"]
                result[day_date] = {
                    "planned_energy_mwh": planned,
                    "actual_energy_mwh": actual,
                    "plan_error_mwh": (planned - actual) if actual is not None else None,
                    "measurement_basis_matches": True,
                }
        return result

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
                "start_date": FIRST_DAY.isoformat(),
                "end_date": LAST_DAY.isoformat(),
            },
            headers={"Accept-Language": "en"},
        )
        self.clock.at(moment)
        assert response.status_code == 200, response.content
        workbook = load_workbook(BytesIO(response.content))
        try:
            hours_rows = _sheet_rows(workbook["Hours"])
            noon: dict[date, tuple[float | None, float | None]] = {}
            for row in hours_rows:
                start = row.get("Start")
                if isinstance(start, datetime) and start.time() == time(12):
                    planned = row.get("KGÜP (MWh)")
                    actual = row.get("Actual (MWh)")
                    if planned is not None:
                        diff = (float(planned) - float(actual)) if actual is not None else None
                        noon[start.date()] = (float(planned), diff)
            days_sheet = workbook["Days"]
            all_rows = list(days_sheet.iter_rows(values_only=True))
            header_idx = next(idx for idx, row in enumerate(all_rows) if row and row[0] == "Date")
            day_dates = [
                _day_of(row[0]) for row in all_rows[header_idx + 1 :] if row and row[0] is not None
            ]
            return {
                day: (
                    WorkbookPlanDay(noon[day][0], noon[day][1], noon[day])
                    if day in noon
                    else WorkbookPlanDay(None, None, None)
                )
                for day in day_dates
            }
        finally:
            workbook.close()

    def other_workspace_plant(self, code: str) -> Plant:
        other = second_workspace(self.system)
        plant = create_plant(
            Member(other.member),
            other.tenant.pk,
            other.region.pk,
            PlantParameters(
                production_start=date(2025, 10, 23),
                name="Other plant",
            ),
            Values(100, 130, date(2025, 10, 23), mounting_type="fixed"),
        )
        propose_code(
            Member(other.member),
            other.tenant.pk,
            other.region.pk,
            plant.pk,
            code=code,
            from_creation=True,
        )
        return plant


def _signed_in(member: User) -> Client:
    client = Client()
    client.force_login(member)
    return client


class FrozenMarketDateTime(datetime):
    clock: MarketClock

    @classmethod
    def now(cls, tz: Any = None) -> FrozenMarketDateTime:
        return cls.fromtimestamp(cls.clock.now.timestamp(), tz)


type Parties = tuple[System, Plant, User]


def _new_plant(monkeypatch: pytest.MonkeyPatch) -> Parties:
    system, plant = neutral_plant(monkeypatch, eic=PLANT_CODE)
    enroll(system, plant, monkeypatch, at=NOW - timedelta(days=10), rows=ROWS)
    viewer = User.objects.create(username="viewer")
    Membership.objects.create(user=viewer, tenant=system.tenant, role=WorkspaceRole.VIEWER)
    plant.refresh_from_db()
    return system, plant, viewer


def _world(
    monkeypatch: pytest.MonkeyPatch,
    parties: Parties,
    now: datetime,
    server: MarketServer,
) -> PlanLinkWorld:
    leave_out_prices(monkeypatch)
    clock = MarketClock(now)
    monkeypatch.setattr(timezone, "now", lambda: clock.now)
    FrozenMarketDateTime.clock = clock
    monkeypatch.setattr(epias, "datetime", FrozenMarketDateTime)
    provider = EpiasClient(
        httpx.Client(transport=httpx.MockTransport(server.respond)),
        username=USERNAME,
        password=PASSWORD,
    )
    monkeypatch.setattr(market_client, "_cached_client", lambda: provider)
    return PlanLinkWorld(*parties, server, clock, register_actors(StubBroker()))


@pytest.fixture
def plan_link_world(monkeypatch: pytest.MonkeyPatch) -> PlanLinkWorld:
    return _world(monkeypatch, _new_plant(monkeypatch), market_time(FIRST_DAY, 8), MarketServer())


def _reached(
    monkeypatch: pytest.MonkeyPatch, *steps: Callable[[PlanLinkWorld], object]
) -> PlanLinkWorld:
    def build() -> tuple[Parties, datetime, list[str], dict[str, CataloguePlant]]:
        parties = _new_plant(monkeypatch)
        world = _world(monkeypatch, parties, market_time(FIRST_DAY, 8), MarketServer())
        for step in steps:
            step(world)
        return parties, world.clock.now, world.server.calls, world.server.catalogue

    name = " ".join(step.__name__ for step in steps)
    parties, now, calls, catalogue = prepared(name, build)
    return _world(monkeypatch, parties, now, MarketServer(calls=calls, catalogue=catalogue))


@pytest.fixture
def connected_world(monkeypatch: pytest.MonkeyPatch) -> PlanLinkWorld:
    return _reached(monkeypatch, PlanLinkWorld.connect)


@pytest.fixture
def discovered_world(monkeypatch: pytest.MonkeyPatch) -> PlanLinkWorld:
    return _reached(monkeypatch, PlanLinkWorld.connect, PlanLinkWorld.discover)


@pytest.fixture
def confirmed_world(monkeypatch: pytest.MonkeyPatch) -> PlanLinkWorld:
    return _reached(monkeypatch, PlanLinkWorld.confirmed_link)


@pytest.fixture
def two_unit_world(monkeypatch: pytest.MonkeyPatch) -> PlanLinkWorld:
    return _reached(
        monkeypatch, PlanLinkWorld.add_unit, PlanLinkWorld.connect, PlanLinkWorld.discover
    )
