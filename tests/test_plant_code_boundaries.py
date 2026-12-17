import importlib
from datetime import date, timedelta
from typing import cast
from uuid import uuid4

import pytest
from allauth.account.models import EmailAddress
from django.apps import apps
from django.contrib.auth.models import User
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection as db_connection
from django.db import transaction
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from pyracast.accounts.acting import ActingRole
from pyracast.accounts.authorization import ActedBy, Member, Platform
from pyracast.background.clock import Clock
from pyracast.epias import EpiasClient, EpiasError, EpiasPlant
from pyracast.errors import DomainError, ErrorCode, ForbiddenError
from pyracast.forecasts.validation import validate_binding
from pyracast.metering.code_state import (
    FoundProposal,
    NeedsReviewProposal,
    NoProposal,
    plant_code_state,
    workspace_code_state,
)
from pyracast.metering.lookup import Claim, _finish, _lock_lookup, _record_failure, run_eic_lookup
from pyracast.metering.market_admission import grant, reserve
from pyracast.metering.models import (
    EicVerification,
    EpiasCollectionJob,
    EpiasConnection,
    EpiasConnectionRevision,
    EpiasJobError,
    LookupOutcome,
    PlantCodeProposal,
    ProposalResolution,
)
from pyracast.metering.operations import (
    EvidenceUpdateWrite,
    NoConnectionWrite,
    VerifiedMeter,
    _apply_connection_write,
    connect_epias,
    disconnect_epias,
    locked_metering_plant,
    planned_run,
    reconnect_epias,
    retry_eic_lookup,
    verification_is_current,
)
from pyracast.metering.plant_code_models import VerificationAction
from pyracast.metering.plant_codes import (
    DirectoryMatches,
    StalePlantCodeError,
    _connect_proposal,
    connect_accepted_proposal,
    connect_proposal,
    propose_code,
    propose_restored_code,
    record_proposal_result,
    remove_code,
    require_acceptable_new_code,
    require_eic_format,
    withdraw_proposal,
)
from pyracast.orchestration.waiting_steps import WaitingStep, waiting_steps
from pyracast.plants.capacity import Values
from pyracast.plants.models import Plant, PlantConfiguration, PlantEvent, PlantEventAction
from pyracast.plants.operations import create_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.plants.serializers import PlantOutput
from pyracast.platform_admin.forms import EpiasProposeForm
from pyracast.platform_admin.plant_review import _epias, _page
from pyracast.platform_admin.production_review import (
    _candidate_choices,
    _connect_proposal_option,
    _manual_error_text,
    production_review,
)
from pyracast.regions.models import Region
from pyracast.trash import restore_region, trash_region
from tests.support.api import verified_admin
from tests.support.approvals import approve_region
from tests.support.domain import NOW, FakeAdapter, System, make_system
from tests.support.metering import connect

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def fixed_now(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)


CODE_A = "40W0000000000014"
CODE_B = "40W000000000123R"
CODE_C = "40W000000000788C"
MISTYPED = "40W0000000000015"


def _create_plant(system: System, name: str = "Alpha") -> Plant:
    return create_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(
            production_start=date(2024, 1, 1),
            name=name,
        ),
        Values(4.0, 5.0, date(2024, 1, 1)),
    )


def _make_approved_plant(label: str) -> tuple[User, Plant, User]:
    system = make_system(approved=True, label=label)
    plant = _create_plant(system, name="Alpha")
    plant.refresh_from_db()
    return system.member, plant, system.admin


def _matched_proposal(
    plant: Plant,
    actor: User,
    code: str,
    *,
    realtime_id: int = 71,
    settlement_id: int | None = 81,
    name: str = "Alpha SPP",
    manual_only: bool = False,
) -> PlantCodeProposal:
    now = timezone.now()
    return PlantCodeProposal.objects.create(
        plant=plant,
        eic=code,
        proposed_by=actor,
        proposed_at=now,
        origin=ActingRole.PLATFORM if manual_only else ActingRole.WORKSPACE,
        manual_only=manual_only,
        outcome=LookupOutcome.MATCHED,
        provider_plant_id=realtime_id,
        settlement_plant_id=settlement_id,
        epias_name=name,
        offer_realtime_id=realtime_id,
        offer_settlement_id=settlement_id,
        offer_registered_name=name,
        available_at=now,
        looked_up_at=now,
    )


def _accept_match(plant: Plant, member: User, proposal: PlantCodeProposal) -> None:
    connect_proposal(
        Member(member),
        plant.region.tenant_id,
        plant.region_id,
        plant.pk,
        proposal.pk,
        workspace_code_state(plant).version,
    )
    proposal.refresh_from_db()


def _historical_decision(proposal: PlantCodeProposal, member: User) -> None:
    proposal.freeze_offer()
    proposal.accepted_at = timezone.now()
    proposal.accepted_by = member
    proposal.accepted_origin = ActingRole.WORKSPACE
    proposal.accepted_version = "b" * 64
    proposal.accepted_eic = proposal.eic
    proposal.accepted_registered_name = proposal.epias_name
    proposal.accepted_realtime_id = proposal.provider_plant_id
    proposal.accepted_settlement_id = proposal.settlement_plant_id
    proposal.save()


class _StubEpiasClient:
    def __init__(
        self,
        *,
        realtime: tuple[EpiasPlant, ...] = (),
        settlement: tuple[EpiasPlant, ...] = (),
        error: Exception | None = None,
    ) -> None:
        self.realtime = realtime
        self.settlement = settlement
        self.error = error

    def list_plants(self, *, deadline: float | None = None) -> tuple[EpiasPlant, ...]:
        if self.error is not None:
            raise self.error
        return self.realtime

    def resolve_settlement_plant(self, eic: str) -> EpiasPlant | None:
        return None

    def list_settlement_plants(self, *, deadline: float | None = None) -> tuple[EpiasPlant, ...]:
        if self.error is not None:
            raise self.error
        return self.settlement


def test_code_api_rejects_unexpected_field_and_plant_creation_and_release_market_code() -> None:
    system = make_system(approved=True, label="api-boundary")
    user = system.member
    user.email = "api-boundary@pyracast.test"
    user.save(update_fields=("email",))
    EmailAddress.objects.create(user=user, email=user.email, verified=True, primary=True)
    client = Client()
    client.force_login(user)
    plants_url = f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/"

    created = client.post(
        plants_url,
        data={
            "name": "Created With Code",
            "mount_card": "ground_fixed",
            "direction": "south",
            "dc_capacity_mw": 5.0,
            "permitted_power_mw": 4.0,
            "production_start": "2024-01-01",
            "eic": CODE_A,
            "licence_choice": "licensed",
            "seller": "self",
            "site_equipment": "none",
        },
        content_type="application/json",
    )
    assert created.status_code == 201
    plant = Plant.objects.get(pk=created.json()["id"])
    open_proposals = PlantCodeProposal.objects.open().filter(plant=plant, eic=CODE_A)
    assert open_proposals.exists()

    code_url = f"{plants_url}{plant.pk}/code/"
    version = client.get(code_url).json()["version"]
    bad = client.post(
        code_url,
        data={
            "operation": "propose",
            "expected_version": version,
            "code": CODE_B,
            "proposal_id": 1,
        },
        content_type="application/json",
    )
    assert bad.status_code == 400
    assert bad.json()["code"] == "invalid_request"

    conn = connect(
        plant, system.admin, identity=EpiasPlant(7, "40X000000000001R", "Solar plant", "Solar")
    )
    state = workspace_code_state(plant)
    remove_code(Member(user), system.tenant.pk, system.region.pk, plant.pk, conn.eic, state.version)
    plant.refresh_from_db()
    assert PlantOutput(plant).data["market_code"] is None


def test_code_state_manual_error_manual_only_and_verified_choice_branches() -> None:
    member, plant, op = _make_approved_plant("StateBoundary")
    now = timezone.now()

    p1 = PlantCodeProposal.objects.create(
        plant=plant,
        eic=CODE_A,
        proposed_by=op,
        proposed_at=now,
        origin=ActingRole.PLATFORM,
        manual_only=True,
        outcome=LookupOutcome.PENDING,
        available_at=now,
    )
    state_pending_manual = plant_code_state(plant)
    assert isinstance(state_pending_manual.proposal, NeedsReviewProposal)
    assert state_pending_manual.proposal.review_reason == "manual_error"

    p1.outcome = LookupOutcome.NOT_FOUND
    p1.save(update_fields=("outcome",))
    state_not_found_manual = plant_code_state(plant)
    assert isinstance(state_not_found_manual.proposal, NeedsReviewProposal)
    assert state_not_found_manual.proposal.review_reason == "not_found"

    p1.manual_error = ErrorCode.EPIAS_PLANT_IDENTITY_MISMATCH
    p1.candidates = [{"directory": "realtime", "id": 12, "name": "Fallback"}]
    p1.save(update_fields=("manual_error", "candidates"))
    state_manual_err = plant_code_state(plant)
    assert isinstance(state_manual_err.proposal, NeedsReviewProposal)
    assert state_manual_err.proposal.review_reason == "manual_error"
    assert state_manual_err.proposal.candidates == (
        {"directory": "realtime", "id": 12, "name": "Fallback"},
    )

    p1.manual_error = ""
    p1.outcome = LookupOutcome.MATCHED
    p1.provider_plant_id = 12
    p1.epias_name = "Manual Matched"
    p1.candidates = []
    p1.freeze_offer()
    p1.save()
    state_manual_matched = plant_code_state(plant)
    assert isinstance(state_manual_matched.proposal, NeedsReviewProposal)
    assert state_manual_matched.proposal.review_reason == "verified_choice"
    assert member.pk is not None


def test_plant_codes_validation_locks_and_permission_boundaries() -> None:
    member, plant, op = _make_approved_plant("CodeValBoundary")
    region = plant.region
    tenant_id = region.tenant_id

    assert require_eic_format("   ") == ""
    with pytest.raises(DomainError) as empty_code:
        require_acceptable_new_code("   ")
    assert empty_code.value.code == ErrorCode.INVALID_REQUEST

    with pytest.raises(DomainError) as blank_ver:
        propose_code(Member(member), tenant_id, region.pk, plant.pk, CODE_A, "   ")
    assert blank_ver.value.field == "expected_version"

    with pytest.raises(DomainError) as blank_eic:
        propose_code(
            Member(member),
            tenant_id,
            region.pk,
            plant.pk,
            "   ",
            workspace_code_state(plant).version,
        )
    assert blank_eic.value.field == "code"

    with pytest.raises(ForbiddenError) as member_confirm:
        propose_code(
            Member(member),
            tenant_id,
            region.pk,
            plant.pk,
            MISTYPED,
            workspace_code_state(plant).version,
            confirmed_as_registered=True,
        )
    assert member_confirm.value.code == ErrorCode.PLATFORM_ADMIN_REQUIRED

    non_staff = User.objects.create_user(username="not-staff", email="notstaff@pyracast.test")
    with pytest.raises(ForbiddenError) as fake_platform:
        propose_code(
            Platform(non_staff),
            tenant_id,
            region.pk,
            plant.pk,
            MISTYPED,
            plant_code_state(plant).version,
            confirmed_as_registered=True,
        )
    assert fake_platform.value.code == ErrorCode.PLATFORM_ADMIN_REQUIRED

    with pytest.raises(Region.DoesNotExist):
        propose_code(Member(member), tenant_id, 999_999, plant.pk, CODE_A, "v1")
    with pytest.raises(Plant.DoesNotExist):
        propose_code(Member(member), tenant_id, region.pk, 999_999, CODE_A, "v1")

    state1 = propose_code(
        Member(member), tenant_id, region.pk, plant.pk, CODE_A, workspace_code_state(plant).version
    )
    assert not isinstance(state1.proposal, NoProposal)
    first_id = state1.proposal.id
    with pytest.raises(ForbiddenError) as platform_withdraw:
        withdraw_proposal(Platform(op), tenant_id, region.pk, plant.pk, first_id, state1.version)
    assert platform_withdraw.value.code == ErrorCode.PERMISSION_DENIED

    state2 = propose_code(Member(member), tenant_id, region.pk, plant.pk, CODE_B, state1.version)
    with pytest.raises(StalePlantCodeError):
        withdraw_proposal(Member(member), tenant_id, region.pk, plant.pk, first_id, state2.version)

    with transaction.atomic():
        locked = Plant.objects.select_for_update().get(pk=plant.pk)
        restored = propose_restored_code(
            locked,
            CODE_A,
            by=ActedBy(member, ActingRole.WORKSPACE),
            restored_from=None,
        )
    assert restored.eic == CODE_A
    assert not isinstance(state2.proposal, NoProposal)
    assert PlantCodeProposal.objects.get(pk=state2.proposal.id).resolution == (
        ProposalResolution.REPLACED
    )


def test_connect_and_remove_proposal_boundary_states() -> None:
    system = make_system(approved=False, label="connect-remove")
    member = system.member
    op = system.admin
    plant = _create_plant(system, name="Beta")

    prop = _matched_proposal(plant, member, CODE_A)
    pre_accept_version = workspace_code_state(plant).version
    accepted = connect_proposal(
        Member(member), system.tenant.pk, system.region.pk, plant.pk, prop.pk, pre_accept_version
    )
    assert accepted.proposal.state == "accepted"

    # Idempotent retry on unapproved plant with the original pre-acceptance version.
    again = connect_proposal(
        Member(member), system.tenant.pk, system.region.pk, plant.pk, prop.pk, pre_accept_version
    )
    assert again == accepted

    # Platform connect_proposal on an unapproved plant raises CONFIGURATION_UNAVAILABLE.
    with pytest.raises(DomainError) as unapproved_err:
        connect_proposal(
            Platform(op),
            system.tenant.pk,
            system.region.pk,
            plant.pk,
            prop.pk,
            plant_code_state(plant).version,
        )
    assert unapproved_err.value.code == ErrorCode.CONFIGURATION_UNAVAILABLE
    with pytest.raises(DomainError) as activation:
        _connect_proposal(plant, None, prop, ActedBy.system(), accepted_version=pre_accept_version)
    assert activation.value.code == ErrorCode.CONFIGURATION_UNAVAILABLE

    validate_binding(op, system.binding.pk, FakeAdapter(), NOW - timedelta(hours=1))
    approve_region(op, system.region.pk, system.binding.pk, NOW, verified_market_code=False)
    plant.refresh_from_db()

    # Retired proposal with current state version raises StalePlantCodeError.
    w_state = withdraw_proposal(
        Member(member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        prop.pk,
        workspace_code_state(plant).version,
    )
    with pytest.raises(StalePlantCodeError):
        connect_proposal(
            Member(member), system.tenant.pk, system.region.pk, plant.pk, prop.pk, w_state.version
        )

    # Platform connect_proposal on a non-connectable proposal (checking) raises StalePlantCodeError.
    checking_state = propose_code(
        Member(member), system.tenant.pk, system.region.pk, plant.pk, CODE_B, w_state.version
    )
    assert not isinstance(checking_state.proposal, NoProposal)
    with pytest.raises(StalePlantCodeError):
        connect_proposal(
            Platform(op),
            system.tenant.pk,
            system.region.pk,
            plant.pk,
            checking_state.proposal.id,
            plant_code_state(plant).version,
        )

    # remove_code boundary cases.
    with pytest.raises(DomainError) as blank_rm:
        remove_code(
            Member(member),
            system.tenant.pk,
            system.region.pk,
            plant.pk,
            "   ",
            workspace_code_state(plant).version,
        )
    assert blank_rm.value.field == "code"

    with pytest.raises(StalePlantCodeError):
        remove_code(
            Member(member),
            system.tenant.pk,
            system.region.pk,
            plant.pk,
            CODE_A,
            workspace_code_state(plant).version,
        )

    conn = connect(plant, op, identity=EpiasPlant(7, "40X000000000001R", "Solar plant", "Solar"))
    with pytest.raises(ForbiddenError) as platform_rm_live:
        remove_code(
            Platform(op),
            system.tenant.pk,
            system.region.pk,
            plant.pk,
            conn.eic,
            plant_code_state(plant).version,
        )
    assert platform_rm_live.value.code == ErrorCode.PERMISSION_DENIED

    disconnect_epias(
        plant.pk, access=Platform(op), expected_version=plant_code_state(plant).version
    )
    with pytest.raises(StalePlantCodeError):
        remove_code(
            Member(member),
            system.tenant.pk,
            system.region.pk,
            plant.pk,
            conn.eic,
            workspace_code_state(plant).version,
        )

    released = remove_code(
        Platform(op),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        conn.eic,
        plant_code_state(plant).version,
    )
    # Idempotent retry of remove_code on already-released connection.
    assert (
        remove_code(
            Platform(op), system.tenant.pk, system.region.pk, plant.pk, conn.eic, released.version
        )
        == released
    )


def test_internal_connect_proposal_and_acceptance_carry_boundaries() -> None:
    member, plant, _ = _make_approved_plant("InternalBoundary")
    by = ActedBy(member, ActingRole.WORKSPACE)
    now = timezone.now()

    unmatched = PlantCodeProposal.objects.create(
        plant=plant,
        eic=CODE_A,
        proposed_by=member,
        proposed_at=now,
        origin=ActingRole.WORKSPACE,
        available_at=now,
    )
    with pytest.raises(ValueError, match="matched realtime plant"):
        _connect_proposal(plant, None, unmatched, by, accepted_version="v1")
    unmatched.delete()

    matched = _matched_proposal(plant, member, CODE_A)

    # Legacy config with code_run=0 and another EIC makes a new config while connection is None.
    assert plant.current_configuration is not None
    PlantConfiguration.objects.filter(pk=plant.current_configuration.pk).update(
        eic=CODE_B, code_run=0
    )
    plant.refresh_from_db()

    with pytest.raises(ValueError, match="recorded acceptor"):
        _connect_proposal(plant, None, matched, ActedBy.system(), accepted_version="v1")

    _accept_match(plant, member, matched)
    with transaction.atomic():
        _connect_proposal(
            plant, None, matched, ActedBy.system(), accepted_version=matched.accepted_version
        )
    plant.refresh_from_db()
    assert plant.current_configuration is not None
    assert plant.current_configuration.eic == CODE_A
    assert plant.current_configuration.code_run == 1

    # connect_accepted_proposal early exits: unapproved plant & trashed plant.
    sys2 = make_system(approved=False, label="unapproved-accept")
    m2 = sys2.member
    p2 = _create_plant(sys2, name="Unapproved")
    prop2 = _matched_proposal(p2, m2, CODE_B)
    connect_proposal(
        Member(m2),
        sys2.tenant.pk,
        sys2.region.pk,
        p2.pk,
        prop2.pk,
        workspace_code_state(p2).version,
    )
    assert connect_accepted_proposal(prop2.pk) is False

    # Re-lookup changing registered name retires the earlier decision.
    prop2.refresh_from_db()
    record_proposal_result(
        p2,
        None,
        prop2,
        DirectoryMatches((EpiasPlant(71, CODE_B, "Renamed SPP", "Solar"),)),
        timezone.now(),
    )
    prop2.refresh_from_db()
    assert prop2.accepted_at is not None
    assert prop2.resolution == ProposalResolution.REPLACED
    replacement = PlantCodeProposal.objects.open().get(plant=p2)
    assert replacement.accepted_at is None

    # Restore acceptance carry skipped when settlement plant ID differs from source.
    source_prop = PlantCodeProposal.objects.create(
        plant=p2,
        eic=CODE_B,
        proposed_by=m2,
        proposed_at=now,
        origin=ActingRole.WORKSPACE,
        outcome=LookupOutcome.MATCHED,
        provider_plant_id=71,
        settlement_plant_id=81,
        epias_name="Same",
        available_at=now,
        looked_up_at=now,
        accepted_by=m2,
        accepted_at=now,
        accepted_origin=ActingRole.WORKSPACE,
        accepted_version="b" * 64,
        retired_at=now,
        resolution=ProposalResolution.CONNECTED,
        connected_revision=1,
    )
    with transaction.atomic():
        locked = Plant.objects.select_for_update().get(pk=p2.pk)
        prop2 = propose_restored_code(
            locked, CODE_B, by=ActedBy(m2, ActingRole.WORKSPACE), restored_from=source_prop
        )
    record_proposal_result(
        p2,
        None,
        prop2,
        DirectoryMatches(
            (EpiasPlant(71, CODE_B, "Same", "Solar"),),
            (EpiasPlant(999, CODE_B, "Different Settlement", "Solar"),),
        ),
        timezone.now(),
    )
    prop2.refresh_from_db()
    assert prop2.settlement_plant_id == 999
    assert workspace_code_state(p2).proposal.state == "found"
    assert prop2.accepted_at is None

    # Trashed region causes connect_accepted_proposal to return False.
    _accept_match(p2, m2, prop2)
    trash_region(Member(m2), sys2.tenant.pk, sys2.region.pk)
    # Restore proposal open state directly to test trashed-plant guard in connect_accepted_proposal.
    PlantCodeProposal.objects.filter(pk=prop2.pk).update(retired_at=None, resolution="")
    assert connect_accepted_proposal(prop2.pk) is False


def test_verification_recording_reconnect_and_connect_boundaries() -> None:
    member, plant, op = _make_approved_plant("VerifyRecBoundary")
    conn = connect(plant, op, identity=EpiasPlant(7, "40X000000000001R", "Solar plant", "Solar"))
    now = timezone.now()

    prop = PlantCodeProposal.objects.create(
        plant=plant,
        eic=conn.eic,
        proposed_by=op,
        proposed_at=now,
        origin=ActingRole.PLATFORM,
        manual_only=True,
        available_at=now,
    )
    ver_invalid = EicVerification.objects.create(
        lookup=prop,
        operator=op,
        action=VerificationAction.RECONNECT,
        connection_revision=conn.revision,
        expected_eic=conn.eic,
        provider_plant_id=conn.provider_plant_id,
        settlement_plant_id=55,
        available_at=now,
    )
    # Invalid reconnect verification (settlement 55 missing) sets manual_error on unaccepted row.
    record_proposal_result(
        plant,
        conn,
        prop,
        DirectoryMatches((EpiasPlant(7, conn.eic, "Solar plant", "Solar"),), ()),
        now,
        verification=ver_invalid,
    )
    prop.refresh_from_db()
    assert prop.manual_error == ErrorCode.EPIAS_PLANT_IDENTITY_MISMATCH
    assert prop.outcome == LookupOutcome.AMBIGUOUS

    prop.outcome = LookupOutcome.MATCHED
    prop.provider_plant_id = conn.provider_plant_id
    prop.epias_name = conn.name
    prop.manual_error = ""
    _historical_decision(prop, member)
    ver_changed = EicVerification.objects.create(
        lookup=prop,
        operator=op,
        action=VerificationAction.RECONNECT,
        connection_revision=conn.revision,
        expected_eic=conn.eic,
        provider_plant_id=conn.provider_plant_id,
        settlement_plant_id=55,
        available_at=now,
    )
    record_proposal_result(
        plant,
        conn,
        prop,
        DirectoryMatches(
            (EpiasPlant(99, conn.eic, "Moved plant", "Solar"),),
            (EpiasPlant(55, conn.eic, "Moved settlement", "Solar"),),
        ),
        now,
        verification=ver_changed,
    )
    prop.refresh_from_db()
    assert prop.resolution == ProposalResolution.REPLACED
    assert prop.accepted_at is not None
    prop = PlantCodeProposal.objects.open().get(plant=plant)
    assert prop.outcome == LookupOutcome.MATCHED
    assert prop.provider_plant_id == 99
    assert prop.settlement_plant_id == 55
    assert prop.accepted_at is None

    _historical_decision(prop, member)
    ver_connect_bad = EicVerification.objects.create(
        lookup=prop,
        operator=op,
        action=VerificationAction.CONNECT,
        connection_revision=conn.revision,
        expected_eic=conn.eic,
        provider_plant_id=1234,
        settlement_plant_id=None,
        available_at=now,
    )
    record_proposal_result(
        plant,
        conn,
        prop,
        DirectoryMatches((EpiasPlant(7, conn.eic, "Solar plant", "Solar"),)),
        now,
        verification=ver_connect_bad,
    )
    prop = PlantCodeProposal.objects.get(pk=prop.pk)
    assert prop.resolution == ProposalResolution.REPLACED
    assert prop.accepted_at is not None
    prop = PlantCodeProposal.objects.open().get(plant=plant)
    assert prop.manual_error == ErrorCode.EPIAS_PLANT_IDENTITY_MISMATCH
    assert prop.accepted_at is None


def test_metering_operations_boundaries() -> None:
    member, plant, op = _make_approved_plant("ops-boundary")
    other_member, other_plant, _ = _make_approved_plant("ops-boundary-other")
    assert other_member.pk is not None

    with pytest.raises(ValueError, match="connection is required"):
        planned_run(None, NoConnectionWrite(1, None))

    with pytest.raises(ValueError, match="existing connection"):
        _apply_connection_write(
            plant,
            None,
            VerifiedMeter(CODE_A, 7, 8, "Alpha"),
            EvidenceUpdateWrite(1, 8),
            ActedBy(op, ActingRole.PLATFORM),
        )

    with transaction.atomic():
        assert locked_metering_plant(999_999) is None

    with pytest.raises(Plant.DoesNotExist):
        connect_epias(999_999, access=Platform(op), provider_plant_id=7, expected_version="v1")

    with pytest.raises(DomainError) as blank_v:
        disconnect_epias(plant.pk, access=Platform(op), expected_version="   ")
    assert blank_v.value.field == "expected_version"

    with pytest.raises(DomainError) as bad_rt:
        connect_epias(plant.pk, access=Platform(op), provider_plant_id=0, expected_version="v1")
    assert bad_rt.value.code == ErrorCode.INVALID_EPIAS_PLANT

    with pytest.raises(DomainError) as bad_set:
        connect_epias(
            plant.pk,
            access=Platform(op),
            provider_plant_id=7,
            settlement_plant_id=0,
            expected_version="v1",
        )
    assert bad_set.value.code == ErrorCode.INVALID_EPIAS_PLANT

    with pytest.raises(StalePlantCodeError):
        connect_epias(
            plant.pk, access=Platform(op), provider_plant_id=7, expected_version="wrong-version"
        )

    with pytest.raises(StalePlantCodeError):
        connect_epias(
            plant.pk,
            access=Platform(op),
            provider_plant_id=7,
            proposal_id=999_999,
            expected_version=plant_code_state(plant).version,
        )

    # connect_epias with proposal_id=None on an enabled connection creates a manual_only proposal.
    conn = connect(plant, op, identity=EpiasPlant(7, "40X000000000001R", "Solar plant", "Solar"))
    assert (
        connect_epias(
            plant.pk,
            access=Platform(op),
            provider_plant_id=7,
            settlement_plant_id=90,
            expected_version=plant_code_state(plant).version,
        )
        is True
    )
    manual_prop = PlantCodeProposal.objects.open().get(plant=plant)
    assert manual_prop.manual_only is True

    # retry_eic_lookup while verification is already queued returns False.
    assert (
        retry_eic_lookup(
            plant.pk,
            access=Platform(op),
            proposal_id=manual_prop.pk,
            expected_version=plant_code_state(plant).version,
        )
        is False
    )

    # disconnect_epias stale version raises StalePlantCodeError; valid retires manual_only proposal.
    with pytest.raises(StalePlantCodeError):
        disconnect_epias(plant.pk, access=Platform(op), expected_version="wrong")
    assert (
        disconnect_epias(
            plant.pk, access=Platform(op), expected_version=plant_code_state(plant).version
        )
        is True
    )
    manual_prop.refresh_from_db()
    assert manual_prop.resolution == ProposalResolution.SUPERSEDED

    # Held connection: same-EIC connect_epias refuses unreviewed replacement, accepts reviewed one.
    held_prop = PlantCodeProposal.objects.create(
        plant=plant,
        eic=conn.eic,
        proposed_by=op,
        proposed_at=timezone.now(),
        origin=ActingRole.PLATFORM,
        manual_only=True,
        available_at=timezone.now(),
    )
    with pytest.raises(DomainError) as unreviewed:
        connect_epias(
            plant.pk,
            access=Platform(op),
            provider_plant_id=99,
            proposal_id=held_prop.pk,
            expected_version=plant_code_state(plant).version,
        )
    assert unreviewed.value.code == ErrorCode.CONFIGURATION_UNAVAILABLE

    held_prop.manual_error = ErrorCode.EPIAS_PLANT_IDENTITY_MISMATCH
    held_prop.manual_candidates = [{"directory": "realtime", "id": 99, "name": "Replacement"}]
    held_prop.save(update_fields=("manual_error", "manual_candidates"))
    assert (
        connect_epias(
            plant.pk,
            access=Platform(op),
            provider_plant_id=99,
            proposal_id=held_prop.pk,
            expected_version=plant_code_state(plant).version,
        )
        is True
    )

    # Retry on manual_only proposal when verification was cleared queues RECONNECT.
    EicVerification.objects.filter(lookup=held_prop).delete()
    assert (
        retry_eic_lookup(
            plant.pk,
            access=Platform(op),
            proposal_id=held_prop.pk,
            expected_version=plant_code_state(plant).version,
        )
        is True
    )
    ver = EicVerification.objects.get(lookup=held_prop)
    assert ver.action == VerificationAction.RECONNECT
    # verification_is_current returns False when expected_eic mismatches.
    ver.expected_eic = CODE_B
    assert (
        verification_is_current(ver, held_prop, plant, EpiasConnection.objects.get(plant=plant))
        is False
    )
    ver.delete()

    # retry_eic_lookup error paths & manual_only with unapproved plant.
    with pytest.raises(StalePlantCodeError):
        retry_eic_lookup(
            plant.pk, access=Platform(op), proposal_id=held_prop.pk, expected_version="wrong"
        )
    with pytest.raises(StalePlantCodeError):
        retry_eic_lookup(
            plant.pk,
            access=Platform(op),
            proposal_id=999_999,
            expected_version=plant_code_state(plant).version,
        )
    EpiasConnection.objects.filter(plant=plant).update(reconnect_required=False)
    assert (
        retry_eic_lookup(
            plant.pk,
            access=Platform(op),
            proposal_id=held_prop.pk,
            expected_version=plant_code_state(plant).version,
        )
        is False
    )
    EpiasConnection.objects.filter(plant=plant).update(reconnect_required=True)

    # reconnect_epias error paths and automatic same-EIC replacement.
    with pytest.raises(DomainError) as bad_rec_set:
        reconnect_epias(plant.pk, access=Platform(op), expected_version="v1", settlement_plant_id=0)
    assert bad_rec_set.value.code == ErrorCode.INVALID_EPIAS_PLANT

    held_prop.retired_at = timezone.now()
    held_prop.resolution = ProposalResolution.SUPERSEDED
    held_prop.save(update_fields=("retired_at", "resolution"))
    auto_same = PlantCodeProposal.objects.create(
        plant=plant,
        eic=conn.eic,
        proposed_by=member,
        proposed_at=timezone.now(),
        origin=ActingRole.WORKSPACE,
        manual_only=False,
        available_at=timezone.now(),
    )
    assert (
        reconnect_epias(
            plant.pk, access=Platform(op), expected_version=plant_code_state(plant).version
        )
        is True
    )
    auto_same.refresh_from_db()
    assert auto_same.resolution == ProposalResolution.REPLACED

    # Another plant owning CODE_B blocks connect_epias for a proposal targeting CODE_B.
    other_identity = EpiasPlant(8, CODE_B, "Other plant", "Solar")
    connect(
        other_plant,
        op,
        client=cast(EpiasClient, _StubEpiasClient(realtime=(other_identity,))),
        identity=other_identity,
    )
    owned_prop = PlantCodeProposal.objects.open().get(plant=plant)
    owned_prop.retired_at = timezone.now()
    owned_prop.resolution = ProposalResolution.SUPERSEDED
    owned_prop.save(update_fields=("retired_at", "resolution"))
    EicVerification.objects.filter(lookup=owned_prop).delete()
    competing_prop = PlantCodeProposal.objects.create(
        plant=plant,
        eic=CODE_B,
        proposed_by=member,
        proposed_at=timezone.now(),
        origin=ActingRole.WORKSPACE,
        outcome=LookupOutcome.NOT_FOUND,
        available_at=timezone.now(),
    )
    with pytest.raises(DomainError) as owned_conn:
        connect_epias(
            plant.pk,
            access=Platform(op),
            provider_plant_id=99,
            proposal_id=competing_prop.pk,
            expected_version=plant_code_state(plant).version,
        )
    assert owned_conn.value.code == ErrorCode.EIC_CONNECTED_ELSEWHERE

    # Trashed region makes locked_metering_plant return None.
    trash_region(Member(member), plant.region.tenant_id, plant.region.pk)
    with transaction.atomic():
        assert locked_metering_plant(plant.pk) is None


@pytest.mark.usefixtures("fixed_now")
def test_lookup_worker_failure_and_race_boundaries() -> None:
    member, plant, op = _make_approved_plant("LookupBoundary")
    now = timezone.now()

    with transaction.atomic():
        assert _lock_lookup(999_999) is None

    prop = _matched_proposal(plant, member, CODE_A)
    _accept_match(plant, member, prop)
    receipt = prop.accepted_version
    ver = EicVerification.objects.create(
        lookup=prop,
        operator=op,
        action=VerificationAction.CONNECT,
        connection_revision=None,
        expected_eic=CODE_A,
        provider_plant_id=71,
        settlement_plant_id=None,
        available_at=now,
    )
    assert reserve(now, "look_up_eic") == ("look_up_eic", prop.pk)
    run_eic_lookup(
        prop.pk,
        client=cast(EpiasClient, _StubEpiasClient(error=EpiasError("broken", retryable=False))),
    )
    prop = PlantCodeProposal.objects.get(pk=prop.pk)
    assert prop.manual_error == EpiasJobError.PROVIDER_FAILURE
    assert prop.accepted_at == now
    assert prop.accepted_version == receipt
    assert not EicVerification.objects.filter(pk=ver.pk).exists()

    # _finish when EicVerification was concurrently deleted returns cleanly.
    token = uuid4()
    clock = Clock(timezone.now())
    prop.outcome = LookupOutcome.PENDING
    prop.available_at = clock.entered
    prop.save(update_fields=("outcome", "available_at"))
    assert reserve(clock.entered, "look_up_eic") == ("look_up_eic", prop.pk)
    grant("look_up_eic", prop.pk, token, clock.entered + timedelta(minutes=5))
    _finish(
        Claim(prop.pk, token, CODE_A, verification_id=999_999, operator_id=op.pk),
        clock,
        DirectoryMatches(()),
        None,
    )

    _record_failure(prop, prop, timezone.now())
    prop.refresh_from_db()
    assert prop.outcome == LookupOutcome.FAILED
    assert prop.accepted_at == now
    assert prop.accepted_version == receipt


def test_production_review_and_console_form_boundaries() -> None:
    member, plant, op = _make_approved_plant("ReviewBoundary")
    now = timezone.now()

    assert _manual_error_text("") == ""
    assert _manual_error_text(EpiasJobError.PROVIDER_FAILURE) != ""
    assert _manual_error_text(ErrorCode.EPIAS_PLANT_IDENTITY_MISMATCH) != ""

    base_nr = NeedsReviewProposal(
        id=1,
        code=CODE_A,
        review_reason="ambiguous",
        realtime_id=71,
        candidates=(
            {"directory": "realtime", "id": 71, "name": "RT"},
            {"directory": "settlement", "id": 81, "name": "S1"},
            {"directory": "settlement", "id": 82, "name": "S2"},
        ),
    )
    assert len(_candidate_choices(base_nr)) == 2
    one_rt = NeedsReviewProposal(
        id=1,
        code=CODE_A,
        review_reason="manual_error",
        candidates=({"directory": "realtime", "id": 71, "name": "RT"},),
    )
    assert len(_candidate_choices(one_rt)) == 1
    with pytest.raises(ValueError, match="real-time identity"):
        _connect_proposal_option(plant_code_state(plant), one_rt, None)
    set_only = NeedsReviewProposal(
        id=1,
        code=CODE_A,
        review_reason="ambiguous",
        realtime_id=71,
        candidates=({"directory": "settlement", "id": 81, "name": "S1"},),
    )
    assert len(_candidate_choices(set_only)) == 1
    assert (
        _candidate_choices(NeedsReviewProposal(id=1, code=CODE_A, review_reason="ambiguous")) == ()
    )

    # EpiasProposeForm.offers_eic_confirmation branches.
    assert EpiasProposeForm(prefix="epias_propose").offers_eic_confirmation is False
    assert (
        EpiasProposeForm(
            {"epias_propose-eic": MISTYPED}, prefix="epias_propose"
        ).offers_eic_confirmation
        is True
    )
    assert (
        EpiasProposeForm(
            {"epias_propose-eic": CODE_A}, prefix="epias_propose"
        ).offers_eic_confirmation
        is False
    )

    assert production_review(None, now).state == "Not connected"

    # Failed automatic proposal & manual_only not_found & manual_error variants.
    prop = PlantCodeProposal.objects.create(
        plant=plant,
        eic=CODE_A,
        proposed_by=member,
        proposed_at=now,
        origin=ActingRole.WORKSPACE,
        outcome=LookupOutcome.FAILED,
        available_at=now,
    )
    assert production_review(plant, now).recovery[0].action == "epias_retry"

    prop.manual_only = True
    prop.outcome = LookupOutcome.NOT_FOUND
    prop.save(update_fields=("manual_only", "outcome"))
    assert production_review(plant, now).recovery[0].action == "epias_connect"

    prop.manual_error = EpiasJobError.PROVIDER_FAILURE
    prop.save(update_fields=("manual_error",))
    rev_prov = production_review(plant, now)
    assert rev_prov.recovery[0].action == "epias_retry"

    prop.manual_error = ErrorCode.EPIAS_PLANT_IDENTITY_MISMATCH
    prop.manual_candidates = []
    prop.save(update_fields=("manual_error", "manual_candidates"))
    rev_mm = production_review(plant, now)
    assert rev_mm.recovery[0].action == "epias_connect"

    prop.retired_at = now
    prop.resolution = ProposalResolution.SUPERSEDED
    prop.save(update_fields=("retired_at", "resolution"))

    # Connected plant: settlement_candidates review and active manual check.
    conn = connect(plant, op, identity=EpiasPlant(7, "40X000000000001R", "Solar plant", "Solar"))
    conn.settlement_candidates = [
        {"directory": "settlement", "id": 81, "name": "S1"},
        {"directory": "settlement", "id": 82, "name": "S2"},
    ]
    conn.save(update_fields=("settlement_candidates",))
    rev_set = production_review(plant, now)
    assert rev_set.reviews_connection is True
    assert len(rev_set.recovery) == 2

    reconnect_epias(plant.pk, access=Platform(op), expected_version=plant_code_state(plant).version)
    assert production_review(plant, now).can_recheck is False

    disconnect_epias(
        plant.pk, access=Platform(op), expected_version=plant_code_state(plant).version
    )
    reconnect_epias(plant.pk, access=Platform(op), expected_version=plant_code_state(plant).version)
    assert production_review(plant, now).can_recheck is False

    # Console POST missing hidden proposal_id / code returns 400 form errors.
    admin_client, _ = verified_admin()
    url = reverse("admin:workspace_plant", args=(plant.region.pk,))
    version = plant_code_state(plant).version
    for action in ("epias_connect_proposal", "epias_retry", "epias_remove_code"):
        response = admin_client.post(
            url,
            {"action": action, "epias-expected_version": version},
        )
        assert response.status_code == 400

    # _epias re-raises ForbiddenError codes other than PERMISSION_DENIED.
    from django.test import RequestFactory

    post_request = RequestFactory().post(
        url, {"action": "epias_remove_code", "epias-expected_version": version}
    )
    post_request.user = op
    page = _page(post_request, plant.region.pk, "epias_remove_code")

    def _raise_other(_target: Plant) -> tuple[int, str]:
        raise ForbiddenError(ErrorCode.PLATFORM_ADMIN_REQUIRED)

    with pytest.raises(ForbiddenError) as reraised:
        _epias(page, page.epias_version_form, _raise_other)
    assert reraised.value.code == ErrorCode.PLATFORM_ADMIN_REQUIRED


def test_configure_plant_code_option_boundaries(capsys: pytest.CaptureFixture[str]) -> None:
    member, plant, op = _make_approved_plant("CmdBoundary")
    base_args = [
        "--username",
        member.username,
        "--region-id",
        str(plant.region.pk),
        "--plant-id",
        str(plant.pk),
        "--name",
        plant.name,
        "--mounting-type",
        "fixed",
        "--production-start",
        "2024-01-01",
    ]
    with pytest.raises(CommandError, match="--replace-proposal requires --code-version"):
        call_command("configure_plant", *base_args, "--eic", CODE_A, "--replace-proposal", "1")
    with pytest.raises(CommandError, match="--replace-proposal requires --eic"):
        call_command(
            "configure_plant",
            *base_args,
            "--replace-proposal",
            "1",
            "--code-version",
            "v1",
        )
    with pytest.raises(CommandError, match="Current version"):
        call_command(
            "configure_plant",
            *base_args,
            "--eic",
            CODE_A,
            "--replace-proposal",
            "1",
            "--code-version",
            workspace_code_state(plant).version,
        )

    conn = connect(plant, op, identity=EpiasPlant(7, "40X000000000001R", "Solar plant", "Solar"))
    call_command("configure_plant", *base_args, "--eic", conn.eic)
    out = capsys.readouterr().out
    assert "Code version " in out


def test_backfill_code_runs_refuses_ambiguous_configuration_revisions() -> None:
    _, plant, op = _make_approved_plant("MigrationRefusalBoundary")
    conn = connect(plant, op, identity=EpiasPlant(7, "40X000000000001R", "Solar plant", "Solar"))
    now = timezone.now()
    EpiasConnectionRevision.objects.create(
        connection=conn,
        revision=2,
        provider_plant_id=8,
        eic=CODE_B,
        connected_at=now + timedelta(minutes=1),
        meter_period_start=2,
        code_run_start=2,
    )
    EpiasConnectionRevision.objects.create(
        connection=conn,
        revision=3,
        provider_plant_id=7,
        eic=conn.eic,
        connected_at=now + timedelta(minutes=2),
        meter_period_start=3,
        code_run_start=3,
    )
    migration = importlib.import_module("pyracast.plants.migrations.0029_plant_code_run")
    with (
        db_connection.schema_editor() as schema_editor,
        pytest.raises(ValueError, match="refused_config_multiple_code_runs=1"),
    ):
        migration.backfill_code_runs(apps, schema_editor)


def test_trash_restore_without_connection_and_with_open_proposal_only() -> None:
    member, plant, _ = _make_approved_plant("TrashNoConnBoundary")
    propose_code(
        Member(member),
        plant.region.tenant_id,
        plant.region.pk,
        plant.pk,
        CODE_A,
        workspace_code_state(plant).version,
    )
    trash_region(Member(member), plant.region.tenant_id, plant.region.pk)
    open_after_trash = PlantCodeProposal.objects.open().filter(plant=plant)
    assert not open_after_trash.exists()
    restore_region(Member(member), plant.region.tenant_id, plant.region.pk)
    open_after_restore = PlantCodeProposal.objects.open().filter(plant=plant)
    restored = open_after_restore.get()
    assert (restored.eic, restored.restored_from_id, restored.accepted_at) == (CODE_A, None, None)


def test_proposing_connected_code_withdraws_visible_open_proposal_only() -> None:
    member, plant, op = _make_approved_plant("ProposeConnectedWithdraws")
    conn = connect(plant, op, identity=EpiasPlant(7, "40X000000000001R", "Solar plant", "Solar"))
    plant.refresh_from_db()
    initial_configuration_id = plant.current_configuration_id
    tenant_id = plant.region.tenant_id
    region_id = plant.region.pk

    with_other = propose_code(
        Member(member),
        tenant_id,
        region_id,
        plant.pk,
        CODE_B,
        workspace_code_state(plant).version,
    )
    assert not isinstance(with_other.proposal, NoProposal)
    proposal_id = with_other.proposal.id

    reverted = propose_code(
        Member(member),
        tenant_id,
        region_id,
        plant.pk,
        conn.eic,
        with_other.version,
    )
    assert isinstance(reverted.proposal, NoProposal)
    assert reverted.connection.state == "connected"
    assert PlantCodeProposal.objects.get(pk=proposal_id).resolution == ProposalResolution.WITHDRAWN
    assert Plant.objects.get(pk=plant.pk).current_configuration_id == initial_configuration_id
    assert EpiasConnection.objects.get(pk=conn.pk).revision == conn.revision
    assert PlantEvent.objects.filter(
        plant=plant, action=PlantEventAction.PLANT_CODE_PROPOSAL_WITHDRAWN
    ).values_list("actor_id", "details").get() == (
        member.pk,
        {"proposal_id": proposal_id, "code": CODE_B, "origin": "workspace"},
    )

    noop = propose_code(
        Member(member),
        tenant_id,
        region_id,
        plant.pk,
        conn.eic,
        reverted.version,
    )
    assert noop == reverted
    assert (
        PlantEvent.objects.filter(
            plant=plant, action=PlantEventAction.PLANT_CODE_PROPOSAL_WITHDRAWN
        ).count()
        == 1
    )


def test_platform_cannot_queue_manual_selection_on_found_or_non_selectable_proposal() -> None:
    member, plant, op = _make_approved_plant("FoundRefusal")
    prop = _matched_proposal(plant, member, CODE_A, realtime_id=71)
    before = plant_code_state(plant)
    assert isinstance(before.proposal, FoundProposal)

    with pytest.raises(ForbiddenError) as denied:
        connect_epias(
            plant.pk,
            access=Platform(op),
            provider_plant_id=71,
            proposal_id=prop.pk,
            expected_version=before.version,
        )
    assert denied.value.code == ErrorCode.PERMISSION_DENIED
    assert not EicVerification.objects.filter(lookup=prop).exists()
    prop.refresh_from_db()
    assert prop.operator_verified is False
    assert isinstance(plant_code_state(plant).proposal, FoundProposal)

    # Console POST enforces the same role boundary.
    admin_client, _ = verified_admin()
    url = reverse("admin:workspace_plant", args=(plant.region.pk,))
    response = admin_client.post(
        url,
        {
            "action": "epias_connect",
            "epias-proposal_id": prop.pk,
            "epias-provider_plant_id": 71,
            "epias-expected_version": before.version,
        },
    )
    assert response.status_code == 400
    assert b"editing support visit" in response.content
    assert not EicVerification.objects.filter(lookup=prop).exists()
    assert isinstance(plant_code_state(plant).proposal, FoundProposal)

    # Accepted ordinary proposal is also refused with PERMISSION_DENIED.
    _accept_match(plant, member, prop)
    with pytest.raises(ForbiddenError) as denied_accepted:
        connect_epias(
            plant.pk,
            access=Platform(op),
            provider_plant_id=71,
            proposal_id=prop.pk,
            expected_version=plant_code_state(plant).version,
        )
    assert denied_accepted.value.code == ErrorCode.PERMISSION_DENIED
    assert not EicVerification.objects.filter(lookup=prop).exists()

    # Non-selectable states (checking, failed, unnamed) raise stale.
    prop.clear_acceptance()
    prop.offer_realtime_id = None
    prop.offer_registered_name = ""
    prop.offer_settlement_id = None
    for outcome, epias_name in (
        (LookupOutcome.PENDING, "Solar A"),
        (LookupOutcome.FAILED, "Solar A"),
        (LookupOutcome.MATCHED, ""),
    ):
        prop.outcome = outcome
        prop.epias_name = epias_name
        prop.save()
        with pytest.raises(StalePlantCodeError):
            connect_epias(
                plant.pk,
                access=Platform(op),
                provider_plant_id=71,
                proposal_id=prop.pk,
                expected_version=plant_code_state(plant).version,
            )
        assert not EicVerification.objects.filter(lookup=prop).exists()


@pytest.mark.usefixtures("fixed_now")
def test_disconnecting_current_code_preserves_verified_choice_and_review_of_replacement_code() -> (
    None
):
    member, plant, op = _make_approved_plant("DisconnectPreservesB")
    now = timezone.now()
    conn_a = connect(plant, op, identity=EpiasPlant(7, "40X000000000001R", "Solar A", "Solar"))
    assert conn_a.enabled
    EpiasCollectionJob.objects.filter(plant=plant).update(available_at=now + timedelta(hours=1))

    # Propose replacement code B with an ambiguous match; platform selects and verifies a candidate.
    propose_code(
        Member(member),
        plant.region.tenant_id,
        plant.region.pk,
        plant.pk,
        CODE_B,
        workspace_code_state(plant).version,
    )
    prop_b = PlantCodeProposal.objects.open().get(plant=plant)
    ambiguous_client = _StubEpiasClient(
        realtime=(
            EpiasPlant(81, CODE_B, "Solar B1", "Solar"),
            EpiasPlant(82, CODE_B, "Solar B2", "Solar"),
        )
    )
    assert reserve(timezone.now(), "look_up_eic") == ("look_up_eic", prop_b.pk)
    run_eic_lookup(prop_b.pk, client=cast(EpiasClient, ambiguous_client))

    assert connect_epias(
        plant.pk,
        access=Platform(op),
        provider_plant_id=82,
        proposal_id=prop_b.pk,
        expected_version=plant_code_state(plant).version,
    )
    assert reserve(timezone.now(), "look_up_eic") == ("look_up_eic", prop_b.pk)
    run_eic_lookup(prop_b.pk, client=cast(EpiasClient, ambiguous_client))
    prop_b.refresh_from_db()
    assert prop_b.operator_verified is True
    assert WaitingStep.PLANT_CODE_UNRESOLVED in waiting_steps(now).get(plant.region.pk, ())

    # Disconnecting A must preserve B's verified_choice requirement and waiting step.
    assert disconnect_epias(
        plant.pk,
        access=Platform(op),
        expected_version=plant_code_state(plant).version,
    )
    prop_b.refresh_from_db()
    assert prop_b.operator_verified is True
    after_state = plant_code_state(plant)
    assert isinstance(after_state.proposal, NeedsReviewProposal)
    assert after_state.proposal.review_reason == "verified_choice"
    assert WaitingStep.PLANT_CODE_UNRESOLVED in waiting_steps(now).get(plant.region.pk, ())

    # Workspace still cannot connect B without platform confirmation.
    ws_state = workspace_code_state(plant)
    assert isinstance(ws_state.proposal, NeedsReviewProposal)
    with pytest.raises(StalePlantCodeError):
        connect_proposal(
            Member(member),
            plant.region.tenant_id,
            plant.region.pk,
            plant.pk,
            prop_b.pk,
            ws_state.version,
        )

    # Platform confirmation succeeds and switches the plant to B.
    connect_proposal(
        Platform(op),
        plant.region.tenant_id,
        plant.region.pk,
        plant.pk,
        prop_b.pk,
        after_state.version,
    )
    conn_b = EpiasConnection.objects.get(plant=plant)
    assert (conn_b.enabled, conn_b.eic, conn_b.provider_plant_id) == (True, CODE_B, 82)

    # Unresolved manual_error on another replacement proposal also survives disconnect.
    propose_code(
        Member(member),
        plant.region.tenant_id,
        plant.region.pk,
        plant.pk,
        CODE_A,
        workspace_code_state(plant).version,
    )
    prop_a = PlantCodeProposal.objects.open().get(plant=plant)
    prop_a.outcome = LookupOutcome.NOT_FOUND
    prop_a.manual_error = ErrorCode.EPIAS_PLANT_IDENTITY_MISMATCH
    prop_a.manual_candidates = [{"directory": "realtime", "id": 71, "name": "Solar A"}]
    prop_a.save(update_fields=("outcome", "manual_error", "manual_candidates"))
    assert disconnect_epias(
        plant.pk,
        access=Platform(op),
        expected_version=plant_code_state(plant).version,
    )
    prop_a.refresh_from_db()
    assert prop_a.manual_error == ErrorCode.EPIAS_PLANT_IDENTITY_MISMATCH
    assert prop_a.manual_candidates == [{"directory": "realtime", "id": 71, "name": "Solar A"}]


@pytest.mark.usefixtures("fixed_now")
def test_disconnecting_current_code_cancels_queued_verification_of_replacement_code() -> None:
    # Case 1: Disconnect before the worker claims replacement B's queued verification.
    member, plant, op = _make_approved_plant("DisconnectCancelsQueuedB")
    now = timezone.now()
    conn_a = connect(plant, op, identity=EpiasPlant(7, "40X000000000001R", "Solar A", "Solar"))
    EpiasCollectionJob.objects.filter(plant=plant).update(available_at=now + timedelta(hours=1))
    propose_code(
        Member(member),
        plant.region.tenant_id,
        plant.region.pk,
        plant.pk,
        CODE_B,
        workspace_code_state(plant).version,
    )
    prop_b = PlantCodeProposal.objects.open().get(plant=plant)
    assert reserve(timezone.now(), "look_up_eic") == ("look_up_eic", prop_b.pk)
    run_eic_lookup(
        prop_b.pk,
        client=cast(
            EpiasClient,
            _StubEpiasClient(
                realtime=(
                    EpiasPlant(71, CODE_B, "Solar B1", "Solar"),
                    EpiasPlant(72, CODE_B, "Solar B2", "Solar"),
                )
            ),
        ),
    )
    assert connect_epias(
        plant.pk,
        access=Platform(op),
        provider_plant_id=71,
        proposal_id=prop_b.pk,
        expected_version=plant_code_state(plant).version,
    )
    assert EicVerification.objects.filter(lookup=prop_b).exists()

    assert disconnect_epias(
        plant.pk, access=Platform(op), expected_version=plant_code_state(plant).version
    )
    assert not EicVerification.objects.filter(lookup=prop_b).exists()
    prop_b.refresh_from_db()
    assert prop_b.outcome == LookupOutcome.AMBIGUOUS
    assert len(prop_b.candidates) == 2
    assert prop_b.operator_verified is False

    calls: list[str] = []

    class RecordingClient(_StubEpiasClient):
        def list_plants(self, *, deadline: float | None = None) -> tuple[EpiasPlant, ...]:
            calls.append("realtime")
            return super().list_plants(deadline=deadline)

    assert reserve(timezone.now(), "look_up_eic") is None
    run_eic_lookup(
        prop_b.pk,
        client=cast(
            EpiasClient,
            RecordingClient(realtime=(EpiasPlant(71, CODE_B, "Solar B1", "Solar"),)),
        ),
    )
    assert calls == []
    prop_b.refresh_from_db()
    assert prop_b.operator_verified is False
    assert prop_b.provider_plant_id is None
    conn_a.refresh_from_db()
    assert (conn_a.enabled, conn_a.reconnect_required) == (False, True)

    # Case 2: Disconnect while B's verification directory request is in flight.
    member2, plant2, op2 = _make_approved_plant("DisconnectCancelsInFlightB")
    identity2 = EpiasPlant(8, "40W0000000000014", "Solar A2", "Solar")
    conn2 = connect(
        plant2,
        op2,
        cast(EpiasClient, _StubEpiasClient(realtime=(identity2,))),
        identity=identity2,
    )
    EpiasCollectionJob.objects.filter(plant=plant2).update(available_at=now + timedelta(hours=1))
    propose_code(
        Member(member2),
        plant2.region.tenant_id,
        plant2.region.pk,
        plant2.pk,
        CODE_C,
        workspace_code_state(plant2).version,
    )
    prop_c = PlantCodeProposal.objects.open().get(plant=plant2)
    assert reserve(timezone.now(), "look_up_eic") == ("look_up_eic", prop_c.pk)
    run_eic_lookup(
        prop_c.pk,
        client=cast(
            EpiasClient,
            _StubEpiasClient(
                realtime=(
                    EpiasPlant(81, CODE_C, "Solar C1", "Solar"),
                    EpiasPlant(82, CODE_C, "Solar C2", "Solar"),
                )
            ),
        ),
    )
    assert connect_epias(
        plant2.pk,
        access=Platform(op2),
        provider_plant_id=81,
        proposal_id=prop_c.pk,
        expected_version=plant_code_state(plant2).version,
    )

    class DisconnectInFlightClient(_StubEpiasClient):
        def list_plants(self, *, deadline: float | None = None) -> tuple[EpiasPlant, ...]:
            assert disconnect_epias(
                plant2.pk,
                access=Platform(op2),
                expected_version=plant_code_state(plant2).version,
            )
            return super().list_plants(deadline=deadline)

    assert reserve(timezone.now(), "look_up_eic") == ("look_up_eic", prop_c.pk)
    run_eic_lookup(
        prop_c.pk,
        client=cast(
            EpiasClient,
            DisconnectInFlightClient(realtime=(EpiasPlant(81, CODE_C, "Solar C1", "Solar"),)),
        ),
    )
    assert not EicVerification.objects.filter(lookup=prop_c).exists()
    prop_c.refresh_from_db()
    assert prop_c.outcome == LookupOutcome.AMBIGUOUS
    assert len(prop_c.candidates) == 2
    assert prop_c.operator_verified is False
    assert prop_c.provider_plant_id is None
    conn2.refresh_from_db()
    assert (conn2.enabled, conn2.reconnect_required) == (False, True)


@pytest.mark.usefixtures("fixed_now")
def test_manual_provider_failure_requires_explicit_platform_resolution_after_retry() -> None:
    member, plant, op = _make_approved_plant("ManualProviderRetry")
    now = timezone.now()
    propose_code(
        Member(member),
        plant.region.tenant_id,
        plant.region.pk,
        plant.pk,
        CODE_A,
        workspace_code_state(plant).version,
    )
    prop = PlantCodeProposal.objects.open().get(plant=plant)
    assert reserve(timezone.now(), "look_up_eic") == ("look_up_eic", prop.pk)
    run_eic_lookup(prop.pk, client=cast(EpiasClient, _StubEpiasClient(realtime=())))

    assert connect_epias(
        plant.pk,
        access=Platform(op),
        provider_plant_id=71,
        proposal_id=prop.pk,
        expected_version=plant_code_state(plant).version,
    )
    assert reserve(timezone.now(), "look_up_eic") == ("look_up_eic", prop.pk)
    run_eic_lookup(
        prop.pk,
        client=cast(EpiasClient, _StubEpiasClient(error=EpiasError("down", retryable=False))),
    )
    prop.refresh_from_db()
    assert prop.manual_error == EpiasJobError.PROVIDER_FAILURE
    review_after_failure = production_review(plant, now)
    assert review_after_failure.state == "EIC verification failed"
    assert [choice.action for choice in review_after_failure.recovery] == [
        "epias_retry",
        "epias_connect",
    ]
    assert WaitingStep.PLANT_CODE_UNRESOLVED in waiting_steps(now).get(plant.region.pk, ())

    # Retrying queues an automatic lookup without clearing manual_error or the waiting step.
    assert retry_eic_lookup(
        plant.pk,
        access=Platform(op),
        proposal_id=prop.pk,
        expected_version=plant_code_state(plant).version,
    )
    prop.refresh_from_db()
    assert prop.manual_error == EpiasJobError.PROVIDER_FAILURE
    assert WaitingStep.PLANT_CODE_UNRESOLVED in waiting_steps(now).get(plant.region.pk, ())

    # Automatic lookup matches another ID (99): manual_error stays set so workspace cannot connect.
    assert reserve(timezone.now(), "look_up_eic") == ("look_up_eic", prop.pk)
    run_eic_lookup(
        prop.pk,
        client=cast(
            EpiasClient,
            _StubEpiasClient(realtime=(EpiasPlant(99, CODE_A, "Different Solar", "Solar"),)),
        ),
    )
    prop.refresh_from_db()
    assert prop.manual_error == EpiasJobError.PROVIDER_FAILURE
    assert prop.provider_plant_id == 99
    state_after_retry = plant_code_state(plant).proposal
    assert isinstance(state_after_retry, NeedsReviewProposal)
    assert state_after_retry.review_reason == "manual_error"
    assert state_after_retry.realtime_id == 99
    assert WaitingStep.PLANT_CODE_UNRESOLVED in waiting_steps(now).get(plant.region.pk, ())
    with pytest.raises(StalePlantCodeError):
        connect_proposal(
            Member(member),
            plant.region.tenant_id,
            plant.region.pk,
            plant.pk,
            prop.pk,
            workspace_code_state(plant).version,
        )
    review_after_retry = production_review(plant, now)
    assert review_after_retry.state == "EIC verification failed"
    assert [(choice.action, choice.realtime_id) for choice in review_after_retry.recovery] == [
        ("epias_retry", None),
        ("epias_connect", 99),
        ("epias_connect", None),
    ]

    # Explicit platform choice verifies ID 99 into verified_choice, then platform confirms Connect.
    assert connect_epias(
        plant.pk,
        access=Platform(op),
        provider_plant_id=99,
        proposal_id=prop.pk,
        expected_version=plant_code_state(plant).version,
    )
    assert reserve(timezone.now(), "look_up_eic") == ("look_up_eic", prop.pk)
    run_eic_lookup(
        prop.pk,
        client=cast(
            EpiasClient,
            _StubEpiasClient(realtime=(EpiasPlant(99, CODE_A, "Different Solar", "Solar"),)),
        ),
    )
    verified_state = plant_code_state(plant)
    assert isinstance(verified_state.proposal, NeedsReviewProposal)
    assert verified_state.proposal.review_reason == "verified_choice"
    connect_proposal(
        Platform(op),
        plant.region.tenant_id,
        plant.region.pk,
        plant.pk,
        prop.pk,
        verified_state.version,
    )
    assert EpiasConnection.objects.get(plant=plant).provider_plant_id == 99
    assert WaitingStep.PLANT_CODE_UNRESOLVED not in waiting_steps(now).get(plant.region.pk, ())
    EpiasCollectionJob.objects.filter(plant=plant).update(available_at=now + timedelta(hours=1))

    # Direct re-verification after a manual provider failure (without retry) also recovers.
    member2, plant2, op2 = _make_approved_plant("ManualProviderDirectReverify")
    propose_code(
        Member(member2),
        plant2.region.tenant_id,
        plant2.region.pk,
        plant2.pk,
        CODE_B,
        workspace_code_state(plant2).version,
    )
    prop2 = PlantCodeProposal.objects.open().get(plant=plant2)
    assert reserve(timezone.now(), "look_up_eic") == ("look_up_eic", prop2.pk)
    run_eic_lookup(prop2.pk, client=cast(EpiasClient, _StubEpiasClient(realtime=())))
    assert connect_epias(
        plant2.pk,
        access=Platform(op2),
        provider_plant_id=71,
        proposal_id=prop2.pk,
        expected_version=plant_code_state(plant2).version,
    )
    assert reserve(timezone.now(), "look_up_eic") == ("look_up_eic", prop2.pk)
    run_eic_lookup(
        prop2.pk,
        client=cast(EpiasClient, _StubEpiasClient(error=EpiasError("down", retryable=False))),
    )
    assert connect_epias(
        plant2.pk,
        access=Platform(op2),
        provider_plant_id=71,
        proposal_id=prop2.pk,
        expected_version=plant_code_state(plant2).version,
    )
    assert reserve(timezone.now(), "look_up_eic") == ("look_up_eic", prop2.pk)
    run_eic_lookup(
        prop2.pk,
        client=cast(
            EpiasClient,
            _StubEpiasClient(realtime=(EpiasPlant(71, CODE_B, "Recovered Solar", "Solar"),)),
        ),
    )
    verified2 = plant_code_state(plant2)
    assert isinstance(verified2.proposal, NeedsReviewProposal)
    assert verified2.proposal.review_reason == "verified_choice"
    connect_proposal(
        Platform(op2),
        plant2.region.tenant_id,
        plant2.region.pk,
        plant2.pk,
        prop2.pk,
        verified2.version,
    )
    assert EpiasConnection.objects.get(plant=plant2).provider_plant_id == 71

    # A manual_only recheck proposal with provider failure keeps retry-only recovery.
    prop2_recheck = PlantCodeProposal.objects.create(
        plant=plant2,
        eic=CODE_B,
        proposed_by=op2,
        proposed_at=now,
        origin=ActingRole.PLATFORM,
        manual_only=True,
        manual_error=EpiasJobError.PROVIDER_FAILURE,
        available_at=now,
    )
    recheck_review = production_review(plant2, now)
    assert [choice.action for choice in recheck_review.recovery] == ["epias_retry"]
    assert retry_eic_lookup(
        plant2.pk,
        access=Platform(op2),
        proposal_id=prop2_recheck.pk,
        expected_version=plant_code_state(plant2).version,
    )
    assert EicVerification.objects.get(lookup=prop2_recheck).action == VerificationAction.RECONNECT


def test_connect_epias_without_proposal_id_refuses_when_proposal_is_open() -> None:
    member, plant, op = _make_approved_plant("ConnectWithoutProposalOpen")
    connect(plant, op, identity=EpiasPlant(7, "40X000000000001R", "Solar plant", "Solar"))

    # An open workspace proposal blocks creating a direct manual_only verification.
    propose_code(
        Member(member),
        plant.region.tenant_id,
        plant.region.pk,
        plant.pk,
        CODE_B,
        workspace_code_state(plant).version,
    )
    workspace_prop = PlantCodeProposal.objects.open().get(plant=plant)
    state_with_workspace = plant_code_state(plant)
    with pytest.raises(StalePlantCodeError) as workspace_err:
        connect_epias(
            plant.pk,
            access=Platform(op),
            provider_plant_id=7,
            settlement_plant_id=90,
            expected_version=state_with_workspace.version,
        )
    assert workspace_err.value.current == state_with_workspace
    open_ids = list(
        PlantCodeProposal.objects.open().filter(plant=plant).values_list("pk", flat=True)
    )
    assert open_ids == [workspace_prop.pk]
    has_verification = EicVerification.objects.filter(lookup__plant=plant).exists()
    assert not has_verification

    # Withdrawing the proposal lets proposal_id=None queue a manual_only verification,
    # and a second proposal_id=None call with the new version is refused while it stays open.
    withdraw_proposal(
        Member(member),
        plant.region.tenant_id,
        plant.region.pk,
        plant.pk,
        workspace_prop.pk,
        workspace_code_state(plant).version,
    )
    queued = connect_epias(
        plant.pk,
        access=Platform(op),
        provider_plant_id=7,
        settlement_plant_id=90,
        expected_version=plant_code_state(plant).version,
    )
    assert queued is True
    manual_prop = PlantCodeProposal.objects.open().get(plant=plant)
    verification = EicVerification.objects.get(lookup=manual_prop)
    state_with_manual = plant_code_state(plant)
    with pytest.raises(StalePlantCodeError) as manual_err:
        connect_epias(
            plant.pk,
            access=Platform(op),
            provider_plant_id=7,
            settlement_plant_id=91,
            expected_version=state_with_manual.version,
        )
    assert manual_err.value.current == state_with_manual
    still_open = list(
        PlantCodeProposal.objects.open().filter(plant=plant).values_list("pk", flat=True)
    )
    assert still_open == [manual_prop.pk]
    still_verification = EicVerification.objects.get(lookup=manual_prop)
    assert (still_verification.pk, still_verification.settlement_plant_id) == (
        verification.pk,
        90,
    )


@pytest.mark.usefixtures("fixed_now")
def test_disconnect_after_queued_verification_preserves_manual_error_on_matched_replacement() -> (
    None
):
    member, plant, op = _make_approved_plant("DisconnectKeepsManualError")
    now = timezone.now()
    conn_a = connect(plant, op, identity=EpiasPlant(7, "40X000000000001R", "Solar A", "Solar"))
    assert conn_a.enabled
    EpiasCollectionJob.objects.filter(plant=plant).update(available_at=now + timedelta(hours=1))

    # Replacement code B fails lookup, fails manual verification, then retry matches ID 99
    # while manual_error keeps it under platform review.
    propose_code(
        Member(member),
        plant.region.tenant_id,
        plant.region.pk,
        plant.pk,
        CODE_B,
        workspace_code_state(plant).version,
    )
    prop_b = PlantCodeProposal.objects.open().get(plant=plant)
    reserved = reserve(timezone.now(), "look_up_eic")
    assert reserved == ("look_up_eic", prop_b.pk)
    run_eic_lookup(prop_b.pk, client=cast(EpiasClient, _StubEpiasClient(realtime=())))

    queued = connect_epias(
        plant.pk,
        access=Platform(op),
        provider_plant_id=71,
        proposal_id=prop_b.pk,
        expected_version=plant_code_state(plant).version,
    )
    assert queued is True
    reserved = reserve(timezone.now(), "look_up_eic")
    assert reserved == ("look_up_eic", prop_b.pk)
    run_eic_lookup(
        prop_b.pk,
        client=cast(EpiasClient, _StubEpiasClient(error=EpiasError("down", retryable=False))),
    )
    retried = retry_eic_lookup(
        plant.pk,
        access=Platform(op),
        proposal_id=prop_b.pk,
        expected_version=plant_code_state(plant).version,
    )
    assert retried is True
    reserved = reserve(timezone.now(), "look_up_eic")
    assert reserved == ("look_up_eic", prop_b.pk)
    run_eic_lookup(
        prop_b.pk,
        client=cast(
            EpiasClient,
            _StubEpiasClient(realtime=(EpiasPlant(99, CODE_B, "Matched Solar B", "Solar"),)),
        ),
    )
    prop_b.refresh_from_db()
    assert (prop_b.outcome, prop_b.provider_plant_id, prop_b.manual_error) == (
        LookupOutcome.MATCHED,
        99,
        EpiasJobError.PROVIDER_FAILURE,
    )

    # Queue verification of ID 99, then disconnect A before the worker finishes.
    requeued = connect_epias(
        plant.pk,
        access=Platform(op),
        provider_plant_id=99,
        proposal_id=prop_b.pk,
        expected_version=plant_code_state(plant).version,
    )
    assert requeued is True
    has_verification = EicVerification.objects.filter(lookup=prop_b).exists()
    assert has_verification
    prop_b.refresh_from_db()
    assert prop_b.manual_error == EpiasJobError.PROVIDER_FAILURE

    disconnected = disconnect_epias(
        plant.pk,
        access=Platform(op),
        expected_version=plant_code_state(plant).version,
    )
    assert disconnected is True
    has_verification = EicVerification.objects.filter(lookup=prop_b).exists()
    assert not has_verification
    prop_b.refresh_from_db()
    assert (prop_b.outcome, prop_b.provider_plant_id, prop_b.manual_error) == (
        LookupOutcome.MATCHED,
        99,
        EpiasJobError.PROVIDER_FAILURE,
    )
    after_state = plant_code_state(plant)
    assert isinstance(after_state.proposal, NeedsReviewProposal)
    assert after_state.proposal.review_reason == "manual_error"
    steps = waiting_steps(now).get(plant.region.pk, ())
    assert WaitingStep.PLANT_CODE_UNRESOLVED in steps

    # Workspace Connect must remain unavailable until platform completes verification.
    ws_state = workspace_code_state(plant)
    assert isinstance(ws_state.proposal, NeedsReviewProposal)
    assert ws_state.proposal.review_reason == "manual_error"
    with pytest.raises(StalePlantCodeError):
        connect_proposal(
            Member(member),
            plant.region.tenant_id,
            plant.region.pk,
            plant.pk,
            prop_b.pk,
            ws_state.version,
        )

    # Completing a fresh verification clears manual_error and moves to verified_choice.
    final_queue = connect_epias(
        plant.pk,
        access=Platform(op),
        provider_plant_id=99,
        proposal_id=prop_b.pk,
        expected_version=after_state.version,
    )
    assert final_queue is True
    reserved = reserve(timezone.now(), "look_up_eic")
    assert reserved == ("look_up_eic", prop_b.pk)
    run_eic_lookup(
        prop_b.pk,
        client=cast(
            EpiasClient,
            _StubEpiasClient(realtime=(EpiasPlant(99, CODE_B, "Matched Solar B", "Solar"),)),
        ),
    )
    prop_b.refresh_from_db()
    assert (prop_b.manual_error, prop_b.operator_verified) == ("", True)
    verified = plant_code_state(plant)
    assert isinstance(verified.proposal, NeedsReviewProposal)
    assert verified.proposal.review_reason == "verified_choice"


@pytest.mark.usefixtures("fixed_now")
def test_duplicate_retry_while_manual_error_lookup_is_in_flight_applies_result_once() -> None:
    member, plant, op = _make_approved_plant("DuplicateRetryInFlight")
    propose_code(
        Member(member),
        plant.region.tenant_id,
        plant.region.pk,
        plant.pk,
        CODE_A,
        workspace_code_state(plant).version,
    )
    prop = PlantCodeProposal.objects.open().get(plant=plant)
    reserved = reserve(timezone.now(), "look_up_eic")
    assert reserved == ("look_up_eic", prop.pk)
    run_eic_lookup(prop.pk, client=cast(EpiasClient, _StubEpiasClient(realtime=())))

    queued = connect_epias(
        plant.pk,
        access=Platform(op),
        provider_plant_id=71,
        proposal_id=prop.pk,
        expected_version=plant_code_state(plant).version,
    )
    assert queued is True
    reserved = reserve(timezone.now(), "look_up_eic")
    assert reserved == ("look_up_eic", prop.pk)
    run_eic_lookup(
        prop.pk,
        client=cast(EpiasClient, _StubEpiasClient(error=EpiasError("down", retryable=False))),
    )
    version = plant_code_state(plant).version

    # First retry queues the automatic lookup while retaining manual_error.
    first_retry = retry_eic_lookup(
        plant.pk,
        access=Platform(op),
        proposal_id=prop.pk,
        expected_version=version,
    )
    assert first_retry is True
    # Visible state and version are unchanged; a queued duplicate retry is a no-op.
    assert plant_code_state(plant).version == version
    queued_duplicate = retry_eic_lookup(
        plant.pk,
        access=Platform(op),
        proposal_id=prop.pk,
        expected_version=version,
    )
    assert queued_duplicate is False

    # A duplicate retry submitted while the first worker holds its lease must not clear it.
    calls: list[str] = []
    duplicate_returns: list[bool] = []

    class DuplicateRetryClient(_StubEpiasClient):
        def list_plants(self, *, deadline: float | None = None) -> tuple[EpiasPlant, ...]:
            calls.append("realtime")
            duplicate_returns.append(
                retry_eic_lookup(
                    plant.pk,
                    access=Platform(op),
                    proposal_id=prop.pk,
                    expected_version=version,
                )
            )
            return super().list_plants(deadline=deadline)

    reserved = reserve(timezone.now(), "look_up_eic")
    assert reserved == ("look_up_eic", prop.pk)
    run_eic_lookup(
        prop.pk,
        client=cast(
            EpiasClient,
            DuplicateRetryClient(realtime=(EpiasPlant(99, CODE_A, "Recovered Solar", "Solar"),)),
        ),
    )
    assert duplicate_returns == [False]
    assert calls == ["realtime"]
    prop.refresh_from_db()
    assert (prop.outcome, prop.provider_plant_id, prop.manual_error) == (
        LookupOutcome.MATCHED,
        99,
        EpiasJobError.PROVIDER_FAILURE,
    )
    next_reserved = reserve(timezone.now(), "look_up_eic")
    assert next_reserved is None


@pytest.mark.parametrize("returned_id", [71, 73])
def test_a_refused_manual_choice_rechecks_the_frozen_offer(returned_id: int) -> None:
    member, plant, operator = _make_approved_plant("manual-after-match")
    proposal = _matched_proposal(plant, member, CODE_A)
    _accept_match(plant, member, proposal)
    proposal.manual_error = EpiasJobError.PROVIDER_FAILURE
    proposal.save(update_fields=("manual_error",))
    queued = connect_epias(
        plant.pk,
        access=Platform(operator),
        provider_plant_id=72,
        proposal_id=proposal.pk,
        expected_version=plant_code_state(plant).version,
    )
    assert queued
    reserved = reserve(timezone.now(), "look_up_eic")
    assert reserved == ("look_up_eic", proposal.pk)
    answer = EpiasPlant(returned_id, CODE_A, "Alpha SPP", "Solar")
    run_eic_lookup(proposal.pk, client=cast(EpiasClient, _StubEpiasClient(realtime=(answer,))))

    current = PlantCodeProposal.objects.open().get(plant=plant)
    assert current.manual_error == ErrorCode.EPIAS_PLANT_IDENTITY_MISMATCH
    assert not current.operator_verified
    assert current.manual_candidates == [
        {"directory": "realtime", "id": returned_id, "name": "Alpha SPP"}
    ]
    assert current.outcome == LookupOutcome.MATCHED
    assert current.provider_plant_id == current.offer_realtime_id == returned_id
    assert current.offer_registered_name == "Alpha SPP"
    if returned_id == 71:
        assert current.pk == proposal.pk
        assert current.offer_settlement_id == current.accepted_settlement_id == 81
        assert current.accepted_version == proposal.accepted_version != ""
    else:
        assert current.pk != proposal.pk
        assert current.offer_settlement_id is None
        assert current.accepted_at is None
        proposal.refresh_from_db()
        assert proposal.resolution == ProposalResolution.REPLACED
    assert connect_accepted_proposal(current.pk) is False


def test_a_refused_manual_choice_before_a_named_match_keeps_the_original_proposal() -> None:
    member, plant, operator = _make_approved_plant("manual-before-match")
    now = timezone.now()
    proposal = PlantCodeProposal.objects.create(
        plant=plant,
        eic=CODE_A,
        proposed_by=member,
        proposed_at=now,
        origin=ActingRole.WORKSPACE,
        available_at=now,
        outcome=LookupOutcome.NOT_FOUND,
        looked_up_at=now,
    )
    verification = EicVerification.objects.create(
        lookup=proposal,
        operator=operator,
        action=VerificationAction.CONNECT,
        expected_eic=CODE_A,
        provider_plant_id=71,
        available_at=now,
    )
    record_proposal_result(
        plant, None, proposal, DirectoryMatches(()), now, verification=verification
    )
    proposal.refresh_from_db()
    assert proposal.manual_error == ErrorCode.EPIAS_PLANT_IDENTITY_MISMATCH
    assert proposal.outcome == LookupOutcome.NOT_FOUND
    assert proposal.retired_at is None
    assert proposal.offer_realtime_id is None
    assert not EicVerification.objects.filter(lookup=proposal).exists()
