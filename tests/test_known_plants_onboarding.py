import json
from datetime import date
from typing import Any

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.utils import timezone

from pyracast.accounts.models import Membership, WorkspaceRole
from pyracast.metering.code_state import (
    AcceptedProposal,
    CheckingProposal,
    FoundProposal,
    acceptance_matches,
    receipt_digest,
    reviewed_market_code,
    workspace_code_state,
)
from pyracast.metering.directory_models import DirectoryScope
from pyracast.metering.plant_code_models import LookupOutcome, PlantCodeProposal, ProposalOrigin
from pyracast.metering.plant_codes import connect_accepted_proposal
from pyracast.plants.known_plants import (
    known_plant,
    load_known_plants,
    parse_known_plants,
)
from pyracast.plants.models import Plant
from pyracast.plants.regime import plant_regime
from pyracast.plants.registration_rules import RegistrationAnswers, build_registration
from pyracast.regions.models import Region
from tests.support.approvals import approve_region
from tests.support.domain import System, make_system
from tests.support.market_directory import hold_directory

HAMAL_EIC = "40W0000000123055"
MARDIN_EIC = "40W0000000137661"
VIRANSEHIR_EIC = "40W0000050050039"


def _client(user: User) -> Client:
    client = Client()
    client.force_login(user)
    return client


def _site_payload(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "name": "Hamal GES",
        "latitude": 39.0938,
        "longitude": 37.3327,
        "mount_card": "ground_fixed",
        "direction": "south",
        "licence_choice": "licensed",
        "seller": "aggregator",
        "eic": HAMAL_EIC,
        "eic_registered_name": "HAMAL GES",
        "scheme": "yekdem",
        "scheme_ends_on": "2028-12-31",
        "dc_capacity_mw": 10.9,
        "permitted_power_mw": 9.0,
        "production_start": "2018-08-01",
        "site_equipment": "none",
    }
    return base | overrides


def _post_site(system: System, payload: dict[str, Any], user: User | None = None) -> Any:
    return _client(user or system.member).post(
        f"/api/tenants/{system.tenant.pk}/sites/",
        data=json.dumps(payload),
        content_type="application/json",
    )


def test_known_plants_catalog_loads_cached_and_satisfies_registration_rules() -> None:
    catalog = load_known_plants()
    assert load_known_plants() is catalog
    assert len(catalog.by_eic) >= 3
    for facts in catalog.by_eic.values():
        assert known_plant(facts.eic.lower()) == facts
        assert facts.name is not None
        assert facts.mount_card is not None
        assert facts.dc_capacity_mw is not None
        assert facts.production_start is not None
        assert facts.latitude is not None
        assert facts.longitude is not None
        built = build_registration(
            RegistrationAnswers(
                name=facts.name,
                mount_card=facts.mount_card,
                direction=facts.direction,
                licence_choice="licensed",
                seller=facts.seller,
                eic=facts.eic,
                scheme=facts.scheme,
                scheme_ends_on=facts.scheme_ends_on,
                dc_capacity_mw=facts.dc_capacity_mw,
                permitted_power_mw=facts.permitted_power_mw,
                production_start=facts.production_start,
                site_equipment="none",
            ),
            latitude=facts.latitude,
            today=date(2026, 12, 26),
        )
        assert built.eic == facts.eic
        assert built.scheme == facts.scheme
        assert built.scheme_ends_on == facts.scheme_ends_on


@pytest.mark.parametrize(
    "bad_entry",
    [
        {"eic": "INVALID"},
        {"eic": HAMAL_EIC, "unknown_key": 1},
        {"eic": HAMAL_EIC, "mount_card": "tracker", "direction": "south"},
        {"eic": HAMAL_EIC, "scheme": "market", "scheme_ends_on": "2029-12-31"},
        {"eic": HAMAL_EIC, "dc_capacity_mw": -1},
    ],
)
def test_known_plants_parser_refuses_invalid_entries(bad_entry: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="Known plant"):
        parse_known_plants({"as_of": "2026-12-26", "plants": [bad_entry]})


@pytest.mark.django_db(transaction=True)
def test_registration_writes_same_consent_receipt_and_scheme_atomically() -> None:
    hold_directory([("HAMAL GES", "HAMAL", HAMAL_EIC)], DirectoryScope.REALTIME)
    hold_directory([("HAMAL GES", "HAMAL", HAMAL_EIC)], DirectoryScope.SETTLEMENT)
    system = make_system()

    response = _post_site(system, _site_payload())
    assert response.status_code == 201, response.content
    body = response.json()
    plant = Plant.objects.select_related("region").get(pk=body["plant"]["id"])

    proposal = PlantCodeProposal.objects.open().get(plant=plant)
    assert proposal.outcome == LookupOutcome.MATCHED
    assert proposal.eic == HAMAL_EIC
    assert proposal.epias_name == "HAMAL GES"
    assert proposal.accepted_by_id == system.member.pk
    assert proposal.accepted_at is not None
    assert proposal.accepted_origin == ProposalOrigin.WORKSPACE
    assert len(proposal.accepted_version) == 64
    assert proposal.accepted_receipt_digest is not None
    assert acceptance_matches(plant, None, proposal) is True

    found_equivalent = FoundProposal(
        id=proposal.pk,
        code=proposal.eic,
        registered_name=proposal.epias_name,
        realtime_id=proposal.provider_plant_id or 0,
        settlement_id=proposal.settlement_plant_id,
    )
    assert proposal.accepted_receipt_digest == receipt_digest(
        proposal.accepted_version, found_equivalent
    )

    state = workspace_code_state(plant)
    assert isinstance(state.proposal, AcceptedProposal)
    assert state.proposal.code == HAMAL_EIC
    assert state.proposal.registered_name == "HAMAL GES"
    assert state.proposal.awaits_approval is True

    loaded_regime = plant_regime(plant)
    assert loaded_regime is not None
    _, rows = loaded_regime
    assert len(rows) == 1
    assert rows[0].scheme == "yekdem"
    assert rows[0].scheme_ends_on == date(2028, 12, 31)
    assert rows[0].field_sources["scheme"] == "declared"
    assert rows[0].field_sources["scheme_ends_on"] == "declared"

    operator = User.objects.create_superuser(username="op_eic3")
    verified = reviewed_market_code(plant)
    assert verified is not None
    assert verified.proposal_state == "accepted"
    assert approve_region(
        operator,
        plant.region_id,
        timezone.now(),
        verified_market_code=verified,
    )
    assert connect_accepted_proposal(proposal.pk) is True
    proposal.refresh_from_db()
    assert proposal.retired_at is not None


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("realtime_rows", "settlement_rows"),
    [
        ([("HAMAL RENAMED GES", "HAMAL", HAMAL_EIC)], [("HAMAL RENAMED GES", "HAMAL", HAMAL_EIC)]),
        ([("OTHER GES", "OTH", MARDIN_EIC)], []),
        (
            [("HAMAL GES", "HAMAL", HAMAL_EIC), ("HAMAL GES", "HAMAL 2", HAMAL_EIC)],
            [("HAMAL GES", "HAMAL", HAMAL_EIC)],
        ),
        (
            [("HAMAL GES", "HAMAL", HAMAL_EIC)],
            [("HAMAL GES", "HAMAL", HAMAL_EIC), ("HAMAL GES", "HAMAL 2", HAMAL_EIC)],
        ),
    ],
)
def test_directory_change_between_search_and_press_falls_back_to_checking(
    realtime_rows: list[tuple[str, str, str]],
    settlement_rows: list[tuple[str, str, str]],
) -> None:
    hold_directory(realtime_rows, DirectoryScope.REALTIME)
    if settlement_rows:
        hold_directory(settlement_rows, DirectoryScope.SETTLEMENT)
    system = make_system()

    response = _post_site(system, _site_payload())
    assert response.status_code == 201, response.content
    plant = Plant.objects.get(pk=response.json()["plant"]["id"])
    proposal = PlantCodeProposal.objects.open().get(plant=plant)
    assert proposal.outcome == LookupOutcome.PENDING
    assert proposal.accepted_at is None
    assert proposal.accepted_receipt_digest is None
    assert isinstance(workspace_code_state(plant).proposal, CheckingProposal)


@pytest.mark.django_db(transaction=True)
def test_code_reuse_in_workspace_keeps_separate_receipts_and_duplicate_place_rolls_back() -> None:
    hold_directory([("HAMAL GES", "HAMAL", HAMAL_EIC)], DirectoryScope.REALTIME)
    hold_directory([("HAMAL GES", "HAMAL", HAMAL_EIC)], DirectoryScope.SETTLEMENT)
    system = make_system()

    first = _post_site(system, _site_payload())
    assert first.status_code == 201, first.content
    first_plant = Plant.objects.get(pk=first.json()["plant"]["id"])
    first_proposal = PlantCodeProposal.objects.open().get(plant=first_plant)
    assert first_proposal.accepted_at is not None

    # Same coordinates fail and roll back cleanly without touching the first plant or adding rows.
    duplicate_place = _post_site(system, _site_payload(name="Hamal Duplicate"))
    assert duplicate_place.status_code == 400
    assert duplicate_place.json()["code"] == "location_already_exists"
    assert PlantCodeProposal.objects.filter(eic=HAMAL_EIC).count() == 1

    # Different location in the same workspace keeps its own independent receipt.
    second = _post_site(
        system,
        _site_payload(name="Hamal Block 2", latitude=39.2, longitude=37.4),
    )
    assert second.status_code == 201, second.content
    second_plant = Plant.objects.get(pk=second.json()["plant"]["id"])
    second_proposal = PlantCodeProposal.objects.open().get(plant=second_plant)
    assert second_proposal.pk != first_proposal.pk
    assert second_proposal.accepted_at is not None
    assert acceptance_matches(second_plant, None, second_proposal) is True
    first_proposal.refresh_from_db()
    assert acceptance_matches(first_plant, None, first_proposal) is True


@pytest.mark.django_db(transaction=True)
def test_viewer_is_refused_and_another_workspace_plant_is_never_visible() -> None:
    hold_directory([("HAMAL GES", "HAMAL", HAMAL_EIC)], DirectoryScope.REALTIME)
    workspace_a = make_system(label="alpha")
    workspace_b = make_system(label="beta")

    viewer = User.objects.create_user(username="viewer_eic3")
    Membership.objects.create(user=viewer, tenant=workspace_a.tenant, role=WorkspaceRole.VIEWER)

    assert (
        _client(viewer)
        .get(f"/api/tenants/{workspace_a.tenant.pk}/registered-plants/", {"name": HAMAL_EIC})
        .status_code
        == 403
    )
    assert _post_site(workspace_a, _site_payload(), user=viewer).status_code == 403
    assert not Region.objects.filter(tenant=workspace_a.tenant, name="Hamal GES").exists()

    # Workspace B saves custom private values for Hamal's EIC.
    created_b = _post_site(
        workspace_b,
        _site_payload(
            name="Private Secret Plant Name",
            dc_capacity_mw=77.7,
            permitted_power_mw=55.5,
        ),
    )
    assert created_b.status_code == 201, created_b.content

    # Workspace A's search sees only public catalog facts, never Workspace B's entered values.
    by_code = _client(workspace_a.member).get(
        f"/api/tenants/{workspace_a.tenant.pk}/registered-plants/", {"name": HAMAL_EIC}
    )
    assert by_code.status_code == 200
    [hit] = by_code.json()["plants"]
    assert hit["known_facts"]["name"] == "Hamal GES"
    assert hit["known_facts"]["dc_capacity_mw"] == 10.9
    assert "Private Secret" not in by_code.content.decode()

    by_private_name = _client(workspace_a.member).get(
        f"/api/tenants/{workspace_a.tenant.pk}/registered-plants/", {"name": "Private Secret"}
    )
    assert by_private_name.status_code == 200
    assert by_private_name.json()["plants"] == []


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("patch", "bad_field"),
    [
        ({"scheme": "market", "scheme_ends_on": "2028-12-31"}, "scheme_ends_on"),
        ({"scheme": "unlicensed_purchase", "scheme_ends_on": None}, "scheme"),
        ({"eic": "", "eic_registered_name": "HAMAL GES"}, "eic_registered_name"),
        (
            {
                "licence_choice": "unlicensed_all_grid",
                "seller": None,
                "eic": "",
                "eic_registered_name": "HAMAL GES",
                "scheme": None,
                "scheme_ends_on": None,
            },
            "eic_registered_name",
        ),
    ],
)
def test_scheme_and_registered_name_rules_are_enforced(
    patch: dict[str, Any], bad_field: str
) -> None:
    system = make_system()
    response = _post_site(system, _site_payload(**patch))
    assert response.status_code == 400
    assert bad_field in response.json()["fields"]


@pytest.mark.django_db(transaction=True)
def test_registration_allows_omitting_scheme_when_unknown() -> None:
    hold_directory([("G4-VİRANŞEHİR-8 GES", "G4V8", VIRANSEHIR_EIC)], DirectoryScope.REALTIME)
    system = make_system()
    response = _post_site(
        system,
        _site_payload(
            name="G4-Viranşehir-8 GES",
            latitude=37.3968,
            longitude=39.9351,
            mount_card="tracker",
            direction=None,
            seller="self",
            eic=VIRANSEHIR_EIC,
            eic_registered_name="G4-VİRANŞEHİR-8 GES",
            scheme=None,
            scheme_ends_on=None,
            dc_capacity_mw=65.0,
            permitted_power_mw=50.0,
            production_start="2025-02-17",
        ),
    )
    assert response.status_code == 201, response.content
    plant = Plant.objects.get(pk=response.json()["plant"]["id"])
    loaded = plant_regime(plant)
    assert loaded is not None
    _, rows = loaded
    assert rows[0].scheme is None
    assert rows[0].scheme_ends_on is None
