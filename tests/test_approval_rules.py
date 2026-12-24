import re
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from typing import Any

import pytest
from django.db import connections, transaction
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from pyracast.accounts.authorization import Member
from pyracast.connections.contracts import ProviderError
from pyracast.connections.models import BindingHealth, ProviderAccount, SiteBinding
from pyracast.db import read_snapshot
from pyracast.epias import EpiasPlant
from pyracast.errors import ConflictError, ErrorCode
from pyracast.forecasts.models import CollectionJob
from pyracast.forecasts.validation import validate_binding
from pyracast.metering.models import EpiasConnection, PlantCodeProposal
from pyracast.metering.plant_codes import (
    DirectoryMatches,
    connect_proposal,
    record_proposal_result,
    withdraw_proposal,
    workspace_code_state,
)
from pyracast.method_forecasts.capacity_save import revise_plant_declaration
from pyracast.plants import approval
from pyracast.plants.approval import ReviewDecision, decide_review
from pyracast.plants.capacity import Values, capacity_rows, current_capacity
from pyracast.plants.models import Plant, PlantConfiguration
from pyracast.plants.operations import create_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.platform_admin import plant_review
from pyracast.regions.models import AuditAction, AuditEvent, Region, RegionStatus
from pyracast.regions.operations import configure_binding, request_location_change
from tests.support.admin_setup import admin_system, form_fields, submitted_plant
from tests.support.api import verified_admin
from tests.support.approvals import approve_region
from tests.support.domain import (
    NOW,
    FakeAdapter,
    ProviderSystem,
    System,
    declared_start,
    make_system,
    plant_today,
    with_provider_site,
)
from tests.support.meter_periods import Meter, attach
from tests.support.plant_operations import make_plant

pytestmark = pytest.mark.django_db(transaction=True)

REASON = "The declared capacity does not match the grid licence."
APPROVED = "Plant approved."
ALREADY_APPROVED = "This plant is already approved."
DECLARATION_CHANGED = (
    "The declared plant details changed after this page opened. "
    "The details shown now are the current ones; review them before approving."
)
STATUS_CHANGED = (
    "The review status changed after this page opened. Reload the plant and review it again."
)
DECISION_UNAVAILABLE = "This review decision is unavailable for the current review status."
LAST_VALIDATION_FAILED = (
    "The last validation failed. Validate the connection again before approval."
)
REJECTED = "Plant not approved."
ALREADY_REJECTED = "This plant is already marked not approved."
REVIEW_NOT_APPLIED = "The review could not be applied. Reload and review the current plant."
LOCATION_APPROVED = "Location change approved."
LOCATION_ALREADY_APPROVED = "This location change is already approved."


def plant_url(region: Region) -> str:
    return reverse("admin:workspace_plant", args=(region.pk,))


def decision_url(region: Region) -> str:
    return reverse("admin:workspace_decision", args=(region.pk,))


def validated(system: ProviderSystem) -> ProviderSystem:
    validate_binding(system.admin, system.binding.pk, FakeAdapter(), timezone.now())
    return system


def actions_of(response: Any) -> dict[str, str]:
    """The hidden inputs of the form that holds the validate and approve buttons."""
    return form_fields(response.content, "validate")


def page_actions(client: Client, region: Region) -> dict[str, str]:
    return actions_of(client.get(plant_url(region)))


def review_decision(region: Region, action: str) -> dict[str, object]:
    region.refresh_from_db()
    return {
        "expected_revision": region.revision,
        "expected_status": region.status,
        "action": action,
        **({"decision_reason": REASON} if action in {"reject", "suspend"} else {}),
    }


def notices(client: Client, url: str, data: Mapping[str, object]) -> tuple[int, list[str]]:
    response = client.post(url, data, follow=True)
    status = response.redirect_chain[0][1] if response.redirect_chain else response.status_code
    return status, [str(message) for message in response.context["messages"]]


def status_of(region: Region) -> str:
    region.refresh_from_db()
    return region.status


def test_approval_is_refused_when_the_declaration_changed_after_the_page_opened() -> None:
    system = validated(admin_system())
    plant = submitted_plant(system)
    client, _ = verified_admin()
    seen = page_actions(client, system.region)
    revise_plant_declaration(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        PlantParameters(
            production_start=declared_start(plant),
            name=plant.name,
        ),
        inverter_capacity_mw=4.1,
    )

    url = plant_url(system.region)
    response = client.post(url, {**seen, "action": "approve"})

    assert response.status_code == 400
    html = response.content.decode()
    summary = re.search(r"<section ([^>]*\bdata-error-summary\b[^>]*)>(.*?)</section>", html, re.S)
    assert summary is not None
    assert 'tabindex="-1"' in summary[1]
    assert DECLARATION_CHANGED in summary[2]
    assert f'<a href="{url}">Reload plant</a>' in summary[2]
    assert 'value="approve"' in html
    assert 'value="validate"' in html
    assert status_of(system.region) == RegionStatus.PENDING
    assert not PlantConfiguration.objects.filter(plant=plant).exists()


def test_approval_from_a_page_opened_before_a_rejection_is_refused() -> None:
    system = validated(admin_system())
    submitted_plant(system)
    client, _ = verified_admin()
    seen = page_actions(client, system.region)
    client.post(decision_url(system.region), review_decision(system.region, "reject"))

    response = client.post(plant_url(system.region), {**seen, "action": "approve"})

    assert response.status_code == 400
    assert STATUS_CHANGED in response.content.decode()
    assert status_of(system.region) == RegionStatus.REJECTED


def test_a_rejected_plant_cannot_be_approved() -> None:
    system = validated(admin_system())
    submitted_plant(system)
    client, _ = verified_admin()
    client.post(decision_url(system.region), review_decision(system.region, "reject"))

    response = client.post(
        plant_url(system.region), {**page_actions(client, system.region), "action": "approve"}
    )

    assert response.status_code == 400
    assert DECISION_UNAVAILABLE in response.content.decode()
    assert status_of(system.region) == RegionStatus.REJECTED


def test_a_suspended_plant_is_reinstated_by_approval(monkeypatch: pytest.MonkeyPatch) -> None:
    system, _ = make_plant(monkeypatch)
    client, _ = verified_admin()
    client.post(decision_url(system.region), review_decision(system.region, "suspend"))

    page = client.get(plant_url(system.region))
    response = client.post(
        plant_url(system.region), {**form_fields(page.content, "approve"), "action": "approve"}
    )

    assert response.status_code == 302
    assert status_of(system.region) == RegionStatus.APPROVED


def test_approval_after_a_rejected_key_is_refused_until_validation_succeeds() -> None:
    system = validated(admin_system())
    submitted_plant(system)

    def reject_key() -> None:
        raise ProviderError("provider_request_failed", retryable=False, status_code=401)

    with pytest.raises(ProviderError):
        validate_binding(system.admin, system.binding.pk, FakeAdapter(reject_key), timezone.now())
    client, _ = verified_admin()

    response = client.post(
        plant_url(system.region), {**page_actions(client, system.region), "action": "approve"}
    )

    assert response.status_code == 400
    assert LAST_VALIDATION_FAILED in response.content.decode()
    assert status_of(system.region) == RegionStatus.PENDING


def test_a_double_approval_reports_the_approval_once() -> None:
    system = validated(admin_system())
    submitted_plant(system)
    client, _ = verified_admin()
    seen = {**page_actions(client, system.region), "action": "approve"}

    url = plant_url(system.region)

    assert notices(client, url, seen) == (302, [APPROVED])
    assert notices(client, url, seen) == (302, [ALREADY_APPROVED])
    assert AuditEvent.objects.filter(action=AuditAction.REGION_APPROVED).count() == 1


def test_a_double_rejection_reports_the_rejection_once() -> None:
    system = admin_system()
    client, _ = verified_admin()
    seen = review_decision(system.region, "reject")

    url = decision_url(system.region)

    assert notices(client, url, seen) == (302, [REJECTED])
    assert notices(client, url, seen) == (302, [ALREADY_REJECTED])
    assert AuditEvent.objects.filter(action=AuditAction.REGION_REJECTED).count() == 1


def test_a_location_decision_without_a_location_change_is_refused() -> None:
    system = admin_system()
    client, _ = verified_admin()

    outcome = notices(
        client, decision_url(system.region), review_decision(system.region, "approve_location")
    )

    assert outcome == (302, [REVIEW_NOT_APPLIED])


def test_a_double_location_approval_reports_the_approval_once() -> None:
    system = admin_system()
    change = request_location_change(
        Member(system.member),
        system.region.pk,
        system.tenant.pk,
        expected_revision=system.region.revision,
        latitude=41,
        longitude=30,
    )
    client, _ = verified_admin()
    seen = {**review_decision(system.region, "approve_location"), "location_change_id": change.pk}

    url = decision_url(system.region)

    assert notices(client, url, seen) == (302, [LOCATION_APPROVED])
    assert notices(client, url, seen) == (302, [LOCATION_ALREADY_APPROVED])
    assert AuditEvent.objects.filter(action=AuditAction.LOCATION_CHANGE_APPROVED).count() == 1


def test_a_location_decision_is_refused_after_the_review_status_changed() -> None:
    system = admin_system()
    change = request_location_change(
        Member(system.member),
        system.region.pk,
        system.tenant.pk,
        expected_revision=system.region.revision,
        latitude=41,
        longitude=30,
    )
    client, _ = verified_admin()
    seen = {**review_decision(system.region, "reject_location"), "location_change_id": change.pk}
    decide_review(system.admin, system.region.pk, ReviewDecision.REJECT, reason=REASON)

    assert notices(client, decision_url(system.region), seen) == (302, [STATUS_CHANGED])
    change.refresh_from_db()
    assert change.status == "pending"


def customer_edit(system: System, plant: Plant, **changes: Any) -> None:
    ac = changes.pop("inverter_capacity_mw", 100)
    mounting = changes.pop("mounting_type", "fixed")
    values: dict[str, Any] = {
        "name": "East array",
        "production_start": declared_start(plant),
        **changes,
    }
    revise_plant_declaration(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        PlantParameters(**values),
        mounting_type=mounting,
        inverter_capacity_mw=ac,
    )


def edited_while_approved_then_back_in_review() -> tuple[ProviderSystem, Plant, SiteBinding]:
    """Submitted at 100 MW and approved, edited to 150 MW while approved, then back in review
    with a replacement binding; the first submission row still holds 100 MW."""
    system = with_provider_site(make_system())
    plant = create_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(
            production_start=plant_today(),
            name="East array",
        ),
        Values(100, 100, mounting_type="fixed", inverter_capacity_mw=100),
    )
    validate_binding(system.admin, system.binding.pk, FakeAdapter(), NOW)
    approve_region(
        system.admin, system.region.pk, system.binding.pk, NOW, verified_market_code=False
    )
    customer_edit(system, plant, inverter_capacity_mw=150, measurement_basis="ac_generation")
    replacement = configure_binding(
        system.admin,
        system.region.pk,
        provider_account_id=system.account.pk,
        site_id="replacement",
        capacity_kw=1,
        capacity_semantics_verified=True,
    )
    validate_binding(system.admin, replacement.pk, FakeAdapter(), NOW)
    assert status_of(system.region) == RegionStatus.PENDING
    return system, plant, replacement


def activated(plant: Plant) -> tuple[int, int, float]:
    plant.refresh_from_db()
    configuration = plant.current_configuration
    assert configuration is not None
    assert configuration.binding_id is not None
    rows = capacity_rows(current_capacity(plant.pk))
    ac = rows[0].inverter_capacity_mw
    assert ac is not None
    return configuration.binding_id, configuration.revision, ac


def test_the_review_page_shows_and_approval_activates_the_values_edited_while_approved() -> None:
    system, plant, replacement = edited_while_approved_then_back_in_review()
    client, _ = verified_admin()

    page = client.get(plant_url(system.region)).content.decode()

    assert '<td data-label="Inverter capacity (MW AC)">150</td>' in page
    assert '<td data-label="Inverter capacity (MW AC)">100</td>' not in page
    approval = {**page_actions(client, system.region), "action": "approve"}
    assert notices(client, plant_url(system.region), approval) == (302, [APPROVED])
    assert activated(plant) == (replacement.pk, 3, 150)


@pytest.mark.parametrize(
    "edit",
    [{"inverter_capacity_mw": 100}, {"inverter_capacity_mw": 150, "name": "West array"}],
    ids=["back_to_the_value_of_the_earlier_submission", "rename"],
)
def test_an_edit_after_the_review_page_opened_refuses_the_approval(edit: dict[str, Any]) -> None:
    system, plant, _ = edited_while_approved_then_back_in_review()
    client, _ = verified_admin()
    seen = page_actions(client, system.region)

    customer_edit(system, plant, measurement_basis="ac_generation", **edit)
    response = client.post(plant_url(system.region), {**seen, "action": "approve"})

    assert response.status_code == 400
    assert DECLARATION_CHANGED in response.content.decode()
    assert status_of(system.region) == RegionStatus.PENDING
    assert activated(plant) == (system.binding.pk, 2, edit["inverter_capacity_mw"])


def shown_inverter_capacity(response: Any) -> float:
    shown = re.findall(
        r'<td data-label="Inverter capacity \(MW AC\)">([0-9.]+)</td>', response.content.decode()
    )
    assert len(shown) == 1, shown
    return float(shown[0])


def test_the_values_a_review_page_shows_are_the_values_its_approval_activates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant, replacement = edited_while_approved_then_back_in_review()
    client, _ = verified_admin()
    read = approval.declarations
    edits = iter([175])

    def edited_after_the_read(region_id: int) -> Any:
        rows = read(region_id)
        for capacity in edits:
            _commit_separately(
                partial(
                    customer_edit,
                    system,
                    plant,
                    measurement_basis="ac_generation",
                    inverter_capacity_mw=capacity,
                )
            )
        return rows

    with monkeypatch.context() as patched:
        patched.setattr(approval, "declarations", edited_after_the_read)
        patched.setattr(plant_review, "declarations", edited_after_the_read)
        page = client.get(plant_url(system.region))

    shown = shown_inverter_capacity(page)
    customer_edit(system, plant, measurement_basis="ac_generation", inverter_capacity_mw=shown)
    approved = {**actions_of(page), "action": "approve"}
    assert notices(client, plant_url(system.region), approved) == (302, [APPROVED])
    assert activated(plant) == (replacement.pk, 3, shown)


def refused_after_an_edit_to_175() -> tuple[ProviderSystem, Plant, SiteBinding, Client, Any]:
    system, plant, replacement = edited_while_approved_then_back_in_review()
    client, _ = verified_admin()
    seen = page_actions(client, system.region)
    customer_edit(system, plant, measurement_basis="ac_generation", inverter_capacity_mw=175)
    refused = client.post(plant_url(system.region), {**seen, "action": "approve"})
    assert refused.status_code == 400
    assert DECLARATION_CHANGED in refused.content.decode()
    assert shown_inverter_capacity(refused) == 175
    return system, plant, replacement, client, refused


def test_a_page_refused_for_changed_values_approves_the_values_it_shows() -> None:
    system, plant, replacement, client, refused = refused_after_an_edit_to_175()

    again = {**actions_of(refused), "action": "approve"}

    assert notices(client, plant_url(system.region), again) == (302, [APPROVED])
    assert activated(plant) == (replacement.pk, 3, 175)


def test_a_page_refused_for_changed_values_carries_the_form_a_fresh_page_carries() -> None:
    system, _, _, client, refused = refused_after_an_edit_to_175()

    assert actions_of(refused) == page_actions(client, system.region)


def test_a_page_refused_for_changed_values_refuses_when_they_change_again() -> None:
    system, plant, _, client, refused = refused_after_an_edit_to_175()
    customer_edit(system, plant, inverter_capacity_mw=180)

    again = client.post(plant_url(system.region), {**actions_of(refused), "action": "approve"})

    assert again.status_code == 400
    assert DECLARATION_CHANGED in again.content.decode()
    assert shown_inverter_capacity(again) == 180
    assert activated(plant) == (system.binding.pk, 2, 180)


def test_values_edited_away_and_back_after_the_review_page_opened_are_approved() -> None:
    system, plant, replacement = edited_while_approved_then_back_in_review()
    client, _ = verified_admin()
    seen = {**page_actions(client, system.region), "action": "approve"}

    customer_edit(system, plant, measurement_basis="ac_generation", inverter_capacity_mw=120)
    customer_edit(system, plant, measurement_basis="ac_generation", inverter_capacity_mw=150)

    assert notices(client, plant_url(system.region), seen) == (302, [APPROVED])
    assert activated(plant) == (replacement.pk, 3, 150)


def trash(region: Region) -> None:
    Region.objects.filter(pk=region.pk).update(deleted_at=timezone.now())


def test_a_review_page_whose_location_moved_to_the_trash_before_it_rendered_is_not_found(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, _, _ = edited_while_approved_then_back_in_review()
    client, _ = verified_admin()

    def trashed_before_snapshot() -> Any:
        trash(system.region)
        return read_snapshot()

    monkeypatch.setattr(plant_review, "read_snapshot", trashed_before_snapshot)

    assert client.get(plant_url(system.region)).status_code == 404


def test_trash_during_review_takes_effect_on_the_next_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, _, _ = edited_while_approved_then_back_in_review()
    client, _ = verified_admin()
    url = plant_url(system.region)
    original = page_actions(client, system.region)

    def trash_after_page_load(region_id: int) -> approval.Declarations:
        _commit_separately(partial(trash, system.region))
        return approval.declarations(region_id)

    with monkeypatch.context() as patch:
        patch.setattr(plant_review, "declarations", trash_after_page_load)
        page = client.get(url)

    assert page.status_code == 200
    assert actions_of(page) == original
    assert client.get(url).status_code == 404


def test_an_approval_whose_location_moved_to_the_trash_while_it_waited_is_not_found(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant, _ = edited_while_approved_then_back_in_review()
    client, _ = verified_admin()
    seen = {**page_actions(client, system.region), "action": "approve"}

    def trashed_while_waiting(*arguments: Any, **keywords: Any) -> Any:
        trash(system.region)
        return approval.approve_region(*arguments, **keywords)

    monkeypatch.setattr(plant_review, "approve_region", trashed_while_waiting)

    assert client.post(plant_url(system.region), seen).status_code == 404
    assert activated(plant) == (system.binding.pk, 2, 150)


def test_the_review_page_names_the_plant_from_the_read_its_values_and_hash_come_from(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant, _ = edited_while_approved_then_back_in_review()
    client, _ = verified_admin()

    def renamed_after_the_read(region_id: int) -> Any:
        rows = approval.declarations(region_id)
        _commit_separately(
            lambda: customer_edit(system, plant, name="Renamed array", inverter_capacity_mw=150)
        )
        return rows

    monkeypatch.setattr(plant_review, "declarations", renamed_after_the_read)
    page = client.get(plant_url(system.region)).content.decode()

    assert "<h1>East array</h1>" in page
    assert "<title>East array " in page
    assert "Renamed array" not in page


def test_layout_change_after_review_opens_refuses_approval() -> None:
    system = with_provider_site(make_system())
    member_client = Client()
    member_client.force_login(system.member)
    created = member_client.post(
        f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/",
        {
            "name": "Pending roof plant",
            "mount_card": "ground_fixed",
            "direction": "south",
            "production_start": plant_today().isoformat(),
            "dc_capacity_mw": 10.0,
            "permitted_power_mw": 8.0,
            "licence_choice": "licensed",
            "seller": "self",
            "site_equipment": "none",
        },
        content_type="application/json",
    )
    assert created.status_code == 201, created.content
    validate_binding(system.admin, system.binding.pk, FakeAdapter(), NOW)

    admin_client, _ = verified_admin()
    seen = page_actions(admin_client, system.region)

    layout_url = reverse("admin:workspace_plant_layout", args=(system.region.pk, 1))
    saved = admin_client.post(
        layout_url,
        {
            "expected_revision": "1",
            "export_limit_mode": "value",
            "export_limit_mw": "8",
            "inverter_capacity_mw": "",
            "storage_present": "no",
            "other_generation_present": "no",
            "arrays-TOTAL_FORMS": "1",
            "arrays-INITIAL_FORMS": "1",
            "arrays-MIN_NUM_FORMS": "1",
            "arrays-MAX_NUM_FORMS": "100",
            "arrays-0-dc_share": "1",
            "arrays-0-placement": "roof",
            "arrays-0-mount": "fixed",
            "arrays-0-tilt": "15",
            "arrays-0-azimuth": "180",
            "stations-TOTAL_FORMS": "0",
            "stations-INITIAL_FORMS": "0",
            "stations-MIN_NUM_FORMS": "0",
            "stations-MAX_NUM_FORMS": "100",
            "form_action": "save",
        },
    )
    assert saved.status_code == 302, saved.content

    response = admin_client.post(plant_url(system.region), {**seen, "action": "approve"})
    assert response.status_code == 400
    assert DECLARATION_CHANGED in response.content.decode()
    assert status_of(system.region) == RegionStatus.PENDING


def test_regime_edit_refuses_console_approval_while_recording_evidence_preserves_hash() -> None:
    from datetime import timedelta

    system = validated(admin_system())
    plant = submitted_plant(system)
    member_client = Client()
    member_client.force_login(system.member)
    day = (plant_today() - timedelta(days=10)).isoformat()
    regime_url = (
        f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}/regime/"
    )
    created = member_client.post(
        regime_url,
        {
            "operation": "add",
            "revision": None,
            "first_day": day,
            "licence_kind": "licensed",
            "seller": "self",
        },
        content_type="application/json",
    )
    assert created.status_code == 200, created.content

    admin_client, _ = verified_admin()
    seen_before_evidence = page_actions(admin_client, system.region)

    # Recording evidence does NOT invalidate the declaration hash.
    recorded = admin_client.post(
        plant_url(system.region),
        {
            "action": "record_regime_evidence",
            "regime_evidence-kind": "epdk_licence",
            "regime_evidence-reference": "EÜ/555-1/001",
            "regime_evidence-note": "",
        },
    )
    assert recorded.status_code == 302
    seen_after_evidence = page_actions(admin_client, system.region)
    assert seen_after_evidence["declaration"] == seen_before_evidence["declaration"]

    # Editing regime after the review page opened refuses approval with DECLARATION_CHANGED.
    edited = member_client.post(
        regime_url,
        {
            "operation": "correct",
            "revision": 1,
            "entry": 1,
            "first_day": day,
            "licence_kind": "licensed",
            "seller": "aggregator",
            "aggregator_name": "Sun Agg",
        },
        content_type="application/json",
    )
    assert edited.status_code == 200, edited.content
    refused = admin_client.post(
        plant_url(system.region), {**seen_before_evidence, "action": "approve"}
    )
    assert refused.status_code == 400
    assert DECLARATION_CHANGED in refused.content.decode()
    assert status_of(system.region) == RegionStatus.PENDING

    # Editing back restores exact hash and approves with the original pre-evidence snapshot.
    reverted = member_client.post(
        regime_url,
        {
            "operation": "correct",
            "revision": 2,
            "entry": 1,
            "first_day": day,
            "licence_kind": "licensed",
            "seller": "self",
        },
        content_type="application/json",
    )
    assert reverted.status_code == 200, reverted.content
    approved = admin_client.post(
        plant_url(system.region), {**seen_before_evidence, "action": "approve"}
    )
    assert approved.status_code == 302
    assert status_of(system.region) == RegionStatus.APPROVED


def _market_review(bound: bool) -> tuple[ProviderSystem, Plant, Client]:
    system = admin_system()
    if bound:
        validated(system)
    else:
        system.binding.delete()
    plant = submitted_plant(system)
    admin, _ = verified_admin()
    return system, plant, admin


def _review_match(plant: Plant, code: str = "40W0000000000014") -> PlantCodeProposal:
    row = PlantCodeProposal.objects.create(plant=plant, eic=code, available_at=NOW)
    _answer_match(plant, row)
    return row


def _answer_match(
    plant: Plant,
    row: PlantCodeProposal,
    realtime: int = 71,
    settlement: int = 81,
    name: str = "North registered",
) -> None:
    with transaction.atomic():
        record_proposal_result(
            plant,
            EpiasConnection.objects.filter(plant=plant).first(),
            row,
            DirectoryMatches(
                (EpiasPlant(realtime, row.eic, name, "N"),),
                (EpiasPlant(settlement, row.eic, name, "N"),),
            ),
            NOW,
        )


def _confirm_match(system: System, plant: Plant, proposal: PlantCodeProposal) -> None:
    connect_proposal(
        Member(system.member),
        system.tenant.pk,
        plant.region_id,
        plant.pk,
        proposal.pk,
        workspace_code_state(plant).version,
    )


@pytest.mark.parametrize("bound", [False, True])
@pytest.mark.parametrize(
    "change", ["replace", "withdraw", "name", "realtime", "settlement", "accept"]
)
def test_approval_refuses_stale_market_identity_on_both_paths(bound: bool, change: str) -> None:
    system, plant, admin = _market_review(bound)
    row = _review_match(plant)
    url = plant_url(system.region)
    seen = form_fields(admin.get(url).content, "approve")
    if change in ("replace", "withdraw"):
        withdraw_proposal(
            Member(system.member),
            system.tenant.pk,
            plant.region_id,
            plant.pk,
            row.pk,
            workspace_code_state(plant).version,
        )
        if change == "replace":
            _review_match(plant, "40W000000000123R")
    elif change == "accept":
        _confirm_match(system, plant, row)
    else:
        _answer_match(
            plant,
            row,
            72 if change == "realtime" else 71,
            82 if change == "settlement" else 81,
            "Changed" if change == "name" else "North registered",
        )
    response = admin.post(url, {**seen, "action": "approve"})
    assert response.status_code == 400
    assert DECLARATION_CHANGED in response.content.decode()
    assert status_of(system.region) == RegionStatus.PENDING
    assert not PlantConfiguration.objects.filter(plant=plant).exists()
    events = AuditEvent.objects.filter(region=system.region, action=AuditAction.REGION_APPROVED)
    assert not events.exists()
    fresh = form_fields(response.content, "approve")
    assert fresh == form_fields(admin.get(url).content, "approve")
    assert admin.post(url, {**fresh, "action": "approve"}).status_code == 302
    evidence = events.get().details["market_code"]
    if change == "withdraw":
        assert evidence is None
    else:
        current = PlantCodeProposal.objects.open().get(plant=plant)
        assert evidence == {
            "kind": "proposal",
            "code": current.eic,
            "proposal_id": current.pk,
            "proposal_state": "accepted" if change == "accept" else "found",
            "accepted_origin": "workspace" if change == "accept" else "",
            "realtime_id": current.provider_plant_id,
            "settlement_id": current.settlement_plant_id,
            "registered_name": current.epias_name,
        }


@pytest.mark.parametrize("bound", [False, True])
def test_connected_e1_grounds_approval_while_pending_e2_is_shown_separately(
    monkeypatch: pytest.MonkeyPatch,
    bound: bool,
) -> None:
    system, plant, admin = _market_review(bound)
    binding_id = system.binding.pk if bound else None
    approve_region(system.admin, plant.region_id, binding_id, NOW, verified_market_code=False)
    plant.refresh_from_db()
    live = attach(monkeypatch, plant, system.admin, NOW, Meter(71, 81, "40W0000000000014"))
    other = _review_match(plant, "40W000000000123R")
    _confirm_match(system, plant, other)
    assert decide_review(system.admin, plant.region_id, "suspend", reason="Check")
    url = plant_url(system.region)
    for language, basis, pending in (
        (
            "en",
            "Connected market identity (rev. 1)",
            "Pending replacement (not part of this approval)",
        ),
        (
            "tr",
            "Bağl\u0131 piyasa kimliği (sürüm 1)",
            "Bekleyen değişiklik (bu onay\u0131n parças\u0131 değil)",
        ),
    ):
        page = admin.get(url, headers={"Accept-Language": language})
        html = page.content.decode()
        summary = html.split('value="approve"')[0].split("production-state--approval")[-1]
        assert basis in summary
        assert live.eic in summary
        assert live.name in summary
        assert "· 71" in summary
        assert "· 81" in summary
        assert pending in summary
        assert html.count(pending) == 2
        assert other.eic in summary
        assert other.epias_name in summary
    seen = form_fields(page.content, "approve")
    for outcome in ("pending", "not_found", "ambiguous", "matched"):
        other.refresh_from_db()
        other.clear_acceptance()
        PlantCodeProposal.objects.filter(pk=other.pk).update(outcome=outcome)
        current = admin.get(url)
        assert form_fields(current.content, "approve") == seen
        assert current.content.count(b"Pending replacement (not part of this approval)") == 2
    assert admin.post(url, {**seen, "action": "approve"}).status_code == 302
    assert AuditEvent.objects.filter(
        region=system.region, action=AuditAction.REGION_APPROVED
    ).latest("pk").details == {
        "binding_id": binding_id,
        "market_code": {
            "kind": "connection",
            "connection_revision": 1,
            "code": live.eic,
            "registered_name": live.name,
            "realtime_id": 71,
            "settlement_id": 81,
        },
    }


def _commit_separately(write: Callable[[], object]) -> None:
    def commit() -> None:
        try:
            write()
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as pool:
        pool.submit(commit).result()


def test_review_page_reads_declaration_and_market_identity_from_one_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant, admin = _market_review(True)
    proposal = _review_match(plant)
    url = plant_url(system.region)
    original = actions_of(admin.get(url))
    render = plant_review._render
    names = iter(("Second name", "Third name"))

    def concurrent_change(region: int) -> approval.Declarations:
        shown = approval.declarations(region)
        name = next(names)
        _commit_separately(
            lambda: _answer_match(
                plant, PlantCodeProposal.objects.open().get(plant=plant), name=name
            )
        )
        return shown

    def late_edit(*args: Any, **kwargs: Any) -> Any:
        response = render(*args, **kwargs)
        _commit_separately(lambda: Plant.objects.filter(pk=plant.pk).update(name="Late edit"))
        return response

    monkeypatch.setattr(plant_review, "declarations", concurrent_change)
    monkeypatch.setattr(plant_review, "_render", late_edit)
    page = admin.get(url)
    assert proposal.epias_name in page.content.decode()
    assert "Second name" not in page.content.decode()
    assert "Late edit" not in page.content.decode()
    assert actions_of(page) == original
    refused = admin.post(url, {**original, "action": "approve"})
    assert refused.status_code == 400
    assert "Second name" in refused.content.decode()
    assert "Third name" not in refused.content.decode()
    assert actions_of(refused) != original


def test_a_changed_connected_meter_refuses_reapproval_and_refreshes_the_evidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant, admin = _market_review(False)
    approve_region(system.admin, plant.region_id, None, NOW, verified_market_code=None)
    plant.refresh_from_db()
    link = attach(monkeypatch, plant, system.admin, NOW, Meter(71, None, "40W0000000000014"))
    assert decide_review(system.admin, plant.region_id, "suspend", reason="Check")
    url = plant_url(system.region)
    seen = form_fields(admin.get(url).content, "approve")
    EpiasConnection.objects.filter(pk=link.pk).update(settlement_plant_id=89)
    refused = admin.post(url, {**seen, "action": "approve"})
    assert refused.status_code == 400
    assert status_of(system.region) == RegionStatus.SUSPENDED
    assert "Settlement · 89" in refused.content.decode()
    current = form_fields(refused.content, "approve")
    assert current != seen
    assert admin.post(url, {**current, "action": "approve"}).status_code == 302
    event = AuditEvent.objects.filter(
        region=system.region, action=AuditAction.REGION_APPROVED
    ).latest("pk")
    assert event.details["market_code"]["settlement_id"] == 89


@pytest.mark.parametrize(
    ("account_changes", "binding_changes", "message"),
    [
        (
            {},
            {"validated_at": None, "validated_credential_revision": None},
            "Validate the current setup and key revision before approval.",
        ),
        (
            {},
            {"health": BindingHealth.ERROR},
            "The last validation failed. Validate the connection again before approval.",
        ),
        (
            {"authentication_failed_revision": 1},
            {},
            "The provider rejected this account's current key. Replace it, then validate again.",
        ),
        (
            {"enabled": False},
            {},
            "The provider account is disabled or not authorized for this service.",
        ),
        (
            {},
            {"installation_date": None},
            "Confirm the provider site settings and installation date before approval.",
        ),
    ],
    ids=["unvalidated", "last-validation-failed", "key-rejected", "disabled", "unconfirmed"],
)
def test_approval_with_a_provider_retains_all_five_blockers(
    account_changes: dict[str, object], binding_changes: dict[str, object], message: str
) -> None:
    system = admin_system()
    validate_binding(system.admin, system.binding.pk, FakeAdapter(), NOW)
    if account_changes:
        ProviderAccount.objects.filter(pk=system.account.pk).update(**account_changes)
    if binding_changes:
        SiteBinding.objects.filter(pk=system.binding.pk).update(**binding_changes)

    with pytest.raises(ConflictError) as refusal:
        approve_region(
            system.admin, system.region.pk, system.binding.pk, NOW, verified_market_code=False
        )

    assert refusal.value.code == ErrorCode.CONFLICT
    assert refusal.value.messages == [message]
    system.region.refresh_from_db()
    assert system.region.status == RegionStatus.PENDING
    assert system.region.approved_binding_id is None
    assert not CollectionJob.objects.filter(binding=system.binding).exists()
