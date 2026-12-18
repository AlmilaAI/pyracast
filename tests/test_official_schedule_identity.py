import json
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from io import BytesIO, StringIO
from typing import Any, cast
from uuid import uuid4

import httpx
import pytest
from django.contrib.auth.models import User
from django.core.management import CommandError, call_command
from django.db.models import BooleanField, Case, CharField, Value, When
from django.test import Client
from django.urls import reverse
from openpyxl import load_workbook

from pyracast.accounts.authorization import Member as WorkspaceMember
from pyracast.accounts.models import Membership, WorkspaceRole
from pyracast.background.clock import Clock
from pyracast.epias import (
    AUTH_URL,
    CREDENTIALS_REJECTED,
    SCHEDULE_ORG_BATCH,
    TIMEZONE,
    EpiasCall,
    EpiasClient,
    EpiasCredentialsError,
    EpiasError,
    EpiasPlant,
    EpiasPmsPlant,
    EpiasScheduleUnit,
    OfficialKgupDay,
    OfficialKgupHour,
    response_changed,
)
from pyracast.metering import market_checks, official_schedules
from pyracast.metering.code_state import workspace_code_state
from pyracast.metering.directory_models import DirectoryScope
from pyracast.metering.directory_reconcile import reconcile_market_directory
from pyracast.metering.models import (
    EpiasConnection,
    EpiasConnectionRevision,
    EpiasJobError,
    EpiasJobStatus,
    MarketAccount,
    OfficialScheduleDiscoveryError,
    OfficialScheduleHour,
    OfficialScheduleJob,
    OfficialScheduleMapping,
    OfficialScheduleSnapshot,
    PlantCodeProposal,
    ProposalOrigin,
    ScheduleDiscoveryJob,
)
from pyracast.metering.official_acquisition import Acquisition
from pyracast.metering.official_publications import OfficialPublications
from pyracast.metering.official_schedule_discovery import run_official_schedule_discovery
from pyracast.metering.official_schedule_runtime import run_official_schedule_job
from pyracast.metering.official_schedules import (
    OfficialScheduleUnitInput,
    SchedulePublication,
    collect_official_schedule,
    configure_official_schedule,
    discover_official_schedule_mapping,
    official_schedule_hours,
    revoke_official_schedule,
)
from pyracast.metering.plant_codes import connect_accepted_proposal, connect_proposal, remove_code
from pyracast.method_forecasts.as_issued_reads import as_issued_report
from pyracast.plants.models import MeasurementBasis, Plant, PlantConfiguration
from pyracast.plants.operations import revise_plant_outcome
from pyracast.plants.parameters import PlantParameters, declaration
from tests.support.api import verified_admin
from tests.support.domain import NOW, System
from tests.support.epias import PASSWORD, TICKET, USERNAME
from tests.support.market_directory import publish
from tests.support.meter_periods import Meter
from tests.support.metering import PROVIDER_PLANT, FixtureClient, connect, connected
from tests.support.method_issues import enroll, neutral_plant
from tests.support.official_schedule import (
    automatic_mapping,
    permit_without_job_lease,
    record_link,
    single_page_kgup_day,
    stored_snapshot,
)
from tests.support.plan_link import (
    FIRST_DAY,
    ORGANIZATION,
    RECONNECT_DAY,
    PlanLinkWorld,
    WorkbookPlanDay,
    market_time,
    planned_noon,
)
from tests.support.plan_link import (
    OTHER_CODE as LINK_OTHER_CODE,
)
from tests.support.plan_link import (
    OTHER_UNIT as LINK_OTHER_UNIT,
)
from tests.support.plan_link import (
    PLANT_CODE as LINK_PLANT_CODE,
)
from tests.support.plan_link import (
    UNIT as LINK_UNIT,
)
from tests.support.plan_link import (
    plan_link_world as plan_link_world,
)
from tests.support.plant_operations import make_plant
from tests.support.provisional_measurements import acquisition
from tests.support.series_reads import (
    HOUR,
    ROWS,
    SeriesReads,
    company_plan,
    local_day,
    plan_day_start,
    retrospective_plan_issue,
)

pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])

TODAY = NOW.astimezone(TIMEZONE).date()
PAST = TODAY - timedelta(days=7)
UNIT = EpiasScheduleUnit(841, "40W000000000841Z", "Verified solar unit")
OTHER_EIC = "40W000000000999Z"
OWNER = 30
PAST_OWNER = 10
PLANT_CODE = "40W000000000788C"
OTHER_PLANT_CODE = "40W0000000007997"
UNIT_INPUT = OfficialScheduleUnitInput(OWNER, UNIT.id, "40W000000000841Z")
SECOND_UNIT = EpiasScheduleUnit(842, "40W000000000842Z", "Second solar unit")
SECOND_UNIT_INPUT = OfficialScheduleUnitInput(OWNER, SECOND_UNIT.id, "40W000000000842Z")
OTHER_UNIT = EpiasScheduleUnit(851, "40W000000000851Z", "Other plant solar unit")
IDENTITY_MISMATCH_TEXT = {
    "en": "The organization, UEVÇB ID and EIC do not match the catalog on the effective date.",
    "tr": "Kuruluş, UEVÇB kimliği ve EIC kodu geçerlilik tarihindeki katalogla eşleşmiyor.",
}
OVERLAP_TEXT = {
    "en": (
        "The dates overlap another verified mapping. Choose a new effective date "
        "or revoke the incorrect mapping."
    ),
    "tr": (
        "Tarihler doğrulanm\u0131ş başka bir eşlemeyle çak\u0131ş\u0131yor. Yeni bir geçerlilik "
        "tarihi seçin veya hatal\u0131 eşlemeyi iptal edin."
    ),
}
AS_ISSUED_VARIANTS = (
    "settlement_all_hours",
    "settlement_without_outages",
    "provisional_all_hours",
    "provisional_without_outages",
)


class DatedCatalog(EpiasClient):
    def __init__(self) -> None:
        self.physical: dict[date, tuple[EpiasScheduleUnit, ...]] = {TODAY: (UNIT,), PAST: (UNIT,)}
        self.units: dict[date, dict[int, tuple[EpiasScheduleUnit, ...]]] = {
            TODAY: {OWNER: (UNIT,)},
            PAST: {OWNER: (UNIT,)},
        }
        self.one_org: list[tuple[date, int]] = []
        self.batch_reads: list[tuple[date, tuple[int, ...]]] = []
        self.roster_reads: list[date] = []
        self.plan_reads: list[tuple[date, int, int]] = []
        self.deadlines: list[float | None] = []

    def pms_plants(
        self, target_date: date, *, deadline: float | None = None
    ) -> tuple[EpiasPmsPlant, ...]:
        self.deadlines.append(deadline)
        return tuple(
            EpiasPmsPlant(22 if target_date == TODAY else 17, code)
            for code in (PLANT_CODE, "40X000000000001R")
        )

    def pms_schedule_units(
        self, pms_plant_id: int, target_date: date, *, deadline: float | None = None
    ) -> tuple[EpiasScheduleUnit, ...]:
        self.deadlines.append(deadline)
        return self.physical[target_date]

    def schedule_units(
        self, organization_id: int, target_date: date, *, deadline: float | None = None
    ) -> tuple[EpiasScheduleUnit, ...]:
        self.one_org.append((target_date, organization_id))
        return self.units[target_date].get(organization_id, ())

    def schedule_organizations(
        self, target_date: date, *, deadline: float | None = None
    ) -> tuple[int, ...]:
        self.roster_reads.append(target_date)
        self.deadlines.append(deadline)
        return tuple(self.units[target_date])

    def bulk_schedule_units(
        self, organization_ids: tuple[int, ...], target_date: date, *, deadline: float | None = None
    ) -> tuple[tuple[int, EpiasScheduleUnit], ...]:
        self.batch_reads.append((target_date, organization_ids))
        self.deadlines.append(deadline)
        return tuple(
            (organization_id, unit)
            for organization_id in organization_ids
            for unit in self.units[target_date][organization_id]
        )

    def first_kgup(
        self,
        organization_id: int,
        uevcb_id: int,
        target_date: date,
        *,
        deadline: float | None = None,
    ) -> OfficialKgupDay:
        self.deadlines.append(deadline)
        self.plan_reads.append((target_date, organization_id, uevcb_id))
        start = datetime.combine(target_date, datetime.min.time(), TIMEZONE).astimezone(UTC)
        return single_page_kgup_day(
            organization_id,
            uevcb_id,
            target_date,
            NOW,
            tuple(
                OfficialKgupHour(start + timedelta(hours=hour), Decimal("2.5"))
                for hour in range(24)
            ),
        )


def _bootstrap(monkeypatch: pytest.MonkeyPatch, provider: DatedCatalog) -> OfficialScheduleMapping:
    _, _, meter = connected(monkeypatch)
    mapping = discover_official_schedule_mapping(meter.pk, meter.revision, now=NOW, client=provider)
    assert mapping is not None
    return mapping


def test_automatic_history_uses_the_verified_owner_and_unit_id_for_the_delivery_date(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = DatedCatalog()
    mapping = _bootstrap(monkeypatch, provider)
    transferred = EpiasScheduleUnit(191, UNIT.eic, "Historical solar unit")
    provider.physical[PAST] = (transferred,)
    provider.units[PAST] = {
        PAST_OWNER: (transferred,),
        OWNER: (EpiasScheduleUnit(999, OTHER_EIC, "Separate solar unit"),),
    }
    provider.deadlines.clear()

    receipt = collect_official_schedule(mapping.pk, PAST, client=provider)
    assert receipt is not None
    snapshot = receipt.snapshot
    assert snapshot is not None
    assert provider.plan_reads == [(PAST, PAST_OWNER, transferred.id)]
    assert provider.roster_reads == [TODAY, PAST]
    assert provider.one_org == []
    assert len(set(provider.deadlines)) == 1
    assert provider.deadlines[0] is not None
    assert (snapshot.unit_series[0]["organization_id"], snapshot.unit_series[0]["uevcb_id"]) == (
        PAST_OWNER,
        transferred.id,
    )
    assert snapshot.unit_series[0]["uevcb_eic"] == UNIT.eic
    assert snapshot.unit_series[0]["pms_plant_id"] == 17
    assert snapshot.officialschedulehour_set.filter(planned_mwh=Decimal("2.5")).count() == 24
    assert mapping.units.get().organization_id == OWNER


@pytest.mark.parametrize(
    "conflict",
    [
        EpiasScheduleUnit(442, UNIT.eic, "Conflicting numeric id"),
        EpiasScheduleUnit(UNIT.id, OTHER_EIC, "Conflicting EIC"),
        EpiasScheduleUnit(UNIT.id, None, "Missing competing EIC"),
        UNIT,
    ],
)
def test_automatic_delivery_rejects_a_competing_catalog_identity_in_another_batch(
    monkeypatch: pytest.MonkeyPatch, conflict: EpiasScheduleUnit
) -> None:
    provider = DatedCatalog()
    mapping = _bootstrap(monkeypatch, provider)
    unrelated: dict[int, tuple[EpiasScheduleUnit, ...]] = dict.fromkeys(
        range(1_000, 1_000 + SCHEDULE_ORG_BATCH - 1), ()
    )
    provider.units[PAST] = {OWNER: (UNIT,), **unrelated, 2000: (conflict,)}

    with pytest.raises(EpiasError, match="epias_schedule_discovery_ambiguous") as rejected:
        collect_official_schedule(mapping.pk, PAST, client=provider)

    assert rejected.value.retryable is False
    assert [(day, len(ids)) for day, ids in provider.batch_reads] == [
        (TODAY, 1),
        (PAST, SCHEDULE_ORG_BATCH),
        (PAST, 1),
    ]
    assert provider.plan_reads == []
    assert not OfficialScheduleSnapshot.objects.exists()


def test_automatic_bootstrap_rejects_aliases_even_when_the_exact_pair_exists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = DatedCatalog()
    provider.units[TODAY] = {
        OWNER: (UNIT, EpiasScheduleUnit(UNIT.id, OTHER_EIC, "Conflicting EIC"))
    }
    _, _, meter = connected(monkeypatch)

    with pytest.raises(EpiasError, match="epias_schedule_discovery_ambiguous"):
        discover_official_schedule_mapping(meter.pk, meter.revision, now=NOW, client=provider)

    assert not OfficialScheduleMapping.objects.exists()
    assert provider.plan_reads == []


def test_manual_collection_keeps_its_explicit_organization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = DatedCatalog()
    system, plant, _ = connected(monkeypatch)
    assert UNIT.eic is not None
    mapping = configure_official_schedule(
        plant.pk,
        actor=system.admin,
        starts_on=PAST,
        ends_before=None,
        units=(OfficialScheduleUnitInput(OWNER, UNIT.id, UNIT.eic),),
        client=provider,
    )
    provider.units[TODAY] = {OWNER: (UNIT,), PAST_OWNER: (UNIT,)}

    snapshot = collect_official_schedule(mapping.pk, TODAY, client=provider)

    assert snapshot is not None
    assert provider.plan_reads == [(TODAY, OWNER, UNIT.id)]
    assert provider.one_org == [(PAST, OWNER), (TODAY, OWNER)]
    assert provider.roster_reads == []


def test_manual_collection_rejects_a_conflicting_row_in_its_selected_organization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = DatedCatalog()
    system, plant, _ = connected(monkeypatch)
    assert UNIT.eic is not None
    mapping = configure_official_schedule(
        plant.pk,
        actor=system.admin,
        starts_on=PAST,
        ends_before=None,
        units=(OfficialScheduleUnitInput(OWNER, UNIT.id, UNIT.eic),),
        client=provider,
    )
    provider.units[TODAY][OWNER] = (UNIT, EpiasScheduleUnit(UNIT.id, OTHER_EIC, "Conflicting EIC"))

    with pytest.raises(EpiasError, match="epias_schedule_identity_mismatch") as rejected:
        collect_official_schedule(mapping.pk, TODAY, client=provider)

    assert rejected.value.retryable is False
    assert provider.plan_reads == []
    assert not OfficialScheduleSnapshot.objects.exists()


def test_automatic_collection_requires_the_complete_physical_unit_set_before_owner_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = DatedCatalog()
    mapping = _bootstrap(monkeypatch, provider)
    extra = EpiasScheduleUnit(999, OTHER_EIC, "New physical unit")
    provider.physical[PAST] = (UNIT, extra)

    with pytest.raises(EpiasError, match="epias_schedule_identity_mismatch") as rejected:
        collect_official_schedule(mapping.pk, PAST, client=provider)

    assert rejected.value.retryable is False
    assert provider.roster_reads == [TODAY]
    assert provider.plan_reads == []
    assert not OfficialScheduleSnapshot.objects.exists()


def test_automatic_collection_wont_use_a_saved_owner_absent_from_the_dated_roster(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = DatedCatalog()
    mapping = _bootstrap(monkeypatch, provider)
    provider.units[PAST] = {PAST_OWNER: (EpiasScheduleUnit(999, OTHER_EIC, "Other unit"),)}

    with pytest.raises(EpiasError, match="epias_schedule_discovery_unmatched") as rejected:
        collect_official_schedule(mapping.pk, PAST, client=provider)

    assert rejected.value.retryable is False
    assert provider.roster_reads == [TODAY, PAST]
    assert provider.one_org == []
    assert provider.plan_reads == []
    assert not OfficialScheduleSnapshot.objects.exists()


class PlantCatalogueStub(DatedCatalog):
    def __init__(self) -> None:
        super().__init__()
        self.plant_ids: dict[tuple[str, date], int | Exception] = {}
        self.by_plant: dict[tuple[int, date], tuple[EpiasScheduleUnit, ...]] = {}
        self.plant_list_calls: list[date] = []
        self.before_org: Callable[[], object] = lambda: None
        self.before_units_by_plant: Callable[[], object] = lambda: None
        self.before_plan: Callable[[], object] = lambda: None
        self.noon_mwh_by_day: dict[date, Decimal] = {}

    def pms_plants(
        self, target_date: date, *, deadline: float | None = None
    ) -> tuple[EpiasPmsPlant, ...]:
        self.plant_list_calls.append(target_date)
        self.deadlines.append(deadline)
        rows = []
        for code in (PLANT_CODE, OTHER_PLANT_CODE, "40X000000000001R"):
            entry = self.plant_ids.get((code, target_date))
            if isinstance(entry, Exception):
                raise entry
            rows.append(EpiasPmsPlant(entry or (22 if target_date == TODAY else 17), code))
        return tuple(rows)

    def pms_schedule_units(
        self, pms_plant_id: int, target_date: date, *, deadline: float | None = None
    ) -> tuple[EpiasScheduleUnit, ...]:
        self.deadlines.append(deadline)
        self.before_units_by_plant()
        if (pms_plant_id, target_date) in self.by_plant:
            return self.by_plant[(pms_plant_id, target_date)]
        return self.physical.get(target_date, (UNIT,))

    def schedule_units(
        self, organization_id: int, target_date: date, *, deadline: float | None = None
    ) -> tuple[EpiasScheduleUnit, ...]:
        self.one_org.append((target_date, organization_id))
        self.before_org()
        return self.units.get(target_date, {OWNER: (UNIT,)}).get(organization_id, ())

    def first_kgup(
        self,
        organization_id: int,
        uevcb_id: int,
        target_date: date,
        *,
        deadline: float | None = None,
    ) -> OfficialKgupDay:
        self.deadlines.append(deadline)
        self.plan_reads.append((target_date, organization_id, uevcb_id))
        self.before_plan()
        start = datetime.combine(target_date, datetime.min.time(), TIMEZONE).astimezone(UTC)
        noon = self.noon_mwh_by_day.get(target_date)
        return single_page_kgup_day(
            organization_id,
            uevcb_id,
            target_date,
            NOW,
            tuple(
                OfficialKgupHour(
                    start + timedelta(hours=hour),
                    (noon if hour == 12 else Decimal("0")) if noon is not None else Decimal("2.5"),
                )
                for hour in range(24)
            ),
        )


@dataclass
class ManualCatalogueServer:
    plant_list_by_day: dict[date, list[dict[str, object]]] = field(default_factory=dict)
    plant_units_by_day: dict[date, list[dict[str, object]]] = field(default_factory=dict)
    org_units_by_day: dict[date, list[dict[str, object]]] = field(default_factory=dict)
    default_plant_list: list[dict[str, object]] = field(
        default_factory=lambda: [{"id": 71, "eic": PLANT_CODE}]
    )
    default_plant_units: list[dict[str, object]] = field(
        default_factory=lambda: [{"id": UNIT.id, "eic": UNIT.eic, "name": UNIT.name}]
    )
    default_org_units: list[dict[str, object]] = field(
        default_factory=lambda: [{"id": UNIT.id, "eic": UNIT.eic, "name": UNIT.name}]
    )
    paths: list[str] = field(default_factory=list)
    plan_mwh: float = 2.5

    def handle(self, request: httpx.Request) -> httpx.Response:
        if str(request.url) == AUTH_URL:
            return httpx.Response(201, text=TICKET)
        path = request.url.path.rsplit("/", 1)[-1]
        self.paths.append(path)
        body: dict[str, Any] = json.loads(request.content) if request.content else {}
        if path in ("powerplant-list", "injection-quantity-powerplant-list"):
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": 788 if path == "powerplant-list" else 789,
                            "eic": PLANT_CODE,
                            "name": "Solar station",
                            "shortName": "SS",
                        }
                    ]
                },
            )
        day = date.fromisoformat(str(body["startDate"])[:10])
        if path == "power-plant-list-by-organization-id":
            return httpx.Response(
                200, json={"items": self.plant_list_by_day.get(day, self.default_plant_list)}
            )
        if path == "uevcb-list-by-power-plant-id":
            return httpx.Response(
                200, json={"items": self.plant_units_by_day.get(day, self.default_plant_units)}
            )
        if path == "uevcb-list":
            return httpx.Response(
                200, json={"items": self.org_units_by_day.get(day, self.default_org_units)}
            )
        if path == "organization-list":
            return httpx.Response(200, json={"items": [{"organizationId": OWNER}]})
        if path == "uevcb-list-bulk":
            items = [
                {**row, "orgId": OWNER}
                for row in self.org_units_by_day.get(day, self.default_org_units)
            ]
            return httpx.Response(200, json={"items": items})
        assert path == "dpp-first-version", path
        start = datetime.combine(day, time.min, TIMEZONE)
        rows = [
            {
                "date": (start + timedelta(hours=hour)).isoformat(),
                "time": f"{hour:02}:00",
                "gunes": self.plan_mwh,
                "toplam": self.plan_mwh,
                "organizationId": OWNER,
                "uevcbId": UNIT.id,
            }
            for hour in range(24)
        ]
        return httpx.Response(
            200,
            json={"items": rows, "page": {"number": 1, "size": body["page"]["size"], "total": 24}},
        )

    def client(self, observer: market_checks.AnswerRecorder | None = None) -> EpiasClient:
        return EpiasClient(
            httpx.Client(transport=httpx.MockTransport(self.handle)),
            username=USERNAME,
            password=PASSWORD,
            observer=observer,
        )


def _check_market_responses(plant: Plant, actor: User, day: date) -> tuple[int, dict[str, str]]:
    output, errors = StringIO(), StringIO()
    returncode = 0
    try:
        call_command(
            "check_market_responses",
            "--username",
            actor.username,
            "--plant-id",
            str(plant.pk),
            "--plan-day",
            day.isoformat(),
            stdout=output,
            stderr=errors,
        )
    except CommandError as error:
        returncode = error.returncode
    lines = dict(line.split(": ", 1) for line in output.getvalue().splitlines())
    outcomes = {label: detail.split(" | ")[0] for label, detail in lines.items()}
    return returncode, outcomes


def _connect_code(
    plant: Plant,
    actor: User,
    plant_eic: str,
    *,
    provider_plant_id: int = 788,
    settlement_plant_id: int | None = None,
) -> EpiasConnection:
    identity = EpiasPlant(provider_plant_id, plant_eic, "Solar station", "Solar")
    settlement = (
        EpiasPlant(settlement_plant_id, plant_eic, "Solar station", "Solar")
        if settlement_plant_id is not None
        else None
    )

    class SinglePlantDirectory(FixtureClient):
        def list_plants(self, *, deadline: float | None = None) -> tuple[EpiasPlant, ...]:
            return (identity,)

        def resolve_settlement_plant(self, eic: str) -> EpiasPlant | None:
            return settlement

    connection = connect(plant, actor, SinglePlantDirectory(), identity=identity)
    plant.refresh_from_db()
    return connection


def _plant_with_code(
    monkeypatch: pytest.MonkeyPatch, plant_eic: str = PLANT_CODE, *, label: str = ""
) -> tuple[System, Plant]:
    system, plant = make_plant(monkeypatch, label=label)
    if plant_eic:
        _connect_code(plant, system.admin, plant_eic)
    return system, plant


def _disconnected_with_code(
    monkeypatch: pytest.MonkeyPatch, plant_eic: str = PLANT_CODE
) -> tuple[System, Plant]:
    system, plant = _plant_with_code(monkeypatch, plant_eic)
    if plant_eic:
        remove_code(
            WorkspaceMember(system.member),
            system.tenant.pk,
            system.region.pk,
            plant.pk,
            code=plant_eic,
            expected_version=workspace_code_state(plant).version,
        )
        plant.refresh_from_db()
    return system, plant


def _switch_code_via_proposal(system: System, plant: Plant, new_eic: str) -> None:
    proposal = PlantCodeProposal.objects.create(
        plant=plant,
        eic=new_eic,
        origin=ProposalOrigin.WORKSPACE,
        proposed_by=system.member,
        proposed_at=NOW,
        requested_at=NOW,
        available_at=NOW,
    )
    reconcile_market_directory(NOW)
    connect_proposal(
        WorkspaceMember(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        proposal_id=proposal.pk,
        expected_version=workspace_code_state(plant).version,
    )
    assert connect_accepted_proposal(proposal.pk)
    remove_code(
        WorkspaceMember(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        code=new_eic,
        expected_version=workspace_code_state(plant).version,
    )
    plant.refresh_from_db()


def _connected_with_code(
    monkeypatch: pytest.MonkeyPatch, plant_eic: str = PLANT_CODE
) -> tuple[System, Plant, EpiasConnection]:
    system, plant = make_plant(monkeypatch)
    connection = EpiasConnection.objects.create(
        plant=plant,
        provider_plant_id=788,
        settlement_plant_id=789,
        eic=plant_eic,
        name="Solar station",
        connected_by=system.admin,
    )
    EpiasConnectionRevision.objects.create(
        connection=connection,
        revision=connection.revision,
        meter_period_start=connection.revision,
        code_run_start=connection.revision,
        provider_plant_id=connection.provider_plant_id,
        eic=connection.eic,
        connected_at=NOW,
    )
    return system, plant, connection


def _run_plan_job(
    mapping: OfficialScheduleMapping,
    target_date: date,
    *,
    now: datetime = NOW,
    retry_until: datetime | None = None,
) -> tuple[bool, OfficialScheduleJob]:
    job = OfficialScheduleJob.objects.create(
        mapping=mapping,
        target_date=target_date,
        available_at=now,
        retry_until=retry_until or (now + timedelta(hours=12)),
    )
    outcome = run_official_schedule_job(job.pk, now=now)
    job.refresh_from_db()
    return outcome, job


def _comparison_plant(
    monkeypatch: pytest.MonkeyPatch, *, eic: str = PLANT_CODE
) -> tuple[SeriesReads, User]:
    system, plant = neutral_plant(monkeypatch)
    if eic:
        _connect_code(plant, system.admin, eic, provider_plant_id=2, settlement_plant_id=77)
    facts = enroll(system, plant, monkeypatch, at=NOW - timedelta(days=10), rows=ROWS)
    admin_client = Client()
    admin_client.force_login(system.member)
    viewer = User.objects.create_user(username=f"viewer-{plant.pk}")
    Membership.objects.create(tenant=system.tenant, user=viewer, role=WorkspaceRole.VIEWER)
    return SeriesReads(system, plant, facts, admin_client), viewer


def _client_for(read: SeriesReads, viewer: User, role: str) -> Client:
    if role == "admin":
        return read.client
    client = Client()
    client.force_login(viewer)
    return client


def _workbook_contains_number(content: bytes, target: float) -> bool:
    workbook = load_workbook(BytesIO(content))
    try:
        for name in workbook.sheetnames:
            for row in workbook[name].iter_rows(values_only=True):
                for cell in row:
                    if (
                        isinstance(cell, int | float | Decimal)
                        and not isinstance(cell, bool)
                        and float(cell) == target
                    ):
                        return True
        return False
    finally:
        workbook.close()


def _seed_day_forecast_and_meter(read: SeriesReads, offset: int) -> None:
    read.issue(offset, issued_at=plan_day_start(read, offset) - 13 * HOUR, power_mw=9)
    retrospective_plan_issue(read, offset, time(8, 50), power_mw=9)
    read.meter(offset, 8)


def _seed_contradicted_manual_link(
    read: SeriesReads,
    monkeypatch: pytest.MonkeyPatch,
    *,
    d1_offset: int = -2,
    d2_offset: int = -1,
    d1_noon_mwh: Decimal = Decimal("29"),
    d0_offset: int | None = None,
    d0_noon_mwh: Decimal = Decimal("23"),
) -> tuple[OfficialScheduleMapping, PlantCatalogueStub]:
    d1 = local_day(d1_offset)
    d2 = local_day(d2_offset)
    provider = PlantCatalogueStub()
    provider.units = {d1: {OWNER: (UNIT,)}, d2: {OWNER: (UNIT,)}}
    provider.physical = {d1: (UNIT,), d2: (OTHER_UNIT,)}
    provider.noon_mwh_by_day = {d1: d1_noon_mwh}
    if d0_offset is not None:
        d0 = local_day(d0_offset)
        provider.units[d0] = {OWNER: (UNIT,)}
        provider.physical[d0] = (UNIT,)
        provider.noon_mwh_by_day[d0] = d0_noon_mwh
        earlier = configure_official_schedule(
            read.plant.pk,
            actor=read.system.admin,
            starts_on=d0,
            ends_before=d1,
            units=(UNIT_INPUT,),
            measurement_basis=MeasurementBasis.NET_EXPORT,
            client=provider,
        )
        assert collect_official_schedule(earlier.pk, d0, client=provider) is not None
    mapping = configure_official_schedule(
        read.plant.pk,
        actor=read.system.admin,
        starts_on=d1,
        ends_before=None,
        units=(UNIT_INPUT,),
        measurement_basis=MeasurementBasis.NET_EXPORT,
        client=provider,
    )
    assert collect_official_schedule(mapping.pk, d1, client=provider) is not None
    monkeypatch.setattr(official_schedules, "get_epias_client", lambda: provider)
    _run_plan_job(mapping, d2)
    mapping.refresh_from_db()
    return mapping, provider


@pytest.mark.parametrize(
    "listed",
    [
        pytest.param((OTHER_UNIT,), id="omitted"),
        pytest.param((EpiasScheduleUnit(UNIT.id, OTHER_EIC, "Other EIC"),), id="different_eic"),
        pytest.param((EpiasScheduleUnit(999, UNIT.eic, "Other ID"),), id="different_id"),
    ],
)
def test_manual_save_refuses_plant_catalogue_contradiction(
    monkeypatch: pytest.MonkeyPatch, listed: tuple[EpiasScheduleUnit, ...]
) -> None:
    system, plant = _plant_with_code(monkeypatch, PLANT_CODE)
    provider = PlantCatalogueStub()
    provider.physical[TODAY] = listed

    with pytest.raises(EpiasError, match="epias_schedule_identity_mismatch") as rejected:
        configure_official_schedule(
            plant.pk,
            actor=system.admin,
            starts_on=TODAY,
            ends_before=None,
            units=(UNIT_INPUT,),
            client=provider,
        )

    assert rejected.value.retryable is False
    assert not OfficialScheduleMapping.objects.exists()
    from pyracast.metering.official_schedules import CatalogueContradictionError

    assert isinstance(rejected.value, CatalogueContradictionError)


@pytest.mark.parametrize("language", ["en", "tr"])
def test_manual_save_console_shows_identity_mismatch_on_catalogue_contradiction(
    monkeypatch: pytest.MonkeyPatch, language: str
) -> None:
    system, _plant = _plant_with_code(monkeypatch, PLANT_CODE)
    provider = PlantCatalogueStub()
    provider.physical[TODAY] = (OTHER_UNIT,)
    monkeypatch.setattr(official_schedules, "get_epias_client", lambda: provider)
    client, _ = verified_admin()
    url = reverse("admin:workspace_official_schedules", args=(system.region.pk,))

    response = client.post(
        f"{url}?advanced=1",
        {
            "action": "map",
            "starts_on": TODAY.isoformat(),
            "ends_before": "",
            "organization_id": str(UNIT_INPUT.organization_id),
            "uevcb_id": str(UNIT_INPUT.uevcb_id),
            "uevcb_eic": UNIT_INPUT.uevcb_eic,
            "additional_units": "",
            "basis": "",
        },
        headers={"Accept-Language": language},
    )

    assert response.status_code == 400
    assert IDENTITY_MISMATCH_TEXT[language] in response.content.decode()
    assert not OfficialScheduleMapping.objects.exists()


@pytest.mark.parametrize(
    ("plant_eic", "plant_id_result", "listed"),
    [
        pytest.param("", 22, (OTHER_UNIT,), id="blank_plant_code"),
        pytest.param(
            PLANT_CODE,
            EpiasError("epias_schedule_discovery_unmatched", retryable=False),
            (OTHER_UNIT,),
            id="unknown_plant_code",
        ),
        pytest.param(PLANT_CODE, 22, (), id="empty_unit_list"),
        pytest.param(
            PLANT_CODE,
            22,
            (
                UNIT,
                EpiasScheduleUnit(999, None, "Unrelated without EIC"),
                EpiasScheduleUnit(998, "not-an-eic", "Unrelated invalid EIC"),
                EpiasScheduleUnit(997, OTHER_EIC, "Unrelated duplicate"),
                EpiasScheduleUnit(997, OTHER_EIC, "Unrelated duplicate"),
                *(
                    EpiasScheduleUnit(900 + index, f"40W00000000090{index}Z", f"Extra {index}")
                    for index in range(6)
                ),
            ),
            id="unrelated_malformed_duplicates_and_many_entries",
        ),
        pytest.param(PLANT_CODE, 22, (UNIT, UNIT), id="identical_manual_unit_rows"),
    ],
)
def test_manual_save_allows_missing_evidence_and_unrelated_or_identical_catalogue_rows(
    monkeypatch: pytest.MonkeyPatch,
    plant_eic: str,
    plant_id_result: int | Exception,
    listed: tuple[EpiasScheduleUnit, ...],
) -> None:
    system, plant = _plant_with_code(monkeypatch, plant_eic)
    provider = PlantCatalogueStub()
    provider.plant_ids[(plant_eic, TODAY)] = plant_id_result
    provider.physical[TODAY] = listed

    mapping = configure_official_schedule(
        plant.pk,
        actor=system.admin,
        starts_on=TODAY,
        ends_before=None,
        units=(UNIT_INPUT,),
        client=provider,
    )

    assert mapping.plant_eic == plant_eic
    if not plant_eic:
        assert provider.plant_list_calls == []


def test_manual_save_allows_blank_or_absent_plant_list_eic_via_real_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = _plant_with_code(monkeypatch, PLANT_CODE)
    server = ManualCatalogueServer(
        default_plant_list=[
            {"id": 11},
            {"id": 12, "eic": None},
            {"id": 13, "eic": ""},
            {"id": 14, "eic": "   "},
        ]
    )
    mapping = configure_official_schedule(
        plant.pk,
        actor=system.admin,
        starts_on=TODAY,
        ends_before=None,
        units=(UNIT_INPUT,),
        client=server.client(),
    )
    assert mapping.plant_eic == PLANT_CODE


@pytest.mark.parametrize("catalogue_eic", [None, "not-an-eic"], ids=["none_eic", "invalid_eic"])
def test_manual_save_recovers_after_automatic_discovery_ends_ambiguous(
    monkeypatch: pytest.MonkeyPatch, catalogue_eic: str | None
) -> None:
    system, plant, connection = _connected_with_code(monkeypatch, PLANT_CODE)
    revision = EpiasConnectionRevision.objects.get(connection=connection)
    provider = PlantCatalogueStub()
    provider.physical[TODAY] = (EpiasScheduleUnit(UNIT.id, catalogue_eic, "Uncoded plant unit"),)
    monkeypatch.setattr(official_schedules, "get_epias_client", lambda: provider)
    job = ScheduleDiscoveryJob.objects.create(connection_revision=revision, available_at=NOW)

    assert not run_official_schedule_discovery(job.pk, now=NOW)
    job.refresh_from_db()
    assert (job.status, job.last_error) == (
        EpiasJobStatus.FAILED,
        OfficialScheduleDiscoveryError.AMBIGUOUS,
    )
    assert not OfficialScheduleMapping.objects.exists()

    mapping = configure_official_schedule(
        plant.pk,
        actor=system.admin,
        starts_on=TODAY,
        ends_before=None,
        units=(UNIT_INPUT,),
        client=provider,
    )
    assert mapping.plant_eic == PLANT_CODE


def test_manual_save_refuses_null_production_code_without_spending_a_permit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    Plant.objects.filter(pk=plant.pk).update(current_configuration=None)
    provider = PlantCatalogueStub()

    with pytest.raises(EpiasError, match="epias_schedule_identity_mismatch") as rejected:
        configure_official_schedule(
            plant.pk,
            actor=system.admin,
            starts_on=TODAY,
            ends_before=None,
            units=(UNIT_INPUT,),
            client=provider,
        )

    assert rejected.value.retryable is False
    assert provider.one_org == []
    assert provider.plant_list_calls == []
    assert not OfficialScheduleMapping.objects.exists()
    assert not MarketAccount.objects.exists()


@pytest.mark.parametrize(
    ("error", "code"),
    [
        pytest.param(
            EpiasError("epias_request_failed", transport="timeout", call=EpiasCall.PLANT_LIST),
            "epias_request_failed",
            id="timeout",
        ),
        pytest.param(
            EpiasCredentialsError(CREDENTIALS_REJECTED, call=EpiasCall.PLANT_LIST, http_status=401),
            CREDENTIALS_REJECTED,
            id="credentials",
        ),
        pytest.param(
            EpiasError("invalid_epias_schema", call=EpiasCall.PLANT_LIST, received=True),
            "invalid_epias_schema",
            id="schema",
        ),
        pytest.param(
            EpiasError(
                "epias_schedule_discovery_ambiguous",
                retryable=False,
                call=EpiasCall.PLANT_LIST,
            ),
            "epias_schedule_discovery_ambiguous",
            id="ambiguous_plant_list",
        ),
    ],
)
def test_manual_save_refuses_failed_or_ambiguous_plant_catalogue_check(
    monkeypatch: pytest.MonkeyPatch, error: EpiasError, code: str
) -> None:
    system, plant = _plant_with_code(monkeypatch, PLANT_CODE)
    provider = PlantCatalogueStub()
    provider.plant_ids[(PLANT_CODE, TODAY)] = error

    with pytest.raises(EpiasError, match=code):
        configure_official_schedule(
            plant.pk,
            actor=system.admin,
            starts_on=TODAY,
            ends_before=None,
            units=(UNIT_INPUT,),
            client=provider,
        )

    assert not OfficialScheduleMapping.objects.exists()


@pytest.mark.parametrize(
    ("units", "org_units", "listed"),
    [
        pytest.param(
            (UNIT_INPUT,),
            (UNIT,),
            (UNIT, EpiasScheduleUnit(UNIT.id, OTHER_EIC, "Conflicting EIC")),
            id="conflicting_eic",
        ),
        pytest.param(
            (UNIT_INPUT,),
            (UNIT,),
            (UNIT, EpiasScheduleUnit(UNIT.id, None, "Missing competing EIC")),
            id="exact_plus_none_eic",
        ),
        pytest.param(
            (UNIT_INPUT,),
            (UNIT,),
            (UNIT, EpiasScheduleUnit(999, UNIT.eic, "Conflicting ID")),
            id="conflicting_id",
        ),
        pytest.param(
            (UNIT_INPUT, SECOND_UNIT_INPUT),
            (UNIT, SECOND_UNIT),
            (SECOND_UNIT, EpiasScheduleUnit(SECOND_UNIT.id, OTHER_EIC, "Conflicting second")),
            id="partial_ambiguity_beats_omission",
        ),
    ],
)
def test_manual_save_refuses_multiple_distinct_matches_in_plant_catalogue(
    monkeypatch: pytest.MonkeyPatch,
    units: tuple[OfficialScheduleUnitInput, ...],
    org_units: tuple[EpiasScheduleUnit, ...],
    listed: tuple[EpiasScheduleUnit, ...],
) -> None:
    system, plant = _plant_with_code(monkeypatch, PLANT_CODE)
    provider = PlantCatalogueStub()
    provider.units[TODAY] = {OWNER: org_units}
    provider.physical[TODAY] = listed

    with pytest.raises(EpiasError, match="epias_schedule_discovery_ambiguous") as rejected:
        configure_official_schedule(
            plant.pk,
            actor=system.admin,
            starts_on=TODAY,
            ends_before=None,
            units=units,
            client=provider,
        )

    assert rejected.value.retryable is False
    assert rejected.value.call == EpiasCall.UNITS_BY_PLANT
    assert not OfficialScheduleMapping.objects.exists()


@pytest.mark.parametrize(
    "bad_eic",
    [
        pytest.param({"code": PLANT_CODE}, id="object"),
        pytest.param(123, id="integer"),
        pytest.param(True, id="boolean"),
        pytest.param([], id="array"),
    ],
)
def test_pms_plant_id_and_manual_save_refuse_wrong_typed_plant_list_eic(
    monkeypatch: pytest.MonkeyPatch, bad_eic: object
) -> None:
    system, plant = _plant_with_code(monkeypatch, PLANT_CODE)
    server = ManualCatalogueServer(default_plant_list=[{"id": 71, "eic": bad_eic}])
    client = server.client()

    with pytest.raises(EpiasError, match="invalid_epias_schema") as parser_error:
        client.pms_plant_id(PLANT_CODE, TODAY)
    assert parser_error.value.call == EpiasCall.PLANT_LIST
    assert response_changed(parser_error.value)

    with pytest.raises(EpiasError, match="invalid_epias_schema") as save_error:
        configure_official_schedule(
            plant.pk,
            actor=system.admin,
            starts_on=TODAY,
            ends_before=None,
            units=(UNIT_INPUT,),
            client=client,
        )
    assert response_changed(save_error.value)
    assert not OfficialScheduleMapping.objects.exists()


def test_manual_save_refuses_connection_eic_switch_during_verification(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant, _ = connected(monkeypatch)
    switched = EpiasPlant(9, OTHER_PLANT_CODE, "Switched solar plant", "Switched")

    class SwitchedDirectory(FixtureClient):
        def list_plants(self, *, deadline: float | None = None) -> tuple[EpiasPlant, ...]:
            return (PROVIDER_PLANT, switched)

    provider = PlantCatalogueStub()
    provider.before_org = lambda: connect(
        plant, system.admin, SwitchedDirectory(), identity=switched
    )

    with pytest.raises(EpiasError, match="epias_schedule_identity_mismatch") as rejected:
        configure_official_schedule(
            plant.pk,
            actor=system.admin,
            starts_on=TODAY,
            ends_before=None,
            units=(UNIT_INPUT,),
            client=provider,
        )

    assert rejected.value.retryable is False
    assert not OfficialScheduleMapping.objects.exists()


@pytest.mark.parametrize(
    ("initial_eic", "switched_eic"),
    [
        pytest.param(PLANT_CODE, OTHER_PLANT_CODE, id="code_to_other_code"),
        pytest.param("", PLANT_CODE, id="blank_to_code"),
    ],
)
def test_manual_save_refuses_configuration_eic_switch_during_verification(
    monkeypatch: pytest.MonkeyPatch, initial_eic: str, switched_eic: str
) -> None:
    system, plant = _disconnected_with_code(monkeypatch, initial_eic)
    assert not EpiasConnection.objects.filter(plant=plant, enabled=True).exists()
    directory = Meter(799, None, switched_eic)
    for scope in DirectoryScope:
        publish(scope, cast(EpiasClient, directory), NOW)

    def switch_configuration() -> None:
        fresh = Plant.objects.select_related("current_configuration").get(pk=plant.pk)
        _switch_code_via_proposal(system, fresh, switched_eic)

    provider = PlantCatalogueStub()
    provider.before_org = switch_configuration

    with pytest.raises(EpiasError, match="epias_schedule_identity_mismatch") as rejected:
        configure_official_schedule(
            plant.pk,
            actor=system.admin,
            starts_on=TODAY,
            ends_before=None,
            units=(UNIT_INPUT,),
            client=provider,
        )

    assert rejected.value.retryable is False
    assert not OfficialScheduleMapping.objects.exists()


def test_manual_save_refuses_same_code_configuration_change_during_verification(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = _disconnected_with_code(monkeypatch, PLANT_CODE)
    assert not EpiasConnection.objects.filter(plant=plant, enabled=True).exists()

    def switch_basis() -> None:
        fresh = Plant.objects.select_related("current_configuration").get(pk=plant.pk)
        record = declaration(fresh)
        assert record is not None
        revise_plant_outcome(
            WorkspaceMember(system.member),
            system.tenant.pk,
            system.region.pk,
            fresh.pk,
            PlantParameters(
                name=fresh.name,
                production_start=record.production_start,
                measurement_basis=MeasurementBasis.AC_GENERATION,
            ),
            expected_revision=fresh.parameters_revision,
        )

    provider = PlantCatalogueStub()
    provider.before_org = switch_basis

    with pytest.raises(EpiasError, match="market_account_unavailable") as rejected:
        configure_official_schedule(
            plant.pk,
            actor=system.admin,
            starts_on=TODAY,
            ends_before=None,
            units=(UNIT_INPUT,),
            client=provider,
        )

    assert rejected.value.retryable is False
    assert not OfficialScheduleMapping.objects.exists()


def test_plan_matches_meter_sql_truth_table_and_matches_meter_field(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.metering.official_schedules import plan_matches_meter

    _, coded_plant = _plant_with_code(monkeypatch, PLANT_CODE, label="coded")
    _, blank_plant = make_plant(monkeypatch, label="blank")
    _, null_plant = make_plant(monkeypatch, label="null")
    Plant.objects.filter(pk=null_plant.pk).update(current_configuration=None)

    def evaluate(plant: Plant, checked: str | None) -> tuple[bool, bool, bool, bool]:
        predicate = plan_matches_meter("", Value(checked, output_field=CharField()))
        qs = Plant.objects.filter(pk=plant.pk)
        where_pos = qs.filter(predicate).exists()
        where_neg = qs.filter(~predicate).exists()
        annotated_pos, annotated_neg = (
            qs.annotate(
                pos=Case(
                    When(predicate, then=Value(True)),
                    default=Value(False),
                    output_field=BooleanField(),
                ),
                neg=Case(
                    When(~predicate, then=Value(True)),
                    default=Value(False),
                    output_field=BooleanField(),
                ),
            )
            .values_list("pos", "neg")
            .get()
        )
        return where_pos, where_neg, annotated_pos, annotated_neg

    assert evaluate(coded_plant, None) == (False, True, False, True)
    assert evaluate(null_plant, PLANT_CODE) == (False, True, False, True)
    assert evaluate(null_plant, None) == (False, True, False, True)
    assert evaluate(blank_plant, "") == (True, False, True, False)
    assert evaluate(coded_plant, PLANT_CODE) == (True, False, True, False)
    assert evaluate(coded_plant, OTHER_PLANT_CODE) == (False, True, False, True)

    start = datetime.combine(TODAY, time.min, TIMEZONE).astimezone(UTC)
    end = start + timedelta(days=1)
    for plant, code, expected in (
        (coded_plant, PLANT_CODE, True),
        (coded_plant, OTHER_PLANT_CODE, False),
        (coded_plant, None, False),
        (blank_plant, "", True),
    ):
        mapping = OfficialScheduleMapping.objects.create(
            plant=plant,
            starts_on=TODAY,
            measurement_basis=MeasurementBasis.NET_EXPORT,
            plant_eic=code,
        )
        snapshot = stored_snapshot(mapping, TODAY, NOW, digest="a" * 64)
        OfficialScheduleHour.objects.create(
            snapshot=snapshot, interval_start=start, planned_mwh=Decimal("1.0")
        )
        hours = official_schedule_hours(plant, start, end, known_by=NOW)
        assert len(hours) == 1
        assert hours[0].matches_meter is expected
        OfficialScheduleHour.objects.filter(snapshot=snapshot).delete()
        snapshot.receipts.all().delete()
        mapping.states.all().delete()
        snapshot.delete()
        mapping.delete()


@pytest.mark.parametrize(
    ("case", "listed"),
    [
        pytest.param(
            "unrelated",
            (
                UNIT,
                EpiasScheduleUnit(999, None, "Unrelated no EIC"),
                EpiasScheduleUnit(998, OTHER_EIC, "Unrelated dup"),
                EpiasScheduleUnit(998, OTHER_EIC, "Unrelated dup"),
            ),
            id="normal_and_unrelated",
        ),
        pytest.param("identical", (UNIT, UNIT), id="identical_rows"),
        pytest.param(
            "ambiguous_none",
            (EpiasScheduleUnit(UNIT.id, None, "Uncoded unit"),),
            id="ambiguous_recovery_none_eic",
        ),
        pytest.param(
            "ambiguous_invalid",
            (EpiasScheduleUnit(UNIT.id, "not-an-eic", "Invalid EIC"),),
            id="ambiguous_recovery_invalid_eic",
        ),
    ],
)
def test_manual_daily_read_collects_on_normal_unrelated_duplicate_and_ambiguous_recovery_catalogues(
    monkeypatch: pytest.MonkeyPatch, case: str, listed: tuple[EpiasScheduleUnit, ...]
) -> None:
    system, plant, connection = _connected_with_code(monkeypatch, PLANT_CODE)
    provider = PlantCatalogueStub()
    provider.physical[TODAY] = listed
    monkeypatch.setattr(official_schedules, "get_epias_client", lambda: provider)
    monkeypatch.setattr(Clock, "elapsed", lambda self: 0.0)
    if case.startswith("ambiguous"):
        revision = EpiasConnectionRevision.objects.get(connection=connection)
        discovery = ScheduleDiscoveryJob.objects.create(
            connection_revision=revision, available_at=NOW
        )
        assert not run_official_schedule_discovery(discovery.pk, now=NOW)
        discovery.refresh_from_db()
        assert discovery.last_error == OfficialScheduleDiscoveryError.AMBIGUOUS
    mapping = configure_official_schedule(
        plant.pk,
        actor=system.admin,
        starts_on=TODAY,
        ends_before=None,
        units=(UNIT_INPUT,),
        client=provider,
    )

    succeeded, job = _run_plan_job(mapping, TODAY)
    assert succeeded is True
    assert job.status == EpiasJobStatus.SUCCEEDED
    assert OfficialScheduleSnapshot.objects.filter(mapping=mapping, target_date=TODAY).exists()
    start = datetime.combine(TODAY, time.min, TIMEZONE).astimezone(UTC)
    assert len(official_schedule_hours(plant, start, start + timedelta(days=1), known_by=NOW)) == 24


@pytest.mark.parametrize(
    "bad_eic",
    [
        pytest.param({"code": PLANT_CODE}, id="object"),
        pytest.param(123, id="integer"),
        pytest.param(True, id="boolean"),
        pytest.param([], id="array"),
    ],
)
def test_manual_daily_collection_refuses_wrong_typed_plant_list_eic_as_response_changed(
    monkeypatch: pytest.MonkeyPatch, bad_eic: object
) -> None:
    d1, d2 = local_day(-2), local_day(-1)
    system, plant = _plant_with_code(monkeypatch, PLANT_CODE)
    server = ManualCatalogueServer(
        plant_list_by_day={
            d1: [{"id": 71, "eic": PLANT_CODE}],
            d2: [{"id": 71, "eic": bad_eic}],
        }
    )
    client = server.client()
    mapping = configure_official_schedule(
        plant.pk,
        actor=system.admin,
        starts_on=d1,
        ends_before=None,
        units=(UNIT_INPUT,),
        client=client,
    )
    monkeypatch.setattr(official_schedules, "get_epias_client", lambda: client)

    succeeded, job = _run_plan_job(mapping, d2)

    assert succeeded is False
    assert job.last_error == EpiasJobError.RESPONSE_CHANGED
    assert job.response_changed_at is not None
    assert not OfficialScheduleSnapshot.objects.filter(mapping=mapping, target_date=d2).exists()
    mapping.refresh_from_db()
    assert mapping.catalogue_contradicted_on is None


@pytest.mark.parametrize(
    "conflicting_units",
    [
        pytest.param(
            [{"id": UNIT.id, "eic": UNIT.eic}, {"id": UNIT.id, "eic": OTHER_EIC}],
            id="conflicting_eic",
        ),
        pytest.param(
            [{"id": UNIT.id, "eic": UNIT.eic}, {"id": UNIT.id, "eic": None}],
            id="exact_plus_none",
        ),
        pytest.param(
            [{"id": UNIT.id, "eic": UNIT.eic}, {"id": 999, "eic": UNIT.eic}],
            id="conflicting_id",
        ),
    ],
)
def test_manual_daily_collection_and_response_check_treat_multiple_distinct_matches_as_ambiguous(
    monkeypatch: pytest.MonkeyPatch, conflicting_units: list[dict[str, object]]
) -> None:
    d1, d2 = local_day(-2), local_day(-1)
    system, plant, _ = _connected_with_code(monkeypatch, PLANT_CODE)
    server = ManualCatalogueServer(plant_units_by_day={d2: conflicting_units})
    mapping = configure_official_schedule(
        plant.pk,
        actor=system.admin,
        starts_on=d1,
        ends_before=None,
        units=(UNIT_INPUT,),
        client=server.client(),
    )
    assert collect_official_schedule(mapping.pk, d1, client=server.client()) is not None
    server.paths.clear()
    monkeypatch.setattr(market_checks, "observed_epias_client", server.client)

    returncode, outcomes = _check_market_responses(plant, system.admin, d2)

    assert returncode == 1
    assert outcomes["plant_list"] == "matches"
    assert outcomes["units_by_plant"] == "failed epias_schedule_discovery_ambiguous"
    assert "plan" not in outcomes
    assert not {"plant_list (shape only)", "units_by_plant (shape only)"} & outcomes.keys()
    assert server.paths.count("power-plant-list-by-organization-id") == 1
    assert server.paths.count("uevcb-list-by-power-plant-id") == 1
    assert OfficialScheduleSnapshot.objects.count() == 1
    assert OfficialScheduleHour.objects.count() == 24
    assert OfficialScheduleJob.objects.count() == 0
    account = MarketAccount.objects.get(pk=1)
    assert (account.lease_token, account.lease_expires_at) == (None, None)

    monkeypatch.setattr(official_schedules, "get_epias_client", server.client)
    succeeded, job = _run_plan_job(mapping, d2)
    assert succeeded is False
    assert job.last_error == EpiasJobError.PROVIDER_FAILURE
    assert not OfficialScheduleSnapshot.objects.filter(mapping=mapping, target_date=d2).exists()
    mapping.refresh_from_db()
    assert mapping.catalogue_contradicted_on is None


def test_manual_plant_contradiction_marks_link_shows_notice_and_leaves_check_read_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    d1, d2 = local_day(-2), local_day(-1)
    system, plant, _ = _connected_with_code(monkeypatch, PLANT_CODE)
    server = ManualCatalogueServer(
        plant_units_by_day={d2: [{"id": OTHER_UNIT.id, "eic": OTHER_UNIT.eic, "name": "Other"}]}
    )
    mapping = configure_official_schedule(
        plant.pk,
        actor=system.admin,
        starts_on=d1,
        ends_before=None,
        units=(UNIT_INPUT,),
        client=server.client(),
    )
    assert collect_official_schedule(mapping.pk, d1, client=server.client()) is not None
    server.paths.clear()
    monkeypatch.setattr(market_checks, "observed_epias_client", server.client)

    returncode, outcomes = _check_market_responses(plant, system.admin, d2)

    assert returncode == 1
    assert outcomes["plant_list"] == "matches"
    assert outcomes["units_by_plant"] == "failed epias_schedule_identity_mismatch"
    assert "plan" not in outcomes
    assert not {"plant_list (shape only)", "units_by_plant (shape only)"} & outcomes.keys()
    assert outcomes["organization_list (shape only)"] == "matches"
    assert outcomes["unit_check (shape only)"] == "matches"
    assert server.paths.count("power-plant-list-by-organization-id") == 1
    assert server.paths.count("uevcb-list-by-power-plant-id") == 1
    assert OfficialScheduleSnapshot.objects.count() == 1
    assert OfficialScheduleHour.objects.count() == 24
    assert OfficialScheduleJob.objects.count() == 0
    account = MarketAccount.objects.get(pk=1)
    assert (account.lease_token, account.lease_expires_at) == (None, None)
    mapping.refresh_from_db()
    assert mapping.catalogue_contradicted_on is None

    monkeypatch.setattr(official_schedules, "get_epias_client", server.client)
    succeeded, job = _run_plan_job(mapping, d2, retry_until=NOW + timedelta(hours=12))

    assert succeeded is False
    assert job.last_error == EpiasJobError.PROVIDER_FAILURE
    assert job.automatic_returns == 1
    assert job.response_changed_at is None
    assert not ScheduleDiscoveryJob.objects.exists()
    assert not OfficialScheduleSnapshot.objects.filter(mapping=mapping, target_date=d2).exists()
    mapping.refresh_from_db()
    assert mapping.catalogue_contradicted_on == d2

    console_client, _ = verified_admin()
    url = reverse("admin:workspace_official_schedules", args=(system.region.pk,))
    for language in ("en", "tr"):
        page = console_client.get(f"{url}?advanced=1", headers={"Accept-Language": language})
        assert page.status_code == 200
        assert IDENTITY_MISMATCH_TEXT[language] in page.content.decode()


def test_manual_daily_read_checks_stored_plant_code_not_current_production_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    d1, d2 = local_day(-2), local_day(-1)
    system, plant, _ = _connected_with_code(monkeypatch, PLANT_CODE)
    provider = PlantCatalogueStub()
    provider.plant_ids = {
        (PLANT_CODE, d1): 71,
        (PLANT_CODE, d2): 71,
        (OTHER_PLANT_CODE, d2): 72,
    }
    provider.by_plant = {
        (71, d1): (UNIT,),
        (71, d2): (OTHER_UNIT,),
        (72, d2): (UNIT,),
    }
    provider.units = {d1: {OWNER: (UNIT,)}, d2: {OWNER: (UNIT,)}}
    mapping = configure_official_schedule(
        plant.pk,
        actor=system.admin,
        starts_on=d1,
        ends_before=None,
        units=(UNIT_INPUT,),
        client=provider,
    )
    assert collect_official_schedule(mapping.pk, d1, client=provider) is not None

    switched = EpiasPlant(799, OTHER_PLANT_CODE, "Switched plant", "Switched")

    class SwitchedDirectory(FixtureClient):
        def list_plants(self, *, deadline: float | None = None) -> tuple[EpiasPlant, ...]:
            return (switched,)

    connect(plant, system.admin, SwitchedDirectory(), identity=switched)
    monkeypatch.setattr(official_schedules, "get_epias_client", lambda: provider)

    succeeded, job = _run_plan_job(mapping, d2)

    assert succeeded is False
    assert job.last_error == EpiasJobError.PROVIDER_FAILURE
    assert not OfficialScheduleSnapshot.objects.filter(mapping=mapping, target_date=d2).exists()
    mapping.refresh_from_db()
    assert mapping.catalogue_contradicted_on == d2


def test_manual_dual_reassignment_marks_link_and_hides_earlier_stored_official_plan(
    plan_link_world: PlanLinkWorld,
) -> None:
    world = plan_link_world
    world.connect()
    manual = configure_official_schedule(
        world.plant.pk,
        actor=world.operator,
        starts_on=FIRST_DAY,
        ends_before=None,
        units=(OfficialScheduleUnitInput(ORGANIZATION, *LINK_UNIT),),
        measurement_basis=MeasurementBasis.NET_EXPORT,
    )
    world.collect(FIRST_DAY)
    world.meter_readings((FIRST_DAY,))
    before = world.comparison(world.viewer, first=FIRST_DAY, last=FIRST_DAY)[FIRST_DAY]
    assert before is not None
    assert before["planned_energy_mwh"] == float(planned_noon(FIRST_DAY))

    world.server.plant_units(LINK_PLANT_CODE, (ORGANIZATION + 1, *LINK_OTHER_UNIT))
    world.clock.at(market_time(RECONNECT_DAY))
    succeeded, job = _run_plan_job(manual, RECONNECT_DAY, now=market_time(RECONNECT_DAY))

    assert succeeded is False
    assert job.last_error == EpiasJobError.PROVIDER_FAILURE
    assert not OfficialScheduleSnapshot.objects.filter(
        mapping=manual, target_date=RECONNECT_DAY
    ).exists()
    assert world.comparison(world.viewer, first=FIRST_DAY, last=FIRST_DAY)[FIRST_DAY] is None
    manual.refresh_from_db()
    assert manual.catalogue_contradicted_on == RECONNECT_DAY


def test_manual_organisation_only_mismatch_keeps_earlier_official_plan_visible(
    plan_link_world: PlanLinkWorld,
) -> None:
    world = plan_link_world
    world.connect()
    manual = configure_official_schedule(
        world.plant.pk,
        actor=world.operator,
        starts_on=FIRST_DAY,
        ends_before=None,
        units=(OfficialScheduleUnitInput(ORGANIZATION, *LINK_UNIT),),
        measurement_basis=MeasurementBasis.NET_EXPORT,
    )
    world.collect(FIRST_DAY)
    world.meter_readings((FIRST_DAY,))
    world.server.plant_units(LINK_PLANT_CODE, (ORGANIZATION + 1, *LINK_UNIT))
    world.clock.at(market_time(RECONNECT_DAY))

    succeeded, job = _run_plan_job(manual, RECONNECT_DAY, now=market_time(RECONNECT_DAY))

    assert succeeded is False
    assert job.last_error == EpiasJobError.PROVIDER_FAILURE
    assert not OfficialScheduleSnapshot.objects.filter(
        mapping=manual, target_date=RECONNECT_DAY
    ).exists()
    kept = world.comparison(world.viewer, first=FIRST_DAY, last=FIRST_DAY)[FIRST_DAY]
    assert kept is not None
    assert kept["planned_energy_mwh"] == float(planned_noon(FIRST_DAY))


def test_manual_organisation_only_mismatch_leaves_catalogue_contradiction_unset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    d1, d2 = local_day(-2), local_day(-1)
    system, plant = _plant_with_code(monkeypatch, PLANT_CODE)
    provider = PlantCatalogueStub()
    provider.physical = {d1: (UNIT,), d2: (UNIT,)}
    provider.units = {d1: {OWNER: (UNIT,)}, d2: {OWNER: ()}}
    mapping = configure_official_schedule(
        plant.pk,
        actor=system.admin,
        starts_on=d1,
        ends_before=None,
        units=(UNIT_INPUT,),
        client=provider,
    )
    monkeypatch.setattr(official_schedules, "get_epias_client", lambda: provider)

    succeeded, job = _run_plan_job(mapping, d2)

    assert succeeded is False
    assert job.last_error == EpiasJobError.PROVIDER_FAILURE
    mapping.refresh_from_db()
    assert mapping.catalogue_contradicted_on is None


@pytest.mark.parametrize(
    "d3_case",
    [
        pytest.param("agreement", id="d3_agreement"),
        pytest.param("empty_list", id="d3_empty_unit_list"),
        pytest.param("unmatched", id="d3_unmatched_plant"),
        pytest.param("concurrent_publish", id="d3_concurrent_in_flight_publish"),
    ],
)
def test_marked_manual_link_keeps_failing_on_later_days_and_concurrent_publish(
    monkeypatch: pytest.MonkeyPatch, d3_case: str
) -> None:
    d1, d2, d3 = local_day(-3), local_day(-2), local_day(-1)
    system, plant = _plant_with_code(monkeypatch, PLANT_CODE)
    provider = PlantCatalogueStub()
    provider.units = {d1: {OWNER: (UNIT,)}, d2: {OWNER: (UNIT,)}, d3: {OWNER: (UNIT,)}}
    provider.physical = {
        d1: (UNIT,),
        d2: (OTHER_UNIT,),
        d3: () if d3_case == "empty_list" else (UNIT,),
    }
    if d3_case == "unmatched":
        provider.plant_ids[(PLANT_CODE, d3)] = EpiasError(
            "epias_schedule_discovery_unmatched", retryable=False
        )
    mapping = configure_official_schedule(
        plant.pk,
        actor=system.admin,
        starts_on=d1,
        ends_before=None,
        units=(UNIT_INPUT,),
        client=provider,
    )
    monkeypatch.setattr(official_schedules, "get_epias_client", lambda: provider)

    d2_contradicted = False
    if d3_case == "concurrent_publish":
        d2_started = False

        def mark_on_d2_during_d3_read() -> None:
            nonlocal d2_started, d2_contradicted
            if not d2_started:
                d2_started = True
                with pytest.raises(official_schedules.CatalogueContradictionError):
                    collect_official_schedule(mapping.pk, d2, client=provider)
                d2_contradicted = True

        with pytest.raises(official_schedules.CatalogueContradictionError):
            official_schedules.read_official_schedule(
                mapping, d2, OfficialPublications(provider, Acquisition(Clock(NOW))), None
            )
        provider.before_plan = mark_on_d2_during_d3_read
    else:
        _run_plan_job(mapping, d2)

    succeeded, job = _run_plan_job(mapping, d3)

    if d3_case == "concurrent_publish":
        assert d2_contradicted

    assert succeeded is False
    assert job.last_error == EpiasJobError.PROVIDER_FAILURE
    assert not OfficialScheduleSnapshot.objects.filter(mapping=mapping, target_date=d3).exists()
    mapping.refresh_from_db()
    assert mapping.catalogue_contradicted_on == d2


def test_manual_exact_resubmission_of_contradicted_link_is_refused_as_overlapping(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    d1, d2 = local_day(-2), local_day(-1)
    system, plant = _plant_with_code(monkeypatch, PLANT_CODE)
    provider = PlantCatalogueStub()
    provider.units = {d1: {OWNER: (UNIT,)}, d2: {OWNER: (UNIT,)}}
    provider.physical = {d1: (UNIT,), d2: (OTHER_UNIT,)}
    mapping = configure_official_schedule(
        plant.pk,
        actor=system.admin,
        starts_on=d1,
        ends_before=None,
        units=(UNIT_INPUT,),
        client=provider,
    )
    monkeypatch.setattr(official_schedules, "get_epias_client", lambda: provider)
    _run_plan_job(mapping, d2)

    with pytest.raises(EpiasError, match="epias_schedule_mapping_overlap") as rejected:
        configure_official_schedule(
            plant.pk,
            actor=system.admin,
            starts_on=d1,
            ends_before=None,
            units=(UNIT_INPUT,),
            client=provider,
        )
    assert rejected.value.retryable is False

    console_client, _ = verified_admin()
    url = reverse("admin:workspace_official_schedules", args=(system.region.pk,))
    response = console_client.post(
        f"{url}?advanced=1",
        {
            "action": "map",
            "starts_on": d1.isoformat(),
            "ends_before": "",
            "organization_id": str(UNIT_INPUT.organization_id),
            "uevcb_id": str(UNIT_INPUT.uevcb_id),
            "uevcb_eic": UNIT_INPUT.uevcb_eic,
            "additional_units": "",
            "basis": "",
        },
        headers={"Accept-Language": "en"},
    )
    assert response.status_code == 400
    assert OVERLAP_TEXT["en"] in response.content.decode()


@pytest.mark.parametrize(
    "fence",
    [
        pytest.param("stale_permit", id="stale_permit"),
        pytest.param("expired_lease", id="expired_lease"),
        pytest.param("revoked_mapping", id="revoked_mapping"),
        pytest.param("already_marked", id="already_marked_preserves_first_date"),
    ],
)
def test_catalogue_contradiction_recording_respects_fences_and_preserves_first_date(
    monkeypatch: pytest.MonkeyPatch, fence: str
) -> None:
    d1, d2, d3 = local_day(-3), local_day(-2), local_day(-1)
    system, plant = _plant_with_code(monkeypatch, PLANT_CODE)
    provider = PlantCatalogueStub()
    provider.units = {d1: {OWNER: (UNIT,)}, d2: {OWNER: (UNIT,)}, d3: {OWNER: (UNIT,)}}
    provider.physical = {d1: (UNIT,), d2: (OTHER_UNIT,), d3: (OTHER_UNIT,)}
    mapping = configure_official_schedule(
        plant.pk,
        actor=system.admin,
        starts_on=d1,
        ends_before=None,
        units=(UNIT_INPUT,),
        client=provider,
    )

    if fence == "stale_permit":
        stale = SchedulePublication(uuid4(), Clock(NOW), lambda _at: True)
        with pytest.raises(EpiasError, match="epias_schedule_mapping_unavailable"):
            collect_official_schedule(mapping.pk, d2, client=provider, publication=stale)
        assert provider.plan_reads == []
        mapping.refresh_from_db()
        assert mapping.catalogue_contradicted_on is None
        return

    if fence == "expired_lease":
        with (
            permit_without_job_lease(system.admin, NOW) as expired,
            pytest.raises(EpiasError, match="epias_schedule_mapping_unavailable"),
        ):
            collect_official_schedule(mapping.pk, d2, client=provider, publication=expired)
        assert provider.plan_reads == []
        mapping.refresh_from_db()
        assert mapping.catalogue_contradicted_on is None
        return

    if fence == "revoked_mapping":
        provider.before_units_by_plant = lambda: revoke_official_schedule(
            mapping.pk, actor=system.admin
        )
        with pytest.raises(EpiasError, match="epias_schedule_mapping_unavailable"):
            collect_official_schedule(mapping.pk, d2, client=provider)
        assert provider.plan_reads == []
        mapping.refresh_from_db()
        assert mapping.catalogue_contradicted_on is None
        return

    marked_first = False

    def mark_d2_first() -> None:
        nonlocal marked_first
        if not marked_first:
            marked_first = True
            with pytest.raises(EpiasError, match="epias_schedule_identity_mismatch"):
                collect_official_schedule(mapping.pk, d2, client=provider)

    with pytest.raises(official_schedules.CatalogueContradictionError):
        official_schedules.read_official_schedule(
            mapping, d2, OfficialPublications(provider, Acquisition(Clock(NOW))), None
        )
    provider.before_units_by_plant = mark_d2_first
    with pytest.raises(EpiasError, match="epias_schedule_identity_mismatch"):
        collect_official_schedule(mapping.pk, d3, client=provider)
    assert provider.plan_reads == []
    mapping.refresh_from_db()
    assert mapping.catalogue_contradicted_on == d2


def test_stale_permit_cannot_record_contradiction_from_cached_catalogues(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    d1, d2 = local_day(-3), local_day(-2)
    system, plant = _plant_with_code(monkeypatch, PLANT_CODE)
    provider = PlantCatalogueStub()
    provider.units = {d1: {OWNER: (UNIT,)}, d2: {OWNER: (UNIT,)}}
    provider.physical = {d1: (UNIT,), d2: (OTHER_UNIT,)}
    mapping = configure_official_schedule(
        plant.pk,
        actor=system.admin,
        starts_on=d1,
        ends_before=None,
        units=(UNIT_INPUT,),
        client=provider,
    )
    with pytest.raises(official_schedules.CatalogueContradictionError):
        official_schedules.read_official_schedule(
            mapping, d2, OfficialPublications(provider, Acquisition(Clock(NOW))), None
        )
    stale = SchedulePublication(uuid4(), Clock(NOW), lambda _at: True)
    with pytest.raises(EpiasError, match="epias_schedule_mapping_unavailable") as refusal:
        collect_official_schedule(mapping.pk, d2, client=provider, publication=stale)
    assert not refusal.value.retryable
    assert provider.plan_reads == []
    mapping.refresh_from_db()
    assert mapping.catalogue_contradicted_on is None


@pytest.mark.parametrize("role", ["admin", "viewer"])
@pytest.mark.parametrize("language", ["en", "tr"])
def test_contradicted_manual_link_hides_official_plan_and_keeps_whole_range_company_fallback(
    monkeypatch: pytest.MonkeyPatch, role: str, language: str
) -> None:
    read, viewer = _comparison_plant(monkeypatch)
    d1 = local_day(-2)
    _seed_day_forecast_and_meter(read, -2)
    company_plan(read, -2, {12: 41}, priced=True)
    _seed_contradicted_manual_link(read, monkeypatch, d1_noon_mwh=Decimal("29"))
    client = _client_for(read, viewer, role)
    headers = {"Accept-Language": language}
    dates = {"start_date": d1.isoformat(), "end_date": d1.isoformat()}

    for mode in ("live", "historical"):
        response = client.get(
            read.path("performance"), dates | {"plan_mode": mode}, headers=headers
        )
        assert response.status_code == 200, response.content
        body = response.json()
        assert body["plan_comparison"]["source"] == "company"
        [day] = body["days"]
        assert day["measured_energy_mwh"] == 192.0
        assert day["plan_comparison"]["source"] == "company"
        [noon] = [
            row
            for row in day["plan_comparison"]["hours"]
            if datetime.fromisoformat(row["start"]).astimezone(TIMEZONE).hour == 12
        ]
        assert noon["planned_energy_mwh"] == 41.0
        if role == "viewer":
            assert (
                noon["plan_cost"],
                noon["pyracast_cost"],
                noon["savings"],
                noon["currency"],
            ) == (
                None,
                None,
                None,
                None,
            )
        elif mode == "live":
            assert noon["plan_cost"] is not None
            assert noon["currency"] == "TRY"

    export = client.get(
        read.path("performance/export"), dates | {"plan_mode": "live"}, headers=headers
    )
    assert export.status_code == 200, export.content
    expected_title = "Bildirilen plan" if language == "tr" else "Submitted plan"
    expected_heading = "Santral plan\u0131 (MWh)" if language == "tr" else "Plant plan (MWh)"
    official_title = "\u0130lk KGÜP" if language == "tr" else "First KGÜP"
    workbook = load_workbook(BytesIO(export.content))
    try:
        assert expected_title in workbook.sheetnames
        assert official_title not in workbook.sheetnames
        sheet = workbook[expected_title]
        assert sheet["B1"].value == expected_heading
        rows = list(sheet.values)[1:]
        assert any(row[1] == 41 for row in rows)
    finally:
        workbook.close()
    assert not _workbook_contains_number(export.content, 29.0)

    for query in (
        dates | {"plan_mode": "live", "plan_source": "first_kgup"},
        dates | {"plan_mode": "historical", "plan_source": "first_kgup"},
        dates | {"plan_mode": "automatic"},
    ):
        answer = client.get(read.path("performance"), query, headers=headers)
        assert answer.status_code == 200, answer.content
        body = answer.json()
        assert body["plan_comparison"]["availability"] == "missing_plan"
        [day] = body["days"]
        assert day["plan_comparison"] is None
        assert day["measured_energy_mwh"] == 192.0

        blank_export = client.get(read.path("performance/export"), query, headers=headers)
        assert blank_export.status_code == 200, blank_export.content
        wb = load_workbook(BytesIO(blank_export.content))
        try:
            assert official_title not in wb.sheetnames
            assert expected_title not in wb.sheetnames
            daily_headers = [cell.value for cell in wb.worksheets[0][1]]
            assert "Plant plan (KGÜP), MWh" not in daily_headers
            assert "Santral plan\u0131 (KGÜP), MWh" not in daily_headers
        finally:
            wb.close()
        assert not _workbook_contains_number(blank_export.content, 29.0)
        assert not _workbook_contains_number(blank_export.content, 41.0)


@pytest.mark.parametrize("role", ["admin", "viewer"])
def test_contradicted_manual_link_blanks_only_contradicted_day_in_mixed_range(
    monkeypatch: pytest.MonkeyPatch, role: str
) -> None:
    read, viewer = _comparison_plant(monkeypatch)
    d0, d1 = local_day(-3), local_day(-2)
    _seed_day_forecast_and_meter(read, -3)
    _seed_day_forecast_and_meter(read, -2)
    company_plan(read, -2, {12: 41}, priced=True)
    _seed_contradicted_manual_link(
        read,
        monkeypatch,
        d0_offset=-3,
        d0_noon_mwh=Decimal("23"),
        d1_offset=-2,
        d1_noon_mwh=Decimal("29"),
    )
    client = _client_for(read, viewer, role)
    dates = {"start_date": d0.isoformat(), "end_date": d1.isoformat()}

    for mode in ("live", "historical"):
        response = client.get(
            read.path("performance"),
            dates | {"plan_mode": mode},
            headers={"Accept-Language": "en"},
        )
        assert response.status_code == 200, response.content
        body = response.json()
        assert body["plan_comparison"]["source"] == "first_kgup"
        by_date = {date.fromisoformat(day["date"]): day for day in body["days"]}
        assert by_date[d0]["plan_comparison"] is not None
        assert by_date[d0]["plan_comparison"]["planned_energy_mwh"] == 23.0
        assert by_date[d1]["plan_comparison"] is None

    export = client.get(
        read.path("performance/export"),
        dates | {"plan_mode": "live"},
        headers={"Accept-Language": "en"},
    )
    assert export.status_code == 200, export.content
    wb = load_workbook(BytesIO(export.content))
    try:
        assert "First KGÜP" in wb.sheetnames
        assert "Submitted plan" not in wb.sheetnames
        first_kgup_days = {
            row[0].date()
            for row in list(wb["First KGÜP"].values)[1:]
            if isinstance(row[0], datetime)
        }
        assert first_kgup_days == {d0}
    finally:
        wb.close()
    assert not _workbook_contains_number(export.content, 29.0)
    assert not _workbook_contains_number(export.content, 41.0)


def test_contradicted_manual_link_without_company_plan_is_blank_across_api_workbook_and_as_issued(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    read, viewer = _comparison_plant(monkeypatch)
    d0, d1 = local_day(-3), local_day(-2)
    _seed_day_forecast_and_meter(read, -3)
    _seed_day_forecast_and_meter(read, -2)
    assert read.plant.current_configuration_id is not None
    configuration = PlantConfiguration.objects.get(pk=read.plant.current_configuration_id)
    connection = EpiasConnection.objects.get(plant=read.plant)
    for day in (d0, d1):
        acquisition((configuration, connection), day=day, values=["8"] * 24)
        acquisition((configuration, connection), "settlement_injection", day=day, values=["8"] * 24)
    mapping, _ = _seed_contradicted_manual_link(
        read,
        monkeypatch,
        d0_offset=-3,
        d0_noon_mwh=Decimal("23"),
        d1_offset=-2,
        d1_noon_mwh=Decimal("29"),
    )

    for role in ("admin", "viewer"):
        client = _client_for(read, viewer, role)
        single = {"start_date": d1.isoformat(), "end_date": d1.isoformat()}
        for mode in ("live", "automatic"):
            answer = client.get(
                read.path("performance"),
                single | {"plan_mode": mode},
                headers={"Accept-Language": "en"},
            )
            assert answer.status_code == 200, answer.content
            [day] = answer.json()["days"]
            assert day["plan_comparison"] is None
            assert day["measured_energy_mwh"] == 192.0

        auto_blank = client.get(
            read.path("performance/export"),
            single | {"plan_mode": "automatic"},
            headers={"Accept-Language": "en"},
        )
        assert auto_blank.status_code == 200
        wb = load_workbook(BytesIO(auto_blank.content))
        try:
            assert "Plant plan (KGÜP), MWh" not in [
                cell.value for cell in wb["Daily comparison"][1]
            ]
        finally:
            wb.close()

        live_blank = client.get(
            read.path("performance/export"),
            single | {"plan_mode": "live"},
            headers={"Accept-Language": "en"},
        )
        assert live_blank.status_code == 200
        wb = load_workbook(BytesIO(live_blank.content))
        try:
            assert "First KGÜP" not in wb.sheetnames
        finally:
            wb.close()

        mixed_auto = client.get(
            read.path("performance/export"),
            {"start_date": d0.isoformat(), "end_date": d1.isoformat(), "plan_mode": "automatic"},
            headers={"Accept-Language": "en"},
        )
        assert mixed_auto.status_code == 200
        wb = load_workbook(BytesIO(mixed_auto.content))
        try:
            daily = wb["Daily comparison"]
            headers = [cell.value for cell in daily[1]]
            plan_index = headers.index("Plant plan (KGÜP), MWh")
            by_day = {
                (row[0].date() if isinstance(row[0], datetime) else row[0]): row[plan_index]
                for row in list(daily.values)[1:]
            }
            assert by_day[d0] == 23
            assert by_day[d1] is None
        finally:
            wb.close()

    fresh_plant = Plant.objects.select_related("region").get(pk=read.plant.pk)
    report = as_issued_report(fresh_plant, d0, d1, NOW)
    by_report_day = {item.day: item for item in report.days}
    for key in AS_ISSUED_VARIANTS:
        assert by_report_day[d0].variants[key].plan_mwh is not None
        assert by_report_day[d1].variants[key].plan_mwh is None
        assert "plan" in by_report_day[d1].variants[key].missing

    assert OfficialScheduleSnapshot.objects.filter(mapping=mapping, target_date=d1).count() == 1
    assert OfficialScheduleHour.objects.filter(snapshot__mapping=mapping).count() == 24


def test_contradicted_manual_link_masks_shadowed_automatic_link_until_revoked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    d1, d2 = local_day(-3), local_day(-2)
    d3 = local_day(-1)
    system, plant = make_plant(monkeypatch)
    automatic = automatic_mapping(
        system, plant, d1, NOW, plant_eic=PLANT_CODE, unit=SECOND_UNIT_INPUT
    )
    for target in (d1, d2):
        snapshot = stored_snapshot(automatic, target, NOW, digest="b" * 64)
        start = datetime.combine(target, time.min, TIMEZONE).astimezone(UTC)
        OfficialScheduleHour.objects.bulk_create(
            OfficialScheduleHour(
                snapshot=snapshot,
                interval_start=start + timedelta(hours=hour),
                planned_mwh=Decimal("20") if hour == 12 else Decimal("0"),
            )
            for hour in range(24)
        )
    provider = PlantCatalogueStub()
    provider.units = {d1: {OWNER: (UNIT,)}, d3: {OWNER: (UNIT,)}}
    provider.physical = {d1: (UNIT,), d3: (OTHER_UNIT,)}
    provider.noon_mwh_by_day = {d1: Decimal("12")}
    manual = configure_official_schedule(
        plant.pk,
        actor=system.admin,
        starts_on=d1,
        ends_before=None,
        units=(UNIT_INPUT,),
        client=provider,
    )
    assert collect_official_schedule(manual.pk, d1, client=provider) is not None
    monkeypatch.setattr(official_schedules, "get_epias_client", lambda: provider)
    _run_plan_job(manual, d3)

    d1_start = datetime.combine(d1, time.min, TIMEZONE).astimezone(UTC)
    d2_start = datetime.combine(d2, time.min, TIMEZONE).astimezone(UTC)
    d2_end = d2_start + timedelta(days=1)

    assert official_schedule_hours(plant, d1_start, d2_end, known_by=NOW) == []
    assert OfficialScheduleSnapshot.objects.filter(mapping=manual, target_date=d1).exists()
    assert OfficialScheduleHour.objects.filter(snapshot__mapping=manual).count() == 24

    manual.ends_before = d2
    manual.save(update_fields=("ends_before",))
    manual.refresh_from_db()
    record_link(manual)
    after_close = official_schedule_hours(plant, d1_start, d2_end, known_by=NOW)
    assert {h.interval_start.astimezone(TIMEZONE).date() for h in after_close} == {d2}
    assert {h.mapping_id for h in after_close} == {automatic.pk}

    assert revoke_official_schedule(manual.pk, actor=system.admin)
    after_revoke = official_schedule_hours(plant, d1_start, d2_end, known_by=NOW)
    assert {h.interval_start.astimezone(TIMEZONE).date() for h in after_revoke} == {d1, d2}
    assert {h.mapping_id for h in after_revoke} == {automatic.pk}


def test_uncontradicted_manual_link_with_mismatched_plant_code_keeps_plan_without_difference(
    plan_link_world: PlanLinkWorld,
) -> None:
    world = plan_link_world
    world.connect()
    configure_official_schedule(
        world.plant.pk,
        actor=world.operator,
        starts_on=FIRST_DAY,
        ends_before=None,
        units=(OfficialScheduleUnitInput(ORGANIZATION, *LINK_UNIT),),
        measurement_basis=MeasurementBasis.NET_EXPORT,
    )
    world.collect(FIRST_DAY)
    world.meter_readings((FIRST_DAY,))
    world.clock.at(market_time(RECONNECT_DAY, 11))
    world.save_code(LINK_OTHER_CODE)
    world.look_up()

    planned = float(planned_noon(FIRST_DAY))
    for member in (world.system.member, world.viewer):
        kept = world.comparison(member, first=FIRST_DAY, last=FIRST_DAY)[FIRST_DAY]
        assert kept is not None
        assert (kept["planned_energy_mwh"], kept["measurement_basis_matches"]) == (planned, False)
        assert kept["plan_error_mwh"] is None
        assert world.workbook_plans(member)[FIRST_DAY] == WorkbookPlanDay(
            planned, None, (planned, None)
        )


def test_manual_save_and_collection_follow_dated_plant_catalogue_reassignment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = _plant_with_code(monkeypatch, PLANT_CODE)
    provider = PlantCatalogueStub()
    provider.units = {PAST: {OWNER: (UNIT,)}, TODAY: {OWNER: (UNIT,)}}
    provider.physical = {PAST: (OTHER_UNIT,), TODAY: (UNIT,)}

    with pytest.raises(EpiasError, match="epias_schedule_identity_mismatch") as rejected:
        configure_official_schedule(
            plant.pk,
            actor=system.admin,
            starts_on=PAST,
            ends_before=None,
            units=(UNIT_INPUT,),
            client=provider,
        )
    assert rejected.value.retryable is False
    assert not OfficialScheduleMapping.objects.exists()

    mapping = configure_official_schedule(
        plant.pk,
        actor=system.admin,
        starts_on=TODAY,
        ends_before=None,
        units=(UNIT_INPUT,),
        client=provider,
    )
    snapshot = collect_official_schedule(mapping.pk, TODAY, client=provider)
    assert snapshot is not None
    assert snapshot.target_date == TODAY


@pytest.mark.parametrize(
    "blank_eic",
    [
        pytest.param("", id="empty"),
        pytest.param("   ", id="whitespace"),
        pytest.param(None, id="null"),
    ],
)
def test_automatic_daily_job_allows_blank_eic_on_another_plant_row(
    monkeypatch: pytest.MonkeyPatch, blank_eic: str | None
) -> None:
    system, plant = make_plant(monkeypatch)
    mapping = automatic_mapping(system, plant, TODAY, NOW, plant_eic=PLANT_CODE, unit=UNIT_INPUT)
    server = ManualCatalogueServer(
        default_plant_list=[{"id": 999, "eic": blank_eic}, {"id": 71, "eic": PLANT_CODE}]
    )
    monkeypatch.setattr(official_schedules, "get_epias_client", server.client)

    succeeded, job = _run_plan_job(mapping, TODAY)

    assert succeeded is True
    assert job.status == EpiasJobStatus.SUCCEEDED
    assert OfficialScheduleSnapshot.objects.filter(mapping=mapping, target_date=TODAY).exists()


@pytest.mark.parametrize(
    "bad_eic",
    [
        pytest.param(123, id="integer"),
        pytest.param({"code": OTHER_PLANT_CODE}, id="object"),
        pytest.param(True, id="boolean"),
        pytest.param([], id="array"),
    ],
)
def test_automatic_daily_job_fails_response_changed_on_wrong_typed_eic_in_another_plant_row(
    monkeypatch: pytest.MonkeyPatch, bad_eic: object
) -> None:
    system, plant = make_plant(monkeypatch)
    mapping = automatic_mapping(system, plant, TODAY, NOW, plant_eic=PLANT_CODE, unit=UNIT_INPUT)
    server = ManualCatalogueServer(
        default_plant_list=[{"id": 71, "eic": PLANT_CODE}, {"id": 999, "eic": bad_eic}]
    )
    monkeypatch.setattr(official_schedules, "get_epias_client", server.client)

    succeeded, job = _run_plan_job(mapping, TODAY)

    assert succeeded is False
    assert job.last_error == EpiasJobError.RESPONSE_CHANGED
    assert job.response_changed_at is not None
    assert not OfficialScheduleSnapshot.objects.exists()


@pytest.mark.parametrize(
    "bad_eic",
    [
        pytest.param(123, id="integer"),
        pytest.param({"code": PLANT_CODE}, id="object"),
        pytest.param(True, id="boolean"),
        pytest.param([], id="array"),
    ],
)
def test_automatic_daily_job_fails_response_changed_on_wrong_typed_eic_in_target_row(
    monkeypatch: pytest.MonkeyPatch, bad_eic: object
) -> None:
    system, plant = make_plant(monkeypatch)
    mapping = automatic_mapping(system, plant, TODAY, NOW, plant_eic=PLANT_CODE, unit=UNIT_INPUT)
    server = ManualCatalogueServer(default_plant_list=[{"id": 71, "eic": bad_eic}])
    monkeypatch.setattr(official_schedules, "get_epias_client", server.client)

    succeeded, job = _run_plan_job(mapping, TODAY)

    assert succeeded is False
    assert job.last_error == EpiasJobError.RESPONSE_CHANGED
    assert job.response_changed_at is not None
    assert not OfficialScheduleSnapshot.objects.exists()


@pytest.mark.parametrize(
    "blank_eic",
    [pytest.param("", id="empty"), pytest.param("   ", id="whitespace")],
)
def test_manual_save_accepts_blank_catalogue_unit_eic_via_real_client(
    monkeypatch: pytest.MonkeyPatch, blank_eic: str
) -> None:
    system, plant = _plant_with_code(monkeypatch, PLANT_CODE)
    server = ManualCatalogueServer(
        default_plant_units=[{"id": UNIT.id, "eic": blank_eic, "name": UNIT.name}],
        default_org_units=[{"id": UNIT.id, "eic": UNIT.eic, "name": UNIT.name}],
    )
    mapping = configure_official_schedule(
        plant.pk,
        actor=system.admin,
        starts_on=TODAY,
        ends_before=None,
        units=(UNIT_INPUT,),
        client=server.client(),
    )
    assert mapping.plant_eic == PLANT_CODE
    assert mapping.catalogue_contradicted_on is None
    assert server.paths == [
        "uevcb-list",
        "power-plant-list-by-organization-id",
        "uevcb-list-by-power-plant-id",
    ]


@pytest.mark.parametrize(
    "blank_eic",
    [pytest.param("", id="empty"), pytest.param("   ", id="whitespace")],
)
def test_manual_daily_collection_accepts_blank_catalogue_unit_eic_via_real_client(
    monkeypatch: pytest.MonkeyPatch, blank_eic: str
) -> None:
    system, plant = _plant_with_code(monkeypatch, PLANT_CODE)
    server = ManualCatalogueServer(
        plant_units_by_day={
            PAST: [{"id": UNIT.id, "eic": UNIT.eic, "name": UNIT.name}],
            TODAY: [{"id": UNIT.id, "eic": blank_eic, "name": UNIT.name}],
        },
        default_org_units=[{"id": UNIT.id, "eic": UNIT.eic, "name": UNIT.name}],
    )
    mapping = configure_official_schedule(
        plant.pk,
        actor=system.admin,
        starts_on=PAST,
        ends_before=None,
        units=(UNIT_INPUT,),
        client=server.client(),
    )
    server.paths.clear()
    monkeypatch.setattr(official_schedules, "get_epias_client", server.client)

    succeeded, job = _run_plan_job(mapping, TODAY)
    mapping.refresh_from_db()

    assert succeeded is True
    assert job.status == EpiasJobStatus.SUCCEEDED
    assert job.response_changed_at is None
    assert mapping.catalogue_contradicted_on is None
    assert OfficialScheduleSnapshot.objects.filter(mapping=mapping, target_date=TODAY).exists()
    assert (
        OfficialScheduleHour.objects.filter(
            snapshot__mapping=mapping, snapshot__target_date=TODAY
        ).count()
        == 24
    )
    assert server.paths == [
        "power-plant-list-by-organization-id",
        "uevcb-list-by-power-plant-id",
        "uevcb-list",
        "dpp-first-version",
    ]


def test_manual_save_and_daily_collection_refuse_numeric_catalogue_unit_eic_via_real_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = _plant_with_code(monkeypatch, PLANT_CODE)
    server = ManualCatalogueServer(
        plant_units_by_day={
            PAST: [{"id": UNIT.id, "eic": UNIT.eic, "name": UNIT.name}],
            TODAY: [{"id": UNIT.id, "eic": 123, "name": UNIT.name}],
        },
        default_org_units=[{"id": UNIT.id, "eic": UNIT.eic, "name": UNIT.name}],
    )
    with pytest.raises(EpiasError, match="invalid_epias_schema") as save_error:
        configure_official_schedule(
            plant.pk,
            actor=system.admin,
            starts_on=TODAY,
            ends_before=None,
            units=(UNIT_INPUT,),
            client=server.client(),
        )
    assert save_error.value.call == EpiasCall.UNITS_BY_PLANT
    assert response_changed(save_error.value)
    assert not OfficialScheduleMapping.objects.exists()

    mapping = configure_official_schedule(
        plant.pk,
        actor=system.admin,
        starts_on=PAST,
        ends_before=None,
        units=(UNIT_INPUT,),
        client=server.client(),
    )
    monkeypatch.setattr(official_schedules, "get_epias_client", server.client)

    succeeded, job = _run_plan_job(mapping, TODAY)
    mapping.refresh_from_db()

    assert succeeded is False
    assert job.last_error == EpiasJobError.RESPONSE_CHANGED
    assert job.response_changed_at is not None
    assert mapping.catalogue_contradicted_on is None
    assert not OfficialScheduleSnapshot.objects.exists()


@pytest.mark.parametrize(
    "blank_eic",
    [
        pytest.param("", id="empty"),
        pytest.param("   ", id="whitespace"),
        pytest.param(None, id="null"),
    ],
)
def test_automatic_daily_job_treats_blank_unit_eic_beside_matching_unit_as_ambiguous(
    monkeypatch: pytest.MonkeyPatch, blank_eic: str | None
) -> None:
    system, plant = make_plant(monkeypatch)
    mapping = automatic_mapping(system, plant, TODAY, NOW, plant_eic=PLANT_CODE, unit=UNIT_INPUT)
    server = ManualCatalogueServer(
        default_plant_units=[
            {"id": UNIT.id, "eic": UNIT.eic, "name": UNIT.name},
            {"id": 999, "eic": blank_eic, "name": "Uncoded unit"},
        ]
    )
    with pytest.raises(EpiasError, match="epias_schedule_discovery_ambiguous") as read_error:
        official_schedules.read_official_schedule(mapping, TODAY, server.client(), None)
    assert read_error.value.retryable is False
    assert not response_changed(read_error.value)

    server.paths.clear()
    monkeypatch.setattr(official_schedules, "get_epias_client", server.client)
    succeeded, job = _run_plan_job(mapping, TODAY)

    assert succeeded is False
    assert job.status == EpiasJobStatus.PENDING
    assert job.automatic_returns == 1
    assert job.last_error == EpiasJobError.PROVIDER_FAILURE
    assert job.response_changed_at is None
    assert not OfficialScheduleSnapshot.objects.exists()
    assert not ScheduleDiscoveryJob.objects.exists()
    assert server.paths == [
        "power-plant-list-by-organization-id",
        "uevcb-list-by-power-plant-id",
    ]


@pytest.mark.parametrize("role", ["admin", "viewer"])
@pytest.mark.parametrize("language", ["en", "tr"])
def test_withheld_plan_uses_company_only_for_wholly_unavailable_ranges_in_api_and_workbook(
    monkeypatch: pytest.MonkeyPatch, role: str, language: str
) -> None:
    def workbook_date(value: object) -> date:
        assert isinstance(value, datetime)
        return value.date()

    read, viewer = _comparison_plant(monkeypatch)
    client = _client_for(read, viewer, role)
    first, last = local_day(-3), local_day(-2)
    company_plan(read, -2, {12: 41}, priced=True)
    provider = PlantCatalogueStub()
    for offset, day, units, inputs, noon in (
        (-3, first, (UNIT,), (UNIT_INPUT,), "23"),
        (-2, last, (UNIT, SECOND_UNIT), (UNIT_INPUT, SECOND_UNIT_INPUT), "29"),
    ):
        _seed_day_forecast_and_meter(read, offset)
        provider.units[day] = {OWNER: units}
        provider.physical[day] = units
        provider.noon_mwh_by_day[day] = Decimal(noon)
        mapping = configure_official_schedule(
            read.plant.pk,
            actor=read.system.admin,
            starts_on=day,
            ends_before=day + timedelta(days=1),
            units=inputs,
            measurement_basis=MeasurementBasis.NET_EXPORT,
            client=provider,
        )
        receipt = collect_official_schedule(mapping.pk, day, client=provider)
        assert receipt is not None
        assert receipt.outcome == ("coherent" if day == first else "withheld")
    headers = {"Accept-Language": language}
    for mode in ("live", "historical", "automatic"):
        if mode == "historical":
            submitted = "Plan simülasyonu" if language == "tr" else "Plan simulation"
            official = "İlk KGÜP simülasyonu" if language == "tr" else "First KGÜP simulation"
        else:
            submitted = "Bildirilen plan" if language == "tr" else "Submitted plan"
            official = "İlk KGÜP" if language == "tr" else "First KGÜP"
        for mixed, explicit in ((True, False), (False, False), (False, True)):
            if explicit and mode == "automatic":
                continue
            query = {
                "start_date": (first if mixed else last).isoformat(),
                "end_date": last.isoformat(),
                "plan_mode": mode,
            }
            if explicit:
                query["plan_source"] = "first_kgup"
            response = client.get(read.path("performance"), query, headers=headers)
            assert response.status_code == 200, response.content
            body = response.json()
            plans = {day["date"]: day["plan_comparison"] for day in body["days"]}
            company = not mixed and not explicit and mode != "automatic"
            if company:
                assert plans[last.isoformat()]["source"] == "company"
            else:
                assert plans[last.isoformat()] is None
            if mixed:
                assert plans[first.isoformat()]["planned_energy_mwh"] == 23
            if not company and not mixed:
                assert body["plan_comparison"]["availability"] == "missing_plan"
            export = client.get(read.path("performance/export"), query, headers=headers)
            assert export.status_code == 200, export.content
            with closing(load_workbook(BytesIO(export.content))) as workbook:
                assert (official in workbook.sheetnames) == (mixed and mode != "automatic")
                assert (submitted in workbook.sheetnames) == company
                if mixed and mode == "automatic":
                    daily, hourly, basis = workbook.worksheets
                    assert "ForecastBasis" in basis.tables
                    assert {workbook_date(row[0]): row[3] for row in list(daily.values)[1:]} == {
                        first: 23,
                        last: None,
                    }
                    assert {
                        workbook_date(row[0])
                        for row in list(hourly.values)[1:]
                        if row[4] is not None
                    } == {first}
                elif mixed:
                    assert {
                        workbook_date(row[0])
                        for row in list(workbook[official].values)[1:]
                        if isinstance(row[0], datetime)
                    } == {first}
                if company:
                    assert any(row[1] == 41 for row in workbook[submitted].values)
                    if role == "viewer":
                        assert workbook[submitted].max_column == 7
            for value in (29.0, 58.0):
                assert not _workbook_contains_number(export.content, value)
            assert _workbook_contains_number(export.content, 41.0) == company
