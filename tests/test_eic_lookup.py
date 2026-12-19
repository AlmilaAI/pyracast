import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from html.parser import HTMLParser
from importlib import import_module
from io import StringIO
from typing import Any, cast
from uuid import uuid4

import httpx
import pytest
from allauth.account.models import EmailAddress
from django.apps import apps
from django.contrib.auth.models import User
from django.core.exceptions import PermissionDenied
from django.core.management import call_command
from django.db import IntegrityError, connection, transaction
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from dramatiq import Actor, Message
from dramatiq.brokers.stub import StubBroker

from pyracast.accounts.authorization import Member, Platform, Support, VisitAct
from pyracast.accounts.models import (
    Membership,
    OutboundMail,
    OutboundMailKind,
    SupportVisit,
    Tenant,
    WorkspaceRole,
)
from pyracast.background.clock import Clock
from pyracast.background.deadlines import LAST_REQUEST_START
from pyracast.epias import AUTH_URL, EpiasCall, EpiasClient, EpiasError, EpiasPlant
from pyracast.metering import directory_reconcile, market_admission, official_schedules, scheduler
from pyracast.metering import market_directory as meter_lookup
from pyracast.metering.code_state import (
    FoundProposal,
    LiveConnection,
    StalePlantCodeError,
    plant_code_state,
    workspace_code_state,
)
from pyracast.metering.directory_models import DirectoryRefresh, DirectoryScope
from pyracast.metering.market_controls import stop_official_resource
from pyracast.metering.market_directory import request_directory_refresh
from pyracast.metering.models import (
    EicVerification,
    EpiasCollectionJob,
    EpiasConnection,
    EpiasConnectionRevision,
    EpiasJobStatus,
    EpiasSnapshot,
    EpiasSourceKind,
    MarketAccount,
    OfficialResource,
    OfficialScheduleJob,
    OfficialScheduleMapping,
    OfficialScheduleSource,
    PlantCodeProposal,
    ScheduleDiscoveryJob,
)
from pyracast.metering.official_schedule_discovery import run_official_schedule_discovery
from pyracast.metering.official_schedule_scheduler import eligible_collection_mappings
from pyracast.metering.official_schedules import revoke_official_schedule
from pyracast.metering.operations import connect_epias
from pyracast.metering.plant_codes import connect_accepted_proposal
from pyracast.notifications.models import NotificationDelivery
from pyracast.orchestration import dispatcher
from pyracast.orchestration.kinds import register_actors
from pyracast.plants.approval import decide_review, resubmit_region
from pyracast.plants.capacity import Values
from pyracast.plants.models import (
    CalibrationRun,
    ForecastIssuance,
    Plant,
    PlantEvent,
    ProductionObservation,
)
from pyracast.plants.operations import create_plant
from pyracast.plants.parameters import PlantParameters, declaration
from pyracast.plants.preparation import prepare_calibration
from pyracast.trash import restore_region, trash_region
from tests.support.admin_setup import form_fields
from tests.support.api import verified_admin
from tests.support.calibration_preparation import add_days
from tests.support.concurrency import (
    FirstRead,
    behind_open_transaction,
    committed_elsewhere,
    delivered_again_while_first_reads,
    paused_in,
)
from tests.support.domain import make_system
from tests.support.epias import PASSWORD, TICKET, USERNAME
from tests.support.job_states import (
    succeed_official_schedule_job,
    succeed_schedule_discovery_job,
)
from tests.support.official_schedule import stored_snapshot
from tests.support.plant_training import actual_snapshot_for
from tests.support.settlement_calibration import settlement

pytestmark = pytest.mark.django_db(transaction=True)

EIC = "40W0000000000014"
OTHER_EIC = "40W0000000000022"
REALTIME = EpiasPlant(71, EIC, "Realtime plant", "RT")
OTHER_REALTIME = EpiasPlant(73, EIC, "Alternative realtime plant", "RT2")
SETTLEMENT = EpiasPlant(911, EIC, "Settlement plant", "ST")
OTHER_SETTLEMENT = EpiasPlant(71, EIC, "Alternative settlement plant", "ST2")
WRONG_CODE = EpiasPlant(72, OTHER_EIC, "Unrelated plant", "Other")
LOOKUP_ACTOR = "refresh_market_directory"
NOW = datetime(2026, 12, 10, 13, tzinfo=UTC)
START = NOW.date() - timedelta(days=2)


@dataclass
class Directories:
    realtime: tuple[EpiasPlant, ...] = (REALTIME, WRONG_CODE)
    settlement: tuple[EpiasPlant, ...] = (SETTLEMENT, WRONG_CODE)
    on_realtime: Callable[[], None] | None = None
    error: EpiasError | None = None
    calls: list[str] = field(default_factory=list)

    def list_plants(self, *, deadline: float | None = None) -> tuple[EpiasPlant, ...]:
        assert not connection.in_atomic_block
        self.calls.append("realtime")
        if self.on_realtime is not None:
            self.on_realtime()
        if self.error is not None:
            raise self.error
        return self.realtime

    def list_settlement_plants(self, *, deadline: float | None = None) -> tuple[EpiasPlant, ...]:
        assert not connection.in_atomic_block
        self.calls.append("settlement")
        return self.settlement


@pytest.fixture
def directories(monkeypatch: pytest.MonkeyPatch) -> Directories:
    provider = Directories()
    if LOOKUP_ACTOR in register_actors(StubBroker()):
        monkeypatch.setattr(
            import_module("pyracast.metering.market_directory"),
            "get_epias_client",
            lambda: provider,
        )
    return provider


@dataclass(frozen=True)
class Workspace:
    member: User
    tenant: Tenant
    client: Client

    @property
    def sites(self) -> str:
        return f"/api/tenants/{self.tenant.pk}/sites/"

    def plant_url(self, plant: Plant) -> str:
        return f"/api/tenants/{self.tenant.pk}/regions/{plant.region_id}/plants/{plant.pk}/"


def workspace(name: str = "first") -> Workspace:
    member = User.objects.create_user(username=name, email=f"{name}@example.com")
    EmailAddress.objects.create(user=member, email=member.email, verified=True, primary=True)
    tenant = Tenant.objects.create(name=name)
    Membership.objects.create(user=member, tenant=tenant, role=WorkspaceRole.ADMIN)
    client = Client()
    client.force_login(member)
    return Workspace(member, tenant, client)


def submit(
    space: Workspace, eic: str = EIC, *, start: date = START, latitude: float = 40.2
) -> Plant:
    response = space.client.post(
        space.sites,
        {
            "name": "Declared plant",
            "latitude": latitude,
            "longitude": 29.2,
            "mount_card": "tracker",
            "dc_capacity_mw": 130,
            "permitted_power_mw": 100,
            "production_start": start,
            "eic": eic,
            "licence_choice": "licensed",
            "seller": "self",
            "site_equipment": "none",
        },
        content_type="application/json",
    )
    assert response.status_code == 201, response.content
    return Plant.objects.get(pk=response.json()["plant"]["id"])


def save(space: Workspace, plant: Plant, **changes: object) -> None:
    record = declaration(plant)
    assert record is not None
    response = space.client.put(
        space.plant_url(plant),
        {
            "name": plant.name,
            "expected_revision": plant.parameters_revision,
            "production_start": record.production_start,
            **changes,
        },
        content_type="application/json",
    )
    assert response.status_code == 200, response.content
    plant.refresh_from_db()


def propose(space: Workspace, plant: Plant, code: str) -> Any:
    url = f"{space.plant_url(plant)}code/"
    version = workspace_code_state(plant).version
    response = space.client.post(
        url,
        {"operation": "propose", "code": code, "expected_version": version},
        content_type="application/json",
    )
    assert response.status_code == 200, response.content
    plant.refresh_from_db()
    return response.json()


def withdraw(space: Workspace, plant: Plant, proposal_id: int | None = None) -> Any:
    url = f"{space.plant_url(plant)}code/"
    state = workspace_code_state(plant)
    pid = proposal_id if proposal_id is not None else current_lookup(plant).pk
    response = space.client.post(
        url,
        {"operation": "withdraw", "proposal_id": pid, "expected_version": state.version},
        content_type="application/json",
    )
    assert response.status_code == 200, response.content
    plant.refresh_from_db()
    return response.json()


def connect_workspace(space: Workspace, plant: Plant, proposal_id: int | None = None) -> Any:
    url = f"{space.plant_url(plant)}code/"
    state = workspace_code_state(plant)
    pid = proposal_id if proposal_id is not None else current_lookup(plant).pk
    response = space.client.post(
        url,
        {"operation": "connect", "proposal_id": pid, "expected_version": state.version},
        content_type="application/json",
    )
    assert response.status_code == 200, response.content
    accepted = response.json()["proposal"]
    assert accepted["state"] == "accepted"
    if not accepted["awaits_approval"]:
        reconcile(pid)
    plant.refresh_from_db()
    return response.json()


def remove_workspace(space: Workspace, plant: Plant) -> Any:
    url = f"{space.plant_url(plant)}code/"
    state = workspace_code_state(plant)
    assert isinstance(state.connection, LiveConnection)
    response = space.client.post(
        url,
        {
            "operation": "remove",
            "code": state.connection.code,
            "expected_version": state.version,
        },
        content_type="application/json",
    )
    assert response.status_code == 200, response.content
    plant.refresh_from_db()
    return response.json()


def confirm_console_connect(client: Client, plant: Plant, proposal_id: int | None = None) -> None:
    pid = proposal_id if proposal_id is not None else current_lookup(plant).pk
    response = client.post(
        plant_review(plant),
        {
            "action": "epias_connect_proposal",
            "epias-proposal_id": pid,
            "epias-expected_version": plant_code_state(plant).version,
        },
    )
    assert response.status_code == 302, response.content
    plant.refresh_from_db()


def lookups() -> Any:
    return PlantCodeProposal.objects


def current_lookup(plant: Plant) -> PlantCodeProposal:
    return PlantCodeProposal.objects.open().get(plant_id=plant.pk)


def plant_review(plant: Plant) -> str:
    return reverse("admin:workspace_plant", args=(plant.region_id,))


def approve(plant: Plant, client: Client) -> None:
    from pyracast.plants.models import PlantRegime, PlantRegimeEvidence

    if (
        PlantRegime.objects.filter(plant=plant).exists()
        and not PlantRegimeEvidence.objects.filter(plant=plant).exists()
    ):
        PlantRegimeEvidence.objects.create(
            plant=plant,
            kind="epdk_licence",
            reference="EIC-TEST",
            note="",
            checked_by=User.objects.filter(is_superuser=True).earliest("pk"),
            checked_at=NOW,
        )
    url = plant_review(plant)
    response = client.post(
        url, {**form_fields(client.get(url).content, "approve"), "action": "approve"}
    )
    assert response.status_code == 302, response.content
    plant.refresh_from_db()
    assert plant.current_configuration is not None
    assert plant.current_configuration.binding_id is None


class MeteringCycle:
    def __init__(self) -> None:
        self.broker = StubBroker()
        self.actors = register_actors(self.broker)

    def dispatch(self) -> None:
        result = dict(dispatcher.phases(self.actors, timezone.now()))["metering"]()
        assert result.error == ""

    def messages(self) -> list[Message[int]]:
        queue = self.broker.queues["epias"].queue
        return [
            message
            for data in queue
            if (message := Message.decode(data)).actor_name == LOOKUP_ACTOR
        ]

    def deliver(self, message: Message[int]) -> None:
        assert not message.kwargs
        (lookup_id,) = message.args
        actor: Actor[[int], None] = self.actors[LOOKUP_ACTOR]
        actor(lookup_id)

    def acquire(self) -> None:
        before = len(self.messages())
        self.dispatch()
        (message,) = self.messages()[before:]
        assert DirectoryRefresh.objects.filter(pk=message.args[0], status="pending").exists()
        self.deliver(message)

    def check(self, lookup_id: int) -> None:
        assert lookups().filter(pk=lookup_id).exists()
        for _ in range(3):
            before = len(self.messages())
            self.dispatch()
            if before == len(self.messages()):
                return
            (message,) = self.messages()[before:]
            self.deliver(message)
        pytest.fail("Directory work did not drain.")


def test_workspace_submission_commits_one_normalized_lookup_and_rolls_back_with_the_plant(
    monkeypatch: pytest.MonkeyPatch, directories: Directories
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    space = workspace()
    with transaction.atomic():
        discarded = submit(space, EIC.lower())
        assert not committed_elsewhere(lambda: Plant.objects.filter(pk=discarded.pk).exists())
        transaction.set_rollback(True)
    assert not Plant.objects.filter(pk=discarded.pk).exists()
    plant = submit(space, f" {EIC.lower()} ")

    response = space.client.get(space.sites)
    assert response.status_code == 200, response.content
    (site,) = response.json()["results"]
    assert site["plant"]["id"] == plant.pk
    assert "eic" not in site["plant"]["parameters"]
    assert site["plant"]["market_code"] is None
    assert directories.calls == []
    assert list(lookups().values_list("plant_id", "eic", "outcome")) == [(plant.pk, EIC, "pending")]
    assert plant.parameters_revision == 1


def test_identical_save_capacity_edit_and_duplicate_delivery_reuse_one_check(
    monkeypatch: pytest.MonkeyPatch, directories: Directories
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    space = workspace()
    plant = submit(space)
    lookup = current_lookup(plant)
    propose(space, plant, f" {EIC.lower()} ")
    response = space.client.post(
        f"{space.plant_url(plant)}capacity/",
        {
            "operation": "correct",
            "revision": 1,
            "entry": 1,
            "first_day": START,
            "dc_capacity_mw": 140,
            "export_limit_mw": 100,
            "inverter_station_count": None,
        },
        content_type="application/json",
    )
    assert response.status_code == 200, response.content
    plant.refresh_from_db()
    assert current_lookup(plant).pk == lookup.pk
    assert plant.parameters_revision == 1

    cycle = MeteringCycle()
    cycle.dispatch()
    cycle.dispatch()
    (message,) = cycle.messages()
    assert message.args == (DirectoryRefresh.objects.get(scope="realtime").pk,)
    assert directories.calls == []
    cycle.deliver(message)
    cycle.check(lookup.pk)
    finished = lookups().values().get(pk=lookup.pk)
    cycle.deliver(message)

    assert directories.calls == ["realtime", "settlement"]
    assert lookups().count() == 1
    assert lookups().values().get(pk=lookup.pk) == finished
    assert finished["outcome"] == "matched"


@pytest.mark.parametrize(
    "before_approval", [False, True], ids=["after-approval", "before-approval"]
)
def test_approval_uses_the_declared_lookup_without_a_second_directory_read(
    monkeypatch: pytest.MonkeyPatch, directories: Directories, before_approval: bool
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    plant = submit(workspace())
    admin, _ = verified_admin()
    lookup = current_lookup(plant)
    cycle = MeteringCycle()
    if before_approval:
        cycle.check(lookup.pk)
        assert not EpiasConnection.objects.filter(plant=plant).exists()
    previous_calls = list(directories.calls)
    approve(plant, admin)
    assert directories.calls == previous_calls
    assert current_lookup(plant).pk == lookup.pk
    if not before_approval:
        cycle.check(lookup.pk)
    cycle.dispatch()
    assert len(cycle.messages()) == 2
    assert directories.calls == ["realtime", "settlement"]


def test_empty_eic_then_settings_edits_resubmission_and_operator_write(
    monkeypatch: pytest.MonkeyPatch, directories: Directories
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    space = workspace()
    plant = submit(space, "")
    assert not lookups().exists()
    propose(space, plant, EIC)
    first = current_lookup(plant)
    _, operator = verified_admin()
    decide_review(operator, plant.region_id, "reject", reason="Check the declaration.")
    resubmit_region(
        Member(space.member),
        space.tenant.pk,
        plant.region_id,
        expected_revision=plant.region.revision,
    )
    plant.refresh_from_db()
    assert current_lookup(plant).pk == first.pk
    output = StringIO()
    call_command(
        "configure_plant",
        production_start=START,
        mounting_type="fixed",
        username=space.member.username,
        region_id=plant.region_id,
        plant_id=plant.pk,
        name=plant.name,
        eic=OTHER_EIC,
        replace_proposal=first.pk,
        code_version=workspace_code_state(plant).version,
        stdout=output,
    )
    plant.refresh_from_db()
    second = current_lookup(plant)
    assert (second.eic, second.outcome) == (OTHER_EIC, "pending")
    assert second.pk != first.pk
    withdraw(space, plant, second.pk)
    open_proposals = PlantCodeProposal.objects.open().filter(plant=plant)
    assert not open_proposals.exists()
    MeteringCycle().dispatch()
    assert directories.calls == []


def test_console_add_records_the_final_declaration_without_a_directory_read(
    monkeypatch: pytest.MonkeyPatch, directories: Directories
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    tenant = Tenant.objects.create(name="Console workspace")
    client, _ = verified_admin()
    response = client.post(
        f"/admin/workspaces/{tenant.pk}/plants/new/",
        {
            "name": "Console plant",
            "latitude": "41.0082",
            "longitude": "28.9784",
            "mount_card": "ground_fixed",
            "direction": "south",
            "dc_capacity_mw": "130",
            "permitted_power_mw": "100",
            "production_start": START.isoformat(),
            "eic": f" {EIC.lower()} ",
            "licence_choice": "licensed",
            "seller": "self",
            "site_equipment": "none",
        },
    )
    assert response.status_code == 302, response.content
    plant = Plant.objects.get(region__tenant=tenant)
    assert client.get(plant_review(plant)).status_code == 200
    lookup = current_lookup(plant)
    assert (lookup.eic, lookup.outcome) == (EIC, "pending")
    assert directories.calls == []


def evidence(lookup: Any) -> tuple[Any, ...]:
    return (
        lookup.pk,
        lookup.outcome,
        lookup.provider_plant_id,
        lookup.settlement_plant_id,
        lookup.epias_name,
        lookup.candidates,
        lookup.requested_at,
        lookup.looked_up_at,
        lookup.available_at,
    )


@pytest.mark.parametrize(
    (
        "realtime",
        "settlement",
        "identity",
        "candidates",
        "calls",
        "fails",
    ),
    [
        pytest.param(
            (), (), ("not_found", None, None, ""), [], ["realtime"], False, id="no-realtime"
        ),
        pytest.param(
            (REALTIME,),
            (),
            ("matched", 71, None, REALTIME.name),
            [],
            ["realtime", "settlement"],
            False,
            id="no-settlement",
        ),
        pytest.param(
            (REALTIME,),
            (SETTLEMENT,),
            ("matched", 71, 911, REALTIME.name),
            [],
            ["realtime", "settlement"],
            False,
            id="unique",
        ),
        pytest.param(
            (REALTIME, OTHER_REALTIME),
            (SETTLEMENT,),
            ("ambiguous", None, None, ""),
            [("realtime", 71, REALTIME.name), ("realtime", 73, OTHER_REALTIME.name)],
            ["realtime"],
            False,
            id="multiple-realtime",
        ),
        pytest.param(
            (REALTIME,),
            (SETTLEMENT, OTHER_SETTLEMENT),
            ("ambiguous", 71, None, REALTIME.name),
            [("settlement", 71, OTHER_SETTLEMENT.name), ("settlement", 911, SETTLEMENT.name)],
            ["realtime", "settlement"],
            False,
            id="multiple-settlement",
        ),
        pytest.param(
            (), (), ("pending", None, None, ""), [], ["realtime"], True, id="terminal-refusal"
        ),
    ],
)
def test_lookup_keeps_namespace_evidence_and_renames_keep_the_terminal_outcome(
    monkeypatch: pytest.MonkeyPatch,
    directories: Directories,
    realtime: tuple[EpiasPlant, ...],
    settlement: tuple[EpiasPlant, ...],
    identity: tuple[str, int | None, int | None, str],
    candidates: list[tuple[str, int, str]],
    calls: list[str],
    fails: bool,
) -> None:
    moment = NOW
    monkeypatch.setattr(timezone, "now", lambda: moment)
    directories.realtime = (*realtime, WRONG_CODE)
    directories.settlement = (*settlement, WRONG_CODE)
    if fails:
        directories.error = EpiasError("invalid_epias_schema", retryable=False)
    space = workspace()
    plant = submit(space)
    cycle = MeteringCycle()
    cycle.check(current_lookup(plant).pk)
    finished = current_lookup(plant)

    assert (
        finished.outcome,
        finished.provider_plant_id,
        finished.settlement_plant_id,
        finished.epias_name,
    ) == identity
    assert (
        sorted((row["directory"], row["id"], row["name"]) for row in finished.candidates)
        == candidates
    )
    assert DirectoryRefresh.objects.get(scope="realtime").attempts == 1
    assert finished.looked_up_at == (None if fails else NOW)

    moment += timedelta(minutes=50)
    save(space, plant, name="Renamed plant")
    cycle.dispatch()
    assert plant.parameters_revision == 2
    assert evidence(current_lookup(plant)) == evidence(finished)
    assert directories.calls == calls
    assert len(cycle.messages()) == len(calls)


def test_rename_committed_during_directory_read_preserves_the_inflight_lookup(
    monkeypatch: pytest.MonkeyPatch, directories: Directories
) -> None:
    moment = NOW
    monkeypatch.setattr(timezone, "now", lambda: moment)
    space = workspace()
    plant = submit(space)
    lookup = current_lookup(plant)
    cycle = MeteringCycle()
    cycle.dispatch()
    (message,) = cycle.messages()
    assert message.args == (DirectoryRefresh.objects.get(scope="realtime").pk,)
    claimed: list[tuple[Any, Any, int, datetime]] = []

    def rename() -> None:
        nonlocal moment
        running = DirectoryRefresh.objects.get(pk=message.args[0])
        moment += timedelta(seconds=5)
        committed_elsewhere(lambda: save(space, plant, name="While reading"))
        kept = DirectoryRefresh.objects.get(pk=message.args[0])
        claimed.append((kept.lease_token, kept.lease_expires_at, kept.attempts, kept.available_at))
        assert (
            kept.pk,
            kept.lease_token,
            kept.lease_expires_at,
            kept.attempts,
            kept.available_at,
        ) == (
            running.pk,
            running.lease_token,
            running.lease_expires_at,
            running.attempts,
            running.available_at,
        )
        assert kept.lease_token is not None

    directories.on_realtime = rename
    cycle.deliver(message)
    cycle.deliver(message)
    cycle.check(lookup.pk)

    result = current_lookup(plant)
    assert (result.pk, result.outcome) == (lookup.pk, "matched")
    assert DirectoryRefresh.objects.get(scope="realtime").attempts == 1
    assert result.looked_up_at == moment
    assert not DirectoryRefresh.objects.filter(lease_token__isnull=False).exists()
    assert len(claimed) == 1
    assert directories.calls == ["realtime", "settlement"]


@pytest.mark.parametrize("restore_original", [False, True], ids=["replaced", "A-B-A"])
def test_a_response_from_the_replaced_declaration_cannot_finish_the_new_one(
    monkeypatch: pytest.MonkeyPatch, directories: Directories, restore_original: bool
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    space = workspace()
    plant = submit(space)
    first = current_lookup(plant)
    replacement: list[int] = []
    cycle = MeteringCycle()
    cycle.dispatch()
    (old_message,) = cycle.messages()

    def change() -> None:
        def replace_declaration() -> None:
            propose(space, plant, OTHER_EIC)
            replacement.append(current_lookup(plant).pk)
            if restore_original:
                propose(space, plant, EIC)
                replacement.append(current_lookup(plant).pk)

        committed_elsewhere(replace_declaration)

    directories.on_realtime = change
    cycle.deliver(old_message)
    cycle.deliver(old_message)
    current = current_lookup(plant)
    expected_eic = EIC if restore_original else OTHER_EIC
    assert len({first.pk, *replacement}) == len(replacement) + 1
    assert current.pk == replacement[-1]
    assert (
        current.eic,
        current.outcome,
        current.provider_plant_id,
        current.realtime_edition_id,
    ) == (
        expected_eic,
        "pending",
        None,
        None,
    )
    assert current.looked_up_at is None
    assert not EpiasConnection.objects.filter(plant=plant).exists()
    assert directories.calls.count("realtime") == 1
    directories.on_realtime = None
    directories.realtime = (EpiasPlant(92, expected_eic, "Fresh evidence", "Fresh"),)
    request_directory_refresh([DirectoryScope.REALTIME], NOW)
    cycle.check(current.pk)
    assert (current_lookup(plant).provider_plant_id, current_lookup(plant).epias_name) == (
        92,
        "Fresh evidence",
    )


def test_platform_retries_failed_downloads_without_rewriting_the_request(
    monkeypatch: pytest.MonkeyPatch, directories: Directories
) -> None:
    moment = NOW
    monkeypatch.setattr(timezone, "now", lambda: moment)
    monkeypatch.setattr(Clock, "elapsed", lambda _clock: 0.0)
    directories.error = EpiasError(
        "epias_request_failed", call=EpiasCall.PLANT_LIST, transport="timeout"
    )
    plant = submit(workspace())
    lookup = current_lookup(plant)
    cycle = MeteringCycle()
    for attempt in range(1, 6):
        cycle.check(lookup.pk)
        retry = DirectoryRefresh.objects.get()
        assert retry.attempts == attempt
        assert current_lookup(plant).outcome == "pending"
        assert current_lookup(plant).requested_at == NOW
        if attempt == 5:
            break
        assert retry.status == "pending"
        assert retry.available_at == moment + timedelta(minutes=8 if attempt == 4 else 5)
        moment = retry.available_at - timedelta(seconds=1)
        cycle.dispatch()
        assert len(cycle.messages()) == attempt
        moment = retry.available_at
    assert retry.status == "failed"
    assert directories.calls == ["realtime"] * 5
    moment += timedelta(hours=1) - timedelta(seconds=1)
    cycle.dispatch()
    assert len(cycle.messages()) == 5
    moment += timedelta(seconds=1)
    directories.error = None
    cycle.check(lookup.pk)
    assert current_lookup(plant).outcome == "matched"
    assert directories.calls == ["realtime"] * 6 + ["settlement"]


def reconcile(lookup_id: int) -> None:
    onboarding = import_module("pyracast.orchestration.onboarding")
    onboarding.reconcile_eic_lookup(lookup_id)


def approval_artifacts() -> tuple[set[int], set[int], set[int]]:
    return (
        set(ForecastIssuance.objects.values_list("pk", flat=True)),
        set(NotificationDelivery.objects.values_list("pk", flat=True)),
        set(
            OutboundMail.objects.filter(kind=OutboundMailKind.PLANT_APPROVED).values_list(
                "pk", flat=True
            )
        ),
    )


def queue_connection(
    client: Client,
    plant: Plant,
    *,
    action: str = "epias_connect",
    provider_plant_id: int = REALTIME.id,
    settlement_plant_id: int | str = "",
) -> None:
    open_proposal = PlantCodeProposal.objects.open().filter(plant_id=plant.pk).first()
    payload: dict[str, object] = {
        "action": action,
        "epias-provider_plant_id": provider_plant_id,
        "epias-settlement_plant_id": settlement_plant_id,
        "epias-expected_version": plant_code_state(plant).version,
    }
    if action == "epias_connect" and open_proposal is not None:
        payload["epias-proposal_id"] = open_proposal.pk
    response = client.post(plant_review(plant), payload)
    assert response.status_code == 302, response.content


@pytest.mark.parametrize("role", ["administrator", "viewer", "support", "no-authority"])
def test_meter_commands_reject_non_platform_authority_before_accessing_the_plant(
    directories: Directories, role: str
) -> None:
    space = workspace()
    access: Member | Support | None
    if role == "support":
        _, operator = verified_admin()
        access = Support(
            SupportVisit.objects.create(
                user=operator,
                tenant_id=space.tenant.pk,
                workspace=space.tenant.name,
                reason="Review production readings",
                session_digest="a" * 64,
                started_at=NOW,
                ends_at=NOW + timedelta(minutes=10),
            ),
            VisitAct("POST", "regions/plants", None),
        )
    elif role == "no-authority":
        access = None
    else:
        role_value = WorkspaceRole.VIEWER if role == "viewer" else WorkspaceRole.ADMIN
        Membership.objects.filter(user=space.member).update(role=role_value)
        access = Member(space.member)

    meter = import_module("pyracast.metering.operations")
    with CaptureQueriesContext(connection) as queries:
        with pytest.raises(PermissionDenied):
            meter.connect_epias(
                -1,
                access=cast(Platform, access),
                provider_plant_id=REALTIME.id,
                expected_version="stale",
            )
        with pytest.raises(PermissionDenied):
            meter.disconnect_epias(-1, access=cast(Platform, access), expected_version="stale")
        with pytest.raises(PermissionDenied):
            meter.retry_eic_lookup(
                -1, access=cast(Platform, access), proposal_id=1, expected_version="stale"
            )

    assert len(queries) == 0
    assert directories.calls == []


def test_two_reconcilers_connect_one_approved_plant_without_a_weather_site(
    monkeypatch: pytest.MonkeyPatch, directories: Directories
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    space = workspace()
    plant = submit(space)
    admin, _ = verified_admin()
    lookup = current_lookup(plant)
    cycle = MeteringCycle()
    cycle.check(lookup.pk)
    assert directories.calls == ["realtime", "settlement"]
    connect_workspace(space, plant, lookup.pk)
    approve(plant, admin)
    before = approval_artifacts()
    assert len(before[2]) == 1

    behind_open_transaction(lambda: reconcile(lookup.pk), lambda: reconcile(lookup.pk))

    linked = EpiasConnection.objects.get(plant=plant)
    assert (linked.enabled, linked.revision, linked.connected_by_id) == (True, 1, None)
    assert (linked.eic, linked.provider_plant_id, linked.settlement_plant_id) == (EIC, 71, 911)
    revision = EpiasConnectionRevision.objects.get(connection=linked)
    assert (revision.revision, revision.eic, revision.provider_plant_id) == (1, EIC, 71)
    event = PlantEvent.objects.get(plant=plant, action="epias_connected")
    assert event.actor_id is None
    assert event.details["origin"] == "system"
    jobs = EpiasCollectionJob.objects.filter(connection=linked)
    assert list(
        jobs.order_by("target_date").values_list(
            "connection_revision", "configuration_id", "target_date", "status"
        )
    ) == [
        (1, plant.current_configuration_id, day, "pending")
        for day in (START, START + timedelta(days=1))
    ]
    assert jobs.values("scheduled_for").distinct().count() == 1
    assert directories.calls == ["realtime", "settlement"]
    assert PlantCodeProposal.objects.get(pk=lookup.pk).resolution == "connected"
    assert not CalibrationRun.objects.filter(plant=plant).exists()
    assert approval_artifacts() == before


def reserved_lookup(monkeypatch: pytest.MonkeyPatch) -> tuple[Plant, Any, MeteringCycle]:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    plant = submit(workspace())
    admin, _ = verified_admin()
    approve(plant, admin)
    lookup = current_lookup(plant)
    cycle = MeteringCycle()
    cycle.dispatch()
    account = MarketAccount.objects.get(pk=1)
    assert (account.kind, account.work_id) == (
        LOOKUP_ACTOR,
        DirectoryRefresh.objects.get(scope="realtime").pk,
    )
    return plant, lookup, cycle


def permit() -> tuple[Any, ...]:
    account = MarketAccount.objects.get(pk=1)
    return account.kind, account.work_id, account.lease_token, account.reserved_until


def test_a_second_delivery_of_a_lookup_in_flight_reads_and_changes_nothing(
    monkeypatch: pytest.MonkeyPatch,
    directories: Directories,
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    plant, lookup, cycle = reserved_lookup(monkeypatch)
    (message,) = cycle.messages()
    assert message.args == (DirectoryRefresh.objects.get(scope="realtime").pk,)
    first_read = FirstRead()
    directories.on_realtime = first_read.wait_if_first

    def state() -> tuple[Any, ...]:
        return (
            list(directories.calls),
            evidence(current_lookup(plant)),
            DirectoryRefresh.objects.get(scope="realtime").lease_token,
            permit(),
            lookups().values().get(pk=lookup.pk),
            MarketAccount.objects.values().get(pk=1),
        )

    calls, held, token, account, *_rows = delivered_again_while_first_reads(
        first_read, lambda: cycle.deliver(message), state
    )

    assert calls == ["realtime"]
    assert held[6] == NOW
    assert token is not None
    assert account == (LOOKUP_ACTOR, DirectoryRefresh.objects.get(scope="realtime").pk, token, None)
    cycle.check(lookup.pk)
    assert directories.calls == ["realtime", "settlement"]
    assert first_read.count == 1
    result = current_lookup(plant)
    assert evidence(result) == (
        lookup.pk,
        "matched",
        REALTIME.id,
        SETTLEMENT.id,
        REALTIME.name,
        [],
        NOW,
        NOW,
        lookup.available_at,
    )
    assert not DirectoryRefresh.objects.filter(lease_token__isnull=False).exists()
    assert lookups().filter(plant_id=plant.pk).count() == 1
    assert permit() == ("", None, None, None)
    assert not [record for record in pyracast_logs.records if record.levelno >= logging.ERROR]


def test_two_simultaneous_claims_of_a_reserved_lookup_admit_one(
    monkeypatch: pytest.MonkeyPatch, directories: Directories
) -> None:
    reserved_lookup(monkeypatch)

    winner, loser = behind_open_transaction(
        lambda: meter_lookup._claim(
            DirectoryRefresh.objects.get().pk, Clock(NOW), require_reservation=True
        ),
        lambda: meter_lookup._claim(
            DirectoryRefresh.objects.get().pk, Clock(NOW), require_reservation=True
        ),
        expect_waiter="returns",
    )

    assert winner is not None
    assert loser is None
    assert permit()[:3] == (
        LOOKUP_ACTOR,
        DirectoryRefresh.objects.get(scope="realtime").pk,
        winner.token,
    )
    assert DirectoryRefresh.objects.get().attempts == 1
    assert directories.calls == []


@pytest.mark.parametrize("source", ["meter", "import"])
def test_automatic_calibration_has_no_requester_even_with_human_recorded_readings(
    monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    system = make_system(approved=True)
    first = date(2026, 11, 1)
    last = date(2026, 11, 7)
    plant = create_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(name="Bound plant", production_start=first),
        Values(100, 130, first),
    )
    configuration = plant.current_configuration
    assert configuration is not None
    assert configuration.binding_id == system.binding.pk
    measurements: set[int] = set()
    automatic: CalibrationRun | None
    if source == "import":
        add_days(system, plant, 1, 7)
        assert ProductionObservation.objects.filter(plant=plant).exists()
        automatic = CalibrationRun.objects.get(plant=plant)
    else:
        linked = legacy_connection(plant, system.admin)
        for offset in range(7):
            day = first + timedelta(days=offset)
            actual_snapshot_for(system, day)
            reading = settlement(
                linked, configuration, day, identity={"id": SETTLEMENT.id, "eic": EIC}
            )
            measurements.add(reading.pk)
        assert not ProductionObservation.objects.filter(plant=plant).exists()
        automatic = prepare_calibration(plant.pk)

    assert automatic is not None
    assert automatic.requested_by_id is None
    assert automatic.binding_id == system.binding.pk
    assert (automatic.window_start, automatic.window_end) == (first, last)
    assert set(automatic.production_snapshot_ids) == measurements
    scheduled = PlantEvent.objects.get(plant=plant, action="calibration_scheduled")
    assert scheduled.actor_id is None

    CalibrationRun.objects.filter(pk=automatic.pk).update(status="superseded", completed_at=NOW)
    call_command(
        "calibrate_plant",
        username=system.admin.username,
        plant_id=plant.pk,
        configuration_id=configuration.pk,
        start_date=first.isoformat(),
        end_date=last.isoformat(),
        stdout=StringIO(),
    )
    manual = CalibrationRun.objects.exclude(pk=automatic.pk).get(plant=plant)
    requested = PlantEvent.objects.get(plant=plant, action="calibration_requested")
    assert (manual.requested_by_id, requested.actor_id) == (system.admin.pk, system.admin.pk)


def test_the_first_activation_holds_the_code_without_changing_another_match(
    monkeypatch: pytest.MonkeyPatch, directories: Directories
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    applicant = workspace("first")
    first = submit(applicant, start=NOW.date() - timedelta(days=40))
    cycle = MeteringCycle()
    first_lookup = current_lookup(first)
    cycle.check(first_lookup.pk)
    second = submit(workspace("second"))
    second_lookup = current_lookup(second)
    cycle.check(second_lookup.pk)
    admin, _ = verified_admin()
    approve(first, admin)
    approve(second, admin)
    before = approval_artifacts()

    first_state = plant_code_state(first).proposal
    second_state = plant_code_state(second).proposal
    assert isinstance(first_state, FoundProposal)
    assert isinstance(second_state, FoundProposal)
    assert first_state.registered_name == second_state.registered_name == REALTIME.name

    reconcile(first_lookup.pk)
    reconcile(second_lookup.pk)
    assert not EpiasConnection.objects.filter(enabled=True, eic=EIC).exists()
    assert directories.calls == ["realtime", "settlement"]

    review_html = admin.get(plant_review(first)).content.decode()
    assert "EIC also declared for:" not in review_html
    assert f"EIC matched: {REALTIME.name}" in review_html
    assert 'name="action" value="epias_connect_proposal"' not in review_html

    connect_workspace(applicant, first, first_lookup.pk)
    assert plant_code_state(second).proposal == second_state
    before_refusal = list(directories.calls)
    linked = EpiasConnection.objects.get(enabled=True, eic=EIC)
    assert linked.plant_id == first.pk
    assert (linked.provider_plant_id, linked.settlement_plant_id) == (
        REALTIME.id,
        SETTLEMENT.id,
    )
    assert linked.connected_by_id is None
    event = PlantEvent.objects.get(plant=first, action="epias_connected")
    assert (event.actor_id, event.details["origin"]) == (None, "system")
    changed = PlantEvent.objects.get(plant=first, action="plant_code_changed")
    assert (changed.details["accepted_by"], changed.details["accepted_origin"]) == (
        applicant.member.pk,
        "workspace",
    )
    assert EpiasConnectionRevision.objects.filter(connection=linked).count() == 1
    jobs = EpiasCollectionJob.objects.filter(connection=linked, connection_revision=1)
    assert set(
        jobs.filter(source_kind="realtime_generation").values_list("provider_plant__id", flat=True)
    ) == {REALTIME.id}
    assert set(
        jobs.filter(source_kind="settlement_injection").values_list("provider_plant__id", flat=True)
    ) == {SETTLEMENT.id}

    for payload in (
        {
            "action": "epias_connect_proposal",
            "epias-proposal_id": second_lookup.pk,
            "epias-expected_version": plant_code_state(second).version,
        },
        {
            "action": "epias_connect",
            "epias-provider_plant_id": REALTIME.id,
            "epias-proposal_id": second_lookup.pk,
            "epias-expected_version": plant_code_state(second).version,
        },
    ):
        response = admin.post(plant_review(second), payload)
        assert response.status_code == 400, response.content
        assert "This code change is made in an editing support visit." in response.content.decode()
    assert directories.calls == before_refusal
    reconcile(second_lookup.pk)
    assert not EpiasConnection.objects.filter(plant=second).exists()
    assert approval_artifacts() == before


def test_platform_selects_ambiguous_settlement_candidate_and_refuses_other_workspace(
    monkeypatch: pytest.MonkeyPatch, directories: Directories
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    first = submit(workspace("first-amb"), start=NOW.date() - timedelta(days=40))
    cycle = MeteringCycle()
    first_lookup = current_lookup(first)
    directories.settlement = (SETTLEMENT, OTHER_SETTLEMENT)
    cycle.check(first_lookup.pk)
    second = submit(workspace("second-amb"))
    second_lookup = current_lookup(second)
    cycle.check(second_lookup.pk)
    admin, operator = verified_admin()
    approve(first, admin)
    approve(second, admin)
    before = approval_artifacts()

    directories.settlement = (SETTLEMENT, OTHER_SETTLEMENT)
    for _ in range(2):
        queue_connection(admin, first, settlement_plant_id=OTHER_SETTLEMENT.id)
    assert directories.calls == ["realtime", "settlement"]
    cycle.check(first_lookup.pk)
    directories.settlement = (OTHER_SETTLEMENT,)
    request_directory_refresh([DirectoryScope.SETTLEMENT], NOW)
    cycle.check(second_lookup.pk)
    assert current_lookup(second).outcome == "matched"
    confirm_console_connect(admin, first, first_lookup.pk)
    before_refusal = list(directories.calls)
    linked = EpiasConnection.objects.get(enabled=True, eic=EIC)
    assert linked.plant_id == first.pk
    assert (linked.provider_plant_id, linked.settlement_plant_id) == (
        REALTIME.id,
        OTHER_SETTLEMENT.id,
    )
    assert linked.connected_by_id == operator.pk
    jobs = EpiasCollectionJob.objects.filter(connection=linked, connection_revision=1)
    assert set(
        jobs.filter(source_kind="settlement_injection").values_list("provider_plant__id", flat=True)
    ) == {OTHER_SETTLEMENT.id}

    response = admin.post(
        plant_review(second),
        {
            "action": "epias_connect_proposal",
            "epias-proposal_id": second_lookup.pk,
            "epias-expected_version": plant_code_state(second).version,
        },
    )
    assert response.status_code == 400, response.content
    assert "This code change is made in an editing support visit." in response.content.decode()
    assert directories.calls == before_refusal
    reconcile(second_lookup.pk)
    assert not EpiasConnection.objects.filter(plant=second).exists()
    assert approval_artifacts() == before


@pytest.mark.parametrize("revoked_at", ["before-claim", "during-http", "withdrawn-during-http"])
def test_a_queued_platform_choice_cannot_finish_after_authority_or_proposal_changes(
    monkeypatch: pytest.MonkeyPatch, directories: Directories, revoked_at: str
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    space = workspace()
    plant = submit(space)
    admin, operator = verified_admin()
    approve(plant, admin)
    lookup = current_lookup(plant)
    PlantCodeProposal.objects.filter(pk=lookup.pk).update(outcome="not_found", looked_up_at=NOW)
    queue_connection(admin, plant)
    assert directories.calls == []
    cycle = MeteringCycle()
    cycle.dispatch()
    (message,) = cycle.messages()
    assert message.args == (DirectoryRefresh.objects.get(scope="realtime").pk,)

    def change() -> None:
        if revoked_at == "withdrawn-during-http":
            committed_elsewhere(lambda: withdraw(space, plant, lookup.pk))
        else:
            committed_elsewhere(
                lambda: User.objects.filter(pk=operator.pk).update(is_superuser=False)
            )

    if revoked_at == "before-claim":
        change()
    else:
        directories.on_realtime = change
    cycle.deliver(message)
    cycle.deliver(message)

    assert directories.calls == ["realtime"]
    directory_reconcile.reconcile_market_directory(NOW)
    assert not EicVerification.objects.filter(lookup=lookup).exists()
    assert not PlantCodeProposal.objects.filter(pk=lookup.pk, operator_verified=True).exists()
    assert not EpiasConnection.objects.filter(plant=plant).exists()
    assert not PlantEvent.objects.filter(plant=plant, action="epias_connected").exists()
    assert not EpiasCollectionJob.objects.filter(connection__plant=plant).exists()


@pytest.mark.parametrize("realtime_changed", [False, True])
def test_disconnect_is_held_across_cycles_and_renames_until_verified_reconnect(
    monkeypatch: pytest.MonkeyPatch, directories: Directories, realtime_changed: bool
) -> None:
    moment = NOW
    monkeypatch.setattr(timezone, "now", lambda: moment)
    space = workspace()
    plant = submit(space)
    admin, operator = verified_admin()
    approve(plant, admin)
    artifacts = approval_artifacts()
    lookup = current_lookup(plant)
    cycle = MeteringCycle()
    cycle.check(lookup.pk)
    connect_workspace(space, plant, lookup.pk)
    linked = EpiasConnection.objects.get(plant=plant)
    response = admin.post(
        plant_review(plant),
        {
            "action": "epias_disconnect",
            "epias-expected_version": plant_code_state(plant).version,
        },
    )
    assert response.status_code == 302, response.content
    linked.refresh_from_db()
    assert not linked.enabled
    assert linked.disconnected_by_id == operator.pk
    event = PlantEvent.objects.get(plant=plant, action="epias_disconnected")
    assert (event.actor_id, event.details["origin"], event.details["cause"]) == (
        operator.pk,
        "platform",
        "operator",
    )
    assert set(
        EpiasCollectionJob.objects.filter(connection=linked).values_list("status", flat=True)
    ) == {"superseded"}
    assert not connect_accepted_proposal(lookup.pk)
    save(space, plant, name="Still disconnected")
    for _ in range(3):
        cycle.dispatch()
        moment += timedelta(minutes=1)
    linked.refresh_from_db()
    assert not linked.enabled
    assert linked.disconnected_by_id == operator.pk
    open_proposals = PlantCodeProposal.objects.open().filter(plant=plant)
    assert not open_proposals.exists()
    assert directories.calls == ["realtime", "settlement"]

    if realtime_changed:
        directories.realtime = (OTHER_REALTIME, WRONG_CODE)
        request_directory_refresh([DirectoryScope.REALTIME], moment)
        cycle.acquire()
        unreviewed = admin.post(
            plant_review(plant),
            {
                "action": "epias_connect",
                "epias-provider_plant_id": OTHER_REALTIME.id,
                "epias-expected_version": plant_code_state(plant).version,
            },
        )
        assert unreviewed.status_code == 400, unreviewed.content
    queue_connection(admin, plant, action="epias_reconnect")
    assert directories.calls == ["realtime", "settlement"] + (
        ["realtime"] if realtime_changed else []
    )
    recheck = current_lookup(plant)
    cycle.check(recheck.pk)
    if realtime_changed:
        linked.refresh_from_db()
        assert (linked.enabled, linked.provider_plant_id) == (False, REALTIME.id)
        page = admin.get(plant_review(plant))
        assert b'value="epias_connect_proposal"' in page.content
        assert OTHER_REALTIME.name.encode() in page.content
        assert str(OTHER_REALTIME.id).encode() in page.content
    confirm_console_connect(admin, plant, recheck.pk)
    reconnected = EpiasConnection.objects.get(pk=linked.pk)
    assert (reconnected.enabled, reconnected.revision, reconnected.disconnected_by_id) == (
        True,
        2,
        None,
    )
    assert reconnected.provider_plant_id == (OTHER_REALTIME.id if realtime_changed else REALTIME.id)
    assert list(
        PlantEvent.objects.filter(plant=plant, action="epias_connected")
        .order_by("pk")
        .values_list("actor_id", "details__origin")
    ) == [(None, "system"), (operator.pk, "platform")]
    assert approval_artifacts() == artifacts


@pytest.mark.parametrize("trashed_before_upgrade", [False, True])
def test_legacy_blank_reconnect_verifies_the_held_feed_without_changing_its_declaration(
    monkeypatch: pytest.MonkeyPatch, directories: Directories, trashed_before_upgrade: bool
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    space = workspace()
    plant = submit(space, "")
    admin, operator = verified_admin()
    approve(plant, admin)
    linked = legacy_connection(plant, operator)
    EpiasConnection.objects.filter(pk=linked.pk).update(
        enabled=False,
        reconnect_required=True,
        disconnect_cause="operator",
        disconnected_by=operator,
    )
    member = Member(space.member)
    if trashed_before_upgrade:
        type(plant.region).objects.filter(pk=plant.region_id).update(deleted_at=NOW)
    else:
        trash_region(member, space.tenant.pk, plant.region_id)
    restore_region(member, space.tenant.pk, plant.region_id)
    cycle = MeteringCycle()

    for _ in range(3):
        cycle.dispatch()
    assert not cycle.messages()
    assert not lookups().filter(plant=plant).exists()
    if not trashed_before_upgrade:
        linked.refresh_from_db()
        assert (linked.enabled, linked.reconnect_required, linked.disconnect_cause) == (
            False,
            True,
            "operator",
        )
    page = admin.get(plant_review(plant))
    assert b"Disconnected" in page.content
    assert b'value="epias_reconnect"' in page.content
    queue_connection(admin, plant, action="epias_reconnect")
    queue_connection(admin, plant, action="epias_reconnect")
    assert directories.calls == []
    lookup = current_lookup(plant)
    cycle.check(lookup.pk)
    cycle.deliver(cycle.messages()[-1])
    confirm_console_connect(admin, plant, lookup.pk)

    linked.refresh_from_db()
    assert (linked.enabled, linked.revision, linked.connected_by_id) == (True, 2, operator.pk)
    event = PlantEvent.objects.get(plant=plant, action="epias_connected")
    assert (event.actor_id, event.details["origin"]) == (operator.pk, "platform")
    assert directories.calls == ["realtime", "settlement"]
    assert EpiasCollectionJob.objects.filter(connection=linked, status="pending").exists()


def test_restoring_a_blank_declaration_keeps_discovery_retired_and_honors_retry_after(
    monkeypatch: pytest.MonkeyPatch, directories: Directories
) -> None:
    moment = NOW
    monkeypatch.setattr(timezone, "now", lambda: moment)
    monkeypatch.setattr(Clock, "elapsed", lambda _clock: 0)
    space = workspace()
    plant = submit(space, "")
    admin, operator = verified_admin()
    approve(plant, admin)
    meter = legacy_connection(plant, operator)
    retired = ScheduleDiscoveryJob.objects.create(
        connection_revision=EpiasConnectionRevision.objects.get(connection=meter),
        available_at=moment,
        attempts=2,
    )
    calls: list[int] = []

    def discover(connection_id: int, revision: int, **_kwargs: object) -> object:
        assert connection_id == meter.pk
        calls.append(revision)
        if revision == 1:
            trash_region(Member(space.member), space.tenant.pk, plant.region_id)
            raise EpiasError("epias_request_failed", http_status=429, retry_after_seconds=5)
        return object()

    monkeypatch.setattr(official_schedules, "discover_official_schedule_mapping", discover)
    assert not run_official_schedule_discovery(retired.pk, now=moment)
    resume = moment + timedelta(seconds=30)
    retired.refresh_from_db()
    assert (retired.status, retired.attempts) == (EpiasJobStatus.SUPERSEDED, 2)
    assert retired.provider_pause_until == resume
    assert retired.available_at == moment + timedelta(hours=1)
    restore_region(Member(space.member), space.tenant.pk, plant.region_id)
    # Bin released the connection; restore proposes EIC again and pauses until Retry-After.
    restored = current_lookup(plant)
    assert restored.eic == EIC
    cycle = MeteringCycle()
    moment = resume - timedelta(microseconds=1)
    cycle.dispatch()
    assert cycle.broker.queues["epias"].empty()
    assert not run_official_schedule_discovery(retired.pk, now=moment)
    assert calls == [1]
    assert directories.calls == []

    moment = resume
    cycle.check(restored.pk)
    assert directories.calls == ["realtime", "settlement"]
    connect_workspace(space, plant, restored.pk)
    cycle.dispatch()
    replacement = ScheduleDiscoveryJob.objects.get(
        connection_revision__connection=meter, connection_revision__revision=2
    )
    assert replacement.dispatched_at == resume
    assert run_official_schedule_discovery(replacement.pk, now=moment)
    assert not run_official_schedule_discovery(replacement.pk, now=moment)
    assert calls == [1, 2]
    retired.refresh_from_db()
    assert (retired.status, retired.attempts) == (EpiasJobStatus.SUPERSEDED, 2)


def test_platform_verification_waits_for_the_provider_without_another_confirmation(
    monkeypatch: pytest.MonkeyPatch, directories: Directories
) -> None:
    moment = NOW
    monkeypatch.setattr(timezone, "now", lambda: moment)
    chosen = submit(workspace("operator-choice"))
    admin, operator = verified_admin()
    approve(chosen, admin)
    cycle = MeteringCycle()
    directories.realtime = (WRONG_CODE,)
    lookup = current_lookup(chosen)
    cycle.check(lookup.pk)
    assert current_lookup(chosen).outcome == "not_found"

    moment += timedelta(hours=6)
    blocked = submit(workspace("paused-directory"), OTHER_EIC)
    directories.error = EpiasError(
        "epias_request_failed", retry_after_seconds=1020, http_status=429, call=EpiasCall.PLANT_LIST
    )
    cycle.check(current_lookup(blocked).pk)
    admin, operator = verified_admin()
    queue_connection(admin, chosen)
    queue_connection(admin, chosen)
    moment += timedelta(minutes=16)
    cycle.dispatch()
    assert len(cycle.messages()) == 2
    assert directories.calls == ["realtime", "realtime"]
    assert not EpiasConnection.objects.filter(plant=chosen).exists()

    pause = MarketAccount.objects.get(pk=1).provider_pause_until
    assert pause is not None
    assert pause >= moment + timedelta(minutes=1)
    moment = pause
    directories.error = None
    directories.realtime = (REALTIME, WRONG_CODE)
    cycle.check(lookup.pk)
    assert current_lookup(chosen).operator_verified, (directories.calls, plant_code_state(chosen))
    confirm_console_connect(admin, chosen, lookup.pk)

    owner = EpiasConnection.objects.get(plant=chosen)
    assert (owner.enabled, owner.revision, owner.connected_by_id) == (True, 1, operator.pk)
    assert directories.calls == ["realtime", "realtime", "realtime", "settlement"]


def test_a_workspace_can_confirm_a_released_feed_without_losing_history(
    monkeypatch: pytest.MonkeyPatch, directories: Directories
) -> None:
    moment = NOW
    monkeypatch.setattr(timezone, "now", lambda: moment)
    original = workspace("former-owner")
    later = workspace("new-owner")
    first = submit(original)
    first_lookup = current_lookup(first)
    admin, _ = verified_admin()
    approve(first, admin)
    cycle = MeteringCycle()
    cycle.check(first_lookup.pk)
    connect_workspace(original, first, first_lookup.pk)
    old = EpiasConnection.objects.get(plant=first)
    configuration = first.current_configuration
    assert configuration is not None
    reading = settlement(
        old,
        configuration,
        START,
        source_kind=EpiasSourceKind.REALTIME_GENERATION,
        identity={"id": REALTIME.id, "eic": EIC},
    )
    old_revision = EpiasConnectionRevision.objects.get(connection=old)

    moment += timedelta(minutes=1)
    trash_region(Member(original.member), original.tenant.pk, first.region_id)
    old.refresh_from_db()
    assert not old.enabled
    second = submit(later)
    approve(second, admin)
    second_lookup = current_lookup(second)
    cycle.check(second_lookup.pk)
    reconcile(second_lookup.pk)
    assert not EpiasConnection.objects.filter(eic=EIC, enabled=True).exists()

    assert isinstance(plant_code_state(second).proposal, FoundProposal)
    assert b"Review previous connection" not in admin.get(plant_review(second)).content
    connect_workspace(later, second, second_lookup.pk)
    moment += timedelta(minutes=1)
    restore_region(Member(original.member), original.tenant.pk, first.region_id)
    restored = current_lookup(first)
    cycle.check(restored.pk)
    reconcile(restored.pk)
    assert set(
        EpiasConnection.objects.filter(eic=EIC, enabled=True).values_list("plant_id", flat=True)
    ) == {first.pk, second.pk}
    assert plant_code_state(second).connection.state == "connected"
    remove_workspace(original, first)
    reconcile(second_lookup.pk)
    winner = EpiasConnection.objects.get(eic=EIC, enabled=True)
    assert (winner.plant_id, winner.connected_by_id) == (second.pk, None)
    assert PlantCodeProposal.objects.get(pk=second_lookup.pk).accepted_by_id == later.member.pk
    assert list(
        EpiasConnectionRevision.objects.filter(eic=EIC)
        .order_by("connected_at", "pk")
        .values_list("connection__plant_id", flat=True)
    ) == [first.pk, second.pk, first.pk]
    assert not EpiasCollectionJob.objects.filter(
        connection=old, status__in=("pending", "running")
    ).exists()
    assert EpiasSnapshot.objects.values_list("connection_id", "readings").get(pk=reading.pk) == (
        old.pk,
        reading.readings,
    )
    assert EpiasConnectionRevision.objects.get(pk=old_revision.pk).connection_id == old.pk


def test_a_released_feed_can_connect_to_a_new_plant_in_the_same_workspace(
    monkeypatch: pytest.MonkeyPatch, directories: Directories
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    space = workspace()
    first = submit(space)
    admin, _ = verified_admin()
    approve(first, admin)
    cycle = MeteringCycle()
    first_lookup = current_lookup(first)
    cycle.check(first_lookup.pk)
    connect_workspace(space, first, first_lookup.pk)

    remove_workspace(space, first)
    second = submit(space, latitude=40.3)
    approve(second, admin)
    lookup = current_lookup(second)
    cycle.check(lookup.pk)
    connect_workspace(space, second, lookup.pk)

    owner = EpiasConnection.objects.get(eic=EIC, enabled=True)
    assert (owner.plant_id, owner.connected_by_id) == (second.pk, None)
    assert PlantCodeProposal.objects.get(pk=lookup.pk).accepted_by_id == space.member.pk
    assert directories.calls == ["realtime", "settlement"]


def test_manual_verification_is_independent_of_another_workspace(
    monkeypatch: pytest.MonkeyPatch, directories: Directories
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    cycle = MeteringCycle()
    first_space = workspace("automatic")
    first = submit(first_space)
    first_lookup = current_lookup(first)
    cycle.check(first_lookup.pk)
    connect_workspace(first_space, first, first_lookup.pk)
    second = submit(workspace("manual"))
    second_lookup = current_lookup(second)
    admin, _ = verified_admin()
    approve(second, admin)
    PlantCodeProposal.objects.filter(pk=second_lookup.pk).update(
        outcome="not_found", looked_up_at=NOW
    )
    queue_connection(admin, second)
    assert EicVerification.objects.filter(lookup=second_lookup).exists()
    approve(first, admin)

    behind_open_transaction(
        lambda: reconcile(first_lookup.pk),
        lambda: directory_reconcile.reconcile_market_directory(NOW),
        expect_waiter="returns",
    )
    assert current_lookup(second).operator_verified

    assert directories.calls == ["realtime", "settlement"]
    owner = EpiasConnection.objects.get(eic=EIC, enabled=True)
    assert owner.plant_id == first.pk
    assert not EpiasConnectionRevision.objects.filter(connection__plant=second).exists()
    assert not PlantEvent.objects.filter(plant=second, action="epias_connected").exists()
    assert set(EpiasCollectionJob.objects.values_list("connection_id", flat=True)) == {owner.pk}
    confirm_console_connect(admin, second, second_lookup.pk)
    assert set(
        EpiasConnection.objects.filter(eic=EIC, enabled=True).values_list("plant_id", flat=True)
    ) == {first.pk, second.pk}


def test_activation_takes_no_market_code_lock(
    monkeypatch: pytest.MonkeyPatch, directories: Directories
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    space = workspace()
    plant = submit(space)
    lookup = current_lookup(plant)
    MeteringCycle().check(lookup.pk)
    connect_workspace(space, plant, lookup.pk)
    admin, _ = verified_admin()
    approve(plant, admin)

    with transaction.atomic(), connection.cursor() as cursor:
        reconcile(lookup.pk)
        assert EpiasConnection.objects.get(plant=plant).enabled
        cursor.execute(
            "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' "
            "AND pid = pg_backend_pid() AND classid = %s AND objsubid = 2",
            [0x50594549],
        )
        assert cursor.fetchone() == (0,)


def legacy_connection(
    plant: Plant, operator: User, settlement_id: int | None = SETTLEMENT.id
) -> EpiasConnection:
    link = EpiasConnection.objects.create(
        plant=plant,
        provider_plant_id=REALTIME.id,
        settlement_plant_id=settlement_id,
        settlement_checked_at=NOW,
        eic=EIC,
        name="Retained meter",
        connected_by=operator,
    )
    from tests.support.meter_periods import seed_activation

    seed_activation(link)
    return link


@pytest.mark.parametrize("propose_same", [False, True], ids=["rename-only", "propose-same-eic"])
def test_a_legacy_enabled_feed_survives_an_unrelated_edit_or_proposing_its_eic(
    monkeypatch: pytest.MonkeyPatch, directories: Directories, propose_same: bool
) -> None:
    moment = NOW
    monkeypatch.setattr(timezone, "now", lambda: moment)
    space = workspace()
    plant = submit(space, "")
    admin, operator = verified_admin()
    approve(plant, admin)
    linked = legacy_connection(plant, operator)
    original_configuration = plant.current_configuration_id
    revision = EpiasConnectionRevision.objects.get(connection=linked)
    mapping = OfficialScheduleMapping.objects.create(
        plant=plant,
        starts_on=START,
        source=OfficialScheduleSource.EPIAS_PMS,
        connection_revision=revision,
        verified_revision=revision,
        plant_eic=EIC,
        pms_plant_id=971,
    )
    stored_snapshot(mapping, NOW.date(), NOW)
    job = OfficialScheduleJob.objects.create(
        mapping=mapping,
        target_date=NOW.date(),
        available_at=NOW,
    )
    succeed_official_schedule_job(job, now=NOW, competing=(), expect_next=None)
    scheduler.enqueue_connection(linked, NOW, initial=True)
    jobs = EpiasCollectionJob.objects.filter(connection=linked)
    initial = dict(jobs.values_list("pk", "status"))
    assert initial
    assert eligible_collection_mappings().filter(pk=mapping.pk).exists()
    moment += timedelta(minutes=5)

    save(space, plant, name="Confirmed plant")
    if propose_same:
        propose(space, plant, EIC)
    assert directories.calls == []
    open_proposals = PlantCodeProposal.objects.open().filter(plant=plant)
    assert not open_proposals.exists()
    assert plant.current_configuration_id == original_configuration
    assert dict(jobs.values_list("pk", "status")) == initial

    linked.refresh_from_db()
    assert (linked.enabled, linked.revision, linked.eic, linked.settlement_plant_id) == (
        True,
        1,
        EIC,
        SETTLEMENT.id,
    )
    assert (linked.connected_by_id, linked.updated_at) == (operator.pk, NOW)
    assert list(EpiasConnectionRevision.objects.filter(connection=linked)) == [revision]
    assert eligible_collection_mappings().filter(pk=mapping.pk).exists()
    assert not PlantEvent.objects.filter(
        plant=plant, action__in=("epias_connected", "epias_disconnected")
    ).exists()


def test_removing_a_code_disables_the_feed_and_prevents_reconnect(
    monkeypatch: pytest.MonkeyPatch, directories: Directories
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    space = workspace()
    plant = submit(space)
    admin, operator = verified_admin()
    approve(plant, admin)
    linked = legacy_connection(plant, operator)
    old_lookup = current_lookup(plant)
    scheduler.enqueue_connection(linked, NOW, initial=True)
    jobs = EpiasCollectionJob.objects.filter(connection=linked)
    old_ids = set(jobs.values_list("pk", flat=True))

    remove_workspace(space, plant)

    linked.refresh_from_db()
    assert (linked.enabled, linked.revision, linked.disconnected_by_id) == (False, 1, None)
    event = PlantEvent.objects.get(plant=plant, action="epias_disconnected")
    assert (event.actor_id, event.details["origin"], event.details["cause"]) == (
        space.member.pk,
        "workspace",
        "code_removed",
    )
    assert set(jobs.values_list("pk", "status")) == {(pk, "superseded") for pk in old_ids}
    reconcile(old_lookup.pk)
    assert directories.calls == []
    linked.refresh_from_db()
    assert not linked.enabled
    member = Member(space.member)
    trash_region(member, space.tenant.pk, plant.region_id)
    restore_region(member, space.tenant.pk, plant.region_id)
    url = plant_review(plant)
    page = admin.get(url)
    assert b"Not connected" in page.content
    assert b'value="epias_reconnect"' not in page.content
    fields = {"epias-expected_version": plant_code_state(plant).version}
    assert admin.post(url, fields | {"action": "epias_disconnect"}).status_code == 302
    response = admin.post(url, fields | {"action": "epias_reconnect"})
    assert response.status_code == 400, response.content


@pytest.mark.parametrize(
    ("stored_settlement", "realtime_id", "new_settlement", "expected_settlement"),
    [
        pytest.param(911, 71, None, 911, id="known-settlement-outlasts-null"),
        pytest.param(None, 71, 911, 911, id="missing-settlement-enriched"),
        pytest.param(911, 71, 912, 911, id="positive-settlement-conflict"),
        pytest.param(911, 72, 911, 911, id="positive-realtime-conflict"),
    ],
)
def test_lookup_preserves_existing_positive_identity_and_enriches_only_a_missing_id(
    monkeypatch: pytest.MonkeyPatch,
    directories: Directories,
    stored_settlement: int | None,
    realtime_id: int,
    new_settlement: int | None,
    expected_settlement: int,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    space = workspace()
    plant = submit(space, "", start=date(2026, 11, 20))
    admin, operator = verified_admin()
    approve(plant, admin)
    linked = legacy_connection(plant, operator, stored_settlement)
    discovery = ScheduleDiscoveryJob.objects.create(
        connection_revision=EpiasConnectionRevision.objects.get(connection=linked),
        available_at=NOW,
    )
    succeed_schedule_discovery_job(discovery, now=NOW, competing=(), expect_next=None)
    assert revoke_official_schedule(
        OfficialScheduleMapping.objects.get(plant=plant).pk, actor=operator
    )
    for resource in OfficialResource.objects.all():
        stop_official_resource(
            resource.pk,
            actor=operator,
            expected_revision=resource.revision,
            reason="Clear unrelated official resource",
        )
    scheduler.enqueue_connection(linked, NOW, initial=True)
    jobs = EpiasCollectionJob.objects.filter(connection=linked)
    expected = dict(jobs.values_list("pk", "status"))
    if stored_settlement and new_settlement != stored_settlement:
        [month] = jobs.filter(source_kind=EpiasSourceKind.SETTLEMENT_INJECTION)
        assert expected[month.pk] == EpiasJobStatus.PENDING
        expected[month.pk] = EpiasJobStatus.SUPERSEDED
    directories.realtime = (EpiasPlant(realtime_id, EIC, "New listing", "New"),)
    directories.settlement = (
        (EpiasPlant(new_settlement, EIC, "New settlement listing", "New"),)
        if new_settlement is not None
        else (WRONG_CODE,)
    )
    queue_connection(admin, plant, action="epias_reconnect")
    lookup = current_lookup(plant)
    MeteringCycle().check(lookup.pk)

    linked.refresh_from_db()
    assert (
        linked.enabled,
        linked.revision,
        linked.provider_plant_id,
        linked.settlement_plant_id,
    ) == (True, 1, REALTIME.id, expected_settlement)
    assert (linked.name, linked.updated_at) == ("Retained meter", NOW)
    assert not PlantEvent.objects.filter(
        plant=plant, action__in=("epias_connected", "epias_disconnected")
    ).exists()
    assert EpiasConnectionRevision.objects.filter(connection=linked).count() == 1
    assert dict(jobs.filter(pk__in=expected).values_list("pk", "status")) == expected
    assert list(jobs.exclude(pk__in=expected).values_list("source_kind", "target_date")) == (
        [(EpiasSourceKind.SETTLEMENT_INJECTION, date(2026, 11, 1))]
        if stored_settlement is None
        else []
    )


@pytest.fixture
def directory_work() -> DirectoryRefresh:
    return DirectoryRefresh.objects.create(scope="realtime", requested_at=NOW, available_at=NOW)


def test_directory_refusals_only_store_known_market_calls(directory_work: DirectoryRefresh) -> None:
    with (
        pytest.raises(IntegrityError, match="directoryrefresh_last_call_chk"),
        transaction.atomic(),
    ):
        DirectoryRefresh.objects.filter(pk=directory_work.pk).update(
            last_call="unknown", last_call_status="503"
        )


def test_directory_work_rejects_partial_leases_and_invalid_refusal_metadata(
    directory_work: DirectoryRefresh,
) -> None:
    rows = DirectoryRefresh.objects.filter(pk=directory_work.pk)
    for suffix, changes in (
        ("lease", {"lease_token": uuid4()}),
        ("lease", {"lease_expires_at": NOW}),
        ("last_call_pair", {"last_call": "sign_in"}),
        ("last_call_pair", {"last_call_status": "503"}),
        ("last_call_status", {"last_call": "sign_in", "last_call_status": "unknown"}),
    ):
        with (
            pytest.raises(IntegrityError, match=f"directoryrefresh_{suffix}_chk"),
            transaction.atomic(),
        ):
            rows.update(**changes)
    assert (
        rows.update(
            status="running",
            lease_token=uuid4(),
            lease_expires_at=NOW,
            last_call="sign_in",
            last_call_status="503",
        )
        == 1
    )


@pytest.mark.parametrize(
    "change", ["retired", "cleared", "already_matched", "deferred", "exhausted"]
)
def test_reserved_refresh_survives_private_changes_and_rechecks_its_retry_budget(
    monkeypatch: pytest.MonkeyPatch, directories: Directories, change: str
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    space = workspace()
    plant = submit(space)
    lookup = current_lookup(plant)
    cycle = MeteringCycle()
    cycle.dispatch()
    [message] = cycle.messages()
    if change == "retired":
        propose(space, plant, OTHER_EIC)
    elif change == "cleared":
        withdraw(space, plant, lookup.pk)
    elif change == "already_matched":
        lookups().filter(pk=lookup.pk).update(outcome="matched", provider_plant_id=REALTIME.id)
    elif change == "deferred":
        DirectoryRefresh.objects.update(available_at=NOW + timedelta(minutes=1))
    else:
        DirectoryRefresh.objects.update(attempts=meter_lookup.MAX_ATTEMPTS)

    cycle.deliver(message)
    lookup.refresh_from_db()
    refresh = DirectoryRefresh.objects.get()
    assert directories.calls == ([] if change in ("deferred", "exhausted") else ["realtime"])
    assert refresh.lease_token is None
    if change == "exhausted":
        assert refresh.status == "failed"
        assert refresh.attempts == meter_lookup.MAX_ATTEMPTS
        assert lookup.outcome == "pending"
    if change == "retired":
        assert current_lookup(plant).pk != lookup.pk
    if change == "cleared":
        assert lookup.retired_at == NOW
        assert lookup.realtime_edition_id is None
        open_proposals = PlantCodeProposal.objects.open().filter(plant=plant)
        assert not open_proposals.exists()
        account = MarketAccount.objects.get()
        assert (account.work_id, account.reserved_until, account.lease_token) == (None, None, None)
    assert not EpiasConnection.objects.exists()


def test_an_unexpected_directory_error_is_recorded_and_releases_the_account(
    monkeypatch: pytest.MonkeyPatch, directories: Directories
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    plant = submit(workspace())

    def fail() -> None:
        raise ValueError("malformed directory")

    directories.on_realtime = fail
    with pytest.raises(ValueError, match="malformed directory"):
        MeteringCycle().check(current_lookup(plant).pk)
    lookup = current_lookup(plant)
    assert lookup.outcome == "pending"
    assert DirectoryRefresh.objects.values_list("status", "attempts", "lease_token").get() == (
        "failed",
        1,
        None,
    )
    assert MarketAccount.objects.get().lease_token is None
    assert not EpiasConnection.objects.exists()


@pytest.mark.parametrize(
    "change", ["operator_recheck", "expired_permit", "expired_lookup", "expired_verification"]
)
def test_a_directory_result_cannot_replace_a_later_choice_or_an_expired_lease(
    monkeypatch: pytest.MonkeyPatch, directories: Directories, change: str
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    space = workspace()
    plant = submit(space)
    admin, _ = verified_admin()
    approve(plant, admin)
    if change == "operator_recheck":
        first_lookup = current_lookup(plant)
        MeteringCycle().check(first_lookup.pk)
        connect_workspace(space, plant, first_lookup.pk)
        assert (
            admin.post(
                plant_review(plant),
                {
                    "action": "epias_disconnect",
                    "epias-expected_version": plant_code_state(plant).version,
                },
            ).status_code
            == 302
        )
        propose(space, plant, OTHER_EIC)
    lookup = current_lookup(plant)
    if change == "expired_verification":
        PlantCodeProposal.objects.filter(pk=lookup.pk).update(outcome="not_found", looked_up_at=NOW)
        queue_connection(admin, plant)
    lookup.refresh_from_db()
    before_outcome, before_looked_up_at = lookup.outcome, lookup.looked_up_at

    def supersede() -> None:
        if change == "operator_recheck":
            response = admin.post(
                plant_review(plant),
                {
                    "action": "epias_reconnect",
                    "epias-expected_version": plant_code_state(plant).version,
                },
            )
            assert response.status_code == 302, response.content
        elif change == "expired_permit":
            MarketAccount.objects.update(lease_expires_at=NOW)
        elif change == "expired_verification":
            DirectoryRefresh.objects.filter(status="running").update(lease_expires_at=NOW)
        else:
            DirectoryRefresh.objects.filter(status="running").update(lease_expires_at=NOW)

    directories.on_realtime = supersede
    if change == "operator_recheck":
        request_directory_refresh([DirectoryScope.REALTIME], NOW)
        work = market_admission.reserve(NOW, LOOKUP_ACTOR)
        assert work
        meter_lookup.deliver_market_directory(work[1])
    else:
        MeteringCycle().acquire()
    lookup.refresh_from_db()
    assert lookup.outcome == before_outcome
    assert lookup.looked_up_at == before_looked_up_at
    if change == "operator_recheck":
        assert lookup.resolution == "replaced"
        assert lookup.retired_at is not None
        active_proposal = current_lookup(plant)
        assert active_proposal.pk != lookup.pk
        assert active_proposal.eic == EIC
        assert active_proposal.manual_only is True
        verification = EicVerification.objects.get(lookup=active_proposal)
        assert (verification.action, verification.requested_at) == ("reconnect", NOW)
        linked = EpiasConnection.objects.get(plant=plant)
        assert (linked.enabled, linked.reconnect_required, linked.eic) == (False, True, EIC)
    else:
        assert not EpiasConnection.objects.exists()


def test_manual_selection_is_refused_during_ordinary_first_lookup_and_lookup_completes(
    monkeypatch: pytest.MonkeyPatch, directories: Directories
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    plant = submit(workspace())
    admin, operator = verified_admin()
    approve(plant, admin)
    lookup = current_lookup(plant)
    attempted = False

    def attempt_manual_selection() -> None:
        nonlocal attempted
        attempted = True
        with pytest.raises(StalePlantCodeError):
            connect_epias(
                plant.pk,
                access=Platform(operator),
                provider_plant_id=REALTIME.id,
                proposal_id=lookup.pk,
                expected_version=plant_code_state(plant).version,
            )
        response = admin.post(
            plant_review(plant),
            {
                "action": "epias_connect",
                "epias-provider_plant_id": REALTIME.id,
                "epias-proposal_id": lookup.pk,
                "epias-expected_version": plant_code_state(plant).version,
            },
        )
        assert response.status_code == 400, response.content
        assert not EicVerification.objects.filter(lookup=lookup).exists()

    directories.on_realtime = attempt_manual_selection
    MeteringCycle().check(lookup.pk)
    assert attempted is True
    lookup.refresh_from_db()
    assert (lookup.outcome, lookup.provider_plant_id, lookup.settlement_plant_id) == (
        "matched",
        REALTIME.id,
        SETTLEMENT.id,
    )
    assert lookup.looked_up_at == NOW
    assert not EicVerification.objects.filter(lookup=lookup).exists()
    assert not EpiasConnection.objects.exists()


def test_automatic_lookup_finish_clears_lease_when_verification_row_exists(
    monkeypatch: pytest.MonkeyPatch, directories: Directories
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    plant = submit(workspace())
    admin, operator = verified_admin()
    approve(plant, admin)
    lookup = current_lookup(plant)

    def insert_verification() -> None:
        EicVerification.objects.create(
            lookup=lookup,
            operator=operator,
            action="connect",
            expected_eic=lookup.eic,
            provider_plant_id=REALTIME.id,
            requested_at=NOW,
        )

    directories.on_realtime = insert_verification
    MeteringCycle().acquire()
    lookup.refresh_from_db()
    assert (lookup.outcome, lookup.looked_up_at, DirectoryRefresh.objects.get().lease_token) == (
        "pending",
        None,
        None,
    )
    assert EicVerification.objects.filter(lookup=lookup).exists()
    assert not EpiasConnection.objects.exists()


def test_switching_a_held_connection_to_another_code_releases_its_operator_hold(
    monkeypatch: pytest.MonkeyPatch, directories: Directories
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    space = workspace()
    plant = submit(space)
    admin, operator = verified_admin()
    approve(plant, admin)
    lookup = current_lookup(plant)
    MeteringCycle().check(lookup.pk)
    connect_workspace(space, plant, lookup.pk)
    linked = EpiasConnection.objects.get(plant=plant)
    assert (
        admin.post(
            plant_review(plant),
            {
                "action": "epias_disconnect",
                "epias-expected_version": plant_code_state(plant).version,
            },
        ).status_code
        == 302
    )
    linked.refresh_from_db()
    assert linked.reconnect_required
    assert linked.disconnected_by_id == operator.pk
    propose(space, plant, OTHER_EIC)
    # Proposing keeps the hold until the new code is connected.
    linked = EpiasConnection.objects.get(pk=linked.pk)
    assert (linked.enabled, linked.reconnect_required, linked.disconnected_by_id) == (
        False,
        True,
        operator.pk,
    )
    other_lookup = current_lookup(plant)
    assert other_lookup.eic == OTHER_EIC
    MeteringCycle().check(other_lookup.pk)
    connect_workspace(space, plant, other_lookup.pk)
    linked = EpiasConnection.objects.get(pk=linked.pk)
    assert (linked.enabled, linked.reconnect_required, linked.disconnected_by_id, linked.eic) == (
        True,
        False,
        None,
        OTHER_EIC,
    )


def test_a_new_operator_choice_between_the_claim_read_and_lock_waits_for_another_delivery(
    monkeypatch: pytest.MonkeyPatch, directories: Directories
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    plant = submit(workspace())
    admin, _ = verified_admin()
    approve(plant, admin)
    lookup = current_lookup(plant)
    cycle = MeteringCycle()
    cycle.dispatch()
    [message] = cycle.messages()
    PlantCodeProposal.objects.filter(pk=lookup.pk).update(outcome="not_found", looked_up_at=NOW)
    cycle.deliver(message)
    assert directories.calls == ["realtime"]
    snapshot = current_lookup(plant)
    assert not hasattr(snapshot, "verification")
    queue_connection(admin, plant)
    directory_reconcile._apply_proposal(snapshot)
    assert EicVerification.objects.get(lookup=lookup).requested_at == NOW
    cycle.check(lookup.pk)
    confirm_console_connect(admin, plant, lookup.pk)
    assert EpiasConnection.objects.get(plant=plant).enabled


@pytest.mark.parametrize("change", ["declaration", "operator", "restored_operator", "deadline"])
def test_directory_work_rechecks_authority_and_time_between_sign_in_and_the_first_read(
    monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    elapsed = 0.0
    monkeypatch.setattr(Clock, "elapsed", lambda self: elapsed)
    space = workspace()
    plant = submit(space)
    admin, operator = verified_admin()
    approve(plant, admin)
    lookup = current_lookup(plant)
    if change in {"operator", "restored_operator"}:
        PlantCodeProposal.objects.filter(pk=lookup.pk).update(outcome="not_found", looked_up_at=NOW)
        queue_connection(admin, plant)
    expected_outcome = current_lookup(plant).outcome
    requests = []

    def sign_in(request: httpx.Request) -> httpx.Response:
        nonlocal elapsed
        requests.append(str(request.url))
        if str(request.url) != AUTH_URL:
            return httpx.Response(
                200, json={"items": [{"id": 71, "eic": EIC, "name": "Solar", "shortName": "S"}]}
            )
        if change in {"operator", "restored_operator"}:
            User.objects.filter(pk=operator.pk).update(is_superuser=False)
        elif change == "declaration":
            monkeypatch.setattr(timezone, "now", lambda: NOW + timedelta(seconds=1))
            propose(space, plant, OTHER_EIC)
        else:
            elapsed = LAST_REQUEST_START.total_seconds()
        return httpx.Response(201, text=TICKET)

    with httpx.Client(transport=httpx.MockTransport(sign_in)) as http:
        provider = EpiasClient(http, username=USERNAME, password=PASSWORD)
        monkeypatch.setattr(meter_lookup, "get_epias_client", lambda: provider)
        if change == "restored_operator":
            paused_in(
                monkeypatch,
                meter_lookup,
                "_finish",
                lambda: MeteringCycle().acquire(),
                lambda: User.objects.filter(pk=operator.pk).update(is_superuser=True),
            )
        else:
            MeteringCycle().acquire()
            directory_reconcile.reconcile_market_directory(NOW)
    assert requests[0] == AUTH_URL
    assert len(requests) == (1 if change == "deadline" else 2)
    assert not EpiasConnection.objects.filter(plant=plant).exists()
    if change == "restored_operator":
        choice = EicVerification.objects.get(lookup=lookup)
        assert choice.requested_at == NOW
    else:
        assert not EicVerification.objects.filter(lookup=lookup).exists()
    assert current_lookup(plant).outcome == expected_outcome


def test_automatic_reconciliation_leaves_a_pending_platform_choice_for_its_worker(
    monkeypatch: pytest.MonkeyPatch,
    directories: Directories,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    plant = submit(workspace())
    admin, _ = verified_admin()
    approve(plant, admin)
    lookup = current_lookup(plant)
    assert not connect_accepted_proposal(lookup.pk)
    directories.realtime = (WRONG_CODE,)
    MeteringCycle().check(lookup.pk)
    queue_connection(admin, plant)
    assert not connect_accepted_proposal(lookup.pk)
    assert not EpiasConnection.objects.filter(plant=plant).exists()
    assert EicVerification.objects.filter(lookup=lookup).exists()
    assert not connect_accepted_proposal(-1)


def test_revoked_platform_authority_cannot_queue_a_choice_from_a_stale_session(
    monkeypatch: pytest.MonkeyPatch,
    directories: Directories,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    plant = submit(workspace())
    admin, operator = verified_admin()
    approve(plant, admin)
    version = plant_code_state(plant).version
    User.objects.filter(pk=operator.pk).update(is_superuser=False)
    with pytest.raises(PermissionDenied):
        connect_epias(
            plant.pk,
            access=Platform(operator),
            provider_plant_id=REALTIME.id,
            expected_version=version,
        )
    assert not EicVerification.objects.exists()
    assert directories.calls == []


def test_a_refusal_without_a_transport_or_status_keeps_the_directory_diagnostic_empty(
    monkeypatch: pytest.MonkeyPatch, directories: Directories
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    plant = submit(workspace())

    def refuse() -> None:
        raise EpiasError("invalid_response", retryable=False, call=EpiasCall.REALTIME_DIRECTORY)

    directories.on_realtime = refuse
    MeteringCycle().check(current_lookup(plant).pk)
    lookup = current_lookup(plant)
    assert lookup.outcome == "pending"
    assert DirectoryRefresh.objects.values_list(
        "status", "last_call", "last_call_status"
    ).get() == ("failed", "", "")
    account = MarketAccount.objects.get()
    assert (account.lease_token, account.last_call, account.last_call_status) == (None, "", "")


def _p6_proposals() -> Any:
    for name in ("PlantCodeProposal", "EicLookup"):
        try:
            return apps.get_model("metering", name)._default_manager
        except LookupError:
            continue
    raise AssertionError("No proposal model found")


def _p6_open_proposal(plant: Plant) -> Any:
    return _p6_proposals().get(plant_id=plant.pk, retired_at__isnull=True)


def _p6_matching_form(content: bytes, **wanted: str) -> dict[str, str]:
    class _Parser(HTMLParser):
        def __init__(self) -> None:
            super().__init__()
            self.forms: list[dict[str, str]] = []
            self._inside = False

        def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            if tag == "form":
                self.forms.append({})
                self._inside = True
                return
            if not self._inside:
                return
            values = dict(attrs)
            name, value = values.get("name"), values.get("value") or ""
            if (
                tag == "input"
                and values.get("type") == "hidden"
                and name is not None
                and name != "csrfmiddlewaretoken"
            ):
                self.forms[-1][name] = value

        def handle_endtag(self, tag: str) -> None:
            if tag == "form":
                self._inside = False

    parser = _Parser()
    parser.feed(content.decode())
    matches = [form for form in parser.forms if all(form.get(k) == v for k, v in wanted.items())]
    assert len(matches) == 1, (wanted, parser.forms)
    return matches[0]


@pytest.mark.parametrize(
    ("held", "send_id"),
    [(False, True), (True, True), (True, False)],
    ids=["renumbered", "held-with-id", "held"],
)
def test_reconnect_requires_a_choice_between_settlement_matches(
    monkeypatch: pytest.MonkeyPatch, directories: Directories, held: bool, send_id: bool
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    plant = submit(workspace(), "")
    admin, operator = verified_admin()
    approve(plant, admin)
    realtime = REALTIME if held else OTHER_REALTIME
    directories.realtime = (realtime, WRONG_CODE)
    directories.settlement = (SETTLEMENT, OTHER_SETTLEMENT)
    cycle = MeteringCycle()
    request_directory_refresh(DirectoryScope, NOW)
    cycle.acquire()
    cycle.acquire()

    linked = legacy_connection(plant, operator)
    url = plant_review(plant)
    if held:
        disconnect = form_fields(admin.get(url).content, "epias_disconnect")
        assert admin.post(url, disconnect).status_code == 302
    recheck = form_fields(admin.get(url).content, "epias_reconnect")
    if send_id:
        recheck["epias-settlement_plant_id"] = str(SETTLEMENT.id)
    assert admin.post(url, recheck).status_code == 302
    proposal = current_lookup(plant)
    cycle.check(proposal.pk)
    assert not EicVerification.objects.filter(lookup=proposal).exists()

    page = admin.get(url).content
    assert b'value="epias_connect_proposal"' not in page
    choices = [
        _p6_matching_form(
            page,
            action="epias_connect",
            **{
                "epias-provider_plant_id": str(realtime.id),
                "epias-settlement_plant_id": str(row.id),
            },
        )
        for row in (SETTLEMENT, OTHER_SETTLEMENT)
    ]
    if held:
        for unreviewed in (
            {"epias-settlement_plant_id": ""},
            {"epias-settlement_plant_id": str(WRONG_CODE.id)},
            {"epias-provider_plant_id": str(SETTLEMENT.id)},
        ):
            assert admin.post(url, choices[0] | unreviewed).status_code == 400
        assert not EicVerification.objects.filter(lookup=proposal).exists()
    assert admin.post(url, choices[1]).status_code == 302
    cycle.check(proposal.pk)
    linked.refresh_from_db()
    assert (linked.enabled, linked.provider_plant_id, linked.settlement_plant_id) == (
        not held,
        REALTIME.id,
        SETTLEMENT.id,
    )
    confirm = form_fields(admin.get(url).content, "epias_connect_proposal")
    assert admin.post(url, confirm).status_code == 302
    linked.refresh_from_db()
    assert (linked.enabled, linked.provider_plant_id, linked.settlement_plant_id) == (
        True,
        realtime.id,
        OTHER_SETTLEMENT.id,
    )
    assert directories.calls == ["realtime", "settlement"]


def test_p6_late_answer_cannot_revive_withdrawn_or_replaced_proposal(
    monkeypatch: pytest.MonkeyPatch, directories: Directories
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    space = workspace("p6-late")
    plant = submit(space, eic="")
    admin, _ = verified_admin()
    approve(plant, admin)
    code_url = f"{space.plant_url(plant)}code/"

    # Withdrawn while worker holds lease.
    st0 = space.client.get(code_url)
    assert st0.status_code == 200, st0.content
    prop_b = space.client.post(
        code_url,
        {"operation": "propose", "code": EIC, "expected_version": st0.json()["version"]},
        content_type="application/json",
    )
    assert prop_b.status_code == 200, prop_b.content
    pid_b = prop_b.json()["proposal"]["id"]
    ver_b = prop_b.json()["version"]

    cycle = MeteringCycle()
    cycle.dispatch()
    (msg_b,) = cycle.messages()

    def withdraw_b() -> None:
        def do_withdraw() -> None:
            resp = space.client.post(
                code_url,
                {"operation": "withdraw", "proposal_id": pid_b, "expected_version": ver_b},
                content_type="application/json",
            )
            assert resp.status_code == 200, resp.content

        committed_elsewhere(do_withdraw)

    directories.on_realtime = withdraw_b
    cycle.deliver(msg_b)
    row_b = _p6_proposals().get(pk=pid_b)
    assert row_b.retired_at is not None
    assert row_b.resolution == "withdrawn"
    assert not EpiasConnection.objects.filter(plant=plant).exists()

    # Replaced while worker holds lease.
    directories.on_realtime = None
    st1 = space.client.get(code_url).json()
    prop_b2 = space.client.post(
        code_url,
        {"operation": "propose", "code": EIC, "expected_version": st1["version"]},
        content_type="application/json",
    )
    assert prop_b2.status_code == 200, prop_b2.content
    pid_b2 = prop_b2.json()["proposal"]["id"]
    ver_b2 = prop_b2.json()["version"]
    request_directory_refresh([DirectoryScope.REALTIME], NOW)
    before_msgs = len(cycle.messages())
    cycle.dispatch()
    (msg_b2,) = cycle.messages()[before_msgs:]
    replaced_ids: list[int] = []

    def replace_b2() -> None:
        def do_replace() -> None:
            resp = space.client.post(
                code_url,
                {"operation": "propose", "code": OTHER_EIC, "expected_version": ver_b2},
                content_type="application/json",
            )
            assert resp.status_code == 200, resp.content
            replaced_ids.append(resp.json()["proposal"]["id"])

        committed_elsewhere(do_replace)

    directories.on_realtime = replace_b2
    cycle.deliver(msg_b2)
    row_b2 = _p6_proposals().get(pk=pid_b2)
    assert row_b2.retired_at is not None
    assert row_b2.resolution == "replaced"
    row_c = _p6_proposals().get(pk=replaced_ids[0])
    assert (row_c.eic, row_c.outcome, row_c.retired_at) == (OTHER_EIC, "pending", None)
    assert not EpiasConnection.objects.filter(plant=plant).exists()


def test_p6_verification_records_result_without_connecting_and_requires_bound_connect(
    monkeypatch: pytest.MonkeyPatch, directories: Directories
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    directories.realtime = (REALTIME, OTHER_REALTIME)
    directories.settlement = (SETTLEMENT,)
    space = workspace("p6-verify")
    plant = submit(space, eic=EIC)
    admin, _ = verified_admin()
    approve(plant, admin)
    proposal = _p6_open_proposal(plant)
    cycle = MeteringCycle()
    cycle.check(proposal.pk)

    url = plant_review(plant)
    page_ambig = admin.get(url)
    choose_fields = _p6_matching_form(
        page_ambig.content,
        action="epias_connect",
        **{"epias-provider_plant_id": str(REALTIME.id)},
    )
    assert admin.post(url, choose_fields).status_code == 302
    version_before_verify = choose_fields.get("epias-expected_version", "")

    cycle.check(proposal.pk)
    assert not EpiasConnection.objects.filter(plant=plant).exists()

    page_verified = admin.get(url)
    html_text = page_verified.content.decode()
    assert REALTIME.name in html_text
    assert EIC in html_text
    assert str(REALTIME.id) in html_text
    assert str(SETTLEMENT.id) in html_text

    connect_fields = form_fields(page_verified.content, "epias_connect_proposal")
    stale_fields = {**connect_fields, "epias-expected_version": version_before_verify}
    assert admin.post(url, stale_fields).status_code == 400
    assert not EpiasConnection.objects.filter(plant=plant).exists()

    assert admin.post(url, connect_fields).status_code == 302
    conn = EpiasConnection.objects.get(plant=plant)
    assert (conn.enabled, conn.provider_plant_id, conn.settlement_plant_id, conn.name) == (
        True,
        REALTIME.id,
        SETTLEMENT.id,
        REALTIME.name,
    )

    # Same verification-only rule for console check of a held code on its manual_only proposal.
    directories.realtime = (REALTIME,)
    disc_page = admin.get(url)
    assert admin.post(url, form_fields(disc_page.content, "epias_disconnect")).status_code == 302
    request_directory_refresh([DirectoryScope.REALTIME], NOW)
    cycle.acquire()
    held_page = admin.get(url)
    recheck_fields = form_fields(held_page.content, "epias_reconnect")
    version_before_held_verify = recheck_fields["epias-expected_version"]
    assert admin.post(url, recheck_fields).status_code == 302
    held_prop = _p6_open_proposal(plant)
    cycle.check(held_prop.pk)
    conn.refresh_from_db()
    assert conn.enabled is False

    held_ready = admin.get(url)
    assert REALTIME.name in held_ready.content.decode()
    held_connect = form_fields(held_ready.content, "epias_connect_proposal")
    assert (
        admin.post(
            url, {**held_connect, "epias-expected_version": version_before_held_verify}
        ).status_code
        == 400
    )
    assert not EpiasConnection.objects.get(plant=plant).enabled
    assert admin.post(url, held_connect).status_code == 302
    assert EpiasConnection.objects.get(plant=plant).enabled is True
