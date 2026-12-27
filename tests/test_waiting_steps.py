from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

import pytest
from django.contrib.auth.models import User
from django.core.management import CommandError, call_command
from django.urls import reverse

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import Tenant
from pyracast.incidents.candidates import review_candidate, take_back_refusal
from pyracast.metering import official_schedules
from pyracast.metering.code_state import (
    NeedsReviewProposal,
    batched_workspace_code_readiness,
    plant_code_state,
    workspace_code_state,
)
from pyracast.metering.models import (
    EicVerification,
    EpiasConnection,
    EpiasConnectionRevision,
    EpiasJobStatus,
    LookupOutcome,
    OfficialScheduleBasis,
    OfficialScheduleDiscoveryError,
    OfficialScheduleMapping,
    PlantCodeProposal,
    ScheduleDiscoveryJob,
)
from pyracast.metering.official_schedules import (
    confirm_official_schedule_basis,
    set_unseen_plan_bases,
)
from pyracast.orchestration.delivery_health import (
    DISPATCH_LAG,
    Window,
    check,
    delivery_health,
    listed,
)
from pyracast.orchestration.waiting_steps import WaitingStep, waiting_steps
from pyracast.plants.approval import decide_review, resubmit_region
from pyracast.plants.events import DisconnectCause
from pyracast.plants.models import (
    MeasurementBasis,
    Plant,
)
from pyracast.platform_admin import first_page, plant_list
from pyracast.platform_admin.plant_list import plant_list_context
from pyracast.regions.models import (
    AuditAction,
    AuditEvent,
    Region,
    RegionLocationChangeRequest,
    RegionStatus,
)
from pyracast.regions.operations import reject_location_change, request_location_change
from tests.support.budgets import captured_statements
from tests.support.customer_ranks import only_pyracast_looks
from tests.support.delivery_health import AnsweringBroker, dispatched
from tests.support.domain import NOW, System
from tests.support.meter_periods import seed_activation
from tests.support.metering import disconnect
from tests.support.official_schedule import automatic_mapping, stored_snapshot
from tests.support.official_schedule_jobs import TODAY, JobProvider, manual_mapping
from tests.support.plant_operations import make_plant
from tests.support.stop_questions import RUNNING, asked_stop
from tests.support.trash_operations import sibling_plant
from tests.support.weather_loads import weather_feed

pytestmark = pytest.mark.django_db(transaction=True)
KEY = "steps_waiting_for_platform_admin"
DAY = timedelta(days=1)
# Measured once on PostgreSQL: the statements all plan-linked plants together add to the report.
PLAN_STEP_STATEMENTS = 5

type Scenario = Callable[[System, Plant], Callable[[], None]]


def waiting_count(now: datetime = NOW) -> int:
    return delivery_health(now).counts.get(KEY, 0)


def listed_regions(now: datetime = NOW) -> list[int]:
    return sorted(listed(check(KEY), Window(now, DISPATCH_LAG)).values_list("pk", flat=True))


def schedule_link(region_id: int, fragment: str) -> str:
    return f"{reverse('admin:workspace_official_schedules', args=(region_id,))}{fragment}"


def plant_page(region_id: int, fragment: str | None = None) -> str:
    return reverse("admin:workspace_plant", args=(region_id,), fragment=fragment)


def schedule_connection(plant: Plant, system: System) -> EpiasConnectionRevision:
    connection = EpiasConnection.objects.create(
        plant=plant,
        provider_plant_id=788,
        eic="40W000000000788C",
        name=plant.name,
        connected_by=system.admin,
    )
    return seed_activation(connection, NOW, code_run_start=connection.revision)


def discovery(revision: EpiasConnectionRevision, reason: str) -> ScheduleDiscoveryJob:
    return ScheduleDiscoveryJob.objects.create(
        connection_revision=revision,
        available_at=NOW,
        status=EpiasJobStatus.FAILED,
        last_error=reason,
    )


def plan_link_review(system: System, plant: Plant) -> Callable[[], None]:
    discovery(schedule_connection(plant, system), OfficialScheduleDiscoveryError.AMBIGUOUS)

    def map_by_hand() -> None:
        manual_mapping(system, plant)

    return map_by_hand


def plan_basis_unconfirmed(system: System, plant: Plant) -> Callable[[], None]:
    mapping = automatic_mapping(system, plant, TODAY - 4 * DAY, NOW)
    stored_snapshot(mapping, TODAY, NOW)

    def confirm() -> None:
        confirm_official_schedule_basis(
            mapping.pk,
            actor=system.admin,
            starts_on=None,
            measurement_basis=MeasurementBasis.NET_EXPORT,
        )

    return confirm


def plant_code_unresolved(system: System, plant: Plant) -> Callable[[], None]:
    lookup = PlantCodeProposal.objects.create(
        plant=plant,
        eic="48W0000000001234",
        available_at=NOW,
        outcome=LookupOutcome.NOT_FOUND,
    )

    def match() -> None:
        PlantCodeProposal.objects.filter(pk=lookup.pk).update(
            outcome=LookupOutcome.MATCHED,
            provider_plant_id=7,
            epias_name="Solar plant",
            offer_realtime_id=7,
            offer_registered_name="Solar plant",
        )

    return match


def readings_missing(system: System, plant: Plant) -> Callable[[], None]:
    card = asked_stop(plant, NOW - timedelta(days=1, hours=3), NOW - timedelta(days=1))
    scope = (Member(system.member), system.tenant.pk, plant.region_id, plant.pk)
    review_candidate(*scope, candidate_id=card.pk, expected_revision=1, decision=RUNNING)

    def take_back() -> None:
        take_back_refusal(*scope, candidate_id=card.pk, expected_revision=2)

    return take_back


def plant_review(system: System, plant: Plant) -> Callable[[], None]:
    regions = Region.objects.filter(pk=plant.region_id)
    regions.update(status=RegionStatus.PENDING)

    def approve() -> None:
        regions.update(status=RegionStatus.APPROVED)

    return approve


def location_change_review(system: System, plant: Plant) -> Callable[[], None]:
    change = request_location_change(
        Member(system.member),
        plant.region_id,
        system.tenant.pk,
        expected_revision=plant.region.revision,
        latitude=41,
        longitude=30,
    )

    def reject() -> None:
        reject_location_change(system.admin, change.pk, expected_revision=change.base_revision)

    return reject


SCENARIOS: dict[str, tuple[Scenario, str, Callable[[int], str]]] = {
    "plant_review": (plant_review, "Review the plant", plant_page),
    "location_change_review": (
        location_change_review,
        "Review the location change",
        lambda region: plant_page(region, "location-title"),
    ),
    "plan_link_review": (
        plan_link_review,
        "Review the plant and units",
        lambda region: schedule_link(region, "?advanced=1#catalog-title"),
    ),
    "plan_basis_unconfirmed": (
        plan_basis_unconfirmed,
        "Confirm what the plan measures",
        lambda region: schedule_link(region, "#basis-title"),
    ),
    "plant_code_unresolved": (
        plant_code_unresolved,
        "Check the plant code",
        lambda region: plant_page(region, "production-data-title"),
    ),
    "readings_missing": (
        readings_missing,
        "Find the missing production readings",
        lambda region: plant_page(region, "production-data-title"),
    ),
}


@pytest.fixture
def plant(monkeypatch: pytest.MonkeyPatch) -> tuple[System, Plant]:
    system, plant = make_plant(monkeypatch)
    monkeypatch.setattr(official_schedules, "get_epias_client", JobProvider)
    return system, plant


def other_workspace_plant(system: System) -> Plant:
    other = sibling_plant(system)
    Region.objects.filter(pk=other.region_id).update(tenant=Tenant.objects.create(name="Other"))
    return other


def actions(region_id: int) -> list[tuple[str, str]]:
    (summary,) = [row for row in plant_list_context("", "", "1", KEY)["plants"]]
    assert summary.id == region_id
    return [(action.label, action.url) for action in summary.issue_actions]


@pytest.mark.parametrize("reason", sorted(SCENARIOS))
def test_the_count_the_listed_plants_and_their_action_links_agree_for_each_step(
    plant: tuple[System, Plant], reason: str
) -> None:
    system, waiting = plant
    other_workspace_plant(system)
    scenario, label, url = SCENARIOS[reason]
    scenario(system, waiting)

    assert waiting_count() == 1
    assert listed_regions() == [waiting.region_id]
    assert actions(waiting.region_id) == [(label, url(waiting.region_id))]


def test_a_plant_with_two_steps_counts_once_and_shows_both_links_in_step_order(
    plant: tuple[System, Plant], monkeypatch: pytest.MonkeyPatch
) -> None:
    system, waiting = plant
    plant_code_unresolved(system, waiting)
    readings_missing(system, waiting)
    decided: list[int] = []
    decide = plant_list.__dict__.get("waiting_steps")

    def spy(now: datetime, **kwargs: Any) -> Any:
        decided.append(1)
        assert decide is not None
        return decide(now, **kwargs)

    monkeypatch.setattr(plant_list, "waiting_steps", spy, raising=False)

    assert waiting_count() == 1
    assert actions(waiting.region_id) == [
        ("Check the plant code", plant_page(waiting.region_id, "production-data-title")),
        (
            "Find the missing production readings",
            plant_page(waiting.region_id, "production-data-title"),
        ),
    ]
    assert decided == [1]


@pytest.mark.parametrize("case", ["closed_period", "manual_over_automatic"])
def test_a_plan_link_that_needs_nobody_raises_no_step(
    plant: tuple[System, Plant], case: str
) -> None:
    system, linked = plant
    mapping = automatic_mapping(system, linked, TODAY - 30 * DAY, NOW)
    if case == "closed_period":
        OfficialScheduleMapping.objects.filter(pk=mapping.pk).update(ends_before=TODAY - 20 * DAY)
    else:
        assert mapping.connection_revision is not None
        discovery(mapping.connection_revision, OfficialScheduleDiscoveryError.AMBIGUOUS)
        manual_mapping(system, linked)

    assert check(KEY).scope == "sites"
    assert waiting_count() == 0


@pytest.mark.parametrize("reason", sorted(SCENARIOS))
def test_each_step_clears_at_the_next_report_after_the_person_acts(
    plant: tuple[System, Plant], reason: str
) -> None:
    system, waiting = plant
    act = SCENARIOS[reason][0](system, waiting)
    assert waiting_count() == 1

    act()

    assert waiting_count() == 0
    assert KEY in delivery_health(NOW).counts


def exit_failed() -> bool:
    try:
        call_command("check_delivery_health")
    except CommandError:
        return True
    return False


def test_the_health_command_fails_while_a_step_waits_and_passes_after(
    plant: tuple[System, Plant], monkeypatch: pytest.MonkeyPatch
) -> None:
    system, waiting = plant
    monkeypatch.setattr("pyracast.background.broker.make_broker", AnsweringBroker)
    dispatched(NOW)
    act = plant_code_unresolved(system, waiting)

    assert exit_failed() is True
    assert delivery_health(NOW).alarms == {KEY: 1}
    act()
    assert exit_failed() is False


def missed_plan_day(system: System, plant: Plant) -> None:
    from pyracast.metering.models import EpiasJobError, OfficialScheduleJob

    mapping = automatic_mapping(system, plant, TODAY - 4 * DAY, NOW)
    confirm_official_schedule_basis(
        mapping.pk,
        actor=system.admin,
        starts_on=None,
        measurement_basis=MeasurementBasis.NET_EXPORT,
    )
    OfficialScheduleJob.objects.create(
        mapping=mapping,
        target_date=TODAY - DAY,
        available_at=NOW,
        status=EpiasJobStatus.FAILED,
        last_error=EpiasJobError.PROVIDER_FAILURE,
    )


def manual_hold(system: System, plant: Plant) -> None:
    from tests.support.metering import connect

    connect(plant, system.admin)
    disconnect(plant, system.admin)


def discovery_waiting_for_access(system: System, plant: Plant) -> None:
    revision = schedule_connection(plant, system)
    ScheduleDiscoveryJob.objects.create(
        connection_revision=revision,
        available_at=NOW,
        status=EpiasJobStatus.PENDING,
        last_error=OfficialScheduleDiscoveryError.CREDENTIALS_UNAVAILABLE,
    )


def site_without_plant(system: System, plant: Plant) -> None:
    Region.objects.create(
        tenant=system.tenant, name="Unfinished", latitude=39, longitude=32, timezone="UTC"
    )


@pytest.mark.parametrize(
    "state",
    [
        missed_plan_day,
        manual_hold,
        discovery_waiting_for_access,
        site_without_plant,
    ],
)
def test_states_outside_the_class_raise_no_step(
    plant: tuple[System, Plant], state: Callable[[System, Plant], None]
) -> None:
    state(*plant)

    assert waiting_count() == 0


def test_a_plant_in_review_waits_only_for_its_review(plant: tuple[System, Plant]) -> None:
    system, waiting = plant
    plant_review(system, waiting)
    plant_code_unresolved(system, waiting)

    assert waiting_steps(NOW) == {waiting.region_id: (WaitingStep.PLANT_REVIEW,)}


def test_approvals_are_listed_with_the_time_they_were_sent(
    plant: tuple[System, Plant],
) -> None:
    system, waiting = plant

    def since() -> list[datetime | None]:
        (summary,) = plant_list_context("", "", "1", KEY)["plants"]
        return [action.since for action in summary.issue_actions]

    location_change_review(system, waiting)
    change = RegionLocationChangeRequest.objects.get()
    assert since() == [change.created_at]
    reject_location_change(system.admin, change.pk, expected_revision=change.base_revision)

    regions = Region.objects.filter(pk=waiting.region_id)
    regions.update(status=RegionStatus.PENDING)
    assert since() == [None]
    AuditEvent.objects.filter(action=AuditAction.REGION_APPROVED).delete()
    assert since() == [regions.get().created_at]

    decide_review(system.admin, waiting.region_id, "reject", reason="Wrong panel power")
    assert waiting_count() == 0
    AuditEvent.objects.filter(action=AuditAction.REGION_REJECTED).update(created_at=NOW - DAY)
    resubmit_region(
        Member(system.member),
        system.tenant.pk,
        waiting.region_id,
        expected_revision=regions.get().revision,
    )
    resubmitted = AuditEvent.objects.get(action=AuditAction.REGION_RESUBMITTED).created_at
    assert since() == [resubmitted]


def test_a_stopped_weather_history_keeps_its_own_alarm_and_raises_no_step(
    plant: tuple[System, Plant],
) -> None:
    weather_feed(plant[1], "stopped")

    counts = delivery_health(NOW).counts

    assert counts["weather_history_stopped"] == 1
    assert counts.get(KEY, 0) == 0


def report_statements() -> int:
    delivery_health(NOW)
    with captured_statements() as statements:
        delivery_health(NOW)
    return len(statements)


@pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])
def test_only_the_first_plan_linked_plant_adds_statements(
    plant: tuple[System, Plant],
) -> None:
    system, first = plant
    second = sibling_plant(system)
    assert KEY in delivery_health(NOW).counts
    none = report_statements()
    plan_basis_unconfirmed(system, first)
    one = report_statements()
    mapping = automatic_mapping(
        system, second, TODAY - 4 * DAY, NOW, provider_plant_id=789, plant_eic="40W000000000789A"
    )
    stored_snapshot(mapping, TODAY, NOW)
    two = report_statements()

    assert two == one <= none + PLAN_STEP_STATEMENTS
    assert waiting_count() == 2


def _p15_make_revision(connection: EpiasConnection) -> EpiasConnectionRevision:
    return seed_activation(connection, NOW, code_run_start=connection.revision)


def test_review_steps_follow_local_identity_even_with_another_reader(
    plant: tuple[System, Plant],
) -> None:
    system, waiting = plant
    other = other_workspace_plant(system)
    code_a = "40W0000000000014"
    code_b = "40W000000000123R"
    code_c = "40W000000000788C"

    other_conn = EpiasConnection.objects.create(
        plant=other,
        provider_plant_id=71,
        eic=code_a,
        name="Alpha Solar",
        enabled=True,
        connected_by=system.admin,
    )
    _p15_make_revision(other_conn)
    prop = PlantCodeProposal.objects.create(
        plant=waiting,
        available_at=NOW,
        eic=code_a,
        outcome=LookupOutcome.MATCHED,
        provider_plant_id=71,
        epias_name="Alpha Solar",
        offer_realtime_id=71,
        offer_registered_name="Alpha Solar",
    )

    assert WaitingStep.PLANT_CODE_UNRESOLVED not in waiting_steps(NOW).get(waiting.region_id, ())
    assert waiting_count() == 0
    assert listed_regions() == []
    assert not plant_list.waiting_step_actions(NOW).get(waiting.region_id)

    EpiasConnection.objects.filter(pk=other_conn.pk).update(enabled=False, reconnect_required=False)
    other_prop = PlantCodeProposal.objects.create(
        plant=other,
        available_at=NOW,
        eic=code_a,
        outcome=LookupOutcome.MATCHED,
        provider_plant_id=71,
        epias_name="Alpha Solar",
        offer_realtime_id=71,
        offer_registered_name="Alpha Solar",
    )
    assert listed_regions() == []
    assert waiting_count() == 0

    PlantCodeProposal.objects.filter(pk=other_prop.pk).update(
        retired_at=NOW, resolution="withdrawn"
    )
    assert listed_regions() == []
    assert waiting_count() == 0

    PlantCodeProposal.objects.filter(pk=prop.pk).update(retired_at=NOW, resolution="withdrawn")
    unnamed = PlantCodeProposal.objects.create(
        plant=waiting,
        available_at=NOW,
        eic=code_b,
        outcome=LookupOutcome.MATCHED,
        provider_plant_id=82,
        epias_name="",
    )
    assert listed_regions() == [waiting.region_id]
    ver = EicVerification.objects.create(
        lookup=unnamed,
        action="connect",
        expected_eic=code_b,
        provider_plant_id=82,
        operator=system.admin,
        requested_at=NOW,
    )
    assert waiting_count() == 0
    assert listed_regions() == []
    ver.delete()
    PlantCodeProposal.objects.filter(pk=unnamed.pk).update(retired_at=NOW, resolution="withdrawn")

    w_conn = EpiasConnection.objects.create(
        plant=waiting,
        provider_plant_id=82,
        eic=code_b,
        name="Beta Solar",
        enabled=True,
        connected_by=system.admin,
    )
    _p15_make_revision(w_conn)
    differs = PlantCodeProposal.objects.create(
        plant=waiting,
        available_at=NOW,
        eic=code_b,
        outcome=LookupOutcome.MATCHED,
        provider_plant_id=182,
        epias_name="Beta Solar",
        offer_realtime_id=182,
        offer_registered_name="Beta Solar",
        manual_only=True,
    )
    assert listed_regions() == [waiting.region_id]
    assert waiting_count() == 1
    PlantCodeProposal.objects.filter(pk=differs.pk).update(
        retired_at=NOW, resolution="connected", connected_revision=2
    )
    assert waiting_count() == 0
    assert listed_regions() == []

    EpiasConnection.objects.filter(pk=w_conn.pk).update(enabled=False, reconnect_required=False)
    acc_prop = PlantCodeProposal.objects.create(
        plant=waiting,
        available_at=NOW,
        eic=code_c,
        outcome=LookupOutcome.MATCHED,
        provider_plant_id=93,
        epias_name="Gamma Solar",
        offer_realtime_id=93,
        offer_registered_name="Gamma Solar",
        accepted_eic=code_c,
        accepted_realtime_id=93,
        accepted_registered_name="Gamma Solar",
        accepted_by=system.member,
        accepted_at=NOW,
        accepted_origin="workspace",
        accepted_version="a" * 64,
    )
    assert waiting_count() == 0
    EpiasConnection.objects.filter(pk=other_conn.pk).update(
        eic=code_c, provider_plant_id=93, enabled=True
    )
    assert listed_regions() == []
    assert waiting_count() == 0
    assert not plant_list.waiting_step_actions(NOW).get(waiting.region_id)
    PlantCodeProposal.objects.filter(pk=acc_prop.pk).update(retired_at=NOW, resolution="withdrawn")
    assert waiting_count() == 0


def _matched_code(plant: Plant) -> PlantCodeProposal:
    return PlantCodeProposal.objects.create(
        plant=plant,
        eic="40W0000000000014",
        available_at=NOW,
        outcome=LookupOutcome.MATCHED,
        provider_plant_id=71,
        epias_name="Alpha Solar",
        offer_realtime_id=71,
        offer_registered_name="Alpha Solar",
    )


def _review_case(system: System, plant: Plant, case: str) -> PlantCodeProposal:
    proposal = _matched_code(plant)
    if case == "proposal":
        _matched_code(other_workspace_plant(system))
    elif case in ("former", "owner", "held", "identity", "settlement", "stopped"):
        local = case in ("identity", "settlement", "stopped")
        link = EpiasConnection.objects.create(
            plant=plant if local else other_workspace_plant(system),
            eic=proposal.eic,
            name=proposal.epias_name,
            provider_plant_id=72 if case == "identity" else 71,
            settlement_plant_id=42,
            enabled=case in ("owner", "identity", "settlement"),
            reconnect_required=case in ("held", "stopped"),
            disconnect_cause=DisconnectCause.OPERATOR if case in ("held", "stopped") else "",
            connected_by=system.admin,
        )
        _p15_make_revision(link)
        if case == "settlement":
            proposal.offer_settlement_id = proposal.settlement_plant_id = 43
    elif case in ("empty", "spaces", "tabs", "controls", "no_offer"):
        if case != "no_offer":
            proposal.epias_name = {
                "empty": "",
                "spaces": "   ",
                "tabs": "\t\n",
                "controls": "\r\v\f",
            }[case]
        proposal.offer_realtime_id = None
        proposal.offer_registered_name = ""
    elif case == "offer_id":
        proposal.offer_realtime_id = 72
    elif case == "offer_name":
        proposal.offer_registered_name = "Other"
    elif case == "offer_settlement":
        proposal.offer_settlement_id = 43
    elif case == "missing_pin":
        proposal.settlement_plant_id = 43
    elif case in ("not_found", "manual_missing", "ambiguous", "pending"):
        proposal.outcome = "not_found" if case == "manual_missing" else case
        proposal.manual_only = case == "manual_missing"
        proposal.epias_name = ""
        proposal.provider_plant_id = None
    elif case == "manual_failure":
        proposal.manual_error = "epias_provider_failure"
    elif case == "manual":
        proposal.manual_only = True
    elif case == "verified":
        proposal.operator_verified = True
    elif case == "error":
        proposal.manual_error = "identity_mismatch"
    elif case == "verification":
        EicVerification.objects.create(
            lookup=proposal,
            action="connect",
            expected_eic=proposal.eic,
            provider_plant_id=71,
            operator=system.admin,
            requested_at=NOW,
        )
    else:
        assert case == "clean"
    proposal.save()
    return proposal


@pytest.mark.parametrize(
    ("case", "state"),
    [
        ("clean", "found"),
        ("proposal", "found"),
        ("former", "found"),
        ("owner", "found"),
        ("held", "found"),
        ("empty", "needs_review"),
        ("spaces", "needs_review"),
        ("tabs", "needs_review"),
        ("controls", "needs_review"),
        ("identity", "needs_review"),
        ("settlement", "needs_review"),
        ("no_offer", "needs_review"),
        ("offer_id", "needs_review"),
        ("offer_name", "needs_review"),
        ("offer_settlement", "needs_review"),
        ("missing_pin", "needs_review"),
        ("stopped", "needs_review"),
        ("verified", "needs_review"),
        ("manual", "needs_review"),
        ("error", "needs_review"),
        ("not_found", "not_found"),
        ("manual_missing", "needs_review"),
        ("ambiguous", "needs_review"),
        ("manual_failure", "needs_review"),
        ("pending", "checking"),
        ("verification", "checking"),
    ],
)
def test_unresolved_code_consumers_follow_the_same_decision(
    plant: tuple[System, Plant], case: str, state: str
) -> None:
    system, target = plant
    proposal = _review_case(system, target, case)
    target.refresh_from_db()
    assert target.region.status == RegionStatus.APPROVED
    assert target.region.deleted_at is None
    assert plant_code_state(target).proposal.state == state
    visible = workspace_code_state(target).proposal
    assert visible.state == state
    if case in ("empty", "spaces", "tabs", "controls", "settlement"):
        assert isinstance(visible, NeedsReviewProposal)
        assert visible.review_reason == ("identity_differs" if case == "settlement" else "unnamed")
    ready = batched_workspace_code_readiness([target], [target.pk])
    assert ready[target.pk].proposal_state == state
    alarm = state in ("needs_review", "not_found")
    proposals = PlantCodeProposal.objects.open()
    assert list(proposals.needs_review()) == ([proposal] if alarm else [])
    attention = first_page._production_attention(proposals)
    expected = plant_page(target.region_id, "production-data-title")
    assert [item.review_url for item in attention] == ([expected] if alarm else [])
    if case == "not_found":
        assert attention[0].reason == "EIC not found"
    assert waiting_steps(NOW) == (
        {target.region_id: (WaitingStep.PLANT_CODE_UNRESOLVED,)} if alarm else {}
    )
    assert waiting_count() == int(alarm)
    assert listed_regions() == ([target.region_id] if alarm else [])
    links = plant_list.waiting_step_actions(NOW).get(target.region_id, ())
    assert [(link.label, link.url) for link in links] == (
        [("Check the plant code", expected)] if alarm else []
    )


@pytest.mark.parametrize("drift", ["id", "name", "settlement", "lost_settlement"])
def test_only_contradictory_acceptance_evidence_requires_review(
    plant: tuple[System, Plant], drift: str
) -> None:
    system, target = plant
    row = _matched_code(target)
    row.accepted_by = system.member
    row.accepted_at = NOW
    row.accepted_origin = "workspace"
    row.accepted_version = "a" * 64
    row.accepted_eic = row.eic
    row.accepted_realtime_id = 71
    row.accepted_registered_name = "Alpha Solar"
    row.offer_settlement_id = row.settlement_plant_id = 42
    row.save()
    assert workspace_code_state(target).proposal.state == "accepted"
    assert waiting_count() == 0

    if drift == "id":
        row.accepted_realtime_id = 72
    elif drift == "name":
        row.accepted_registered_name = "Other"
    else:
        row.accepted_settlement_id = 43
        if drift == "lost_settlement":
            row.offer_settlement_id = row.settlement_plant_id = None
    row.save()
    assert workspace_code_state(target).proposal.state == "needs_review"
    assert waiting_steps(NOW) == {target.region_id: (WaitingStep.PLANT_CODE_UNRESOLVED,)}
    assert waiting_count() == 1


@pytest.mark.parametrize(
    ("case", "count"), [("proposal", 0), ("former", 0), ("owner", 0), ("spaces", 1)]
)
def test_only_an_unresolved_code_adds_a_waiting_plant(
    plant: tuple[System, Plant], case: str, count: int
) -> None:
    system, target = plant
    _review_case(system, target, case)
    assert waiting_count() == count
    assert listed_regions() == [target.region_id] * count
    assert (
        WaitingStep.PLANT_CODE_UNRESOLVED in waiting_steps(NOW).get(target.region_id, ())
    ) == bool(count)


def test_a_plant_nobody_outside_sees_is_not_asked_what_its_plan_measures(
    plant: tuple[System, Plant],
) -> None:
    system, unseen = plant
    address = system.member.email
    plan_basis_unconfirmed(system, unseen)
    set_unseen_plan_bases()
    assert not OfficialScheduleBasis.objects.exists()
    assert waiting_count() == 1

    only_pyracast_looks(system)
    set_unseen_plan_bases()
    set_unseen_plan_bases()

    basis = OfficialScheduleBasis.objects.get()
    assert (basis.confirmed_by, basis.measurement_basis) == (None, MeasurementBasis.NET_EXPORT)
    assert waiting_count() == 0

    User.objects.filter(pk=system.member.pk).update(email=address)
    assert waiting_count() == 1

    confirm_official_schedule_basis(
        basis.mapping_id,
        actor=system.admin,
        starts_on=None,
        measurement_basis=MeasurementBasis.NET_EXPORT,
    )
    assert waiting_count() == 0
    only_pyracast_looks(system)
    set_unseen_plan_bases()
    people = OfficialScheduleBasis.objects.values_list("confirmed_by", flat=True).order_by("pk")
    assert list(people) == [None, system.admin.pk]


def test_an_answer_given_while_ours_is_being_set_is_not_followed_by_ours(
    plant: tuple[System, Plant], monkeypatch: pytest.MonkeyPatch
) -> None:
    system, unseen = plant
    answer = plan_basis_unconfirmed(system, unseen)
    only_pyracast_looks(system)
    lock = official_schedules.__dict__["_lock_plan_scope"]

    def answered_first(locked: Plant) -> None:
        monkeypatch.setattr(official_schedules, "_lock_plan_scope", lock)
        answer()
        lock(locked)

    monkeypatch.setattr(official_schedules, "_lock_plan_scope", answered_first)

    set_unseen_plan_bases()

    assert list(OfficialScheduleBasis.objects.values_list("confirmed_by", flat=True)) == [
        system.admin.pk
    ]
