from collections.abc import Callable
from dataclasses import replace
from datetime import date, datetime
from html import unescape
from typing import Any

import pytest
from django.contrib.auth.models import User
from django.db import connection
from django.test import Client, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from pyracast.accounts.models import Tenant
from pyracast.errors import DomainError, ErrorCode
from pyracast.outreach import evidence, leads
from pyracast.outreach.comparisons import Compared
from pyracast.outreach.figures import Figures, Hour, LeftOut, Origin, compare
from pyracast.outreach.models import Contact, ContactReason, OutreachMail, RefusalSource
from pyracast.outreach.offer_operations import OfferAnswer
from pyracast.outreach.people import Firm
from pyracast.outreach.refusals import record_mail_refusal
from pyracast.plants.models import Plant
from pyracast.platform_admin import outreach_comparison, outreach_leads
from tests.support.api import verified_admin
from tests.support.compared_month import OCTOBER, recalculated_plant, team_member
from tests.support.domain import NOW
from tests.support.figures import as_it_is, month
from tests.support.offers import answer, planned_offer, plant_of
from tests.support.outreach import CONNECTED, NOON, add_contact, draft, sender
from tests.support.passkeys import PasskeyDevice
from tests.support.series_reads import SeriesReads
from tests.support.series_reads import series_reads_fixture as series_reads_fixture
from tests.support.several_firms import FIRSTS, figures
from tests.support.step_up import with_proof

pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])
TURKISH = {"accept-language": "tr"}
PLANTS = 51


@pytest.fixture(autouse=True)
def clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOON)


@pytest.fixture
def console() -> Client:
    client, user = verified_admin()
    User.objects.filter(pk=user.pk).update(email="deniz@operator.example")
    factor = PasskeyDevice().seed(user, "Phone")
    with_proof(client, user, "mfa", age=0, reauthenticated=True, type=factor.type, id=factor.pk)
    sender(user)
    return client


def operator() -> User:
    return User.objects.get(is_superuser=True)


class Judged:
    """Plants whose figures, or whose failure, the test sets in place of the stored hours."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.by_plant: dict[int, Figures | Exception] = {}
        self.read: list[int] = []
        monkeypatch.setattr(
            leads, "every_comparable_plant", lambda: Plant.objects.select_related("region__tenant")
        )
        monkeypatch.setattr(
            outreach_comparison,
            "comparable_plants",
            lambda firm: Plant.objects.filter(region__tenant_id=firm.tenant_id),
        )
        monkeypatch.setattr(outreach_leads, "plant_capacity", lambda _plant: (1, ()))
        for page in (outreach_leads, outreach_comparison):
            monkeypatch.setattr(page, "compare_plant", self._compare)

    def add(self, name: str, result: Figures | Exception, *, internal: bool = False) -> Plant:
        tenant = Tenant.objects.create(name=name, is_internal=internal)
        return self.join(Firm(name, tenant.pk), f"{name} GES", result)

    def join(self, firm: Firm, name: str, result: Figures | Exception) -> Plant:
        plant = plant_of(firm, name, latitude=36 + len(self.by_plant) / 10)
        self.by_plant[plant.pk] = result
        return plant

    def _compare(self, plant: Plant, now: datetime) -> Compared:
        self.read.append(plant.pk)
        result = self.by_plant[plant.pk]
        if isinstance(result, Exception):
            raise result
        return Compared(plant, now, result, public=True)


@pytest.fixture
def judged(monkeypatch: pytest.MonkeyPatch) -> Judged:
    return Judged(monkeypatch)


def firm_of(plant: Plant) -> Firm:
    return Firm(plant.region.tenant.name, plant.region.tenant_id)


def url(name: str, *args: object) -> str:
    return reverse(f"admin:workspace_{name}", args=args)


def text(response: Any, status: int = 200) -> str:
    assert response.status_code == status, response.content[:400]
    return " ".join(unescape(response.content.decode()).split())


def every_month(change: Callable[[Hour], Hour] = as_it_is, **changed: Any) -> Figures:
    return compare([month(first, change=change, **changed) for first in FIRSTS])


def from_the_seventh(hour: Hour) -> Hour:
    return hour if hour.day.day > 6 else replace(hour, production=None)


def another_clock(hour: Hour) -> Hour:
    return replace(hour, unusable=LeftOut.CLOCK)


def test_every_one_of_51_plants_says_what_its_comparison_says(
    console: Client, judged: Judged
) -> None:
    too_slow = DomainError(ErrorCode.INVALID_REQUEST, "Reading this plant took too long.")
    a_weak_last_month = compare([*map(month, FIRSTS[:2]), month(FIRSTS[2], "3.7")])
    special: list[tuple[str, Figures | Exception, str]] = [
        ("Few days", every_month(from_the_seventh), "Production data is missing on 6 of 30 days."),
        ("Tie", figures("4"), "There is no clear difference in this period."),
        ("Lost", figures("5"), "The KGÜP was closer to the production than we were."),
        ("Clock", every_month(another_clock), "do not match the sun"),
        ("Slow", too_slow, "Reading this plant took too long."),
        ("Broken", RuntimeError("a bad row"), ""),
        ("Quarter", a_weak_last_month, "September – November 2026"),  # noqa: RUF001
        ("Issued", every_month(origin=Origin.ISSUED), "Forecasts issued in advance"),
    ]
    said = {judged.add(name, result).pk: words for name, result, words in special}
    for index in range(PLANTS - len(special)):
        ours = f"{1 + index % 5}"
        judged.add(f"Company {index}", figures(ours))

    with CaptureQueriesContext(connection) as queries:
        listed = console.get(url("email_plants"))
    page = text(listed)
    assert judged.read == []
    assert len(listed.context["plants"]) == PLANTS
    assert len(queries) < PLANTS
    assert "December 2026 can be compared from 5 January." in page

    console.raise_request_exception = False
    readable = 0
    for plant in listed.context["plants"]:
        assert f'data-figures="{url("email_plant_figures", plant.pk)}"' in page
        answered = console.get(url("email_plant_figures", plant.pk))
        if isinstance(judged.by_plant[plant.pk], RuntimeError):
            assert answered.status_code == 500
            continue
        row = text(answered)
        assert said.get(plant.pk, "") in row
        assert f'href="{url("email_plant", plant.pk)}"' in row
        if judged.by_plant[plant.pk] is too_slow:
            assert "data-lead" not in row
            continue
        readable += 1
        contact = Contact.objects.create(
            tenant=plant.region.tenant,
            name="Ali Tan",
            address=f"ali@firma{plant.pk}.example",
            reason=ContactReason.ASKED,
            request="Asked",
            created_by=operator(),
            created_at=NOON,
        )
        comparison = console.get(
            url("email_comparison"),
            {"firm": plant.region.tenant_id, "to": f"contact-{contact.pk}", "plant": plant.pk},
        )
        proposed = comparison.context["form"].initial["period"]
        assert ("data-lead" in row) is (proposed is not None)
        same = comparison.context["rows"][proposed or 0]
        for words in (same.span, same.errors, same.reason):
            assert words in row
            assert words in text(comparison)
    assert readable == PLANTS - 2


def test_the_row_of_a_measured_plant_names_size_period_and_origin(
    console: Client, series_reads: SeriesReads, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(evidence, "FIRST_MONTH", OCTOBER)
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    plant = recalculated_plant(series_reads)
    team_member(plant)
    listed = console.get(url("email_plants"))
    assert [each.pk for each in listed.context["plants"]] == [plant.read.plant.pk]
    row = text(console.get(url("email_plant_figures", plant.read.plant.pk), headers=TURKISH))
    assert 'data-lead="0.89"' in row
    assert "<strong>0,89 MWh daha az hata</strong>" in row
    assert "KGÜP 3,57, biz 2,68 MWh · yüzde 25 daha az" in row
    assert "MWp · Ekim 2026 · Tahminler sonradan hesaplandı" in row  # noqa: RUF001 -- Turkish copy.
    assert "Bizi zaten kullanıyor" in row  # noqa: RUF001 -- Turkish copy.


@override_settings(**CONNECTED)
def test_who_said_no_is_named_below_the_list(console: Client, judged: Judged) -> None:
    refused, declined, returned, kept = (
        judged.add(name, figures()) for name in ("Refused", "Declined", "Returned", "Kept")
    )
    judged.add("Ours", figures(), internal=True)
    for plant in (refused, declined, returned):
        add_contact(operator(), firm_of(plant), f"ali@firma{plant.pk}.example")
    mail = OutreachMail.objects.get(submission=draft(operator(), firm_of(refused)))
    record_mail_refusal(mail, RefusalSource.TOLD, NOON)
    for plant in (declined, returned):
        offer = planned_offer(operator(), firm_of(plant), NOON)
        leave(offer.mail)
        answer(operator(), offer.mail, OfferAnswer.DECLINED)
    planned_offer(
        operator(), firm_of(returned), NOON, starts_on=date(2028, 1, 1), ends_on=date(2028, 12, 31)
    )
    listed = console.get(url("email_plants"))
    assert list(listed.context["plants"]) == [kept, returned]
    assert "Left out because they said no: Declined, Refused" in text(listed)


def leave(mail: OutreachMail) -> None:
    OutreachMail.objects.filter(pk=mail.pk).update(
        status="sent", transmit_started_at=NOON, finished_at=NOON
    )


def test_nothing_is_read_where_no_company_has_a_plant(console: Client, judged: Judged) -> None:
    hidden = judged.add("Ours", figures(), internal=True)
    page = text(console.get(url("email_plants")))
    assert "No plant can be compared yet." in page
    assert "Left out" not in page
    for name in ("email_plant", "email_plant_figures"):
        assert console.get(url(name, hidden.pk)).status_code == 404


def test_the_plant_of_a_lead_stays_chosen_until_its_comparison(
    console: Client, judged: Judged
) -> None:
    first = judged.add("Bozkir", figures("2"))
    firm = firm_of(first)
    second = judged.join(firm, "Yayla GES", figures())
    page = text(console.get(url("email_plant", second.pk)))
    assert "Last month: 25 percent less" in page
    assert "November 2026 · KGÜP 4.00, we 3.00 MWh" in page
    kept = f"&plant-{firm.tenant_id}={second.pk}"
    people = f"{url('email_people')}?firm={firm.tenant_id}{kept}"
    assert f'href="{people}"' in page

    entry = {"name": "Ali Tan", "address": "ali@bozkir.example", "reason": "asked"}
    added = console.post(people, entry | {"request": "By telephone"})
    contact = Contact.objects.get()
    chosen = f"?firm={firm.tenant_id}&to=contact-{contact.pk}{kept}"
    assert added["Location"] == url("email_people") + chosen
    step = text(console.get(added["Location"]))
    assert f'action="{url("email_comparison")}"' in step
    assert f'<input type="hidden" name="plant-{firm.tenant_id}" value="{second.pk}">' in step
    comparison = console.get(url("email_comparison") + chosen)
    assert comparison.context["plant"] == second
    assert comparison.context["back"] == url("email_people") + chosen
    other = judged.add("Tepe", figures())
    add_contact(operator(), firm_of(other), "ece@tepe.example")
    alone = f"?firm={other.region.tenant_id}&to=contact-{Contact.objects.latest('pk').pk}{kept}"
    assert console.get(url("email_comparison") + alone).context["plant"] == other


def test_a_plant_that_cannot_be_read_still_opens_its_company(
    console: Client, judged: Judged
) -> None:
    slow = DomainError(ErrorCode.INVALID_REQUEST, "Reading this plant took too long.")
    plant = judged.add("Slow", slow)
    page = text(console.get(url("email_plant", plant.pk)))
    assert "Reading this plant took too long." in page
    assert "Nobody here yet." in page
