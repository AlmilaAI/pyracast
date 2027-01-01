from datetime import time, timedelta

import pytest
from django.template.loader import render_to_string

from pyracast.accounts.authorization import Platform
from pyracast.accounts.language import save_user_language
from pyracast.accounts.models import (
    Membership,
    OutboundMail,
    OutboundMailError,
    OutboundMailKind,
    OutboundMailStatus,
)
from pyracast.accounts.operations import reassign_workspace_admin, set_workspace_designation
from pyracast.mail.errors import NotSentError
from pyracast.notifications.mail_returns import close_as_mistake
from pyracast.notifications.models import NotificationDelivery, ReturnKind, UnreachableAddress
from pyracast.notifications.outbox import send_outbound_mail
from pyracast.notifications.unreachable_decisions import code_typed
from pyracast.outreach.models import Contact
from pyracast.outreach.waiting import Task, WaitingLine, waiting_lines
from tests.support.domain import NOW, System
from tests.support.mail_returns import (
    another_plant,
    came_back,
    cards,
    decide_over_http,
    entry_of,
    leave,
    mailed_system,
    sent_on_day,
    told,
    waiting_notice,
)
from tests.support.notification_groups import member
from tests.support.notification_transmission import replying
from tests.support.notifications import SLOT, save_forecast_schedule
from tests.support.updated_forecast_mail import ALICE, BOB, CHANGE, Morning
from tests.support.updated_forecast_mail import morning as morning

pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])

LEFT = "left@firm.example"
ADVISER = "adviser@adviser.example"
READER = "reader@reader.example"


def notices() -> int:
    return OutboundMail.objects.filter(kind=OutboundMailKind.ADDRESS_UNREACHABLE).count()


def administrator_line(system: System) -> WaitingLine | None:
    entry = UnreachableAddress.objects.order_by("-pk").first()
    assert entry is not None
    found = [line for line in waiting_lines(entry.opened_at) if line.task == Task.ADMINISTRATOR]
    assert all(line.tenant == system.tenant for line in found)
    return found[0] if found else None


def test_the_administrator_is_told_once_of_a_member_who_may_have_left() -> None:
    system = mailed_system()
    member(system, LEFT)
    schedule = save_forecast_schedule(system, [READER], include=True)
    first = sent_on_day(schedule, 0)
    now = came_back(system.admin, first, LEFT)
    notice = waiting_notice()
    assert notice is not None
    assert (notice.recipient, notice.available_at) == ("", now + timedelta(minutes=10))
    message = told()
    assert message.to == [system.member.email]
    assert message.subject == "The forecast email did not reach a recipient"
    assert f"On 10 November the receiving server answered that {LEFT} does not exist." in (
        message.body
    )
    assert "can still open your workspace" in message.body
    assert "The other recipients keep receiving the forecast." in message.body
    assert f"/app/w/{system.tenant.pk}/members/" in message.body

    came_back(system.admin, sent_on_day(schedule, 1), LEFT)
    assert notices() == 1


def test_the_turkish_mail_names_a_typed_address_and_the_plant_without_readers() -> None:
    system = mailed_system()
    save_user_language(system.member, "tr")
    schedule = save_forecast_schedule(system, [ADVISER])
    came_back(system.admin, sent_on_day(schedule, 0), ADVISER)
    message = told()
    assert message.subject == "Tahmin e-postası bir alıcıya ulaşmadı"  # noqa: RUF001 -- Turkish copy.
    assert f"Karşı sunucu 10 Kasım günü {ADVISER} adresinde bir posta kutusu" in message.body  # noqa: RUF001 -- Turkish copy.
    assert "Artık kullanılmıyorsa tahmin listesinden çıkarın." in message.body  # noqa: RUF001 -- Turkish copy.
    assert f"{system.region.name} tahmini şu anda kimseye ulaşmıyor." in message.body  # noqa: RUF001 -- Turkish copy.


def test_one_mail_names_all_and_the_next_one_waits_for_the_next_day() -> None:
    system = mailed_system()
    member(system, LEFT)
    schedule = save_forecast_schedule(system, [ADVISER, READER], include=True)
    other = save_forecast_schedule(another_plant(system), [READER, "late@late.example"])
    first, second = sent_on_day(schedule, 0), sent_on_day(other, 0)
    came_back(system.admin, first, LEFT)
    came_back(system.admin, first, ADVISER)
    assert notices() == 1
    message = told()
    assert message.subject == "The forecast email did not reach 2 recipients"
    assert f"{LEFT}: This person can still open" in message.body
    assert f"{ADVISER}: If the address is no longer used" in message.body

    now = came_back(system.admin, second, "late@late.example", after=timedelta(hours=3))
    notice = waiting_notice()
    assert notice is not None
    assert notice.available_at.date() == (now + timedelta(days=1)).date()
    came_back(system.admin, first, READER, after=timedelta(hours=4))
    assert notices() == 2
    message = told()
    assert LEFT not in message.body
    assert "late@late.example" in message.body
    assert READER in message.body


def test_a_silent_domain_is_told_as_one() -> None:
    system = mailed_system()
    member(system, LEFT)
    schedule = save_forecast_schedule(system, [LEFT, "planner@firm.example", ADVISER])
    delivery = sent_on_day(schedule, 0)
    came_back(system.admin, delivery, LEFT)
    came_back(system.admin, delivery, "planner@firm.example")
    message = told()
    assert message.subject == "No email reaches firm.example"
    assert "Ask your IT team." in message.body
    assert "remove" not in message.body.lower()
    assert UnreachableAddress.objects.filter(told_at=None).count() == 0


def test_a_mail_that_did_not_leave_is_written_again_with_the_same_news() -> None:
    system = mailed_system()
    schedule = save_forecast_schedule(system, [ADVISER, READER])
    came_back(system.admin, sent_on_day(schedule, 0), ADVISER)
    notice = waiting_notice()
    assert notice is not None

    def unsent(_: object) -> None:
        raise NotSentError()

    with replying(unsent):
        assert not send_outbound_mail(notice.pk, notice.available_at)
    assert entry_of(ADVISER).told_at is None
    assert ADVISER in told().body
    assert entry_of(ADVISER).told_at is not None


def test_a_matter_ended_before_the_mail_leaves_is_not_told() -> None:
    system = mailed_system()
    schedule = save_forecast_schedule(system, [ADVISER, READER])
    came_back(system.admin, sent_on_day(schedule, 0), ADVISER)
    (card,) = cards(system)
    assert decide_over_http(system, card["id"], "works").status_code == 204
    notice = waiting_notice()
    assert notice is not None
    assert not send_outbound_mail(notice.pk, notice.available_at)
    notice.refresh_from_db()
    assert (notice.status, notice.last_error) == (
        OutboundMailStatus.SKIPPED,
        OutboundMailError.SUBJECT_UNAVAILABLE,
    )


def test_nobody_is_told_of_a_refusal_a_full_mailbox_or_our_own_workspace() -> None:
    system = mailed_system()
    schedule = save_forecast_schedule(system, [ADVISER, READER])
    first = sent_on_day(schedule, 0)
    came_back(system.admin, first, ADVISER, ReturnKind.REFUSED)
    came_back(system.admin, first, READER, ReturnKind.FULL)
    assert notices() == 0
    set_workspace_designation(
        Platform(system.admin), system.tenant.pk, is_internal=True, expected_revision=1
    )
    came_back(system.admin, first, ADVISER)
    assert notices() == 0
    assert len(cards(system)) == 1


def test_without_an_administrator_nobody_is_told() -> None:
    system = mailed_system()
    schedule = save_forecast_schedule(system, [ADVISER, READER])
    delivery = sent_on_day(schedule, 0)
    system.member.is_active = False
    system.member.save(update_fields=["is_active"])
    came_back(system.admin, delivery, ADVISER)
    assert notices() == 0


def test_an_administrator_who_is_gone_is_our_task_until_the_successor_decides() -> None:
    system = mailed_system()
    former = system.member
    successor = member(system, READER)
    schedule = save_forecast_schedule(system, [ADVISER], include=True)
    first = sent_on_day(schedule, 0)
    came_back(system.admin, first, ADVISER)
    came_back(system.admin, first, former.email)
    assert [card["address"] for card in cards(system)] == [ADVISER]
    notice = waiting_notice()
    assert notice is not None
    assert not send_outbound_mail(notice.pk, notice.available_at)
    line = administrator_line(system)
    assert line is not None
    assert "We hold no other contact." in line.text

    Contact.objects.create(
        tenant=system.tenant,
        name="Front desk",
        address="desk@firm.example",
        created_by=system.admin,
        created_at=first.scheduled_for,
    )
    line = administrator_line(system)
    assert line is not None
    assert "Front desk, desk@firm.example" in line.text

    reassign_workspace_admin(
        system.admin, system.tenant.pk, successor.pk, expected_admin_id=former.pk
    )
    assert Membership.objects.get(user=former).role == "viewer"
    line = administrator_line(system)
    assert line is not None
    assert line.text == "The new administrator has yet to decide on the former one."
    shown = {card["address"]: card for card in cards(system, successor)}
    assert set(shown) == {ADVISER, former.email}
    message = told()
    assert message.to == [successor.email]
    assert former.email in message.body
    answered = decide_over_http(system, shown[former.email]["id"], "works", successor)
    assert answered.status_code == 204
    assert administrator_line(system) is None


def test_our_morning_list_names_the_workspace_without_a_reachable_administrator() -> None:
    system = mailed_system()
    schedule = save_forecast_schedule(system, [READER], include=True)
    came_back(system.admin, sent_on_day(schedule, 0), system.member.email)
    line = administrator_line(system)
    for kind in ("txt", "html"):
        shown = render_to_string(f"mail/waiting_tasks.{kind}", {"title": "", "lines": [line]})
        assert "No email reaches the workspace administrator." in shown
        assert system.tenant.name in shown


def test_an_administrator_who_reads_mail_again_learns_of_the_others() -> None:
    system = mailed_system()
    schedule = save_forecast_schedule(system, [ADVISER, READER], include=True)
    first = sent_on_day(schedule, 0)
    came_back(system.admin, first, system.member.email)
    now = came_back(system.admin, first, ADVISER)
    assert notices() == 0
    code_typed(system.member.email, now)
    assert notices() == 1
    assert ADVISER in told().body


def test_a_mistake_about_the_administrator_is_taken_back() -> None:
    system = mailed_system()
    schedule = save_forecast_schedule(system, [ADVISER, READER], include=True)
    first = sent_on_day(schedule, 0)
    came_back(system.admin, first, ADVISER)
    now = came_back(system.admin, first, system.member.email)
    close_as_mistake(
        Platform(system.admin), entry_of(system.member.email).pk, "Another company", now
    )
    assert administrator_line(system) is None
    assert ADVISER in told().body


def test_the_administrator_cannot_decide_on_the_own_address() -> None:
    system = mailed_system()
    schedule = save_forecast_schedule(system, [READER], include=True)
    came_back(system.admin, sent_on_day(schedule, 0), system.member.email)
    entry = entry_of(system.member.email)
    assert cards(system) == []
    assert decide_over_http(system, entry.pk, "works").status_code == 404


@pytest.mark.parametrize("paused_first", [True, False])
def test_an_updated_forecast_leaves_a_paused_address_out(
    morning: Morning, paused_first: bool
) -> None:
    morning.configure(NOW, addresses=(ALICE, BOB))
    morning.publish(SLOT - timedelta(hours=1))
    first = morning.sent()
    other = save_forecast_schedule(another_plant(morning.system), [ALICE, BOB])
    another_day = sent_on_day(other, 1)
    came_back(morning.system.admin, first, BOB)
    if paused_first:
        came_back(morning.system.admin, another_day, BOB)
    morning.publish(CHANGE, 45)
    update = morning.update(CHANGE)
    written = set(update.recipient_rows.values_list("key", flat=True))
    assert written == ({ALICE} if paused_first else {ALICE, BOB})
    if not paused_first:
        came_back(morning.system.admin, another_day, BOB)
    assert leave(update) == {ALICE}


def test_an_email_that_leaves_on_saving_leaves_a_paused_address_out(morning: Morning) -> None:
    other = save_forecast_schedule(another_plant(morning.system), [ALICE, BOB])
    for day in range(2):
        came_back(morning.system.admin, sent_on_day(other, day), BOB)
    saved = SLOT + timedelta(days=2)
    morning.configure(saved - timedelta(hours=1), addresses=(ALICE, BOB), send_time=time(18))
    morning.configure(saved + timedelta(hours=1), addresses=(ALICE, BOB), send_time=time(9))
    delivery = NotificationDelivery.objects.get(schedule=morning.schedule, scheduled_for__gte=saved)
    assert list(delivery.recipient_rows.values_list("key", flat=True)) == [ALICE]
