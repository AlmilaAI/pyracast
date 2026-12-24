from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time, timedelta
from threading import Barrier
from zoneinfo import ZoneInfo

import pytest
from django.core import mail
from django.db import IntegrityError, connections

from pyracast.accounts.authorization import Member
from pyracast.errors import ConflictError
from pyracast.notifications import jobs, scheduler
from pyracast.notifications.jobs import pending_notification_ids, process_notification
from pyracast.notifications.models import NotificationDelivery as Delivery
from pyracast.notifications.models import ReminderSchedule
from pyracast.notifications.operations import configure_reminders
from pyracast.notifications.overview import reminder_overview
from pyracast.notifications.regular_plan import due_slots
from pyracast.notifications.scheduler import enqueue_due, regions_missing_regular_mail
from pyracast.regions.models import AuditEvent
from pyracast.update_clock import morning_of
from tests.support.concurrency import behind_open_transaction
from tests.support.deferrals import reset_deferrals
from tests.support.method_email import TODAY, TOMORROW, finished_morning, issue
from tests.support.method_email import local_mail as local_mail
from tests.support.notifications import SLOT, member_set
from tests.support.refused_tables import application_role as application_role
from tests.support.updated_forecast_mail import ALICE, MINUTE, Morning
from tests.support.updated_forecast_mail import morning as morning

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.usefixtures("application_role"),
]

ISTANBUL = ZoneInfo("Europe/Istanbul")
DAY = timedelta(days=1)
type Step = Callable[[], object]


def at(clock: str, day: date = TODAY) -> datetime:
    return datetime.combine(day, time.fromisoformat(clock), ISTANBUL)


def choose(
    m: Morning, clock: str, send_time: str | None = None, updates: str | None = None
) -> None:
    m.configure(
        at(clock),
        send_time=time.fromisoformat(send_time) if send_time else None,
        updates=updates,
    )


def earlier_forecast(m: Morning) -> None:
    """Without any, the plant's emails have not begun."""
    issue(m.facts, TODAY, SLOT - DAY, 50, reference=morning_of(SLOT - DAY))


def look(m: Morning, moment: datetime) -> list[str]:
    """One look of the dispatcher and the mail worker; the clock of each email that left."""
    m.at(moment)
    due = dict.fromkeys((*enqueue_due(moment), *pending_notification_ids(moment)))
    return [
        f"{moment.astimezone(ISTANBUL):%H:%M}" for pk in due if process_notification(pk, moment)
    ]


def day_of(
    m: Morning,
    first: str = "08:55",
    last: str = "20:10",
    *,
    steps: dict[str, Step] | None = None,
    day: date = TODAY,
) -> list[str]:
    """Every half hour, and around each step, which happens just before its look."""
    begun = {at(clock, day): step for clock, step in (steps or {}).items()}
    looks = {at("08:30", day) + n * 30 * MINUTE for n in range(24)}
    for moment in begun:
        looks |= {moment + n * MINUTE for n in (0, 1, 5, 6, 10, 15, 16, 20, 21)}
    looks |= {at(first, day), at(last, day)}
    left = []
    if day == TOMORROW:
        finished_morning(m.facts.plant, at("09:00", day))
    for moment in sorted(looks):
        if not at(first, day) <= moment <= at(last, day):
            continue
        if step := begun.get(moment):
            m.at(moment)
            step()
        left += look(m, moment)
        assert regions_missing_regular_mail(moment - 15 * MINUTE) == []
    return left


@pytest.mark.parametrize(
    ("first", "changes", "expected"),
    [
        ("09:00", [("08:30", "14:00")], ["14:00"]),
        ("09:00", [("09:00", "14:00")], ["14:00"]),
        ("09:00", [("09:01", "14:00")], ["09:00"]),
        ("09:00", [("10:00", "14:00")], ["09:00"]),
        ("14:00", [("08:30", "09:00")], ["09:00"]),
        ("14:00", [("11:02", "10:00")], ["11:02"]),
        ("14:00", [("14:00", "10:00")], ["14:00"]),
        ("14:00", [("14:02", "10:00")], ["14:00"]),
        ("14:00", [("10:00", "10:00")], ["10:00"]),
        ("14:00", [("11:02", "10:00"), ("11:03", "14:00")], ["11:02"]),
        ("14:00", [("11:02", "12:30"), ("12:32", "20:00")], ["12:30"]),
        ("20:00", [("11:02", "12:30"), ("11:04", "15:30")], ["15:30"]),
    ],
)
def test_a_change_of_time_brings_one_email_that_day_and_the_next(
    morning: Morning, first: str, changes: list[tuple[str, str]], expected: list[str]
) -> None:
    m = morning
    choose(m, "08:00", first)
    m.publish(SLOT - 20 * MINUTE)
    steps: dict[str, Step] = {
        clock: lambda clock=clock, new=new: choose(m, clock, new)  # type: ignore[misc]
        for clock, new in changes
    }

    assert day_of(m, "08:30", steps=steps) == expected

    assert "Sent late" not in str(mail.outbox[0].body)
    assert Delivery.objects.count() == 1
    assert day_of(m, day=TOMORROW) == [changes[-1][1]]


def test_the_look_that_read_the_old_time_plans_nothing_after_the_change(morning: Morning) -> None:
    m = morning
    stale = ReminderSchedule.objects.select_related("region").get()
    choose(m, "08:59", "14:00")

    assert scheduler._create_slot(stale, 1, SLOT, SLOT) is None

    assert not Delivery.objects.exists()


def test_the_look_waits_for_a_save_under_way_at_the_very_minute(morning: Morning) -> None:
    m = morning

    behind_open_transaction(
        lambda: choose(m, "08:59", "14:00"), lambda: enqueue_due(SLOT), expect_waiter="blocks"
    )

    assert not Delivery.objects.exists()


def test_two_saves_at_once_plan_one_email(morning: Morning) -> None:
    m = morning
    choose(m, "08:00", "14:00")
    m.publish(SLOT - 20 * MINUTE)
    revision = ReminderSchedule.objects.get().revision
    members = member_set(m.system.tenant.pk)
    together = Barrier(2)

    def save(new: str) -> bool:
        together.wait(timeout=10)
        try:
            configure_reminders(
                Member(m.system.member),
                m.system.tenant.pk,
                m.system.region.pk,
                enabled=True,
                recipients=[ALICE],
                language="en",
                now=at("11:00"),
                expected_member_set=members,
                expected_revision=revision,
                send_time=time.fromisoformat(new),
            )
        except ConflictError:
            return False
        return True

    def own(new: str) -> bool:
        try:
            return save(new)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(2) as pool:
        saved = list(pool.map(own, ["10:00", "10:30"]))

    assert sorted(saved) == [False, True]
    assert day_of(m, "11:00") == ["11:00"]


@pytest.mark.parametrize("off", [True, False])
def test_switching_on_with_a_time_that_is_over_sends_nothing_that_day(
    morning: Morning, off: bool
) -> None:
    m = morning
    m.configure(at("08:00"), enabled=False)
    m.publish(SLOT - 20 * MINUTE)
    if not off:
        m.configure(at("10:30"))

    assert day_of(m, "10:30", steps={"11:00": lambda: choose(m, "11:00", "10:00")}) == []

    assert not Delivery.objects.exists()
    assert day_of(m, day=TOMORROW) == ["10:00"]


def test_the_new_time_is_not_asked_of_yesterday(morning: Morning) -> None:
    m = morning
    ReminderSchedule.objects.update(effective_from=at("10:30", TODAY - DAY))
    choose(m, "08:00", "14:00")

    m.publish(SLOT - 20 * MINUTE)

    assert day_of(m, "08:05") == ["14:00"]
    assert Delivery.objects.count() == 1


def test_a_restart_just_before_the_chosen_minute_costs_nothing(morning: Morning) -> None:
    m = morning
    choose(m, "08:00", "14:00")
    m.publish(SLOT - 20 * MINUTE)
    assert day_of(m, last="13:55") == []

    reset_deferrals(m.patch)

    assert day_of(m, "13:59", steps={"14:00": lambda: None}) == ["14:00"]


def test_a_worker_lost_at_the_chosen_minute_costs_no_second_email(morning: Morning) -> None:
    m = morning
    choose(m, "08:00", "14:00")
    m.publish(SLOT - 20 * MINUTE)

    def dies(*_: object, **__: object) -> None:
        raise SystemExit

    with m.patch.context() as lost:
        lost.setattr(jobs, "_prepare", dies)
        with pytest.raises(SystemExit):
            look(m, at("14:00"))

    (left,) = day_of(m, "14:01", steps={"14:03": lambda: choose(m, "14:03", "16:00")})

    assert "14:05" <= left <= "14:15"
    assert len(mail.outbox) == 1


@pytest.mark.parametrize("clock", ["12:30", "15:30", "20:00"])
@pytest.mark.parametrize("figures", [True, False])
def test_an_afternoon_email_leaves_at_its_minute_with_what_there_is(
    morning: Morning, clock: str, figures: bool
) -> None:
    m = morning
    choose(m, "08:00", clock)
    if figures:
        m.publish(at("11:55"))
    else:
        earlier_forecast(m)

    assert day_of(m, "12:00") == [clock]

    body = str(mail.outbox[0].body)
    assert ("Tomorrow's forecast is not ready yet" in body) is not figures


def test_an_outage_not_yet_worked_in_holds_the_email_six_minutes_at_most(morning: Morning) -> None:
    m = morning
    choose(m, "08:00", "14:00")
    m.publish(SLOT - 20 * MINUTE)
    m.publish(at("09:25"), 40)

    steps: dict[str, Step] = {"13:40": lambda: m.outage(at("13:40")), "14:00": lambda: None}
    assert day_of(m, steps=steps) == ["14:06"]

    body = str(mail.outbox[0].body)
    assert "Without it: 80.00 MWh" in body
    assert " 0.00 MWh" in body


@pytest.mark.parametrize(
    ("updates", "expected"), [("plan", ["09:00", "09:40", "14:30"]), ("none", ["09:00"])]
)
def test_updates_follow_only_where_the_firm_wants_them(
    morning: Morning, updates: str, expected: list[str]
) -> None:
    m = morning
    choose(m, "08:00", updates=updates)
    m.publish(SLOT - 20 * MINUTE)

    left = day_of(
        m,
        steps={
            "09:25": lambda: m.publish(at("09:25"), 40),
            "14:00": lambda: m.outage(at("14:00")),
        },
    )

    assert left == expected


def _without_figures(m: Morning) -> None:
    earlier_forecast(m)
    assert look(m, SLOT) == ["09:00"]
    assert Delivery.objects.get().forecast_kind == "unavailable"


def _incomplete(m: Morning) -> None:
    m.publish(SLOT - 20 * MINUTE, partial=True)
    assert look(m, SLOT) == ["09:00"]
    assert Delivery.objects.get().forecast_complete is False


def _yesterdays(m: Morning) -> None:
    m.publish(SLOT - DAY)
    assert look(m, SLOT) == ["09:00"]
    assert Delivery.objects.get().forecast_kind == "saved_complete"


@pytest.mark.parametrize("unfinished", [_without_figures, _incomplete, _yesterdays])
def test_an_unfinished_email_is_completed_once_also_without_updates(
    morning: Morning, unfinished: Callable[[Morning], None]
) -> None:
    m = morning
    choose(m, "08:00", updates="none")
    unfinished(m)

    def finish() -> None:
        m.publish(at("09:20"), 40)

    left = day_of(
        m,
        "09:10",
        steps={
            "09:20": finish,
            "14:00": lambda: m.publish(at("14:00"), 20),
        },
    )

    assert left == ["09:35"]


def test_an_email_on_yesterdays_forecast_is_not_repeated_for_an_outage_alone(
    morning: Morning,
) -> None:
    m = morning
    choose(m, "08:00", updates="none")
    _yesterdays(m)

    assert day_of(m, "09:05", steps={"14:00": lambda: m.outage(at("14:00"))}) == []


def test_an_update_that_waits_stays_back_while_the_firm_wants_none(morning: Morning) -> None:
    m = morning
    m.publish(SLOT - 20 * MINUTE)
    steps: dict[str, Step] = {
        "09:20": lambda: m.publish(at("09:20"), 40),
        "09:31": lambda: choose(m, "09:31", updates="none"),
    }
    assert day_of(m, steps=steps, last="11:00") == ["09:00"]
    schedule = ReminderSchedule.objects.select_related("region").get()
    shown = reminder_overview(schedule, at("11:00"), administrator=True).deliveries
    assert [row.is_update for row in shown] == [False]

    assert day_of(m, "11:01", steps={"11:01": lambda: choose(m, "11:01", updates="plan")}) == [
        "11:01"
    ]


@pytest.mark.parametrize(
    ("clock", "chosen", "expected"),
    [
        ("08:00", "14:00", at("14:00")),
        ("11:00", "10:00", at("10:00", TOMORROW)),
        ("08:00", "09:00", at("09:00")),
    ],
)
def test_the_settings_name_the_next_email(
    morning: Morning, clock: str, chosen: str, expected: datetime
) -> None:
    m = morning
    choose(m, "07:00", "20:00")
    choose(m, clock, chosen, "none")
    schedule = ReminderSchedule.objects.select_related("region").get()

    shown = reminder_overview(schedule, at(clock), administrator=False)

    assert (shown.send_time, shown.updates, shown.next_send_at) == (chosen, "none", expected)
    assert shown.files_plan
    details = AuditEvent.objects.filter(action="reminder_schedule_updated").latest("pk").details
    assert (details["send_time"], details["updates"]) == (chosen, "none")


def test_a_save_that_names_no_time_keeps_the_chosen_one(morning: Morning) -> None:
    choose(morning, "07:00", "14:00", "none")
    choose(morning, "08:00")

    schedule = ReminderSchedule.objects.get()

    assert (schedule.send_time, schedule.updates) == (time(14), "none")


@pytest.mark.parametrize("send_time", ["08:30", "14:15", "20:30"])
def test_the_database_refuses_a_time_that_is_not_offered(morning: Morning, send_time: str) -> None:
    with pytest.raises(IntegrityError):
        ReminderSchedule.objects.update(send_time=time.fromisoformat(send_time))


@pytest.mark.parametrize("day", [date(2027, 3, 28), date(2027, 10, 31)])
def test_a_plant_abroad_keeps_its_local_time_when_the_clocks_change(
    morning: Morning, day: date
) -> None:
    berlin = ZoneInfo("Europe/Berlin")
    schedule = ReminderSchedule.objects.select_related("region").get()
    schedule.region.timezone, schedule.send_time = "Europe/Berlin", time(14)

    noon = datetime.combine(day, time(12), berlin)

    assert due_slots(schedule, noon) == [datetime.combine(day - DAY, time(14), berlin)]
    assert due_slots(schedule, noon + 2 * timedelta(hours=1))[-1] == datetime.combine(
        day, time(14), berlin
    )
