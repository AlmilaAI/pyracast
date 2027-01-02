from datetime import date, timedelta

import pytest
from django.template.loader import render_to_string
from django.utils import timezone, translation

from pyracast.accounts.authorization import Platform
from pyracast.accounts.language import save_user_language
from pyracast.accounts.models import (
    Membership,
    OutboundMail,
    OutboundMailError,
    OutboundMailKind,
    OutboundMailStatus,
    WorkspaceRole,
)
from pyracast.accounts.operations import reassign_workspace_admin, set_workspace_designation
from pyracast.mail.errors import NotSentError
from pyracast.notifications.formats import on_day
from pyracast.notifications.mail_returns import close_as_mistake
from pyracast.notifications.models import ReturnKind, UnreachableAddress
from pyracast.notifications.outbox import send_outbound_mail, settle_interrupted_mail
from pyracast.notifications.unreachable_decisions import code_typed
from pyracast.outreach.waiting import Task, WaitingLine, waiting_lines
from tests.support.domain import System
from tests.support.mail_returns import (
    accepted,
    another_plant,
    came_back,
    cards,
    decide_over_http,
    entry_of,
    mailed_system,
    sent_on_day,
    told,
    waiting_notice,
)
from tests.support.notification_groups import member
from tests.support.notification_transmission import replying
from tests.support.notifications import pending_address_change, save_forecast_schedule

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
    told_of = (
        f"On 10 November the receiving server reported that the address {LEFT} does not exist."
    )
    assert told_of in message.body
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
    sentence = f"Karşı sunucu 10 Kasım'da {ADVISER} adresinin bulunmadığını bildirdi."  # noqa: RUF001 -- Turkish copy.
    assert sentence in message.body
    assert "Artık kullanılmıyorsa tahmin listesinden çıkarın." in message.body  # noqa: RUF001 -- Turkish copy.
    assert f"{system.region.name} tahmini şu anda kimseye ulaşmıyor." in message.body  # noqa: RUF001 -- Turkish copy.


def test_a_day_inside_a_turkish_sentence_carries_the_ending_of_its_month() -> None:
    days = [date(2026, month, 5) for month in range(1, 13)]
    with translation.override("tr"):
        shown = [on_day(day) for day in days]
    assert " ".join(day.removeprefix("5 ") for day in shown) == (
        "Ocak'ta Şubat'ta Mart'ta Nisan'da Mayıs'ta Haziran'da "  # noqa: RUF001 -- Turkish copy.
        "Temmuz'da Ağustos'ta Eylül'de Ekim'de Kasım'da Aralık'ta"  # noqa: RUF001 -- Turkish copy.
    )
    with translation.override("en"):
        assert on_day(date(2026, 11, 10)) == "10 November"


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


def test_the_mail_speaks_of_the_address_that_is_missing_and_not_of_the_members_new_one() -> None:
    system = mailed_system()
    leaver = member(system, LEFT)
    schedule = save_forecast_schedule(system, [LEFT])
    first = sent_on_day(schedule, 0)
    pending_address_change(leaver, "new@works.example")()
    second = sent_on_day(schedule, 1)
    now = came_back(system.admin, first, LEFT)
    came_back(system.admin, second, "new@works.example", ReturnKind.REFUSED)
    message = told()
    assert f"On {now:%-d %B} the receiving server reported that the address {LEFT}" in message.body
    assert "new@works.example" not in message.body
    assert f"Nobody receives the forecast of {system.region.name} at the moment." in message.body
    assert entry_of(LEFT).told_at is not None
    assert entry_of("new@works.example").told_at is None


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


def test_an_interrupted_mail_that_may_have_left_is_not_told_again_after_a_restore() -> None:
    system = mailed_system()
    schedule = save_forecast_schedule(system, [ADVISER, READER])
    first = sent_on_day(schedule, 0)
    came_back(system.admin, first, ADVISER)
    notice = waiting_notice()
    assert notice is not None

    def dies(_: object) -> None:
        raise KeyboardInterrupt

    with replying(dies), pytest.raises(KeyboardInterrupt):
        send_outbound_mail(notice.pk, notice.available_at)
    came_back(system.admin, first, READER, after=timedelta(hours=2))
    settle_interrupted_mail(notice.available_at + timedelta(hours=1))
    notice.refresh_from_db()
    assert notice.status == OutboundMailStatus.UNCERTAIN
    assert entry_of(ADVISER).told_at is not None
    assert entry_of(READER).told_at is None
    came_back(system.admin, sent_on_day(schedule, 1), READER)
    message = told()
    assert READER in message.body
    assert ADVISER not in message.body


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
    assert line.text == "No email reaches the workspace administrator."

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


def test_an_administrator_whose_server_only_refuses_us_is_told_of_the_others() -> None:
    system = mailed_system()
    schedule = save_forecast_schedule(system, [ADVISER, READER], include=True)
    first = sent_on_day(schedule, 0)
    came_back(system.admin, first, system.member.email, ReturnKind.REFUSED)
    assert administrator_line(system) is None
    came_back(system.admin, first, ADVISER)
    assert administrator_line(system) is None
    assert ADVISER in told().body


def test_an_administrator_with_a_new_address_is_reached_there() -> None:
    system = mailed_system()
    schedule = save_forecast_schedule(system, [ADVISER, READER], include=True)
    first = sent_on_day(schedule, 0)
    came_back(system.admin, first, system.member.email)
    assert administrator_line(system) is not None
    pending_address_change(system.member, "new@works.example")()
    assert administrator_line(system) is None
    came_back(system.admin, first, ADVISER)
    message = told()
    assert message.to == ["new@works.example"]
    assert ADVISER in message.body


@pytest.mark.parametrize("told_before", [False, True])
def test_a_new_address_of_the_administrator_gets_what_the_old_one_never_did(
    told_before: bool,
) -> None:
    system = mailed_system()
    former = system.member.email
    schedule = save_forecast_schedule(system, [ADVISER, READER], include=True)
    first = sent_on_day(schedule, 0)
    came_back(system.admin, first, ADVISER)
    if told_before:
        assert told().to == [former]
    came_back(system.admin, first, former)
    notice = waiting_notice()
    assert (notice is None) is told_before
    if notice is not None:
        assert not send_outbound_mail(notice.pk, notice.available_at)
    assert waiting_notice() is None

    pending_address_change(system.member, "new@works.example")()
    message = told()
    assert message.to == ["new@works.example"]
    assert ADVISER in message.body
    # A later sign-in with a code from the same mailbox brings nothing twice.
    code_typed("new@works.example", timezone.now())
    assert waiting_notice() is None


def test_an_address_that_joins_is_its_persons_matter() -> None:
    system = mailed_system()
    schedule = save_forecast_schedule(system, [READER, ADVISER])
    came_back(system.admin, sent_on_day(schedule, 0), READER)
    assert cards(system)[0]["kind"] == "typed"
    joined = accepted(system, READER, WorkspaceRole.VIEWER)
    (card,) = cards(system)
    assert (card["kind"], card["user_id"]) == ("member", joined.pk)


@pytest.mark.parametrize("promoted", [True, False])
def test_nobody_is_warned_of_the_own_address_after_becoming_the_administrator(
    promoted: bool,
) -> None:
    system = mailed_system()
    former = system.member
    schedule = save_forecast_schedule(system, [READER, ADVISER, LEFT])
    first = sent_on_day(schedule, 0)
    came_back(system.admin, first, READER)
    came_back(system.admin, first, ADVISER)
    if promoted:
        successor = accepted(system, READER, WorkspaceRole.VIEWER)
        reassign_workspace_admin(
            system.admin, system.tenant.pk, successor.pk, expected_admin_id=former.pk
        )
    else:
        Membership.objects.filter(user=former).delete()
        successor = accepted(system, READER, WorkspaceRole.ADMIN)
    notice = waiting_notice()
    assert notice is not None
    assert not send_outbound_mail(notice.pk, notice.available_at)
    assert [card["address"] for card in cards(system, successor)] == [ADVISER]
    line = administrator_line(system)
    assert line is not None
    assert line.text == "No email reaches the workspace administrator."


def test_an_administrator_who_joins_learns_of_what_nobody_could_be_told() -> None:
    system = mailed_system()
    schedule = save_forecast_schedule(system, [ADVISER, LEFT])
    delivery = sent_on_day(schedule, 0)
    Membership.objects.filter(user=system.member).delete()
    came_back(system.admin, delivery, ADVISER)
    assert notices() == 0
    successor = accepted(system, READER, WorkspaceRole.ADMIN)
    message = told()
    assert message.to == [successor.email]
    assert ADVISER in message.body


def test_the_administrator_cannot_decide_on_the_own_address() -> None:
    system = mailed_system()
    schedule = save_forecast_schedule(system, [READER], include=True)
    came_back(system.admin, sent_on_day(schedule, 0), system.member.email)
    entry = entry_of(system.member.email)
    assert cards(system) == []
    assert decide_over_http(system, entry.pk, "works").status_code == 404
