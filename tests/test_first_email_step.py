from collections.abc import Callable
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from allauth.account.models import EmailAddress
from django.conf import LazySettings
from django.contrib.auth.models import User
from django.core import mail
from django.db import IntegrityError, transaction
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import (
    Membership,
    OutboundMail,
    OutboundMailKind,
    Tenant,
    WorkspaceRole,
)
from pyracast.hosted_weather.models import WeatherHistorySettings
from pyracast.metering.plant_codes import propose_code, workspace_code_state
from pyracast.notifications import runtime, step_request
from pyracast.notifications.event_messages import awaited_step
from pyracast.notifications.models import ReminderSchedule
from pyracast.notifications.step_request import ask_for_first_steps
from pyracast.plants.capacity import Row
from pyracast.plants.models import Plant, PlantRegimeEvidence
from pyracast.regions.models import RegionStatus
from pyracast.regions.zones import ISTANBUL_ZONE
from tests.support.admin_setup import form_fields
from tests.support.api import verified_admin
from tests.support.delivery_health import answering_broker
from tests.support.domain import NOW
from tests.support.metering import connect
from tests.support.method_email import HOUR, TODAY
from tests.support.method_email import local_mail as local_mail
from tests.support.method_issues import HISTORY_FROM, TRACKING_ARRAYS, enrol_capacity
from tests.support.notifications import SLOT, confirmed_save
from tests.support.outbox import deliver_mail
from tests.support.outreach import local
from tests.support.restore_hold import hold, lift
from tests.support.updated_forecast_mail import Morning, on_record_days
from tests.support.updated_forecast_mail import morning as morning

pytestmark = pytest.mark.django_db(transaction=True)

TUESDAY = "2026-11-10"
A_WEEK_LATER = "2026-11-17"
CODE = "40X000000000001R"
STEP = OutboundMailKind.FIRST_EMAIL_STEP
type Act = Callable[[], object]


class Company:
    """A workspace whose administrator registers plants that we approve on Monday afternoon."""

    def __init__(self, patch: pytest.MonkeyPatch) -> None:
        self.patch = patch
        self.at(NOW)
        answering_broker(patch)
        WeatherHistorySettings.objects.get_or_create(pk=1)
        self.tenant = Tenant.objects.create(name="Sun")
        self.member = self.join("ayse@sun.example", WorkspaceRole.ADMIN)
        self.client = Client()
        self.client.force_login(self.member)
        self.console, self.operator = verified_admin()

    def at(self, moment: datetime) -> datetime:
        self.patch.setattr(timezone, "now", lambda: moment)
        return moment

    def join(self, address: str, role: WorkspaceRole) -> User:
        user = User.objects.create_user(address, address)
        EmailAddress.objects.create(user=user, email=address, primary=True, verified=True)
        Membership.objects.create(tenant=self.tenant, user=user, role=role)
        return user

    def plant(self, name: str = "Roof", *, latitude: float = 39, **answers: Any) -> Plant:
        answer = self.client.post(
            f"/api/tenants/{self.tenant.pk}/sites/",
            {
                "name": name,
                "latitude": latitude,
                "longitude": 35,
                "mount_card": "tracker",
                "licence_choice": "licensed",
                "seller": "self",
                "dc_capacity_mw": 12,
                "permitted_power_mw": 10,
                "production_start": "2025-10-01",
                "site_equipment": "none",
                **answers,
            },
            content_type="application/json",
        )
        assert answer.status_code == 201, answer.content
        plant = Plant.objects.select_related("region").get(region_id=answer.json()["id"])
        PlantRegimeEvidence.objects.create(
            plant=plant,
            kind="epdk_licence",
            reference="DOC",
            checked_by=self.operator,
            checked_at=NOW,
        )
        page = reverse("admin:workspace_plant", args=(plant.region_id,))
        fields = form_fields(self.console.get(page).content, "approve")
        self.console.post(page, {**fields, "action": "approve"})
        plant.region.refresh_from_db()
        assert plant.region.status == RegionStatus.APPROVED
        return plant

    def file_plant(self, name: str = "Roof", *, latitude: float = 39) -> Plant:
        return self.plant(
            name, latitude=latitude, licence_choice="unlicensed_all_grid", seller=None
        )

    def add_code(self, plant: Plant) -> None:
        propose_code(
            Member(self.member),
            self.tenant.pk,
            plant.region_id,
            plant.pk,
            CODE,
            workspace_code_state(plant).version,
        )

    def email(
        self, plant: Plant, *, on: bool = True, to: str = "ayse@sun.example"
    ) -> ReminderSchedule:
        return confirmed_save(
            self.member,
            self.tenant.pk,
            plant.region_id,
            enabled=on,
            language="en",
            now=timezone.now(),
            recipients=[to],
        )

    def three_weeks(self, on: dict[str, Act] | None = None) -> list[str]:
        """The clock from the approval on; returns the days on which the step mail left."""
        for day in range(22):
            today = TODAY - timedelta(days=1) + timedelta(days=day)
            for clock in ("09:00", "09:50", "11:55", "12:05", "18:00"):
                now = local(f"{today} {clock}")
                if now < NOW:
                    continue
                self.at(now)
                ask_for_first_steps(now)
                deliver_mail(now)
            if on and (act := on.get(str(today))):
                act()
        return [
            str(local_day(row.created_at))
            for row in OutboundMail.objects.filter(kind=STEP, status="sent").order_by("pk")
        ]


def local_day(moment: datetime) -> date:
    return timezone.localtime(moment, ZoneInfo(ISTANBUL_ZONE)).date()


@pytest.fixture
def company(monkeypatch: pytest.MonkeyPatch, local_mail: None) -> Company:
    return Company(monkeypatch)


def step_mails() -> list[mail.EmailMessage]:
    return [
        message for message in mail.outbox if "left before the forecast email" in subject(message)
    ]


def subject(message: mail.EmailMessage) -> str:
    return str(message.subject)


@pytest.mark.parametrize(
    ("answers", "step", "page"),
    [
        ({}, "Add your EIC code; we fetch your production from the market meter.", "settings/"),
        (
            {"permitted_power_mw": None, "eic": CODE},
            "Check the technical details; the forecast is waiting for them.",
            "settings/",
        ),
        (
            {"licence_choice": "unlicensed_all_grid", "seller": None},
            "Upload your past production file.",
            "production/",
        ),
    ],
    ids=["code", "power", "file"],
)
def test_a_plant_that_waits_for_its_company_is_asked_for_twice_and_never_again(
    company: Company, answers: dict[str, Any], step: str, page: str
) -> None:
    plant = company.plant(**answers)

    assert company.three_weeks() == [TUESDAY, A_WEEK_LATER]

    for message in step_mails():
        assert message.to == ["ayse@sun.example"]
        assert subject(message) == "Roof: one step is left before the forecast email"
        assert "The daily forecast email starts only once this is done." in message.body
        assert step in message.body
        assert f"/app/w/{company.tenant.pk}/plants/{plant.region_id}/{page}" in message.body


def test_a_plant_that_waits_for_us_or_for_time_gets_no_mail(company: Company) -> None:
    company.plant(eic=CODE)
    assert company.three_weeks() == []


def test_a_plant_whose_days_are_being_collected_gets_no_mail(morning: Morning) -> None:
    connect(morning.facts.plant, morning.system.admin)
    record_of(morning, 9)
    member = morning.system.member
    member.email = "ayse@sun.example"
    member.save(update_fields=["email"])
    EmailAddress.objects.create(user=member, email=member.email, primary=True, verified=True)

    morning.at(now := local(f"{TUESDAY} 10:00"))
    ask_for_first_steps(now)

    assert not OutboundMail.objects.filter(kind=STEP).exists()
    assert first_email(morning) == {
        "reasons": [],
        "starts_on": str(TODAY + timedelta(days=5)),
    }


def test_too_short_a_file_asks_for_a_longer_one(morning: Morning) -> None:
    record_of(morning, 9)

    morning.at(local(f"{TUESDAY} 10:00"))
    wait = first_email(morning)

    assert wait["starts_on"] is None
    assert [(reason["code"], reason["remedy"]) for reason in wait["reasons"]] == [
        ("gathering_history", "production_file")
    ]


def test_a_forecast_on_enough_days_waits_for_nothing(morning: Morning) -> None:
    record_of(morning, 14)
    morning.at(local(f"{TUESDAY} 08:30"))
    assert first_email(morning) is None


def record_of(morning: Morning, days: int) -> None:
    enrol_capacity(
        morning.facts.plant,
        morning.system.admin,
        NOW,
        (Row(1, HISTORY_FROM, 100, 100, arrays=TRACKING_ARRAYS),),
    )
    on_record_days(morning.publish(SLOT - HOUR), days)


def first_email(morning: Morning) -> Any:
    client = Client()
    client.force_login(morning.system.member)
    region = morning.system.region
    answer = client.get(f"/api/tenants/{region.tenant_id}/regions/{region.pk}/reminders/")
    assert answer.status_code == 200, answer.content
    return answer.json()["first_email"]


def test_no_mail_while_the_email_is_off(company: Company) -> None:
    plant = company.file_plant()
    company.email(plant, on=False)
    assert company.three_weeks() == []


def test_no_mail_when_only_we_receive_the_forecast(company: Company) -> None:
    plant = company.file_plant()
    company.operator.email = "deniz@operator.example"
    company.operator.save(update_fields=["email"])
    company.email(plant, to=company.operator.email)
    assert company.three_weeks() == []


def test_our_own_administrator_is_not_asked(company: Company, settings: LazySettings) -> None:
    settings.DEFAULT_FROM_EMAIL = "Us <noreply@sun.example>"
    company.email(company.file_plant(), to="mehmet@field.example")
    assert company.three_weeks() == []


def test_a_step_done_after_the_first_mail_ends_the_asking(company: Company) -> None:
    plant = company.plant()
    assert company.three_weeks({"2026-11-12": lambda: company.add_code(plant)}) == [TUESDAY]


def test_a_step_done_before_the_mail_leaves_sends_nothing(company: Company) -> None:
    plant = company.plant()
    deliver_mail(NOW)
    now = company.at(local(f"{TUESDAY} 09:50"))
    ask_for_first_steps(now)
    company.add_code(plant)

    deliver_mail(now)

    assert step_mails() == []
    assert OutboundMail.objects.get(kind=STEP).last_error == "subject_unavailable"


def test_two_plants_of_one_company_share_one_mail(company: Company) -> None:
    company.file_plant("Roof")
    company.plant("Field", latitude=38)

    assert company.three_weeks() == [TUESDAY, A_WEEK_LATER]

    first, _ = step_mails()
    assert subject(first) == "2 plants: one step each is left before the forecast email"
    assert "Roof: Upload your past production file." in first.body
    assert "Field: Add your EIC code;" in first.body


def test_every_administrator_is_asked_and_no_other_member(company: Company) -> None:
    company.join("viewer@sun.example", WorkspaceRole.VIEWER)
    company.file_plant()
    company.three_weeks()
    assert {address for message in step_mails() for address in message.to} == {"ayse@sun.example"}


def test_an_administrator_who_left_before_sending_is_not_written_to(company: Company) -> None:
    company.file_plant()
    deliver_mail(NOW)
    now = company.at(local(f"{TUESDAY} 09:50"))
    ask_for_first_steps(now)
    Membership.objects.filter(user=company.member).delete()

    deliver_mail(now)

    assert step_mails() == []


def test_saving_the_settings_does_not_start_the_asking_anew(company: Company) -> None:
    plant = company.file_plant()

    def off_and_on() -> None:
        company.email(plant, on=False)
        company.email(plant)

    days = company.three_weeks({"2026-11-11": off_and_on, "2026-11-18": off_and_on})

    assert days == [TUESDAY, A_WEEK_LATER]


def test_a_plant_approved_on_friday_is_asked_about_on_monday(company: Company) -> None:
    company.at(local("2026-11-13 16:00"))
    company.file_plant()
    for day in ("2026-11-14", "2026-11-15"):
        ask_for_first_steps(company.at(local(f"{day} 10:00")))
    assert not OutboundMail.objects.filter(kind=STEP).exists()

    ask_for_first_steps(company.at(local("2026-11-16 10:00")))

    assert OutboundMail.objects.filter(kind=STEP).count() == 1


def test_nothing_is_asked_on_the_day_of_a_restore(company: Company) -> None:
    company.file_plant()
    restored_at = company.at(local(f"{TUESDAY} 08:00"))
    lift(company.operator.username, hold(), restored_at)
    ask_for_first_steps(company.at(local(f"{TUESDAY} 10:00")))
    assert not OutboundMail.objects.filter(kind=STEP).exists()

    ask_for_first_steps(company.at(local("2026-11-11 10:00")))

    assert OutboundMail.objects.filter(kind=STEP).count() == 1


def test_two_dispatchers_at_once_write_one_mail(
    company: Company, monkeypatch: pytest.MonkeyPatch
) -> None:
    company.file_plant()
    now = company.at(local(f"{TUESDAY} 10:00"))

    def meanwhile(schedule: ReminderSchedule, moment: datetime) -> object:
        monkeypatch.setattr(step_request, "awaited_step", awaited_step)
        ask_for_first_steps(moment)
        return awaited_step(schedule, moment)

    monkeypatch.setattr(step_request, "awaited_step", meanwhile)
    ask_for_first_steps(now)

    assert OutboundMail.objects.filter(kind=STEP).count() == 1


def test_the_dispatcher_asks_and_a_failing_workspace_waits(
    company: Company, monkeypatch: pytest.MonkeyPatch
) -> None:
    company.file_plant()
    now = company.at(local(f"{TUESDAY} 10:00"))

    def fail(*_: object, **__: object) -> None:
        raise RuntimeError

    with monkeypatch.context() as broken:
        broken.setattr(step_request, "enqueue_mail", fail)
        with pytest.raises(Exception, match="1"):
            runtime._ask_for_first_steps(now)
    assert ReminderSchedule.objects.get().step_asked_on is None

    runtime._ask_for_first_steps(company.at(now + HOUR))

    assert ReminderSchedule.objects.get().step_asked_on == TODAY


def test_the_console_says_when_the_company_was_asked(company: Company) -> None:
    plant = company.file_plant()
    pages = (
        "/admin/plants/?issue=plants_not_forecast_yet",
        reverse("admin:workspace_plant", args=(plant.region_id,)),
    )

    def shown(text: str) -> list[bool]:
        return [text in company.console.get(page).content.decode() for page in pages]

    assert shown("Asked the company by email") == [False, False]
    ask_for_first_steps(company.at(local(f"{TUESDAY} 10:00")))
    assert shown("Asked the company by email on 10 Nov 2026: Upload production file.") == [True] * 2
    ask_for_first_steps(company.at(local(f"{A_WEEK_LATER} 10:00")))
    assert (
        shown("Asked the company by email on 10 Nov 2026 and 17 Nov 2026: Upload production file.")
        == [True] * 2
    )


def test_a_second_request_needs_an_earlier_first(company: Company) -> None:
    company.file_plant()
    schedule = ReminderSchedule.objects.get()
    schedule.step_asked_again_on = TODAY
    with pytest.raises(IntegrityError), transaction.atomic():
        schedule.save(update_fields=["step_asked_again_on"])
