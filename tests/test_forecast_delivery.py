import json
import re
from collections.abc import Collection, Iterator
from datetime import date, datetime
from html import unescape
from io import StringIO
from typing import Any

import pytest
from allauth.account.models import EmailAddress
from django.contrib.auth.models import User
from django.core import mail
from django.core.mail import EmailMultiAlternatives
from django.core.management import call_command
from django.test import Client
from django.urls import URLPattern, reverse
from django.utils.formats import date_format

from pyracast.accounts.authorization import Member, Platform
from pyracast.accounts.models import Membership, OutboundMail, Tenant, WorkspaceRole
from pyracast.errors import ConflictError, ForbiddenError
from pyracast.notifications import jobs, preparation
from pyracast.notifications.jobs import process_notification
from pyracast.notifications.models import NotificationDelivery as Delivery
from pyracast.notifications.models import ReminderSchedule
from pyracast.notifications.scheduler import enqueue_due, regions_missing_regular_mail
from pyracast.notifications.zero_price_schedule import ask_about_zero_prices
from pyracast.orchestration.models import RestoreHold
from pyracast.orchestration.restore_hold import hold_after_restore
from pyracast.outreach import forecast_delivery
from pyracast.outreach.forecast_delivery import turn_off_tonight, turn_on_again
from pyracast.outreach.models import Offer, OfferState, OutreachMail
from pyracast.outreach.offer_operations import OfferAnswer
from pyracast.outreach.offers import regions_of
from pyracast.outreach.waiting import waiting, waiting_lines
from pyracast.outreach.waiting_mail import tell_what_waits
from pyracast.plants.models import MethodIssue, Plant
from pyracast.plants.urls import urlpatterns as plant_routes
from pyracast.regions.delivery import forecasts_off_since, last_shown_day
from pyracast.regions.models import AuditAction, AuditEvent, Region, RegionStatus
from pyracast.regions.operations import approve_location_change, request_location_change
from pyracast.regions.review import set_review_status
from pyracast.trash import trash_region
from tests.support.api import verified_admin
from tests.support.concurrency import behind_open_transaction
from tests.support.domain import NOW
from tests.support.mail_day import DAY, ISTANBUL, Step, at, day_of, look
from tests.support.method_email import TODAY, TOMORROW, issue
from tests.support.method_email import local_mail as local_mail
from tests.support.notifications import SLOT
from tests.support.offers import OFFER, answer, sent_offer
from tests.support.outbox import deliver_mail
from tests.support.outreach import platform_operator
from tests.support.passkeys import PasskeyDevice
from tests.support.step_up import with_proof
from tests.support.updated_forecast_mail import CHANGE, DUE, MINUTE, Morning, mail_plant
from tests.support.updated_forecast_mail import morning as morning
from tests.support.zero_price import HOUR, LUNCH_PAID, publish_forecast, publish_prices

pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])
AFTER = TOMORROW + DAY
ASKED = "Ms Demir, by email at 13:40"
READER = "plan@santral.example"


@pytest.fixture
def plant(morning: Morning) -> Morning:
    morning.configure(NOW, addresses=(READER,))
    morning.publish(SLOT - 20 * MINUTE)
    return morning


def region_of(m: Morning) -> Region:
    return Region.objects.select_related("tenant").get(pk=m.system.region.pk)


PRESSED = at("14:00")


def stop(m: Morning, moment: datetime = PRESSED) -> None:
    m.at(moment)
    turn_off_tonight(Platform(m.system.admin), m.system.region.pk, ASKED)


def bring_back(m: Morning, moment: datetime) -> None:
    m.at(moment)
    turn_on_again(Platform(m.system.admin), m.system.region.pk)


def offer_of(m: Morning, *, state: OfferState = OfferState.OPEN, typed: bool = False) -> Offer:
    return sent_offer(m.facts.plant, m.system.admin, SLOT, state=state, typed=typed)


def test_the_last_email_is_that_of_the_day_of_the_press(plant: Morning) -> None:
    assert day_of(plant, steps={"14:00": lambda: stop(plant, at("14:00"))}) == ["09:00"]
    assert region_of(plant).delivery_ends_at == at("00:00", TOMORROW)

    # `day_of` finds no missing email at any of its looks.
    assert day_of(plant, day=TOMORROW) == []

    assert len(mail.outbox) == Delivery.objects.count() == 1
    (event,) = AuditEvent.objects.filter(action=AuditAction.DELIVERY_ENDED)
    assert (event.actor, event.details) == (plant.system.admin, {"asked_by": ASKED})


@pytest.mark.parametrize(
    ("pressed", "leaves"), [("08:55", ["09:00"]), ("09:00", ["09:00"]), ("11:00", [])]
)
def test_back_in_one_press_the_first_email_leaves_at_the_next_send_time(
    plant: Morning, pressed: str, leaves: list[str]
) -> None:
    stop(plant)

    steps: dict[str, Step] = {pressed: lambda: bring_back(plant, at(pressed, TOMORROW))}
    left = day_of(plant, "08:30", day=TOMORROW, steps=steps)

    assert left == leaves
    assert Delivery.objects.count() == len(leaves)
    assert ReminderSchedule.objects.get().effective_from == at(pressed, TOMORROW)

    enqueue_due(at("09:00", AFTER))
    assert Delivery.objects.filter(scheduled_for=at("09:00", AFTER)).count() == 1


def test_back_after_a_month_no_day_without_delivery_is_missing(plant: Morning) -> None:
    look(plant, SLOT)
    stop(plant)
    day = TODAY + 30 * DAY

    bring_back(plant, at("11:00", day))

    assert regions_missing_regular_mail(at("11:01", day)) == []
    assert enqueue_due(at("11:01", day)) == []
    assert len(enqueue_due(at("09:00", day + DAY))) == 1


def test_a_press_taken_back_the_same_day_changes_nothing(plant: Morning) -> None:
    since = ReminderSchedule.objects.get().effective_from
    steps: dict[str, Step] = {
        "14:00": lambda: stop(plant, at("14:00")),
        "15:00": lambda: bring_back(plant, at("15:00")),
    }

    assert day_of(plant, steps=steps) == ["09:00"]

    assert ReminderSchedule.objects.get().effective_from == since
    assert AuditEvent.objects.filter(action=AuditAction.DELIVERY_RESUMED).count() == 1


def test_a_plant_that_sends_no_email_promises_none(plant: Morning) -> None:
    Membership.objects.create(
        tenant=plant.system.tenant, user=firm_person(), role=WorkspaceRole.VIEWER
    )
    plant.configure(at("10:00"), addresses=(READER,), enabled=False)
    client, _operator = verified_admin()
    page = reverse("admin:workspace_plant", args=(plant.system.region.pk,))
    stop(plant)
    tonight = client.get(page).content.decode()
    assert "Turns off at midnight" in tonight

    bring_back(plant, at("15:00"))

    for shown in (tonight, client.get(page).content.decode()):
        assert "First email" not in shown
        assert "Answer to send" not in shown


def firm_person() -> User:
    person = User.objects.create(username="ayse", email="ayse@santral.example")
    EmailAddress.objects.create(user=person, email=person.email, primary=True, verified=True)
    return person


def test_an_email_waiting_at_midnight_does_not_leave(plant: Morning) -> None:
    waiting = plant.regular()
    stop(plant)
    Delivery.objects.filter(pk=waiting.pk).update(available_at=at("23:58"))
    late = at("00:01", TOMORROW)
    plant.at(late)

    assert not process_notification(waiting.pk, late)

    assert mail.outbox == []


@pytest.mark.parametrize("passes", ["before the claim", "while it is prepared"])
def test_midnight_refuses_an_email_until_the_last_moment(
    plant: Morning, monkeypatch: pytest.MonkeyPatch, passes: str
) -> None:
    waiting = plant.regular()

    def midnight() -> None:
        Region.objects.update(delivery_ends_at=SLOT)

    if passes == "before the claim":
        midnight()
    else:
        prepare = preparation.prepare_delivery

        def prepared(*args: object, **kwargs: object) -> object:
            midnight()
            return prepare(*args, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(jobs, "prepare_delivery", prepared)

    assert not process_notification(waiting.pk, SLOT)

    waiting.refresh_from_db()
    assert (waiting.status, waiting.last_error) == ("skipped", "schedule_or_authority_changed")
    assert mail.outbox == []


@pytest.mark.parametrize("planned", [True, False])
def test_no_update_leaves_or_is_planned_once_delivery_is_off(plant: Morning, planned: bool) -> None:
    plant.sent()
    plant.publish(CHANGE, 45)
    if planned:
        assert plant.update(CHANGE).gate == "sale"
    Region.objects.update(delivery_ends_at=CHANGE)

    look(plant, CHANGE)
    look(plant, DUE)

    assert len(mail.outbox) == 1
    assert Delivery.objects.exclude(gate="").exists() == planned


def test_the_zero_price_question_is_neither_mailed_nor_shown(plant: Morning) -> None:
    publish_forecast(plant, SLOT - 10 * MINUTE)
    publish_prices(LUNCH_PAID)
    client = Client()
    client.force_login(plant.system.member)
    page = f"{plant_url(plant)}outages/?scope=open_loss"
    moment = at("14:10")
    plant.at(moment)
    assert client.get(page).json()["zero_price_hours"]

    Region.objects.update(delivery_ends_at=at("00:00"))

    assert not client.get(page).json().get("zero_price_hours")
    ask_about_zero_prices(moment)
    assert deliver_mail(moment) == 0


def test_a_question_that_waits_for_its_email_is_dropped(plant: Morning) -> None:
    publish_forecast(plant, SLOT - 10 * MINUTE)
    publish_prices(LUNCH_PAID)
    moment = at("14:10")
    plant.at(moment)
    ask_about_zero_prices(moment)
    assert OutboundMail.objects.exists()

    Region.objects.update(delivery_ends_at=at("00:00"))

    assert deliver_mail(moment) == 0


def test_a_press_that_gets_its_lock_after_midnight_ends_the_new_day(
    plant: Morning, monkeypatch: pytest.MonkeyPatch
) -> None:
    locked = forecast_delivery._locked

    def waited(region_ids: Collection[int]) -> list[Region]:
        regions = locked(region_ids)
        plant.at(at("00:01", TOMORROW))
        return regions

    monkeypatch.setattr(forecast_delivery, "_locked", waited)
    stop(plant, at("23:59"))

    assert region_of(plant).delivery_ends_at == at("00:00", AFTER)


def test_a_second_press_keeps_the_first(plant: Morning) -> None:
    stop(plant)
    stop(plant, at("10:00", TOMORROW))

    assert region_of(plant).delivery_ends_at == at("00:00", TOMORROW)
    assert AuditEvent.objects.filter(action=AuditAction.DELIVERY_ENDED).count() == 1


def only_ourselves(m: Morning, moment: datetime) -> None:
    ours = "deniz@operator.example"
    User.objects.filter(pk=m.system.admin.pk).update(email=ours)
    m.configure(moment, addresses=(ours,))


def test_a_plant_that_reaches_only_ourselves_is_not_turned_off(plant: Morning) -> None:
    only_ourselves(plant, at("10:00"))

    with pytest.raises(ConflictError):
        stop(plant)

    assert region_of(plant).delivery_ends_at is None


def test_only_a_platform_administrator_ends_or_resumes(plant: Morning) -> None:
    member = Platform(plant.system.member)
    with pytest.raises(ForbiddenError):
        turn_off_tonight(member, plant.system.region.pk, ASKED)
    with pytest.raises(ForbiddenError):
        turn_on_again(member, plant.system.region.pk)


@pytest.mark.parametrize("typed", [False, True])
def test_an_accepted_offer_refuses_the_stop(plant: Morning, typed: bool) -> None:
    offer = offer_of(plant, state=OfferState.ACCEPTED, typed=typed)

    until = date_format(offer.ends_on, "j F Y")
    with pytest.raises(ConflictError, match=rf"until {until} \({offer.number}\)\. If the company"):
        stop(plant)

    Offer.objects.update(starts_on=TODAY - 90 * DAY, ends_on=TODAY, valid_until=TODAY)
    stop(plant)
    assert region_of(plant).delivery_ends_at == at("00:00", TOMORROW)


@pytest.mark.parametrize(
    ("typed", "trashed"),
    [
        pytest.param(False, False, id="registered"),
        pytest.param(True, False, id="typed"),
        pytest.param(False, True, id="in-the-recycle-bin"),
    ],
)
def test_a_recorded_yes_brings_the_forecasts_back(
    plant: Morning, typed: bool, trashed: bool
) -> None:
    offer = offer_of(plant, typed=typed)
    stop(plant)
    plant.at(at("11:00", TOMORROW))
    if trashed:
        trash_region(Member(plant.system.member), plant.system.tenant.pk, plant.system.region.pk)

    answer(plant.system.admin, offer.mail, OfferAnswer.TALKING)
    assert region_of(plant).delivery_ends_at is not None
    answer(plant.system.admin, offer.mail, OfferAnswer.ACCEPTED, TOMORROW)

    assert region_of(plant).delivery_ends_at is None


def test_a_yes_under_the_legal_name_of_an_earlier_offer_brings_the_forecasts_back(
    plant: Morning,
) -> None:
    offer_of(plant, state=OfferState.DECLINED)
    offer = offer_of(plant, typed=True)
    OutreachMail.objects.filter(pk=offer.mail_id).update(firm_name="Adviser")
    stop(plant)
    plant.at(at("11:00", TOMORROW))

    answer(plant.system.admin, offer.mail, OfferAnswer.ACCEPTED, TOMORROW)

    assert region_of(plant).delivery_ends_at is None


@pytest.mark.parametrize(
    ("workspace", "concerned"),
    [
        pytest.param("own", True, id="registered-again"),
        pytest.param("namesake", False, id="another-workspace-of-that-name"),
        pytest.param(None, False, id="deleted-workspace"),
    ],
)
def test_the_offer_of_a_removed_plant_concerns_only_its_own_workspace(
    plant: Morning, workspace: str | None, concerned: bool
) -> None:
    tenant = plant.system.tenant
    tenants = {"own": tenant, "namesake": Tenant.objects.create(name=tenant.name), None: None}
    offer = offer_of(plant)
    Offer.objects.update(plant=None)
    OutreachMail.objects.update(tenant=tenants[workspace])
    stop(plant)
    plant.at(at("11:00", TOMORROW))

    answer(plant.system.admin, offer.mail, OfferAnswer.ACCEPTED, TOMORROW)

    assert (region_of(plant).delivery_ends_at is None) == concerned
    Region.objects.update(delivery_ends_at=None)
    listed = waiting(at("11:00", TOMORROW)).without_an_offer
    assert listed == ([] if concerned else [plant.facts.plant])


def test_a_yes_that_fits_two_plants_turns_none_on_and_asks_which(plant: Morning) -> None:
    other = mail_plant(plant.patch, label="other")
    Tenant.objects.filter(pk=other.system.tenant.pk).update(name=OFFER.legal_name)
    offer = offer_of(plant, typed=True)
    stop(plant)
    Region.objects.update(delivery_ends_at=at("00:00", TOMORROW))
    plant.at(at("11:00", TOMORROW))
    client, operator = verified_admin()
    passkey = PasskeyDevice().seed(operator, "Phone")
    with_proof(
        client,
        operator,
        "mfa",
        age=0,
        reauthenticated=True,
        type=passkey.type,
        id=passkey.pk,
    )
    page = reverse("admin:workspace_email_offer_answer", args=(offer.mail_id,))
    stopped = [m.system.region.pk for m in (plant, other)]

    def asked() -> list[int]:
        shown = client.get(page)
        assert shown.status_code == 200
        listed = [region.pk for region in shown.context["ending_plants"]]
        links = [reverse("admin:workspace_plant", args=(pk,)) for pk in listed]
        assert all(link in shown.content.decode() for link in links)
        return listed

    assert asked() == []
    answer(plant.system.admin, offer.mail, OfferAnswer.ACCEPTED, TOMORROW)

    assert not Region.objects.filter(delivery_ends_at=None).exists()
    assert asked() == stopped
    bring_back(plant, at("11:05", TOMORROW))
    assert asked() == [other.system.region.pk]
    Plant.objects.filter(pk=plant.facts.plant_id).update(name="Göl GES")
    assert asked() == []


def test_a_typed_offer_matches_only_plants_that_were_ever_approved(plant: Morning) -> None:
    offer = offer_of(plant, typed=True)
    stop(plant)
    other_tenant = Tenant.objects.create(name=OFFER.legal_name)
    pending_region = Region.objects.create(
        tenant=other_tenant,
        name="Pending",
        latitude=38.0,
        longitude=29.0,
        timezone="Europe/Istanbul",
    )
    pending_plant = Plant.objects.create(region=pending_region, name=offer.plant_name)
    plant.at(at("11:00", TOMORROW))

    assert regions_of(offer) == [plant.system.region.pk]
    answer(plant.system.admin, offer.mail, OfferAnswer.ACCEPTED, TOMORROW)

    assert region_of(plant).delivery_ends_at is None
    linked = sent_offer(pending_plant, plant.system.admin, SLOT, state=OfferState.OPEN)
    assert regions_of(linked) == [pending_region.pk]


@pytest.mark.parametrize("state", ["suspended", "moved"])
def test_a_typed_offer_still_matches_a_suspended_or_moved_plant(plant: Morning, state: str) -> None:
    offer = offer_of(plant, typed=True)
    stop(plant)
    region = region_of(plant)
    if state == "suspended":
        set_review_status(region, RegionStatus.SUSPENDED)
    else:
        move = request_location_change(
            Member(plant.system.member),
            region.pk,
            plant.system.tenant.pk,
            expected_revision=region.revision,
            latitude=39.0,
            longitude=35.0,
        )
        approve_location_change(plant.system.admin, move.pk, expected_revision=region.revision)
        region.refresh_from_db()
        assert region.status == RegionStatus.PENDING
        assert region.approved_revision is None
    plant.at(at("11:00", TOMORROW))

    assert regions_of(offer) == [region.pk]
    answer(plant.system.admin, offer.mail, OfferAnswer.ACCEPTED, TOMORROW)

    assert region_of(plant).delivery_ends_at is None


def test_the_yes_of_another_plant_or_of_a_period_that_is_over_brings_nothing_back(
    plant: Morning,
) -> None:
    other, over = offer_of(plant, typed=True), offer_of(plant)
    Offer.objects.filter(pk=other.pk).update(plant_name="Göl GES", plant_key="göl ges")
    Offer.objects.filter(pk=over.pk).update(
        starts_on=TODAY - 90 * DAY, ends_on=TODAY, valid_until=TODAY
    )
    stop(plant)
    plant.at(at("11:00", TOMORROW))

    answer(plant.system.admin, other.mail, OfferAnswer.ACCEPTED, TODAY)
    answer(plant.system.admin, over.mail, OfferAnswer.ACCEPTED, TODAY)

    assert region_of(plant).delivery_ends_at is not None


@pytest.mark.parametrize("first", ["stop", "yes"])
def test_a_stop_and_a_yes_in_two_tabs_leave_the_forecasts_on(plant: Morning, first: str) -> None:
    offer = offer_of(plant)
    plant.at(at("14:00"))

    def press() -> None:
        turn_off_tonight(Platform(plant.system.admin), plant.system.region.pk, ASKED)

    def accept() -> None:
        answer(plant.system.admin, offer.mail, OfferAnswer.ACCEPTED, TODAY)

    if first == "stop":
        behind_open_transaction(press, accept, expect_waiter="blocks")
    else:
        with pytest.raises(ConflictError):
            behind_open_transaction(accept, press, expect_waiter="blocks")

    offer.refresh_from_db()
    assert offer.state == OfferState.ACCEPTED
    assert region_of(plant).delivery_ends_at is None


def test_a_new_offer_to_the_workspace_does_not_wait_for_a_press(plant: Morning) -> None:
    plant.at(at("14:00"))

    behind_open_transaction(
        lambda: turn_off_tonight(Platform(plant.system.admin), plant.system.region.pk, ASKED),
        lambda: sent_offer(plant.facts.plant, plant.system.member, SLOT),
        expect_waiter="returns",
    )

    assert region_of(plant).delivery_ends_at is not None


def test_days_open_as_they_end(plant: Morning) -> None:
    region = region_of(plant)
    region.delivery_ends_at = at("00:00", TOMORROW)

    def shown(moment: datetime) -> tuple[date | None, date | None]:
        return forecasts_off_since(region, moment), last_shown_day(region, moment)

    assert shown(at("23:59")) == (None, None)
    assert shown(at("00:00", TOMORROW)) == (TOMORROW, TOMORROW)
    assert shown(at("12:00", AFTER)) == (TOMORROW, TOMORROW)
    assert shown(at("12:00", AFTER + DAY)) == (TOMORROW, AFTER)


def plant_url(m: Morning) -> str:
    tenant, region = m.system.tenant.pk, m.system.region.pk
    return f"/api/tenants/{tenant}/regions/{region}/plants/{m.facts.plant_id}/"


def pages(m: Morning, client: Client) -> Iterator[tuple[str, str]]:
    """Every page of the plant that answers a read, for each coming day and forecast of one."""
    base = plant_url(m)
    region = f"/api/tenants/{m.system.tenant.pk}/regions/{m.system.region.pk}/"
    paths = [
        base + str(route.pattern).removeprefix("<int:plant_id>/")
        for route in plant_routes
        if isinstance(route, URLPattern) and "<int:plant_id>/" in str(route.pattern)
    ]
    forecast = f"{base}forecast/"
    assert forecast in paths
    issues = MethodIssue.objects.values_list("pk", "target_date")
    asked = [
        *(path for path in paths if "<" not in path and path != forecast),
        *(f"{forecast}?date={TODAY + n * DAY}" for n in range(4)),
        *(f"{forecast}?date={day}&forecast_id={pk}" for pk, day in issues),
        f"{region}reminders/",
        f"{region}plants/",
        f"/api/tenants/{m.system.tenant.pk}/sites/",
        f"/api/tenants/{m.system.tenant.pk}/change-requests/",
    ]
    for path in asked:
        response = client.get(path)
        if response.status_code == 200 and "json" in response["Content-Type"]:
            yield path, response.content.decode()


def hours_after(day: date, text: str) -> list[str]:
    return [
        found
        for found in re.findall(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d[^\"]*", text)
        if datetime.fromisoformat(found).astimezone(ISTANBUL).date() > day
        # The end of the last day itself.
        and datetime.fromisoformat(found) != at("00:00", day + DAY)
    ]


def test_no_page_of_the_plant_shows_an_hour_after_the_last_visible_day(plant: Morning) -> None:
    noon = at("12:00", TOMORROW)
    issue(plant.facts, AFTER, noon - HOUR, 50)
    stop(plant)
    client = Client()
    client.force_login(plant.system.member)
    plant.at(noon)

    read = dict(pages(plant, client))

    assert len(read) > 10
    found = {path: hours_after(TOMORROW, text) for path, text in read.items()}
    assert {path: hours for path, hours in found.items() if hours} == {}
    assert ASKED not in "".join(read.values())
    hidden = json.loads(read[f"{plant_url(plant)}forecast/?date={AFTER}"])
    assert (hidden["result"], hidden["forecasts_off_since"]) == (None, TOMORROW.isoformat())
    today = json.loads(read[f"{plant_url(plant)}forecast/?date={TOMORROW}"])
    assert today["result"]
    assert today["forecasts_off_since"] is None

    Region.objects.update(delivery_ends_at=None)
    delivered = {path for path, text in pages(plant, client) if hours_after(TOMORROW, text)}
    assert {path.removeprefix(plant_url(plant)).partition("?")[0] for path in delivered} >= {
        "forecast/",
        "days/",
    }


def test_the_settings_and_the_list_tell_the_day_only_once_it_came(plant: Morning) -> None:
    client = Client()
    client.force_login(plant.system.member)
    tenant = plant.system.tenant.pk

    def told(moment: datetime) -> tuple[object, ...]:
        plant.at(moment)
        settings = client.get(
            f"/api/tenants/{tenant}/regions/{plant.system.region.pk}/reminders/"
        ).json()
        (site,) = client.get(f"/api/tenants/{tenant}/sites/").json()["results"]
        assert settings["state"] == site["reminder"]["state"]
        next_send = settings["next_send_at"]
        return (
            settings["state"],
            settings["forecasts_off_since"],
            bool(next_send),
            site["attention"],
        )

    stop(plant, at("08:30"))
    assert told(at("08:31")) == ("sending", None, True, None)
    look(plant, SLOT)
    assert told(at("14:00")) == ("sending", None, False, None)
    assert told(at("00:00", TOMORROW)) == (
        "forecasts_off",
        TOMORROW.isoformat(),
        False,
        "forecasts_off",
    )


@pytest.mark.parametrize(("off", "last"), [(False, AFTER), (True, TOMORROW)])
def test_an_outage_entered_while_delivery_is_off_tells_of_no_hidden_day(
    plant: Morning, off: bool, last: date
) -> None:
    noon = at("12:00", TOMORROW)
    issue(plant.facts, AFTER, noon - HOUR, 50)
    if off:
        stop(plant)
    client = Client()
    client.force_login(plant.system.member)
    plant.at(noon)

    def enter(starts_at: datetime, ends_at: datetime) -> dict[str, Any]:
        outage = {
            "kind": "grid",
            "title": "",
            "starts_at": starts_at.isoformat(),
            "ends_at": ends_at.isoformat(),
            "effect": "plant_stopped",
        }
        path = f"{plant_url(plant)}outages/"
        saved = client.post(path, outage, content_type="application/json")
        assert saved.status_code == 201, saved.content
        receipt: dict[str, Any] = saved.json()
        return receipt

    past = enter(at("11:00", TODAY - 10 * DAY), at("15:00", TODAY - 9 * DAY))
    assert past["forecast_update"]["last_date"] == last.isoformat()
    ahead = enter(at("11:00", TOMORROW), at("15:00", AFTER))
    assert (ahead["change_follow_up"] is None) == off


def test_a_stopped_plant_counts_as_mailed_until_its_last_day_is_over(plant: Morning) -> None:
    client, _operator = verified_admin()
    stop(plant)

    def seen_by(moment: datetime) -> list[str]:
        plant.at(moment)
        plants = client.get(reverse("admin:workspace_plants")).context["plants"]
        return [str(row.seen_by) for row in plants]

    assert seen_by(at("23:59")) == ["Forecast email active"]
    assert seen_by(at("00:00", TOMORROW)) == ["Customer can open it"]
    bring_back(plant, at("10:00", TOMORROW))
    assert seen_by(at("10:00", TOMORROW)) == ["Forecast email active"]


def test_a_restore_turns_every_plant_on_and_names_it(plant: Morning) -> None:
    look(plant, SLOT)
    stop(plant)
    plant.at(at("10:00", TOMORROW))
    printed = StringIO()

    call_command("hold_after_restore", archive="recovery", stdout=printed)

    region = region_of(plant)
    assert region.delivery_ends_at is None
    assert f"{region.pk} {region.tenant.name}: {region.name}" in printed.getvalue()
    # The time without delivery is not missing afterwards.
    assert ReminderSchedule.objects.get().effective_from == at("10:00", TOMORROW)
    again = StringIO()
    call_command("hold_after_restore", archive="recovery", stdout=again)
    assert "are on again" not in again.getvalue()


def test_overview_and_our_mail_name_the_plants_a_restore_turned_on(plant: Morning) -> None:
    back = mail_plant(plant.patch, label="back")
    back.configure(NOW, addresses=(READER,))
    stop(back)
    bring_back(back, at("15:00"))
    Plant.objects.filter(pk=plant.facts.plant_id).update(name="Göl GES")
    stop(plant)
    now = at("10:00", TOMORROW)
    plant.at(now)
    call_command("hold_after_restore", archive="recovery", stdout=StringIO())
    client, _operator = verified_admin()
    operator = platform_operator()
    EmailAddress.objects.create(user=operator, email=operator.email, primary=True, verified=True)

    note = "The forecasts of 1 plant had been turned off and are on again."
    page = reverse("admin:workspace_plant", args=(plant.system.region.pk,))
    named = f"Göl GES · {plant.system.tenant.name}"
    overview = client.get(reverse("admin:index")).content.decode()
    assert note in overview
    assert f'<li><a class="text-link" href="{page}">Göl GES</a>' in overview
    tell_what_waits(now)
    assert deliver_mail(now) == 1
    (message,) = mail.outbox
    assert isinstance(message, EmailMultiAlternatives)
    for told in (str(message.body), str(message.alternatives[0][0])):
        assert note in told
        assert named in told

    stop(plant, now + MINUTE)
    assert not any(line.turned_on for line in waiting_lines(now + MINUTE))
    assert note not in client.get(reverse("admin:index")).content.decode()


def test_a_restore_names_no_plant_that_an_earlier_one_turned_on(plant: Morning) -> None:
    first = at("10:00", TOMORROW)
    stop(plant)
    plant.at(first)
    lifted = {"lifted_at": first, "lifted_by": plant.system.admin, "suppress_through": first}
    hold_after_restore("first", first)
    RestoreHold.objects.update(**lifted)

    def named(moment: datetime) -> list[Plant]:
        plant.at(moment)
        return [found for line in waiting_lines(moment) for found in line.turned_on]

    hold_after_restore("two days later", first + 2 * DAY)
    assert named(first + 2 * DAY) == [plant.facts.plant]
    RestoreHold.objects.filter(lifted_at=None).update(**lifted)

    hold_after_restore("a month later", first + 30 * DAY)
    assert named(first + 30 * DAY) == []


def test_a_stop_pressed_while_a_restored_database_is_held_counts_at_once(plant: Morning) -> None:
    plant.at(at("08:00"))
    call_command("hold_after_restore", archive="recovery", stdout=StringIO())
    client, _operator = verified_admin()

    pressed = {"action": "turn_off_tonight", "delivery-asked_by": ASKED}
    page = reverse("admin:workspace_plant", args=(plant.system.region.pk,))
    answered = client.post(page, {**pressed, "delivery-inbox_checked": "on"}, follow=True)

    assert region_of(plant).delivery_ends_at == at("08:00")
    assert "The forecasts are off." in answered.content.decode()
    assert look(plant, SLOT) == []


def test_the_console_ends_and_resumes_a_plant(plant: Morning) -> None:
    client, _operator = verified_admin()
    page = reverse("admin:workspace_plant", args=(plant.system.region.pk,))
    plant.at(at("14:00"))
    assert "Turn off tonight" in client.get(page).content.decode()

    pressed = {"action": "turn_off_tonight", "delivery-asked_by": ASKED}
    refused = client.post(page, pressed)
    assert refused.status_code == 400
    assert region_of(plant).delivery_ends_at is None

    asked = client.post(page, {**pressed, "delivery-inbox_checked": "on"}, follow=True)
    tonight = asked.content.decode()
    assert "The forecasts turn off at midnight." in tonight
    assert "Turns off at midnight" in tonight
    assert ASKED in tonight
    assert "The last forecast email for Site comes on" in tonight

    plant.at(at("10:00", TOMORROW))
    off = client.get(page).content.decode()
    assert f"Off since {TOMORROW:%-d %B %Y}" in off
    assert "Answer to send" not in off
    assert "First email: tomorrow 09:00" in off
    client.post(page, {"action": "turn_on_again"})
    assert region_of(plant).delivery_ends_at is None

    def ready_text(moment: datetime) -> str:
        plant.at(moment)
        found = re.search(r'"ready-letter"[^>]*>([^<]*)', client.get(page).content.decode())
        return unescape(found[1]) if found else ""

    back = "Forecasts are on again. Tomorrow's hours are on the Forecast page; the email comes from"
    assert ready_text(at("10:01", TOMORROW)) == f"{back} tomorrow at 09:00."
    assert ready_text(at("08:00", AFTER)) == f"{back} today at 09:00."
    assert ready_text(at("09:00", AFTER)) == ""

    only_ourselves(plant, at("11:00", TOMORROW))
    assert "Turn off tonight" not in client.get(page).content.decode()
