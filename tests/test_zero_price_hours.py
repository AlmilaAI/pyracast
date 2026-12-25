import re
from collections.abc import Callable
from dataclasses import replace
from datetime import date, datetime
from typing import Any
from uuid import uuid4

import pytest
from django.contrib.auth.models import User
from django.core import mail
from django.core.mail import EmailMultiAlternatives
from django.test import Client
from dramatiq.brokers.stub import StubBroker

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import Membership, OutboundMail, Tenant, WorkspaceRole
from pyracast.change_requests.models import ChangeRequest
from pyracast.change_requests.operations import submit_incident, withdraw_request
from pyracast.change_requests.zero_price_hours import ZeroPriceHours, zero_price_hours
from pyracast.errors import DomainError
from pyracast.mail.errors import NotSentError
from pyracast.metering.models import MarketPrice
from pyracast.notifications import jobs, outbox, zero_price_schedule
from pyracast.notifications.jobs import process_notification
from pyracast.notifications.models import NotificationDelivery, NotificationSettings
from pyracast.notifications.runtime import dispatch_notifications
from pyracast.notifications.scheduler import enqueue_due
from pyracast.notifications.send_window import QUIET_PERIOD
from pyracast.notifications.zero_price_question import asked_plants
from pyracast.notifications.zero_price_schedule import ask_about_zero_prices
from pyracast.orchestration.kinds import OUTBOUND_MAIL, REMINDER
from pyracast.orchestration.models import RestoreHold
from pyracast.plants.models import (
    LicenceKind,
    MethodIssue,
    Plant,
    RegimeOrigin,
    SchemeKind,
    SellerKind,
)
from pyracast.plants.regime import plant_regime, record_regime
from pyracast.regions.models import Region, RegionStatus
from pyracast.update_clock import morning_of
from tests.support.domain import NOW as REGISTERED
from tests.support.invariants import stored_again
from tests.support.method_email import TODAY, TOMORROW
from tests.support.method_email import local_mail as local_mail
from tests.support.notifications import SLOT
from tests.support.outbox import deliver_mail
from tests.support.updated_forecast_mail import ALICE, BOB, Morning
from tests.support.updated_forecast_mail import morning as morning
from tests.support.zero_price import (
    HOUR,
    LUNCH_PAID,
    MIDNIGHT,
    PRODUCING,
    at,
    plan_stop,
    publish_forecast,
    publish_prices,
)

pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])


@pytest.fixture
def plant(morning: Morning) -> Morning:
    publish_forecast(morning, SLOT - HOUR)
    return morning


def ask(plant: Morning, clock: str) -> int:
    """One dispatch and its deliveries; how many emails left."""
    moment = at(clock)
    plant.at(moment)
    ask_about_zero_prices(moment)
    return deliver_mail(moment)


def question(plant: Morning, clock: str) -> ZeroPriceHours | None:
    row = asked_plants().get(pk=plant.facts.plant_id)
    return zero_price_hours(row, at(clock))


def api_root(plant: Morning) -> str:
    region = plant.system.region
    return f"/api/tenants/{region.tenant_id}/regions/{region.pk}/plants/{plant.facts.plant_id}"


def viewer(plant: Morning) -> User:
    user, _ = User.objects.get_or_create(username="viewer")
    Membership.objects.get_or_create(
        user=user, tenant=plant.system.tenant, role=WorkspaceRole.VIEWER
    )
    return user


def propose_stop(
    plant: Morning, clock: str, period: tuple[int, int], kind: str = "price"
) -> ChangeRequest:
    plant.at(at(clock))
    first, last = period
    return submit_incident(
        Member(viewer(plant)),
        plant.system.tenant.pk,
        plant.system.region.pk,
        plant.facts.plant_id,
        action="create",
        idempotency_key=uuid4(),
        values={
            "kind": kind,
            "title": "",
            "notes": "",
            "starts_at": MIDNIGHT + first * HOUR,
            "ends_at": MIDNIGHT + last * HOUR,
            "expected_return_on": None,
            "effect": "plant_stopped",
            "stations_out": [],
            "available_dc_mw": None,
        },
    )


@pytest.mark.parametrize(
    ("language", "expected"),
    [
        (
            "en",
            [
                "Site: The price is zero in 8 hours tomorrow",
                (
                    "The price is zero tomorrow 09:00\u201312:00, 13:00\u201318:00; 400.00 MWh is "
                    "expected. If the plant will stop, add a planned outage; otherwise the "
                    "forecast stays the same."
                ),
                "Add planned outage: ",
            ],
        ),
        (
            "tr",
            [
                "Site: Yarın 8 saatte fiyat sıfır",  # noqa: RUF001 -- Turkish copy.
                (
                    "Yarın 09:00\u201312:00, 13:00\u201318:00 saatlerinde fiyat sıfır; "  # noqa: RUF001 -- Turkish copy.
                    "400,00 MWh bekleniyor. Santral duracaksa planlı kesinti ekleyin; "  # noqa: RUF001 -- Turkish copy.
                    "eklemezseniz tahmin değişmez."
                ),
                "Planlı kesinti ekle: ",  # noqa: RUF001 -- Turkish copy.
            ],
        ),
    ],
)
def test_each_recipient_of_the_forecast_is_asked_once(
    plant: Morning, language: str, expected: list[str]
) -> None:
    plant.configure(REGISTERED, addresses=(ALICE, BOB), language=language)
    assert ask(plant, "14:03") == 0
    publish_prices(LUNCH_PAID)

    assert ask(plant, "14:05") == 2
    assert ask(plant, "14:06") == ask(plant, "14:59") == 0

    assert [message.to for message in mail.outbox] == [[ALICE], [BOB]]
    message = mail.outbox[0]
    assert isinstance(message, EmailMultiAlternatives)
    assert message.subject == expected[0]
    assert not message.attachments
    for line in expected:
        assert line in message.body
    region = plant.system.region
    address = f"/app/w/{region.tenant_id}/plants/{region.pk}/outages/#stop-hours-{TOMORROW}"
    assert address in message.body
    assert address in str(message.alternatives[0][0])


def asked_energy(body: str) -> float:
    asked = re.search(r"The price is zero tomorrow .+; ([\d.]+) MWh is expected\.", body)
    assert asked is not None
    return float(asked[1])


def listed_hours(body: str) -> dict[int, float]:
    return {
        int(hour): float(energy)
        for hour, energy in re.findall(r"^(\d\d):00  ([\d.]+)$", body, re.MULTILINE)
    }


def test_the_question_states_the_energy_of_the_forecast_in_force_when_it_leaves(
    plant: Morning, monkeypatch: pytest.MonkeyPatch
) -> None:
    publish_prices(LUNCH_PAID)

    def unreachable(*_args: Any, **_kwargs: Any) -> None:
        raise NotSentError

    with monkeypatch.context() as down:
        down.setattr(outbox, "send", unreachable)
        assert ask(plant, "14:05") == 0
    publish_forecast(plant, at("14:10"), 60, hourly_rise=1)
    plant.at(at("14:20"))
    assert deliver_mail(at("14:20")) == 1
    assert asked_energy(str(mail.outbox[-1].body)) == sum(60 + hour for hour in LUNCH_PAID)


def test_a_regular_email_after_the_question_lists_the_updated_morning_and_no_older_energy(
    plant: Morning,
) -> None:
    regular = plant.regular()
    publish_prices(LUNCH_PAID)
    assert ask(plant, "14:05") == 1
    assert asked_energy(str(mail.outbox[-1].body)) == 400
    publish_forecast(plant, at("14:10"), 60, hourly_rise=1, reference=morning_of(at("14:10")))
    plant.at(at("14:12"))
    assert process_notification(regular.pk, at("14:12"))
    body = str(mail.outbox[-1].body)
    assert listed_hours(body) == {hour: 60 + hour for hour in PRODUCING}
    assert "price is zero" not in body


def seven_hours_at_night(plant: Morning) -> None:
    publish_prices(range(7))


def six_hours(plant: Morning) -> None:
    publish_prices(range(9, 15))


def some_prices_missing(plant: Morning) -> None:
    publish_prices(LUNCH_PAID)
    MarketPrice.objects.filter(starts_at__gte=MIDNIGHT + 18 * HOUR).delete()


def six_hours_beside_negative_prices(plant: Morning) -> None:
    publish_prices(range(9, 15), other=-1)


def corrected_before_the_question(plant: Morning) -> None:
    publish_prices(LUNCH_PAID)
    publish_prices(range(9, 12), publication=2)


def no_forecast(plant: Morning) -> None:
    publish_prices(LUNCH_PAID)
    MethodIssue.objects.all().delete()


def email_off(plant: Morning) -> None:
    publish_prices(LUNCH_PAID)
    plant.configure(REGISTERED, enabled=False)


def suspended(plant: Morning) -> None:
    publish_prices(LUNCH_PAID)
    Region.objects.filter(pk=plant.system.region.pk).update(status=RegionStatus.SUSPENDED)


def another_market(plant: Morning) -> None:
    publish_prices(LUNCH_PAID)
    Region.objects.filter(pk=plant.system.region.pk).update(timezone="Europe/Berlin")


def stopped_without_an_end(plant: Morning) -> None:
    publish_prices(LUNCH_PAID)
    plant.outage(at("13:00"))


def stop_already_planned(plant: Morning) -> None:
    publish_prices(LUNCH_PAID)
    plan_stop(plant, "13:00", (8, 18), kind="maintenance")


def two_of_the_hours_already_planned(plant: Morning) -> None:
    publish_prices(LUNCH_PAID)
    plan_stop(plant, "13:00", (13, 15), kind="maintenance")


def shorter_stop_for_the_price(plant: Morning) -> None:
    publish_prices(PRODUCING)
    plan_stop(plant, "14:03", (12, 14))


def shorter_stop_proposed_for_the_price(plant: Morning) -> None:
    publish_prices(PRODUCING)
    propose_stop(plant, "14:03", (12, 14))


def record_from(plant: Morning, first_day: date, **facts: Any) -> None:
    row = asked_plants().get(pk=plant.facts.plant_id)
    regime = plant_regime(row)
    assert regime is not None
    revision, rows = regime
    record_regime(
        row,
        (*rows, replace(rows[-1], entry=rows[-1].entry + 1, first_day=first_day, **facts)),
        actor=plant.system.member,
        origin=RegimeOrigin.WORKSPACE,
        revision=revision + 1,
        recorded_at=REGISTERED,
    )


def unlicensed_from_tomorrow(plant: Morning) -> None:
    publish_prices(LUNCH_PAID)
    record_from(
        plant,
        TOMORROW,
        licence_kind=LicenceKind.UNLICENSED,
        seller=SellerKind.INCUMBENT_SUPPLIER,
        scheme=SchemeKind.UNLICENSED_PURCHASE,
    )


def contract_price_from_tomorrow(plant: Morning) -> None:
    publish_prices(LUNCH_PAID)
    record_from(plant, TODAY, scheme=SchemeKind.MARKET)
    record_from(plant, TOMORROW, scheme=SchemeKind.YEKA)


def yekdem_through_tomorrow(plant: Morning) -> None:
    publish_prices(LUNCH_PAID)
    record_from(plant, TODAY, scheme=SchemeKind.YEKDEM, scheme_ends_on=TOMORROW)


def restored_after_the_prices(plant: Morning) -> None:
    publish_prices(LUNCH_PAID)
    RestoreHold.objects.create(
        archive="archive",
        recovery=uuid4(),
        held_since=at("14:03"),
        restored_at=at("14:03"),
        archive_last_mail_id=0,
        lifted_at=at("14:04"),
        lifted_by=plant.system.member,
        suppress_through=at("14:03"),
    )


@pytest.mark.parametrize(
    "prepare",
    [
        seven_hours_at_night,
        six_hours,
        some_prices_missing,
        six_hours_beside_negative_prices,
        corrected_before_the_question,
        no_forecast,
        email_off,
        suspended,
        another_market,
        stopped_without_an_end,
        stop_already_planned,
        two_of_the_hours_already_planned,
        shorter_stop_for_the_price,
        shorter_stop_proposed_for_the_price,
        unlicensed_from_tomorrow,
        contract_price_from_tomorrow,
        yekdem_through_tomorrow,
        restored_after_the_prices,
    ],
)
def test_nobody_is_asked_without_a_decision_to_make(
    plant: Morning, prepare: Callable[[Morning], None]
) -> None:
    prepare(plant)
    assert ask(plant, "14:05") == 0
    assert not OutboundMail.objects.exists()


@pytest.mark.parametrize("scheme", [SchemeKind.YEKDEM, SchemeKind.YEKA])
def test_the_page_asks_no_plant_at_a_fixed_price(plant: Morning, scheme: SchemeKind) -> None:
    publish_prices(LUNCH_PAID)
    record_from(plant, TODAY, scheme=scheme)
    assert question(plant, "14:05") is None


def test_a_plant_whose_market_price_begins_tomorrow_is_asked(plant: Morning) -> None:
    publish_prices(LUNCH_PAID)
    record_from(plant, TODAY, scheme=SchemeKind.YEKDEM)
    record_from(plant, TOMORROW, scheme=SchemeKind.MARKET)
    assert ask(plant, "14:05") == 1


def test_a_plant_whose_fixed_price_ends_today_is_asked(plant: Morning) -> None:
    publish_prices(LUNCH_PAID)
    record_from(plant, TODAY, scheme=SchemeKind.YEKDEM, scheme_ends_on=TODAY)
    assert ask(plant, "14:05") == 1


@pytest.mark.parametrize("scheme", [None, SchemeKind.OTHER])
def test_a_plant_whose_price_is_not_known_is_asked(
    plant: Morning, scheme: SchemeKind | None
) -> None:
    publish_prices(LUNCH_PAID)
    record_from(plant, TODAY, scheme=scheme)
    assert ask(plant, "14:05") == 1


def test_prices_that_arrive_after_three_ask_nothing_by_email(plant: Morning) -> None:
    publish_prices(LUNCH_PAID)
    assert ask(plant, "15:00") == 0
    assert not OutboundMail.objects.exists()


def test_the_page_asks_until_the_plan_is_filed(plant: Morning) -> None:
    publish_prices(LUNCH_PAID)
    assert question(plant, "13:59") is None
    assert question(plant, "15:29") is not None
    assert question(plant, "15:30") is None


def test_a_mail_service_that_returns_after_three_sends_nothing(
    plant: Morning, monkeypatch: pytest.MonkeyPatch
) -> None:
    publish_prices(LUNCH_PAID)

    def unreachable(*_args: Any, **_kwargs: Any) -> None:
        raise NotSentError

    with monkeypatch.context() as down:
        down.setattr(outbox, "send", unreachable)
        assert ask(plant, "14:58") == 0
    [waiting] = OutboundMail.objects.all()
    assert waiting.status == "retry"

    assert ask(plant, "15:01") == 0
    waiting.refresh_from_db()
    assert (waiting.status, waiting.last_error) == ("skipped", "expired")
    assert mail.outbox == []


def test_a_stop_entered_before_the_email_leaves_answers_it(plant: Morning) -> None:
    publish_prices(LUNCH_PAID)
    plant.at(at("14:05"))
    ask_about_zero_prices(at("14:05"))
    plan_stop(plant, "14:05", (9, 12), (13, 18))

    assert deliver_mail(at("14:06")) == 0
    assert OutboundMail.objects.get().last_error == "subject_unavailable"


def test_a_fixed_price_recorded_before_the_email_leaves_ends_it(plant: Morning) -> None:
    publish_prices(LUNCH_PAID)
    plant.at(at("14:05"))
    ask_about_zero_prices(at("14:05"))
    record_from(plant, TOMORROW, scheme=SchemeKind.YEKDEM)

    assert deliver_mail(at("14:06")) == 0
    assert OutboundMail.objects.get().last_error == "subject_unavailable"


def test_a_price_stop_at_other_hours_is_no_answer(plant: Morning) -> None:
    publish_prices({*range(2, 4), *LUNCH_PAID})
    plan_stop(plant, "14:03", (2, 4))
    assert ask(plant, "14:05") == 1


@pytest.mark.parametrize(
    ("period", "kind"), [((2, 4), "price"), ((9, 12), "maintenance")], ids=["night", "maintenance"]
)
def test_a_proposal_that_is_no_price_stop_of_these_hours_is_no_answer(
    plant: Morning, period: tuple[int, int], kind: str
) -> None:
    publish_prices({*range(2, 4), *LUNCH_PAID})
    propose_stop(plant, "14:03", period, kind)
    assert ask(plant, "14:05") == 1


def test_a_withdrawn_proposal_leaves_the_question_open(plant: Morning) -> None:
    publish_prices(LUNCH_PAID)
    request = propose_stop(plant, "14:03", (9, 12))
    assert question(plant, "14:04") is None
    withdraw_request(Member(viewer(plant)), plant.system.tenant.pk, request.pk)
    assert question(plant, "14:05") is not None


def test_a_question_that_ended_unsent_returns_with_its_prices(plant: Morning) -> None:
    publish_prices(LUNCH_PAID)
    plant.at(at("14:05"))
    ask_about_zero_prices(at("14:05"))
    publish_prices((), publication=2)
    assert deliver_mail(at("14:06")) == 0
    assert OutboundMail.objects.get().status == "skipped"

    publish_prices(LUNCH_PAID, publication=3)
    assert ask(plant, "14:10") == 1
    assert ask(plant, "14:11") == 0


def test_a_recipient_removed_before_the_email_leaves_gets_none(plant: Morning) -> None:
    plant.configure(REGISTERED, addresses=(ALICE, BOB))
    publish_prices(LUNCH_PAID)
    ask_about_zero_prices(at("14:05"))
    plant.configure(at("14:05"), addresses=(ALICE,))
    assert deliver_mail(at("14:06")) == 1
    assert [message.to for message in mail.outbox] == [[ALICE]]


def test_forecast_email_turned_off_during_the_check_asks_nobody(
    plant: Morning, monkeypatch: pytest.MonkeyPatch
) -> None:
    publish_prices(LUNCH_PAID)

    def turned_off_meanwhile(row: Plant, now: datetime, *, by_mail: bool) -> ZeroPriceHours | None:
        hours = zero_price_hours(row, now, by_mail=by_mail)
        assert hours is not None
        plant.configure(REGISTERED, enabled=False)
        return hours

    monkeypatch.setattr(zero_price_schedule, "zero_price_hours", turned_off_meanwhile)
    assert ask(plant, "14:05") == 0
    assert not OutboundMail.objects.exists()


def test_a_provisional_forecast_asks_on_the_page_and_not_by_email(plant: Morning) -> None:
    stored_again(
        publish_forecast(plant, at("13:00")),
        version="open-blend-v5",
        diagnostics={"method": {"record_days": 13}},
    )
    publish_prices(LUNCH_PAID)

    assert ask(plant, "14:05") == 0

    row = plant.system.region.plant_set.get()
    assert zero_price_hours(row, at("14:05")) is not None
    assert zero_price_hours(row, at("14:05"), by_mail=True) is None


def test_a_test_workspace_asks_only_platform_administrators(plant: Morning) -> None:
    Tenant.objects.filter(pk=plant.system.tenant.pk).update(is_internal=True)
    publish_prices(LUNCH_PAID)
    assert ask(plant, "14:05") == 0
    assert not OutboundMail.objects.exists()


def test_a_list_over_the_recipient_limit_is_not_asked(plant: Morning) -> None:
    plant.configure(REGISTERED, addresses=(ALICE, BOB))
    NotificationSettings.objects.update_or_create(pk=1, defaults={"max_recipients": 1})
    publish_prices(LUNCH_PAID)
    assert ask(plant, "14:05") == 0
    assert not OutboundMail.objects.exists()


@pytest.mark.parametrize("language", ["en", "tr"])
def test_an_updated_forecast_due_within_a_quarter_of_an_hour_asks_too(
    plant: Morning, language: str
) -> None:
    plant.configure(REGISTERED, language=language)
    plant.sent()
    publish_forecast(plant, at("14:00"), 60)
    publish_prices(LUNCH_PAID)
    update = plant.update(at("14:03"), "plan")
    assert ask(plant, "14:03") == 0

    due = update.available_at
    plant.at(due)
    assert process_notification(update.pk, due)
    message = mail.outbox[-1]
    assert isinstance(message, EmailMultiAlternatives)
    wanted = (
        ["The price is zero tomorrow 09:00", "480.00 MWh is expected.", "Add planned outage:"]
        if language == "en"
        else ["saatlerinde fiyat sıfır; 480,00 MWh", "Planlı kesinti ekle:"]  # noqa: RUF001 -- Turkish copy.
    )
    for text in wanted:
        assert text in message.body
    assert f"/outages/#stop-hours-{TOMORROW}" in str(message.alternatives[0][0])

    assert ask(plant, "14:40") == 0
    assert not OutboundMail.objects.exists()


def test_yesterdays_stop_and_the_zero_price_are_asked_about_each_with_its_own_link(
    plant: Morning,
) -> None:
    today = at("00:00")
    plant.outage(today - 12 * HOUR, since=today - 14 * HOUR, until=today)
    plant.sent()
    publish_forecast(plant, at("14:00"), 60)
    publish_prices(LUNCH_PAID)
    update = plant.update(at("14:03"), "plan")
    client = Client()
    client.force_login(plant.system.member)

    listed = client.get(f"{api_root(plant)}/outages/").json()
    assert [row["open_loss_question"] for row in listed["results"]] == ["ran_over"]
    assert len(listed["zero_price_hours"]["periods"]) == 2

    plant.at(update.available_at)
    assert process_notification(update.pk, update.available_at)
    regular, updated = (str(message.body) for message in mail.outbox)
    still_stopped = "Still stopped?"
    assert still_stopped in regular
    assert "/outages/" in regular
    assert "stop-hours" not in regular
    assert still_stopped not in updated
    assert f"/outages/#stop-hours-{TOMORROW}" in updated


def update_with_the_question_not_sent(
    plant: Morning, monkeypatch: pytest.MonkeyPatch, clock: str
) -> NotificationDelivery:
    """An updated forecast composed with the question, whose first attempt fails at `clock`."""
    plant.sent()
    publish_forecast(plant, at(clock) - QUIET_PERIOD, 60)
    publish_prices(LUNCH_PAID)
    update = plant.update(at(clock) - QUIET_PERIOD, "plan")

    def unreachable(*_args: Any, **_kwargs: Any) -> None:
        raise NotSentError

    plant.at(at(clock))
    with monkeypatch.context() as down:
        down.setattr(jobs, "send", unreachable)
        assert not process_notification(update.pk, at(clock))
    update.refresh_from_db()
    assert update.status == "retry"
    assert update.prepared_message is not None
    assert update.prepared_message["report_context"]["zero_price_hours"]["energy_mwh"] == 480
    return update


def test_an_update_the_mail_service_refused_still_asks_itself(
    plant: Morning, monkeypatch: pytest.MonkeyPatch
) -> None:
    update = update_with_the_question_not_sent(plant, monkeypatch, "14:30")
    assert ask(plant, "14:30") == 0
    plant.at(update.available_at)
    assert process_notification(update.pk, update.available_at)
    assert "stop-hours" in mail.outbox[-1].body


def test_an_update_that_cannot_be_prepared_leaves_the_question_its_own_email(
    plant: Morning, monkeypatch: pytest.MonkeyPatch
) -> None:
    plant.sent()
    publish_forecast(plant, at("14:00"), 60)
    publish_prices(LUNCH_PAID)
    update = plant.update(at("14:00"), "plan")

    def damaged(*_: object) -> None:
        raise ValueError

    plant.at(at("14:15"))
    with monkeypatch.context() as fault:
        fault.setattr(jobs, "prepare_delivery", damaged)
        assert not process_notification(update.pk, at("14:15"))
    assert ask(plant, "14:15") == 1
    assert "zero" in mail.outbox[-1].subject

    update.refresh_from_db()
    plant.at(update.available_at)
    assert process_notification(update.pk, update.available_at)
    assert "stop-hours" not in mail.outbox[-1].body


def test_an_updated_forecast_asks_about_the_energy_of_the_hours_it_lists(
    plant: Morning, monkeypatch: pytest.MonkeyPatch
) -> None:
    waiting = update_with_the_question_not_sent(plant, monkeypatch, "14:30")
    publish_forecast(plant, at("14:31"), 70, hourly_rise=1)
    update = plant.update(at("14:31"), "plan")
    assert update.pk == waiting.pk
    plant.at(update.available_at)
    assert process_notification(update.pk, update.available_at)
    body = str(mail.outbox[-1].body)
    listed = listed_hours(body)
    assert listed == {hour: 70 + hour for hour in PRODUCING}
    assert asked_energy(body) == sum(listed[hour] for hour in LUNCH_PAID)


def test_an_updated_forecast_sent_after_three_no_longer_asks(
    plant: Morning, monkeypatch: pytest.MonkeyPatch
) -> None:
    update = update_with_the_question_not_sent(plant, monkeypatch, "14:58")
    late = max(update.available_at, at("15:01"))
    plant.at(late)
    assert process_notification(update.pk, late)
    assert "60.00 MWh" in mail.outbox[-1].body
    assert "stop-hours" not in mail.outbox[-1].body


def test_an_updated_forecast_drops_the_question_once_a_fixed_price_is_recorded(
    plant: Morning, monkeypatch: pytest.MonkeyPatch
) -> None:
    update = update_with_the_question_not_sent(plant, monkeypatch, "14:30")
    record_from(plant, TOMORROW, scheme=SchemeKind.YEKDEM)
    plant.at(update.available_at)
    assert process_notification(update.pk, update.available_at)
    assert "60.00 MWh" in mail.outbox[-1].body
    assert "stop-hours" not in mail.outbox[-1].body


def test_an_updated_forecast_asks_by_the_corrected_prices(
    plant: Morning, monkeypatch: pytest.MonkeyPatch
) -> None:
    update = update_with_the_question_not_sent(plant, monkeypatch, "14:30")
    publish_prices(range(9, 17), publication=2)
    plant.at(update.available_at)
    assert process_notification(update.pk, update.available_at)
    assert "09:00\u201317:00" in mail.outbox[-1].body


def test_a_recipient_the_updated_forecast_misses_is_asked_by_email(plant: Morning) -> None:
    plant.sent()
    plant.configure(at("13:00"), addresses=(ALICE, BOB))
    publish_forecast(plant, at("14:00"), 60)
    publish_prices(LUNCH_PAID)
    update = plant.update(at("14:03"), "plan")

    assert ask(plant, "14:03") == 1
    assert mail.outbox[-1].to == [BOB]

    plant.at(update.available_at)
    assert process_notification(update.pk, update.available_at)
    assert mail.outbox[-1].recipients() == [ALICE]
    assert "stop-hours" in mail.outbox[-1].body
    assert ask(plant, "14:40") == 0


def test_an_update_no_longer_needed_leaves_the_question_its_own_email(plant: Morning) -> None:
    plant.sent()
    publish_forecast(plant, at("14:00"), 60)
    publish_prices(LUNCH_PAID)
    plant.update(at("14:03"), "plan")
    assert ask(plant, "14:03") == 0
    publish_forecast(plant, at("14:10"))
    update = plant.update(at("14:12"), "plan")
    assert update.update_decision_reason == "no_longer_material"
    assert ask(plant, "14:12") == 1


def test_the_regular_email_never_asks_however_late_it_leaves(plant: Morning) -> None:
    regular = plant.regular()
    publish_prices(LUNCH_PAID)
    plant.at(at("14:05"))
    assert process_notification(regular.pk, at("14:05"))
    assert "50.00 MWh" in mail.outbox[-1].body
    assert "stop-hours" not in mail.outbox[-1].body
    assert ask(plant, "14:05") == 1


def test_the_day_brings_one_regular_email_and_one_question(plant: Morning) -> None:
    publish_prices(LUNCH_PAID)
    broker = StubBroker()
    actors = REMINDER.make_actor(broker), OUTBOUND_MAIL.make_actor(broker)
    try:
        for clock in ("08:59", "09:00", "09:45", "13:59", "14:05", "14:20", "14:59", "15:10"):
            moment = at(clock)
            plant.at(moment)
            dispatch_notifications(*actors, moment)
            for delivery in NotificationDelivery.objects.filter(status="pending"):
                assert delivery.scheduled_for == at("09:00")
                assert process_notification(delivery.pk, moment)
            deliver_mail(moment)
    finally:
        broker.close()
    assert ["zero" in message.subject for message in mail.outbox] == [False, True]


def test_an_update_due_after_three_leaves_the_question_its_own_email(plant: Morning) -> None:
    plant.sent()
    publish_forecast(plant, at("14:50"), 60)
    publish_prices(LUNCH_PAID)
    plant.update(at("14:52"), "plan")
    assert ask(plant, "14:52") == 1


def test_an_updated_forecast_after_the_question_does_not_repeat_it(plant: Morning) -> None:
    plant.sent()
    publish_prices(LUNCH_PAID)
    assert ask(plant, "14:05") == 1
    publish_forecast(plant, at("14:10"), 60)
    update = plant.update(at("14:12"), "plan")
    due = update.available_at
    plant.at(due)
    assert process_notification(update.pk, due)
    assert "stop-hours" not in mail.outbox[-1].body


def test_a_further_update_does_not_repeat_the_question_of_the_first(plant: Morning) -> None:
    plant.sent()
    publish_forecast(plant, at("14:00"), 60)
    publish_prices(LUNCH_PAID)
    first = plant.update(at("14:02"), "plan")
    plant.at(first.available_at)
    assert process_notification(first.pk, first.available_at)
    assert "stop-hours" in mail.outbox[-1].body
    plan_stop(plant, "14:20", (12, 13), kind="maintenance")
    plant.at(at("14:21"))
    enqueue_due(at("14:21"))
    second = NotificationDelivery.objects.latest("pk")
    assert second.predecessor_id == first.pk
    plant.at(second.available_at)
    enqueue_due(second.available_at)

    assert process_notification(second.pk, second.available_at)

    assert second.available_at < at("15:00")
    assert "stop-hours" not in mail.outbox[-1].body


def test_a_saved_answer_gives_the_announced_total_and_closes_the_question(
    plant: Morning,
) -> None:
    publish_prices(LUNCH_PAID)
    plant.at(at("14:10"))
    client = Client()
    client.force_login(plant.system.member)
    root = api_root(plant)
    asked = client.get(f"{root}/outages/").json()["zero_price_hours"]
    first, second = asked["periods"]
    assert (datetime.fromisoformat(first["starts_at"]) - MIDNIGHT) / HOUR == 9
    assert (datetime.fromisoformat(second["starts_at"]) - MIDNIGHT) / HOUR == 13
    assert asked["energy_mwh"] == 400
    offered = question(plant, "14:10")
    assert offered is not None

    saved = client.post(
        f"{root}/outages/",
        {
            "kind": "price",
            "title": "",
            "effect": "plant_stopped",
            **first,
            "further_periods": [second],
        },
        content_type="application/json",
    )
    assert saved.status_code == 201, saved.json()

    assert "zero_price_hours" not in client.get(f"{root}/outages/").json()
    forecast = client.get(f"{root}/forecast/", {"date": TOMORROW.isoformat()}).json()
    total = forecast["outage_scenario"]["result"]["energy_mwh"]
    assert total == pytest.approx(offered.total_mwh - offered.energy_mwh)
    with pytest.raises(DomainError, match="starts on 11 November 09:00 covers part"):
        plan_stop(plant, "14:11", (9, 12), (13, 18))


def test_a_damaged_forecast_asks_nothing_and_keeps_the_outage_list(plant: Morning) -> None:
    publish_prices(LUNCH_PAID)
    row = MethodIssue.objects.get()
    assert row.payloads
    stored_again(row, payloads={"60": {**row.payloads["60"], "limit_mw": -1.0}})
    assert question(plant, "14:05") is None


def test_the_dispatcher_asks_after_the_forecast_emails(plant: Morning) -> None:
    publish_prices(LUNCH_PAID)
    plant.sent()
    plant.at(at("14:05"))
    broker = StubBroker()
    try:
        dispatch_notifications(
            REMINDER.make_actor(broker), OUTBOUND_MAIL.make_actor(broker), at("14:05")
        )
    finally:
        broker.close()
    assert OutboundMail.objects.get().kind == "zero_price_hours"
