from dataclasses import replace
from datetime import date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

from django.contrib.auth.models import User
from django.utils import timezone

from pyracast.accounts.authorization import Platform
from pyracast.outreach import offer_operations
from pyracast.outreach.models import Offer, OutreachMail
from pyracast.outreach.offer_document import OfferDocument, Seller
from pyracast.outreach.offer_operations import Acceptance, OfferAnswer, OfferTerms
from pyracast.outreach.offer_terms import TERMS_VERSION
from pyracast.outreach.people import Firm, outsiders, team
from pyracast.plants.models import (
    LicenceKind,
    Plant,
    PlantRegime,
    PlantRegimeRow,
    RegimeOrigin,
    SellerKind,
)
from pyracast.regions.models import Region
from tests.support.outreach import add_contact, plan

TERMS = OfferTerms(
    plant=None,
    plant_name="Örnek GES",
    legal_name="Örnek Enerji Üretim A.Ş.",
    net_price=Decimal(84000),
    starts_on=date(2027, 1, 1),
    ends_on=date(2027, 12, 31),
    valid_until=date(2027, 1, 31),
)
SENTENCE = "Teklifi ve hizmet koşullarını kabul ediyoruz."  # noqa: RUF001 -- Turkish copy.

OFFER = OfferDocument(
    number="2026-13",
    issued_on=date(2026, 12, 24),
    seller=Seller(
        "Deniz Örnek", "0500 000 00 00", "deniz@posta.example", "Örnek VD 123", "Örnek Mah. No: 1"
    ),
    legal_name="Örnek Enerji Üretim A.Ş.",
    plant_name="Örnek GES",
    net_price=Decimal("84000.00"),
    vat_rate=Decimal("20.00"),
    total_price=Decimal("100800.00"),
    starts_on=date(2027, 1, 1),
    ends_on=date(2027, 12, 31),
    valid_until=date(2027, 1, 31),
    terms_version=TERMS_VERSION,
    reads_plan=True,
    mails_the_firm=True,
)


def plant_of(firm: Firm, name: str = "Örnek GES", *, latitude: float = 39.6) -> Plant:
    assert firm.tenant_id is not None
    region = Region.objects.create(
        tenant_id=firm.tenant_id,
        name=name,
        latitude=latitude,
        longitude=29,
        timezone="Europe/Istanbul",
    )
    return Plant.objects.create(region=region, name=name)


def record_licence(plant: Plant, licence: LicenceKind, actor: User) -> None:
    regime = PlantRegime.objects.create(
        plant=plant,
        revision=1,
        recorded_at=timezone.now(),
        actor=actor,
        origin=RegimeOrigin.WORKSPACE,
    )
    PlantRegimeRow.objects.create(
        regime=regime,
        plant=plant,
        entry=1,
        first_day=date(2026, 1, 1),
        licence_kind=licence,
        # The unlicensed one files no plan itself; its aggregator does.
        seller=SellerKind.SELF if licence == LicenceKind.LICENSED else SellerKind.AGGREGATOR,
        field_sources={"licence_kind": "declared", "seller": "declared"},
    )


def terms_for(firm: Firm, **changes: Any) -> OfferTerms:
    if firm.tenant_id is not None and "plant" not in changes:
        changes["plant"] = Plant.objects.filter(region__tenant_id=firm.tenant_id).first()
    return replace(TERMS, **changes)


def typed_firm(operator: User, name: str = "Göl Örnek") -> Firm:
    firm = Firm(name)
    add_contact(operator, firm, "mehmet@gol.example")
    return firm


def write_offer(
    operator: User, firm: Firm, submission: UUID | None = None, **changes: object
) -> UUID:
    submission = submission or uuid4()
    person = [*team(firm), *outsiders(firm, [])][0]
    offer_operations.write_offer(Platform(operator), submission, person, terms_for(firm, **changes))
    return submission


def planned_offer(operator: User, firm: Firm, now: datetime, **changes: Any) -> Offer:
    (mail,) = plan(operator, write_offer(operator, firm, **changes), now)
    return Offer.objects.get(mail=mail)


def answer(
    operator: User,
    mail: OutreachMail,
    result: OfferAnswer,
    on: date | None = None,
    note: str = "",
    *,
    open_until: date | None = None,
    revision: int | None = None,
) -> None:
    acceptance = Acceptance("Ayşe Gök", "Genel Müdür", on, SENTENCE) if on else None
    if revision is None:
        revision = OutreachMail.objects.get(pk=mail.pk).revision
    offer_operations.record_answer(
        Platform(operator), mail.pk, revision, result, acceptance, note, open_until
    )
