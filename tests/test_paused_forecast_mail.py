"""Who a forecast email leaves for while an address is paused: decided as it leaves, not before."""

from collections.abc import Callable
from datetime import time, timedelta

import pytest
from django.core.mail import EmailMultiAlternatives
from django.test import Client

from pyracast.accounts.authorization import Member
from pyracast.mail.errors import NotSentError
from pyracast.notifications.jobs import LEASE_DURATION, process_notification
from pyracast.notifications.mail_returns import sent_to
from pyracast.notifications.models import (
    NotificationDelivery,
    NotificationDeliveryError,
    NotificationDeliveryStatus,
    ReminderSchedule,
    UnreachableAddress,
    UnreachableEnding,
)
from pyracast.notifications.unreachable import close_entries
from pyracast.notifications.unreachable_decisions import Decision, decide
from tests.support.domain import NOW, System
from tests.support.forecast_mail_stop import STOP, confirmed_post, stop_token
from tests.support.forecast_replay import HOUR
from tests.support.mail_returns import (
    another_plant,
    came_back,
    entry_of,
    envelope,
    leave,
    mailed_system,
    paused,
    sent_on_day,
)
from tests.support.notification_transmission import OpeningBackend, replying
from tests.support.notifications import (
    SLOT,
    queue_forecast_slot,
    reminder_schedule_payload,
    save_forecast_schedule,
)
from tests.support.updated_forecast_mail import CHANGE, SALE, Morning, mail_schedule
from tests.support.updated_forecast_mail import morning as morning

pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])

LEFT = "left@firm.example"
PLANNER = "planner@works.example"
NEWCOMER = "newcomer@firm.example"


def works_again(system: System, schedule: ReminderSchedule) -> None:
    now = SLOT + timedelta(days=1, hours=2)
    decide(Member(system.member), system.tenant.pk, entry_of(LEFT).pk, Decision.WORKS, now)


def works_again_and_the_other_is_removed(system: System, schedule: ReminderSchedule) -> None:
    works_again(system, schedule)
    save_forecast_schedule(system, [LEFT])


def works_again_and_the_other_is_paused(system: System, schedule: ReminderSchedule) -> None:
    works_again(system, schedule)
    for delivery in NotificationDelivery.objects.filter(schedule=schedule, status="sent"):
        came_back(system.admin, delivery, PLANNER)


def the_other_is_removed(system: System, schedule: ReminderSchedule) -> None:
    save_forecast_schedule(system, [LEFT])


def leave_as_it_opens(delivery: NotificationDelivery, change: Callable[[], None]) -> set[str]:
    with replying(lambda _: None) as sent:
        OpeningBackend.action = change
        assert process_notification(delivery.pk, delivery.available_at)
    (message,) = sent
    return envelope(message)


def leave_after_a_crash(delivery: NotificationDelivery, change: Callable[[], None]) -> set[str]:
    """The worker dies before anything left; the mail's next worker finds the changed list."""

    def dies() -> None:
        raise KeyboardInterrupt

    with replying(lambda _: None):
        OpeningBackend.action = dies
        with pytest.raises(KeyboardInterrupt):
            process_notification(delivery.pk, delivery.available_at)
    change()
    lease_over = delivery.available_at + LEASE_DURATION + timedelta(minutes=1)
    assert not process_notification(delivery.pk, lease_over)
    return leave(delivery)


def leave_later(delivery: NotificationDelivery, change: Callable[[], None]) -> set[str]:
    change()
    return leave(delivery)


@pytest.mark.parametrize("leaving", [leave_later, leave_as_it_opens, leave_after_a_crash])
@pytest.mark.parametrize(
    ("change", "readers"),
    [
        (works_again, {LEFT, PLANNER}),
        (works_again_and_the_other_is_removed, {LEFT}),
        (works_again_and_the_other_is_paused, {LEFT}),
        (the_other_is_removed, {LEFT}),
    ],
)
def test_a_written_email_reaches_whoever_the_list_still_has(
    leaving: Callable[[NotificationDelivery, Callable[[], None]], set[str]],
    change: Callable[[System, ReminderSchedule], None],
    readers: set[str],
) -> None:
    system = mailed_system()
    schedule = save_forecast_schedule(system, [LEFT, PLANNER])
    for day in range(2):
        came_back(system.admin, sent_on_day(schedule, day), LEFT)
    written = queue_forecast_slot(schedule, 2)
    assert leaving(written, lambda: change(system, schedule)) == readers


@pytest.mark.parametrize("removed_before", ["sale", "plan"])
@pytest.mark.parametrize("answers", [True, False])
def test_both_updates_reach_whoever_is_left(
    morning: Morning, answers: bool, removed_before: str
) -> None:
    morning.configure(NOW, addresses=(LEFT, PLANNER))
    morning.publish(SLOT - HOUR)
    entry = paused(morning.system, LEFT)
    assert leave(morning.regular()) == {PLANNER}
    if answers:
        close_entries([entry], UnreachableEnding.WORKS, SLOT + HOUR / 2)

    def updated(gate: str, power: float) -> set[str]:
        at = {"sale": CHANGE, "plan": SALE + HOUR}[gate]
        if removed_before == gate:
            morning.configure(at - timedelta(minutes=1), addresses=(LEFT, NEWCOMER))
        morning.publish(at, power)
        return leave(morning.update(at, gate))

    until_removed = {LEFT, PLANNER} if answers else {PLANNER}
    assert updated("sale", 45) == ({LEFT} if removed_before == "sale" else until_removed)
    assert updated("plan", 30) == {LEFT}


def test_an_update_leaves_an_address_out_that_was_paused_after_it_was_written(
    morning: Morning,
) -> None:
    morning.configure(NOW, addresses=(LEFT, PLANNER))
    update = morning.change()
    paused(morning.system, LEFT)
    assert leave(update) == {PLANNER}


def test_an_email_that_leaves_on_saving_looks_at_the_pauses_as_it_leaves() -> None:
    system = mailed_system()
    entry = paused(system, LEFT)
    mail_schedule(system, SLOT - HOUR, addresses=(LEFT, PLANNER), send_time=time(18))
    mail_schedule(system, SLOT + HOUR, addresses=(LEFT, PLANNER), send_time=time(9))
    delivery = NotificationDelivery.objects.get()
    close_entries([entry], UnreachableEnding.WORKS, SLOT + HOUR)
    assert leave(delivery) == {LEFT, PLANNER}


def refused(_: object) -> None:
    raise NotSentError()


def test_the_next_attempt_of_a_refused_email_looks_at_the_pauses_again() -> None:
    system = mailed_system()
    schedule = save_forecast_schedule(system, [LEFT, PLANNER])
    entry = paused(system, LEFT)
    delivery = queue_forecast_slot(schedule, 0)
    with replying(refused):
        assert not process_notification(delivery.pk, delivery.available_at)
    close_entries([entry], UnreachableEnding.WORKS, SLOT)
    assert leave(delivery) == {LEFT, PLANNER}


def test_an_email_whose_list_was_emptied_says_so() -> None:
    system = mailed_system()
    schedule = save_forecast_schedule(system, [LEFT, PLANNER])
    paused(system, LEFT)
    delivery = queue_forecast_slot(schedule, 0)
    save_forecast_schedule(system, [NEWCOMER])
    assert not process_notification(delivery.pk, delivery.available_at)
    delivery.refresh_from_db()
    assert (delivery.status, delivery.last_error) == (
        NotificationDeliveryStatus.SKIPPED,
        NotificationDeliveryError.NO_RECIPIENTS,
    )


def test_an_address_left_out_counts_nowhere_as_a_reader_of_that_email() -> None:
    system = mailed_system()
    schedule = save_forecast_schedule(system, [LEFT, PLANNER])
    paused(system, LEFT)
    delivery = queue_forecast_slot(schedule, 0)
    with replying(lambda _: None) as sent:
        assert process_notification(delivery.pk, delivery.available_at)
    (shown, *_) = reminder_schedule_payload(schedule, SLOT + HOUR)["deliveries"]
    assert (shown["recipient_count"], shown["recipients"]) == (1, [PLANNER])
    assert [role["address"] for role in shown["recipient_roles"]] == [PLANNER]
    assert sent_to(LEFT, SLOT + HOUR) == []
    assert [found.delivery for found in sent_to(PLANNER, SLOT + HOUR)] == [delivery]

    (message,) = sent
    assert isinstance(message, EmailMultiAlternatives)
    client = Client(enforce_csrf_checks=True)
    assert confirmed_post(client, STOP, {"token": stop_token(message)}) == 204
    schedule.refresh_from_db()
    assert schedule.stopped_recipients == [PLANNER]


def test_a_pause_in_one_workspace_leaves_the_same_address_alone_in_another() -> None:
    system, other = mailed_system(), mailed_system("other-")
    paused(other, LEFT)
    close_entries([paused(system, PLANNER)], UnreachableEnding.WORKS, SLOT)
    schedule = save_forecast_schedule(another_plant(system), [LEFT, PLANNER])
    assert leave(queue_forecast_slot(schedule, 0)) == {LEFT, PLANNER}
    assert UnreachableAddress.objects.count() == 2
