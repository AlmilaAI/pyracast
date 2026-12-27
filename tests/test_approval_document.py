from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from html import unescape
from threading import Barrier

import pytest
from allauth.account.models import EmailAddress
from django.db import connections
from django.test import Client

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import OutboundMail, OutboundMailKind
from pyracast.errors import ConflictError, ErrorCode
from pyracast.notifications.models import ReminderSchedule
from pyracast.plants.approval import DECLARATION_CHANGED, CheckedDocument
from pyracast.plants.models import (
    LicenceKind,
    Plant,
    PlantEvent,
    PlantRegimeEvidence,
    RegimeOrigin,
    SellerKind,
)
from pyracast.plants.regime import (
    AddRegime,
    InitialRegime,
    RegimeRow,
    declare_initial_regime,
    plant_regime,
    save_regime,
)
from pyracast.regions.models import AuditAction, AuditEvent, Region, RegionStatus
from tests.support.admin_setup import form_fields, setup_url, submitted_plant
from tests.support.api import verified_admin
from tests.support.approvals import approve_region
from tests.support.domain import NOW, System, make_system, plant_today
from tests.support.notification_groups import member

pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])

DOCUMENT = {
    "checked_document-kind": "call_letter_or_connection",
    "checked_document-reference": "CM-2026-42",
}


def waiting(label: str = "") -> System:
    system = make_system(label=label)
    declare_initial_regime(
        system.member,
        submitted_plant(system),
        system.region,
        InitialRegime(LicenceKind.UNLICENSED, SellerKind.INCUMBENT_SUPPLIER),
        plant_today(),
        origin=RegimeOrigin.WORKSPACE,
    )
    return system


def give_address(system: System, address: str, *, verified: bool = True) -> None:
    user = system.member
    user.first_name, user.last_name, user.email = "Ayşe", "Örnek", address
    user.save()
    EmailAddress.objects.create(user=user, email=address, verified=verified, primary=True)


def rename(system: System, name: str) -> None:
    Plant.objects.filter(region=system.region).update(name=name)


def status(system: System) -> str:
    return Region.objects.get(pk=system.region.pk).status


def documents(system: System) -> list[tuple[str, str]]:
    return list(
        PlantRegimeEvidence.objects.filter(plant__region=system.region).values_list(
            "kind", "reference"
        )
    )


def nothing_stored(system: System) -> bool:
    return (
        status(system) == RegionStatus.PENDING
        and not documents(system)
        and not PlantEvent.objects.filter(plant__region=system.region).exists()
        and not AuditEvent.objects.filter(
            region=system.region, action=AuditAction.REGION_APPROVED
        ).exists()
        and not OutboundMail.objects.exists()
        and not ReminderSchedule.objects.exists()
    )


def pressed(client: Client, system: System, **document: str) -> dict[str, str]:
    seen = form_fields(client.get(setup_url(system)).content, "approve")
    return {**seen, **document, "action": "approve"}


def test_one_press_records_the_document_and_approves_only_this_firms_plant() -> None:
    asking, other = waiting("asking"), waiting("other")
    client, operator = verified_admin()
    press = pressed(client, asking, **DOCUMENT)

    first = client.post(setup_url(asking), press)
    second = client.post(setup_url(asking), press, follow=True, headers={"Accept-Language": "en"})

    assert first.status_code == 302
    assert "This plant is already approved." in second.content.decode()
    assert status(asking) == RegionStatus.APPROVED
    assert documents(asking) == [("call_letter_or_connection", "CM-2026-42")]
    assert PlantRegimeEvidence.objects.get().checked_by_id == operator.pk
    assert PlantEvent.objects.filter(action="regime_evidence_recorded").count() == 1
    assert AuditEvent.objects.filter(action=AuditAction.REGION_APPROVED).count() == 1
    assert nothing_stored(other)


def test_two_presses_at_once_store_one_document_and_one_approval() -> None:
    system = waiting()
    give_address(system, "admin@firm.example")
    clients = [verified_admin()[0], verified_admin()[0]]
    presses = [pressed(client, system, **DOCUMENT) for client in clients]
    together = Barrier(2)

    def press(number: int) -> int:
        try:
            together.wait()
            return clients[number].post(setup_url(system), presses[number]).status_code
        finally:
            connections.close_all()

    with ThreadPoolExecutor(2) as pool:
        answers = list(pool.map(press, range(2)))

    assert answers == [302, 302]
    assert len(documents(system)) == 1
    assert AuditEvent.objects.filter(action=AuditAction.REGION_APPROVED).count() == 1
    assert OutboundMail.objects.filter(kind=OutboundMailKind.PLANT_APPROVED).count() == 1


def test_details_changed_since_the_page_opened_store_nothing_and_keep_what_was_typed() -> None:
    system = waiting()
    client, _ = verified_admin()
    press = pressed(client, system, **DOCUMENT)
    rename(system, "Renamed solar park")

    refused = client.post(setup_url(system), press, headers={"Accept-Language": "en"})

    assert refused.status_code == 400
    page = refused.content.decode()
    assert str(DECLARATION_CHANGED) in page
    assert 'value="CM-2026-42"' in page
    assert nothing_stored(system)


@pytest.mark.parametrize("reference", ["", "   "])
def test_a_press_without_the_documents_number_stores_nothing(reference: str) -> None:
    system = waiting()
    client, _ = verified_admin()
    press = pressed(client, system, **DOCUMENT | {"checked_document-reference": reference})

    refused = client.post(setup_url(system), press, headers={"Accept-Language": "en"})

    assert refused.status_code == 400
    assert 'href="#id_checked_document-reference"' in refused.content.decode()
    assert str(DECLARATION_CHANGED) not in refused.content.decode()
    assert nothing_stored(system)


def test_a_press_without_the_number_still_tells_that_the_details_changed() -> None:
    system = waiting()
    client, _ = verified_admin()
    press = pressed(client, system, **DOCUMENT | {"checked_document-reference": " "})
    rename(system, "Renamed solar park")

    refused = client.post(setup_url(system), press, headers={"Accept-Language": "en"})

    assert refused.status_code == 400
    assert str(DECLARATION_CHANGED) in refused.content.decode()
    assert nothing_stored(system)


def test_an_approval_that_fails_after_the_document_leaves_no_document() -> None:
    system = waiting()

    def refuse(_region: Region, _plants: tuple[Plant, ...], _now: datetime) -> None:
        assert len(documents(system)) == 1
        raise ConflictError(ErrorCode.CONFLICT, "Refused late.")

    with pytest.raises(ConflictError, match=r"Refused late\."):
        approve_region(
            system.admin,
            system.region.pk,
            NOW,
            verified_market_code=False,
            checked_document=CheckedDocument("epdk_licence", "CM-2026-42"),
            on_approved=refuse,
        )

    assert nothing_stored(system)


@pytest.mark.parametrize(
    ("licence", "document"),
    [(LicenceKind.LICENSED, "epdk_licence"), (LicenceKind.UNLICENSED, "call_letter_or_connection")],
)
def test_the_card_offers_the_document_such_a_plant_has(licence: str, document: str) -> None:
    system = make_system()
    declare_initial_regime(
        system.member,
        submitted_plant(system),
        system.region,
        InitialRegime(licence, SellerKind.OTHER, seller_other="Own use"),
        plant_today() - timedelta(days=1),
        origin=RegimeOrigin.WORKSPACE,
    )
    client, _ = verified_admin()

    page = client.get(setup_url(system)).content.decode()

    assert f'<option value="{document}" selected>' in page
    assert 'value="record_regime_evidence"' not in page


def test_the_card_names_the_firms_verified_administrator_and_its_place() -> None:
    system, other = waiting("asking"), waiting("other")
    give_address(system, "admin@firm.example")
    give_address(other, "admin@other.example")
    member(system, "viewer@firm.example")
    Region.objects.filter(pk=system.region.pk).update(latitude=38.1234, longitude=-29.5)
    client, _ = verified_admin()

    page = unescape(
        client.get(setup_url(system), headers={"Accept-Language": "tr"}).content.decode()
    )

    assert 'Ayşe Örnek · <a href="mailto:admin@firm.example">admin@firm.example</a>' in page
    assert page.count("mailto:") == 1
    assert "viewer@firm.example" not in page
    assert "center=38.1234%2C-29.5" in page
    assert "38,1234°, -29,5°" in page


def test_the_card_says_when_the_approval_mail_would_reach_nobody() -> None:
    system = waiting()
    give_address(system, "admin@firm.example", verified=False)
    client, _ = verified_admin()

    page = client.get(setup_url(system), headers={"Accept-Language": "en"}).content.decode()

    assert "The approval email would reach nobody." in page
    assert "mailto:" not in page


def test_the_card_follows_the_licence_in_force_and_not_a_later_one() -> None:
    system = waiting()
    plant = Plant.objects.get(region=system.region)
    regime = plant_regime(plant)
    assert regime is not None
    save_regime(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        regime[0],
        AddRegime(
            RegimeRow(
                entry=0,
                first_day=plant_today() + timedelta(days=30),
                licence_kind=LicenceKind.LICENSED,
                seller=SellerKind.SELF,
            )
        ),
    )
    client, _ = verified_admin()

    page = client.get(setup_url(system)).content.decode()

    assert '<option value="call_letter_or_connection" selected>' in page
