from dataclasses import replace
from datetime import datetime
from html import unescape
from typing import Any
from urllib.parse import urlencode
from uuid import uuid4

import pytest
from allauth.account.models import EmailAddress
from django.contrib.auth.models import User
from django.test import Client, override_settings
from django.urls import reverse
from django.utils import timezone

from pyracast.accounts.models import Membership, WorkspaceRole
from pyracast.errors import DomainError, ErrorCode
from pyracast.outreach import evidence, queue
from pyracast.outreach.comparisons import Compared, compare_plant
from pyracast.outreach.models import (
    Comparison,
    Contact,
    OutreachKind,
    OutreachMail,
    RefusalSource,
)
from pyracast.outreach.people import Firm
from pyracast.outreach.refusals import record_recipient_refusals
from pyracast.plants.models import Plant
from tests.support.api import verified_admin
from tests.support.compared_month import (
    DAYS,
    OCTOBER,
    ComparedPlant,
    energies,
    recalculated_plant,
    team_member,
)
from tests.support.domain import NOW
from tests.support.outreach import (
    CONNECTED,
    Mailbox,
    add_contact,
    draft,
    firm_with_team,
    join,
    own_text,
    plan,
    sender,
)
from tests.support.passkeys import PasskeyDevice
from tests.support.series_reads import SeriesReads
from tests.support.series_reads import series_reads_fixture as series_reads_fixture
from tests.support.step_up import with_proof

pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])
TURKISH = {"accept-language": "tr"}


@pytest.fixture(autouse=True)
def october_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    Mailbox.reset()
    monkeypatch.setattr(evidence, "FIRST_MONTH", OCTOBER)
    monkeypatch.setattr(timezone, "now", lambda: NOW)


def operator_console() -> tuple[Client, User]:
    client, user = verified_admin()
    User.objects.filter(pk=user.pk).update(email="deniz@operator.example")
    factor = PasskeyDevice().seed(user, "Phone")
    with_proof(client, user, "mfa", age=0, reauthenticated=True, type=factor.type, id=factor.pk)
    return client, User.objects.get(pk=user.pk)


def page(route: str, *args: object, **query: object) -> str:
    address = reverse(f"admin:workspace_{route}", args=args)
    return f"{address}?{urlencode(query)}" if query else address


def text(response: Any, status: int = 200) -> str:
    assert response.status_code == status, response.content[:400]
    return unescape(response.content.decode())


def answers(shown: Any, **data: object) -> dict[str, object]:
    return {
        "submission": str(uuid4()),
        "seen": shown.context["seen"],
        "people": shown.context["people"],
        "period": "0",
        "closing": "table",
    } | data


def opened(plant: ComparedPlant) -> tuple[Client, User, dict[str, object]]:
    client, operator = operator_console()
    member = team_member(plant)
    sender(operator)
    return client, member, {"firm": plant.firm.tenant_id, "to": f"member-{member.pk}"}


@override_settings(**CONNECTED)
def test_a_comparison_goes_from_the_choice_to_its_table(series_reads: SeriesReads) -> None:
    plant = recalculated_plant(series_reads)
    client, member, whom = opened(plant)
    for kind in ("email_comparison", "email_offer", "email_text"):
        shown = client.get(page(kind, **whom))
        assert [(choice.address, choice.chosen) for choice in shown.context["kinds"]] == [
            (page(other, **whom), other == kind)
            for other in ("email_comparison", "email_offer", "email_text")
        ]
    shown = client.get(page("email_comparison", **whom), headers=TURKISH)
    body = text(shown)
    assert "Geçen ay: yüzde 25 daha az" in body
    assert "Ekim 2026" in body
    assert 'value="0" checked' in body
    assert "sonradan hesaplandı" in body  # noqa: RUF001 -- Turkish copy.

    chosen = answers(shown)
    for _press in range(2):
        client.post(page("email_comparison", **whom), chosen)
    mail = OutreachMail.objects.get()
    assert (mail.kind, mail.recipients.get().address) == (OutreachKind.COMPARISON, member.email)
    assert mail.subject.endswith(": Ekim 2026 tahmin karşılaştırması")  # noqa: RUF001 -- Turkish copy.
    preview = text(client.get(page("email_draft_preview", mail.submission)))
    assert "hatamız %25 daha az" in preview  # noqa: RUF001 -- Turkish copy.
    assert (
        f'font-weight:bold;">{Comparison.objects.get().statement["blocks"][0]["ours"]}' in preview
    )
    assert "Sayın Ayşe Gök,</p>" in preview  # noqa: RUF001 -- Turkish copy.
    assert "üretim tahminini gönderiyoruz" not in preview
    assert "Excel olarak göndereyim mi?" in preview
    comparison = Comparison.objects.get()
    file = client.get(page("email_comparison_table", comparison.pk))
    assert file.content == bytes(comparison.table)

    edit = page("email_edit", mail.submission)
    texts = {"submission": str(mail.submission), "subject": mail.subject, "message": "Merhaba, bu."}
    refused = client.post(edit, texts | {"closing": "%40 daha az hata."}, headers=TURKISH)
    assert "elle yazılamaz" in text(refused, 400)  # noqa: RUF001 -- Turkish copy.
    verdict = client.post(edit, texts | {"closing": "KGÜP bizden yakındı."})  # noqa: RUF001 -- Turkish copy.
    assert "Only the comparison says who was closer" in text(verdict, 400)
    client.post(edit, texts | {"closing": "Konuşalım mı?"})  # noqa: RUF001 -- Turkish copy.
    look = client.get(page("email_look", mail.submission))
    assert "goes separately" in text(look)
    assert "Send it to me first" in text(look)
    Comparison.objects.update(public=False)
    assert "Send it to me first" not in text(client.get(page("email_look", mail.submission)))
    Comparison.objects.update(public=True)
    client.post(page("email_look", mail.submission), {"seen": look.context["seen"], "when": "soon"})
    planned = OutreachMail.objects.get()
    assert planned.planned_at is not None
    queue.send_outreach_mail(planned.pk, planned.planned_at)
    assert "Konuşalım" in str(Mailbox.sent[0].body)  # noqa: RUF001 -- Turkish copy.

    assert "Send the hourly table" in text(client.get(page("email", planned.pk)))
    for _press in range(2):
        look = client.post(page("email_table", planned.pk), follow=True)
        assert "Attached" in text(look)
    table = OutreachMail.objects.get(kind=OutreachKind.TABLE)
    assert table.comparison_id == comparison.pk

    table.delete()
    Comparison.objects.update(plant=None)
    gone = client.post(page("email_table", planned.pk), follow=True)
    assert "not one of the company's" in text(gone)
    Membership.objects.filter(user=member).delete()
    left = client.post(page("email_table", planned.pk), follow=True)
    assert "can get no emails" in text(left)
    assert OutreachMail.objects.count() == 1


def test_the_stored_hours_of_a_plant_stand_beside_a_company_without_one(
    series_reads: SeriesReads,
) -> None:
    plant = recalculated_plant(series_reads)
    client, member, whom = opened(plant)
    add_contact(User.objects.get(email="deniz@operator.example"), Firm("Göl"), "ali@gol.example")
    typed = f"&name=G%C3%B6l&to=contact-{Contact.objects.get().pk}"
    shown = client.get(page("email_comparison", **whom) + typed)
    (sendable,), (left,) = shown.context["sendable"], shown.context["left"]
    assert (sendable["plant"], sendable["verdict"]) == (
        series_reads.plant,
        "hatamız %25 daha az",  # noqa: RUF001 -- Turkish copy.
    )
    assert left.firm == "Göl"
    client.post(
        page("email_comparison", **whom) + typed,
        shown.context["form"].initial | {"closing": "table"},
    )
    mail = OutreachMail.objects.get()
    assert (mail.recipients.get().address, mail.kind) == (member.email, OutreachKind.COMPARISON)
    assert "No plant of this company" in text(client.get(page("email_look", mail.submission)))


def test_who_refuses_is_named_beside_a_comparison_and_its_mail(series_reads: SeriesReads) -> None:
    plant = recalculated_plant(series_reads)
    client, _member, whom = opened(plant)
    operator = User.objects.get(email="deniz@operator.example")
    add_contact(operator, plant.firm, "ali@gol.example")
    contact = f"contact-{Contact.objects.get().pk}"
    earlier = OutreachMail.objects.get(submission=draft(operator, plant.firm, [contact]))
    record_recipient_refusals(list(earlier.recipients.all()), RefusalSource.LINK, NOW)
    address = f"{page('email_comparison', **whom)}&to={contact}"
    shown = client.get(address, headers=TURKISH)
    assert "Bunlara gitmeyecek" in text(shown)
    refused = "Bu kişi yazmamızı istemiyor."  # noqa: RUF001 -- Turkish copy.
    assert [(row.people, row.reason) for row in shown.context["left"]] == [
        ("Mehmet Demir", refused)
    ]
    look = client.post(address, answers(shown), headers=TURKISH, follow=True)
    assert refused in text(look)


@override_settings(**CONNECTED)
def test_an_outsider_of_a_private_plant_stops_nobody_of_the_team(
    series_reads: SeriesReads, monkeypatch: pytest.MonkeyPatch
) -> None:
    def private(plant: Plant, now: datetime) -> Compared:
        return replace(compare_plant(plant, now), public=False)

    monkeypatch.setattr("pyracast.platform_admin.outreach_comparison.compare_plant", private)
    plant = recalculated_plant(series_reads)
    client, member, whom = opened(plant)
    operator = User.objects.get(email="deniz@operator.example")
    add_contact(operator, plant.firm, "ali@gol.example")
    contact = f"contact-{Contact.objects.get().pk}"
    address = f"{page('email_comparison', **whom)}&to={contact}"
    shown = client.get(address)
    assert shown.context["written_to"].startswith("Ayşe Gök · ")
    look = client.post(address, answers(shown), follow=True)
    for body in (text(shown), text(look)):
        _before, left = body.split("These get no email")
        assert "Mehmet Demir" in left
        assert "This plant's production is not public." in left
    assert OutreachMail.objects.get().recipients.get().address == member.email

    # Alone he is offered no figure, only the text without any.
    alone = client.get(page("email_comparison", **whom | {"to": contact}))
    assert "Write an introduction without figures" in text(alone)
    assert "Continue: look at the email" not in text(alone)
    assert "No period of this plant" not in text(alone)

    mail = OutreachMail.objects.get()
    edit = client.post(
        page("email_draft_people", mail.submission, mail.pk),
        {
            "company": f"0:firm:{plant.firm.tenant_id}",
            "pick-0": [f"member-{member.pk}", contact],
            f"role-0-{contact}": "cc",
        },
    )
    assert "Only people of the team may get it." in text(edit, 400)
    assert list(mail.recipients.values_list("address", flat=True)) == [member.email]

    (planned,) = plan(operator, mail.submission, NOW)
    assert planned.planned_at is not None
    queue.send_outreach_mail(planned.pk, planned.planned_at)
    Membership.objects.filter(user=member).delete()
    add_contact(operator, plant.firm, member.email)
    table = client.post(page("email_table", planned.pk), follow=True)
    assert "can get no emails" in text(table)
    assert not OutreachMail.objects.filter(kind=OutreachKind.TABLE).exists()


def test_a_comparison_goes_to_the_team_the_page_showed(series_reads: SeriesReads) -> None:
    plant = recalculated_plant(series_reads)
    client, member, _whom = opened(plant)
    zeynep = join(plant.firm, "zeynep")
    address = (
        f"{reverse('admin:workspace_email_comparison')}"
        f"?firm={plant.firm.tenant_id}&to=member-{member.pk}&to=member-{zeynep.pk}"
    )
    shown = client.get(address)
    client.post(address, answers(shown))
    assert {r.address for r in OutreachMail.objects.get().recipients.all()} == {
        member.email,
        zeynep.email,
    }
    OutreachMail.objects.all().delete()
    Membership.objects.filter(user=member).delete()
    again = client.post(address, answers(shown))
    assert "no longer belongs to the company's people" in text(again, 400)
    client.post(address, answers(again))
    assert OutreachMail.objects.get().recipients.get().address == "zeynep@firma.example"


def test_a_missing_period_is_named_in_the_operators_language(series_reads: SeriesReads) -> None:
    client, _member, whom = opened(recalculated_plant(series_reads))
    address = page("email_comparison", **whom)
    refused = client.post(address, answers(client.get(address), period=""), headers=TURKISH)
    assert "Dönem: Bir dönem seçin." in text(refused, 400)


def test_figures_that_changed_after_the_page_opened_are_not_sent(
    series_reads: SeriesReads,
) -> None:
    plant = recalculated_plant(series_reads)
    client, _member, whom = opened(plant)
    shown = client.get(page("email_comparison", **whom))
    plant.measure(DAYS[0], energies(-3), minute=30)
    again = client.post(page("email_comparison", **whom), answers(shown))
    assert "The figures changed" in text(again, 400)
    assert again.context["seen"] != shown.context["seen"]
    assert not OutreachMail.objects.exists()


def test_a_company_that_uses_us_gets_its_report_in_a_month_with_gaps(
    series_reads: SeriesReads,
) -> None:
    plant = recalculated_plant(series_reads, without_output=DAYS[:7])
    client, _member, whom = opened(plant)
    shown = client.get(page("email_comparison", **whom), headers=TURKISH)
    body = text(shown)
    assert "31 günün 7 gününde üretim verisi eksik" in body
    assert "Uygun değil" not in body
    client.post(page("email_comparison", **whom), answers(shown, period="0"))
    assert "bir sonuç için veri yeterli değil" in str(Comparison.objects.get().statement)


def test_a_stranger_gets_a_lead_or_no_figure(
    series_reads: SeriesReads, monkeypatch: pytest.MonkeyPatch
) -> None:
    plant = recalculated_plant(series_reads, without_output=DAYS[:7])
    client, _member, whom = opened(plant)
    monkeypatch.setattr("pyracast.platform_admin.outreach_comparison.uses_us", lambda _firm: False)
    monkeypatch.setattr("pyracast.platform_admin.outreach.uses_us", lambda _firm: False)
    shown = client.get(page("email_comparison", **whom), headers=TURKISH)
    body = text(shown)
    assert "Uygun değil" in body
    assert "5 Aralık" in body  # noqa: RUF001 -- Turkish copy.
    refused = client.post(page("email_comparison", **whom), answers(shown))
    assert refused.status_code == 400

    introduction = client.get(shown.context["introduction"])
    assert "30 gün ücretsiz deneyip KGÜP’ünüzle" in text(introduction)  # noqa: RUF001 -- Turkish copy.
    assert "size borç doğurmaz" in text(introduction)
    # The figures cannot be sent, so there is no list to add them from.
    assert "plant" not in introduction.context["form"].fields
    monkeypatch.setattr("pyracast.platform_admin.outreach.reads_plan", lambda *_of: False)
    unplanned = text(client.get(shown.context["introduction"]))
    assert "deneyip gerçekleşen üretimle kendiniz" in unplanned


def test_a_text_greets_one_named_person(
    series_reads: SeriesReads, monkeypatch: pytest.MonkeyPatch
) -> None:
    plant = recalculated_plant(series_reads)
    client, _member, whom = opened(plant)
    monkeypatch.setattr("pyracast.platform_admin.outreach_comparison.uses_us", lambda _firm: False)
    shown = client.get(page("email_comparison", **whom))
    client.post(page("email_comparison", **whom), answers(shown))
    mail = OutreachMail.objects.get()
    assert mail.message.startswith(
        "Güneş santrallerine ertesi günün saatlik üretim tahminini gönderiyoruz; "
    )
    assert "Sayın Ayşe Gök,</p>" in text(  # noqa: RUF001 -- Turkish copy.
        client.get(reverse("admin:workspace_email_draft_preview", args=(mail.submission,)))
    )
    form = client.get(page("email_text", **whom)).context["form"]
    assert form.initial.get("message", "") == ""
    empty = {"submission": str(uuid4()), "subject": "Deneme", "message": "Sayın Ayşe Gök,"}  # noqa: RUF001 -- Turkish copy.
    assert "Write your text." in text(client.post(page("email_text", **whom), empty), 400)


def test_a_refused_month_leaves_the_text_and_takes_the_choice_back(
    series_reads: SeriesReads, monkeypatch: pytest.MonkeyPatch
) -> None:
    plant = recalculated_plant(series_reads, without_output=DAYS[:7])
    client, _member, whom = opened(plant)
    monkeypatch.setattr("pyracast.platform_admin.outreach.uses_us", lambda _firm: False)
    address = page("email_text", **whom)
    own = own_text(client, address, subject="Deneme", message="Merhaba, deneme.")
    refused = client.post(address, own | {"plant": plant.read.plant.pk}, headers=TURKISH)
    body = text(refused, 400)
    form = refused.context["form"]
    assert "31 günün 7 gününde üretim verisi eksik" in str(form["plant"].errors)
    assert '<option value="" selected>Karşılaştırma yok</option>' in body  # noqa: RUF001 -- Turkish copy.
    assert not OutreachMail.objects.exists()

    kept = {name: form[name].value() for name in ("submission", "subject", "message", "plant")}
    assert kept == {name: own[name] for name in ("submission", "subject", "message")} | {
        "plant": ""
    }
    client.post(address, kept | {"people": refused.context["people"]})
    assert OutreachMail.objects.get().comparison is None


def test_an_own_text_can_carry_last_month(series_reads: SeriesReads) -> None:
    plant = recalculated_plant(series_reads)
    client, _member, whom = opened(plant)
    address = page("email_text", **whom)
    own = own_text(client, address, subject="Deneme", message="Merhaba, deneme.")
    client.post(address, own | {"plant": plant.read.plant.pk})
    mail = OutreachMail.objects.get()
    assert mail.kind == OutreachKind.OWN_TEXT
    assert "hatamız %25 daha az" in text(  # noqa: RUF001 -- Turkish copy.
        client.get(page("email_draft_preview", mail.submission))
    )


def test_a_plant_of_another_company_is_not_found(series_reads: SeriesReads) -> None:
    client, _operator = operator_console()
    other, user = firm_with_team("Başka Enerji")
    whom = {"firm": other.tenant_id, "to": f"member-{user.pk}", "plant": series_reads.plant.pk}
    text(client.get(page("email_comparison", **whom)), 404)
    address = page("email_text", **whom)
    own = own_text(client, address, subject="Deneme", message="Merhaba, deneme.")
    client.post(address, own | {"plant": series_reads.plant.pk})
    assert OutreachMail.objects.get().comparison is None


def test_with_several_plants_none_is_read_before_one_is_chosen(
    series_reads: SeriesReads, monkeypatch: pytest.MonkeyPatch
) -> None:
    console = "pyracast.platform_admin.outreach_comparison"
    second = Plant(pk=987654, name="Second plant", region=series_reads.plant.region)

    def refuse(*_args: object) -> None:
        raise DomainError(ErrorCode.INVALID_REQUEST, "Reading this plant took too long.")

    client, operator = operator_console()
    sender(operator)
    member = User.objects.create_user("ayse", "ayse@firma.example")
    EmailAddress.objects.create(user=member, email=member.email, primary=True, verified=True)
    tenant = series_reads.system.tenant
    Membership.objects.create(tenant=tenant, user=member, role=WorkspaceRole.VIEWER)
    whom = {"firm": tenant.pk, "to": f"member-{member.pk}"}
    monkeypatch.setattr(f"{console}.comparable_plants", lambda _firm: [series_reads.plant, second])
    monkeypatch.setattr(f"{console}.compare_plant", refuse)
    choice = text(client.get(page("email_comparison", **whom)))
    assert "Second plant" in choice
    assert "took too long" not in choice
    assert "took too long" in text(client.get(page("email_comparison", **whom, plant=second.pk)))

    nobody = client.get(page("email_comparison", firm=tenant.pk), follow=True)
    assert "Choose at least one recipient in To" in text(nobody)


def test_an_offer_allows_several_people_in_one_company_but_not_two_companies() -> None:
    client, operator = operator_console()
    firm = Firm("Göl Örnek")
    for address in ("mehmet@gol.example", "ayse@gol.example"):
        add_contact(operator, firm, address)
    both = "".join(f"&to=contact-{contact.pk}" for contact in firm.contacts())
    shown = client.get(page("email_text", name=firm.name) + both, headers=TURKISH)
    assert reverse("admin:workspace_email_offer") in text(shown)
    assert [bool(kind.address) for kind in shown.context["kinds"]] == [True, True]

    other = Firm("Tepe Örnek")
    add_contact(operator, other, "can@tepe.example")
    two_firms = (
        f"?name={firm.name}&to=contact-{firm.contacts()[0].pk}"
        f"&name={other.name}&to=contact-{other.contacts()[0].pk}"
    )
    multi = client.get(reverse("admin:workspace_email_text") + two_firms, headers=TURKISH)
    body = text(multi)
    assert "Tek firmaya gider; 1. adımda tek firma seçin" in body  # noqa: RUF001 -- Turkish copy.
    assert reverse("admin:workspace_email_offer") not in body
    assert [bool(kind.address) for kind in multi.context["kinds"]] == [False, True]


def test_a_company_without_a_workspace_has_no_plant_to_compare() -> None:
    client, operator = operator_console()
    firm = Firm("Göl Örnek")
    add_contact(operator, firm, "mehmet@gol.example")
    (contact,) = firm.contacts()
    whom = {"name": firm.name, "to": f"contact-{contact.pk}"}
    kinds = client.get(page("email_text", **whom)).context["kinds"]
    assert [kind.address for kind in kinds] == [
        page("email_offer", **whom),
        page("email_text", **whom),
    ]
    assert client.get(page("email_comparison", **whom))["Location"] == page("email_text", **whom)
