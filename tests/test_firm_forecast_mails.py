import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from html import unescape
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from allauth.account.models import EmailAddress
from django.contrib.auth.models import User
from django.db import DatabaseError, OperationalError
from django.test import Client
from django.utils import timezone
from psycopg.errors import LockNotAvailable

from pyracast.accounts.authorization import Member, Platform
from pyracast.accounts.language import save_user_language
from pyracast.accounts.models import Membership, Tenant, WorkspaceRole
from pyracast.errors import CONTACT_EMAIL
from pyracast.notifications.models import (
    NotificationDelivery,
    NotificationSettings,
    ReminderSchedule,
)
from pyracast.notifications.operations import configure_reminders
from pyracast.notifications.recipients import workspace
from pyracast.notifications.regular_plan import next_slot
from pyracast.notifications.scheduler import enqueue_due
from pyracast.plants.capacity import Values
from pyracast.plants.parameters import PlantParameters
from pyracast.platform_admin import firm_mail
from pyracast.platform_admin.firm_mail import PlantMail, Press, plant_mails, turn_on
from pyracast.regions.models import AuditAction, AuditEvent, Region, RegionStatus
from pyracast.regions.review import set_review_status
from pyracast.regions.zones import ISTANBUL_ZONE
from tests.support.api import verified_admin
from tests.support.domain import NOW, plant_today
from tests.support.notifications import confirmed_save, member_set
from tests.support.sites import submit_site

pytestmark = pytest.mark.django_db(transaction=True)

ISTANBUL = ZoneInfo(ISTANBUL_ZONE)
NIGHT = timedelta(hours=9)
LATER = "The forecast email settings changed in the meantime. Check them and save again."


@dataclass
class Firm:
    tenant: Tenant
    ours: User
    manager: User
    engineer: User
    operator: User

    @property
    def page(self) -> str:
        return f"/admin/workspaces/{self.tenant.pk}/forecast-emails/"

    def plant(self, name: str, *, approved: bool = True) -> Region:
        region = submit_site(
            Platform(self.operator),
            self.tenant.pk,
            PlantParameters(production_start=plant_today(), name=name),
            Values(1.5, 1.5),
            latitude=38 + Region.objects.count() / 10,
            longitude=30,
        )
        if approved:
            set_review_status(region, RegionStatus.APPROVED, now=NOW)
        region.refresh_from_db()
        return region

    def save(self, region: Region, by: User | None = None, **settings: Any) -> ReminderSchedule:
        saved: dict[str, Any] = {"enabled": False, "recipients": [], "language": "en", "now": NOW}
        return configure_reminders(
            Platform(self.operator) if by is None else Member(by),
            self.tenant.pk,
            region.pk,
            expected_member_set=member_set(self.tenant.pk),
            **saved | settings,
        )

    def silent_plant(self, name: str) -> Region:
        region = self.plant(name)
        self.save(region)
        return region

    def rows(self) -> dict[str, PlantMail]:
        found = plant_mails(self.tenant, workspace(self.tenant.pk), timezone.now())
        return {row.name: row for row in found}

    def press(self, rows: Sequence[PlantMail], now: datetime, *people: User) -> dict[int, str]:
        members = workspace(self.tenant.pk)
        chosen = [members.member(user.email) for user in people or (self.manager,)]
        press = Press(
            {row.region_id: row.schedule.revision for row in rows},
            [member for member in chosen if member],
            member_set(self.tenant.pk),
        )
        return turn_on(self.operator, self.tenant, rows, press, now)


def person(tenant: Tenant, email: str, role: WorkspaceRole = WorkspaceRole.VIEWER) -> User:
    user, created = User.objects.get_or_create(username=email, email=email)
    Membership.objects.create(tenant=tenant, user=user, role=role)
    if created:
        EmailAddress.objects.create(user=user, email=email, verified=True, primary=True)
    return user


def new_firm(operator: User, name: str) -> Firm:
    tenant = Tenant.objects.create(name=name)
    manager = person(tenant, f"manager@{name}.example", WorkspaceRole.ADMIN)
    engineer = person(tenant, f"engineer@{name}.example")
    return Firm(tenant, person(tenant, CONTACT_EMAIL), manager, engineer, operator)


@pytest.fixture
def console() -> tuple[Client, User]:
    return verified_admin()


@pytest.fixture
def firm(console: tuple[Client, User]) -> Firm:
    return new_firm(console[1], "firm")


@pytest.fixture
def settled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(firm_mail, "has_settled_forecast", lambda _plant, _now: True)


def form(client: Client, firm: Firm) -> dict[str, Any]:
    """What the browser sends when the page is opened and the button pressed."""
    context = client.get(firm.page).context
    return {
        "member_set": context["member_set"],
        "plant": [row.shown_at for row, ticked, _ in context["plants"] if ticked],
        "to": [member.address for member, chosen in context["people"] if chosen],
    }


def pressed(client: Client, firm: Firm, data: dict[str, Any]) -> list[str]:
    response = client.post(firm.page, data, follow=True)
    assert response.redirect_chain == [(firm.page, 302)]
    return [str(message) for message in response.context["messages"]]


def enabled(firm: Firm) -> set[str]:
    return {name for name, row in firm.rows().items() if row.schedule.enabled}


def at(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 11, 10, hour, minute, tzinfo=ISTANBUL)


def test_the_page_proposes_the_silent_plants_and_the_administrator(
    console: tuple[Client, User], firm: Firm
) -> None:
    for name in ("Silent A", "Silent B"):
        firm.silent_plant(name)
    firm.plant("Unsaved")
    firm.save(firm.plant("Switched off"), by=firm.manager)
    aggregator = firm.plant("Files through another")
    firm.save(aggregator, enabled=True, recipients=["plan@aggregator.example"])
    firm.plant("In review", approved=False)
    trashed = firm.silent_plant("Trashed")
    Region.objects.filter(pk=trashed.pk).update(deleted_at=timezone.now())

    response = console[0].get(firm.page)

    assert [(row.name, ticked) for row, ticked, _ in response.context["plants"]] == [
        ("Files through another", False),
        ("In review", False),
        ("Silent A", True),
        ("Silent B", True),
        ("Switched off", False),
        ("Unsaved", True),
    ]
    assert [(member.address, chosen) for member, chosen in response.context["people"]] == [
        (firm.manager.email, True),
        (firm.engineer.email, False),
    ]
    html = response.content.decode()
    assert (
        "Plants calculated first for the 09:00 email: 1 now, 4 with those suggested here." in html
    )
    assert "aggregator.example" not in html
    assert len(re.findall(r'<input type="checkbox" name="plant"[^>]* disabled>', html)) == 1


def test_one_press_turns_on_eight_plants_and_a_second_changes_nothing(
    console: tuple[Client, User], firm: Firm, settled: None
) -> None:
    names = [f"Plant {number}" for number in range(1, 9)]
    for name in names:
        firm.silent_plant(name)
    client = console[0]
    page = form(client, firm)

    (first,) = pressed(client, firm, page)

    assert enabled(firm) == set(names)
    revisions = {name: row.schedule.revision for name, row in firm.rows().items()}
    assert set(revisions.values()) == {2}
    assert first.startswith(f"On: {', '.join(names)}. Next email: ")
    assert first.endswith(f"09:00. To: {firm.manager.email}.")
    assert (
        AuditEvent.objects.filter(
            action=AuditAction.REMINDER_SCHEDULE_UPDATED, actor=firm.operator
        ).count()
        == 16
    )

    assert pressed(client, firm, page) == [first]
    assert {name: row.schedule.revision for name, row in firm.rows().items()} == revisions


def test_the_same_press_from_two_tabs_at_once_saves_once_and_answers_both(
    console: tuple[Client, User], firm: Firm, settled: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    region = firm.silent_plant("Plant")

    def after_the_other_tab(*pressed: Any) -> dict[int, str]:
        assert turn_on(*pressed) == {}
        refused = turn_on(*pressed)
        assert refused == {region.pk: LATER}
        return refused

    page = form(console[0], firm)
    monkeypatch.setattr(firm_mail, "turn_on", after_the_other_tab)

    (told,) = pressed(console[0], firm, page)

    assert told.startswith("On: Plant. Next email: ")
    assert firm.rows()["Plant"].schedule.revision == 2


@pytest.mark.parametrize(
    ("press_at", "first_mail"), [(at(8, 30), at(9)), (at(14), at(9) + timedelta(days=1))]
)
def test_the_first_mail_is_the_next_one_due_and_reaches_only_this_firm(
    firm: Firm, press_at: datetime, first_mail: datetime
) -> None:
    for name in ("One", "Two"):
        firm.silent_plant(name)
    other = new_firm(firm.operator, "other")
    other.silent_plant("Of another firm")

    assert firm.press(list(firm.rows().values()), press_at) == {}

    assert enqueue_due(press_at + timedelta(minutes=1)) == []
    enqueue_due(first_mail)
    enqueue_due(first_mail + timedelta(minutes=1))
    planned = NotificationDelivery.objects.order_by("schedule__region__name")
    assert [(row.schedule.region.name, row.scheduled_for) for row in planned] == [
        ("One", first_mail),
        ("Two", first_mail),
    ]
    assert {
        address
        for row in planned
        for address in row.recipient_rows.values_list("address", flat=True)
    } == {firm.manager.email}


def test_a_member_who_left_since_the_page_was_opened_stops_the_press(
    console: tuple[Client, User], firm: Firm
) -> None:
    firm.silent_plant("Plant")
    page = form(console[0], firm) | {"to": [firm.manager.email, firm.engineer.email]}
    Membership.objects.filter(user=firm.engineer).delete()

    response = console[0].post(firm.page, page)

    assert response.status_code == 400
    assert "The members changed. Check who gets the emails and press again." in (
        response.content.decode()
    )
    assert enabled(firm) == set()


def test_a_member_who_leaves_during_the_press_gets_no_plant(firm: Firm) -> None:
    region = firm.silent_plant("Plant")
    rows = list(firm.rows().values())
    members = workspace(firm.tenant.pk)
    shown = Press({region.pk: 1}, members.members, member_set(firm.tenant.pk))
    Membership.objects.filter(user=firm.engineer).delete()

    refused = turn_on(firm.operator, firm.tenant, rows, shown, timezone.now())

    assert refused == {region.pk: LATER}
    assert enabled(firm) == set()


def test_a_member_whose_address_changes_during_the_press_is_not_saved_under_the_old_one(
    firm: Firm,
) -> None:
    region = firm.silent_plant("Plant")
    rows = list(firm.rows().values())
    engineer = workspace(firm.tenant.pk).member(firm.engineer.email)
    assert engineer is not None
    EmailAddress.objects.filter(user=firm.engineer).update(email="new@firm.example")
    User.objects.filter(pk=firm.engineer.pk).update(email="new@firm.example")
    press = Press({region.pk: 1}, [engineer], member_set(firm.tenant.pk))

    assert turn_on(firm.operator, firm.tenant, rows, press, timezone.now()) == {region.pk: LATER}
    assert enabled(firm) == set()


def test_the_only_chosen_member_leaving_during_the_press_refuses_every_plant(firm: Firm) -> None:
    region = firm.silent_plant("Plant")
    rows = list(firm.rows().values())
    engineer = workspace(firm.tenant.pk).member(firm.engineer.email)
    assert engineer is not None
    press = Press({region.pk: 1}, [engineer], member_set(firm.tenant.pk))
    Membership.objects.filter(user=firm.engineer).delete()

    assert turn_on(firm.operator, firm.tenant, rows, press, timezone.now()) == {
        region.pk: "The members changed. Check who gets the emails and press again."
    }


def test_a_plant_suspended_since_the_page_was_opened_is_refused(
    console: tuple[Client, User], firm: Firm
) -> None:
    region = firm.plant("Plant")
    firm.save(region, enabled=True, recipients=[firm.engineer.email])
    page = form(console[0], firm)
    page["plant"] = [row.shown_at for row in firm.rows().values()]
    set_review_status(region, RegionStatus.SUSPENDED, now=timezone.now())

    assert pressed(console[0], firm, page) == ["Plant: not turned on. Not approved yet."]
    assert firm.rows()["Plant"].recipients == (firm.engineer.email,)


def test_a_plant_suspended_during_the_press_is_not_reported_as_on(
    console: tuple[Client, User], firm: Firm, monkeypatch: pytest.MonkeyPatch
) -> None:
    region = firm.silent_plant("Plant")
    page = form(console[0], firm)

    def then_suspended(*pressed: Any) -> dict[int, str]:
        refused = turn_on(*pressed)
        set_review_status(region, RegionStatus.SUSPENDED, now=timezone.now())
        return refused

    monkeypatch.setattr(firm_mail, "turn_on", then_suspended)

    assert pressed(console[0], firm, page) == ["Plant: On at 09:00, to 1 person. Not approved yet."]


STOPPED = "Its forecasts are off or end tonight. Turn them on from the plant's page."


@pytest.mark.parametrize(
    ("ends_in", "still"),
    [
        pytest.param(timedelta(hours=1), "On at 09:00, to 1 person. ", id="tonight"),
        pytest.param(-NIGHT, "", id="off"),
    ],
)
def test_a_plant_whose_forecasts_were_turned_off_is_promised_no_email(
    console: tuple[Client, User], firm: Firm, settled: None, ends_in: timedelta, still: str
) -> None:
    region = firm.plant("Plant")
    firm.save(region, enabled=True, recipients=[firm.manager.email])
    page = form(console[0], firm) | {"plant": [firm.rows()["Plant"].shown_at]}
    Region.objects.update(delivery_ends_at=timezone.now() + ends_in)

    shown = unescape(console[0].get(firm.page).content.decode())
    assert f'<span class="row-meta">{still}{STOPPED}' in shown
    assert "Not approved yet" not in shown
    assert pressed(console[0], firm, page) == [f"Plant: not turned on. {STOPPED}"]


@pytest.mark.parametrize(
    ("ends_in", "still"),
    [
        pytest.param(timedelta(hours=1), "On at 09:00, to 1 person. ", id="tonight"),
        pytest.param(-NIGHT, "", id="off"),
    ],
)
def test_a_plant_turned_off_during_the_press_is_promised_no_email(
    console: tuple[Client, User],
    firm: Firm,
    settled: None,
    monkeypatch: pytest.MonkeyPatch,
    ends_in: timedelta,
    still: str,
) -> None:
    firm.silent_plant("Plant")
    page = form(console[0], firm)

    def then_turned_off(*pressed: Any) -> dict[int, str]:
        refused = turn_on(*pressed)
        Region.objects.update(delivery_ends_at=timezone.now() + ends_in)
        return refused

    monkeypatch.setattr(firm_mail, "turn_on", then_turned_off)

    assert pressed(console[0], firm, page) == [f"Plant: {still}{STOPPED}"]


UNREAD = "Saving has ended, but its result could not be read. Check it on this page."


def test_an_unreadable_result_does_not_say_that_nothing_was_saved(
    console: tuple[Client, User], firm: Firm, monkeypatch: pytest.MonkeyPatch
) -> None:
    firm.silent_plant("Plant")
    page = form(console[0], firm)
    monkeypatch.setattr(
        firm_mail, "has_settled_forecast", raising(OperationalError(), LockNotAvailable())
    )

    assert pressed(console[0], firm, page) == [UNREAD]
    assert enabled(firm) == {"Plant"}

    page = form(console[0], firm) | {"plant": [firm.rows()["Plant"].shown_at]}
    monkeypatch.setattr(firm_mail, "has_settled_forecast", raising(DatabaseError()))
    with pytest.raises(DatabaseError):
        console[0].post(firm.page, page)


def test_a_person_added_after_todays_mail_was_planned_gets_the_next_one(firm: Firm) -> None:
    firm.save(firm.plant("Plant"), enabled=True, recipients=[firm.manager.email])
    enqueue_due(at(9))
    schedule = firm.rows()["Plant"].schedule

    assert next_slot(schedule, at(9, 1), readers=[firm.manager.email]) == at(9)
    assert next_slot(schedule, at(9, 1), readers=[firm.engineer.email]) == at(9) + timedelta(days=1)


def test_a_refused_plant_is_named_and_does_not_stop_the_others(
    console: tuple[Client, User], firm: Firm
) -> None:
    changed, trashed = firm.silent_plant("Changed"), firm.silent_plant("Trashed")
    firm.silent_plant("Quiet")
    page = form(console[0], firm)
    firm.save(changed, by=firm.manager, language="tr")
    Region.objects.filter(pk=trashed.pk).update(deleted_at=timezone.now())

    assert pressed(console[0], firm, page) == [
        f"Changed: not turned on. {LATER}",
        "Trashed: not turned on. The plant is in the trash.",
        f"On: Quiet. Next email: with the plant's first forecast. To: {firm.manager.email}.",
    ]
    assert enabled(firm) == {"Quiet"}


def test_the_recipient_limit_refuses_a_plant(console: tuple[Client, User], firm: Firm) -> None:
    firm.silent_plant("Plant")
    NotificationSettings.objects.update_or_create(pk=1, defaults={"max_recipients": 1})
    page = form(console[0], firm) | {"to": [firm.manager.email, firm.engineer.email]}

    assert pressed(console[0], firm, page) == [
        "Plant: not turned on. This plant allows at most 1 distinct recipient addresses in total."
    ]
    assert enabled(firm) == set()


def raising(error: Exception, cause: Exception | None = None) -> Callable[..., None]:
    def configure(*_args: object, **_settings: object) -> None:
        raise error from cause

    return configure


def test_a_busy_database_refuses_a_plant_and_a_broken_one_ends_the_press(
    firm: Firm, monkeypatch: pytest.MonkeyPatch
) -> None:
    region = firm.silent_plant("Plant")
    rows = list(firm.rows().values())

    busy = raising(OperationalError(), LockNotAvailable())
    monkeypatch.setattr(firm_mail, "configure_reminders", busy)
    refused = firm.press(rows, timezone.now())
    assert list(refused) == [region.pk]
    assert "nothing was saved" in refused[region.pk]

    monkeypatch.setattr(firm_mail, "configure_reminders", raising(DatabaseError()))
    with pytest.raises(DatabaseError):
        firm.press(rows, timezone.now())


def test_a_plant_trashed_during_the_press_is_refused(firm: Firm) -> None:
    region = firm.silent_plant("Plant")
    rows = list(firm.rows().values())
    Region.objects.filter(pk=region.pk).update(deleted_at=timezone.now())

    assert firm.press(rows, timezone.now()) == {region.pk: "The plant is in the trash."}


def test_a_ticked_plant_keeps_its_recipients_and_its_language(firm: Firm) -> None:
    save_user_language(firm.engineer, "tr")
    kept = firm.plant("Kept")
    firm.save(kept, enabled=True, recipients=["plan@aggregator.example"])
    firm.save(firm.plant("Everybody"), by=firm.manager, include_workspace_members=True)
    firm.silent_plant("Silent")

    assert firm.press(list(firm.rows().values()), timezone.now(), firm.engineer) == {}

    rows = firm.rows()
    assert {name: (row.typed, row.schedule.language) for name, row in rows.items()} == {
        "Kept": (("plan@aggregator.example", firm.engineer.email), "en"),
        "Everybody": ((), "en"),
        "Silent": ((firm.engineer.email,), "tr"),
    }
    assert rows["Everybody"].recipients == (
        firm.manager.email,
        firm.engineer.email,
        CONTACT_EMAIL,
    )


def test_addresses_from_outside_the_workspace_are_counted_not_shown(
    console: tuple[Client, User], firm: Firm
) -> None:
    firm.save(firm.plant("Plant"), recipients=["plan@aggregator.example"])
    page = form(console[0], firm) | {"to": [firm.manager.email]}
    assert page["plant"] == []
    page["plant"] = [row.shown_at for row in firm.rows().values()]

    (told,) = pressed(console[0], firm, page)

    assert told.endswith(f"To: {firm.manager.email}, 1 other address.")


def test_the_page_shows_who_stays_on_the_list_of_a_plant(
    console: tuple[Client, User], firm: Firm
) -> None:
    firm.save(firm.plant("Everybody"), by=firm.manager, include_workspace_members=True)
    firm.save(firm.plant("Two"), recipients=[firm.engineer.email, "plan@aggregator.example"])
    firm.silent_plant("Nobody")

    response = console[0].get(firm.page)

    assert {row.name: kept for row, _, kept in response.context["plants"]} == {
        "Everybody": "all members",
        "Two": f"{firm.engineer.email}, 1 other address",
        "Nobody": "",
    }
    html = response.content.decode()
    assert "Off, saved by the company<br>Already on its list: all members</span>" in html
    assert html.count("Already on its list") == 2


def test_each_plant_says_how_its_mail_stands(firm: Firm) -> None:
    firm.plant("Never saved")
    firm.silent_plant("Off by us")
    firm.save(firm.plant("Off by them"), by=firm.manager)
    firm.save(firm.plant("Off with a reader"), recipients=["a@x.example"])
    firm.save(firm.plant("On"), enabled=True, recipients=["a@x.example", "b@x.example"])
    firm.save(firm.plant("Ours"), enabled=True, recipients=[CONTACT_EMAIL])
    firm.save(firm.plant("Nobody"), enabled=True, recipients=["gone@x.example"])
    ReminderSchedule.objects.get(region__name="Nobody").recipient_rows.all().delete()
    firm.plant("In review", approved=False)
    confirmed_save(
        firm.manager,
        firm.tenant.pk,
        firm.plant("Visible").pk,
        enabled=False,
        recipients=[],
        language="en",
        hide_recipients=False,
        now=NOW,
    )

    rows = firm.rows()

    assert {name: (row.situation, row.obstacle, row.silent) for name, row in rows.items()} == {
        "Never saved": ("Never saved", "", True),
        "Off by us": ("Off, saved by us", "", True),
        "Off by them": ("Off, saved by the company", "", True),
        "Off with a reader": ("Off, saved by us", "", True),
        "On": ("On at 09:00, to 2 people", "", False),
        "Ours": ("On, but only we get it", "", True),
        "Nobody": ("On, but nobody gets it", "", True),
        "In review": ("Never saved", "Not approved yet.", False),
        "Visible": (
            "Off, saved by the company",
            "Its recipients see each other. Change it in the plant's settings.",
            True,
        ),
    }
    assert {name for name, row in rows.items() if row.proposed} == {
        "Never saved",
        "Off by us",
        "Ours",
        "Nobody",
    }


def test_a_plant_that_is_on_but_held_back_is_told_as_such(
    console: tuple[Client, User], firm: Firm
) -> None:
    recipients = [firm.manager.email, "a@x.example"]
    firm.save(firm.plant("Crowded"), enabled=True, recipients=recipients)
    NotificationSettings.objects.update_or_create(pk=1, defaults={"max_recipients": 1})
    page = form(console[0], firm)
    page["plant"] = [row.shown_at for row in firm.rows().values()]

    assert pressed(console[0], firm, page) == ["Crowded: On, but held back: check its recipients."]


def test_a_press_without_a_plant_or_a_person_says_what_is_missing(
    console: tuple[Client, User], firm: Firm
) -> None:
    firm.silent_plant("Plant")
    foreign = new_firm(firm.operator, "other").silent_plant("Of another firm")
    page = form(console[0], firm)

    response = console[0].post(
        firm.page, {"member_set": page["member_set"], "plant": ["x", f"{foreign.pk}:1"]}
    )

    assert response.status_code == 400
    assert response.context["errors"] == [
        "Choose at least one plant.",
        "Choose at least one person.",
    ]
    assert not ReminderSchedule.objects.filter(enabled=True).exists()


def test_a_new_administrator_brings_up_the_plants_without_mail(
    console: tuple[Client, User], firm: Firm
) -> None:
    firm.silent_plant("One")
    firm.silent_plant("Two")
    client = console[0]
    url = f"/admin/workspaces/{firm.tenant.pk}/administrator/"

    def hand_over(to: User, by: User) -> str:
        change = {"administrator": to.pk, "expected_admin_id": by.pk}
        return client.post(url, change, follow=True).content.decode()

    html = hand_over(firm.engineer, firm.manager)
    assert (
        "2 plants of the company send no forecast email. "
        f'<a href="{firm.page}">Turn on forecast emails</a>'
    ) in html
    assert f'<a href="{firm.page}">Off for 2 of 2</a>' in html

    pressed(client, firm, form(client, firm))
    html = hand_over(firm.manager, firm.engineer)
    assert "no forecast email" not in html
    assert f'<a href="{firm.page}">On for every plant</a>' in html


def test_the_silent_plants_open_the_workspace_page_at_its_messages(
    console: tuple[Client, User], firm: Firm, monkeypatch: pytest.MonkeyPatch
) -> None:
    firm.silent_plant("Plant")
    url = f"/admin/workspaces/{firm.tenant.pk}/administrator/"
    change = {"administrator": firm.engineer.pk, "expected_admin_id": firm.manager.pk}
    top = f"/admin/workspaces/{firm.tenant.pk}/"

    assert console[0].post(url, change)["Location"] == top

    busy = raising(OperationalError(), LockNotAvailable())
    monkeypatch.setattr(firm_mail, "mail_summary", busy)
    change = {"administrator": firm.manager.pk, "expected_admin_id": firm.engineer.pk}
    response = console[0].post(url, change, follow=True)

    assert response.redirect_chain == [(top, 302)]
    assert UNREAD in [str(message) for message in response.context["messages"]]
    assert Membership.objects.get(user=firm.manager).role == WorkspaceRole.ADMIN


def test_a_platform_administrator_does_not_count_as_the_company(firm: Firm) -> None:
    colleague = "colleague@pyracast.example"
    EmailAddress.objects.create(user=firm.operator, email=colleague, verified=True, primary=True)
    firm.save(firm.plant("Plant"), enabled=True, recipients=[colleague])

    row = firm.rows()["Plant"]
    assert (row.situation, row.silent) == ("On, but only we get it", True)


def test_an_internal_workspace_has_no_forecast_mail_step(
    console: tuple[Client, User], firm: Firm
) -> None:
    firm.silent_plant("Plant")
    Tenant.objects.filter(pk=firm.tenant.pk).update(is_internal=True)

    assert console[0].get(firm.page).status_code == 404
    workspace_page = console[0].get(f"/admin/workspaces/{firm.tenant.pk}/").content.decode()
    assert firm.page not in workspace_page
# Run once beside this change.
