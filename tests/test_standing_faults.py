from collections.abc import Collection, Iterable
from datetime import UTC, datetime, timedelta

import psycopg
import pytest
from django.db import IntegrityError, connection, transaction

from pyracast.notifications.models import NotificationDelivery, ReminderSchedule
from pyracast.orchestration.models import HealthFault
from pyracast.orchestration.standing_faults import (
    REPORT_LOCK,
    Event,
    Observation,
    State,
    acknowledge,
    only_report,
    record,
    standing_since,
)
from pyracast.regions.models import Region
from tests.support.domain import make_system

pytestmark = pytest.mark.django_db(transaction=True)
START = datetime(2026, 12, 22, 6, tzinfo=UTC)
TOLD = (
    "tomorrow_missing",
    "overdue_notifications",
    "steps_waiting",
    "failed_notifications",
    "missed_notifications",
)
ONCE = ("steps_waiting", "failed_notifications", "missed_notifications")
STEPS = "steps_waiting"
MISSING = "tomorrow_missing"
LATE = "overdue_notifications"

type Mail = tuple[int, str, dict[str, int]]


class Operator:
    """The mailbox behind the watchdog: one report every five minutes, each notice number mailed
    once however often its line is written."""

    def __init__(self) -> None:
        self.mails: list[Mail] = []
        self.lines: list[tuple[int, bool]] = []
        self.takes_lines = True
        self.acknowledges = True

    def report(
        self,
        minute: int,
        *states: State,
        events: Collection[Event] = (),
        unread: Collection[str] = (),
    ) -> None:
        now = START + timedelta(minutes=minute)
        told_ended = [key for key in TOLD if key not in ONCE]
        for notice in record(Observation(states, events, unread, TOLD, told_ended), now):
            if not self.takes_lines:
                continue
            line = (notice.number, notice.ended)
            if line not in self.lines:
                self.mails.append((minute, "over" if notice.ended else "began", notice.faults))
            self.lines.append(line)
            if self.acknowledges:
                acknowledge(notice.number, now, ended=notice.ended)

    def reports(self, minutes: Iterable[int], *states: State) -> None:
        for minute in minutes:
            self.report(minute, *states)


def regions(count: int) -> list[int]:
    system = make_system(approved=True)
    return [system.region.pk] + [
        Region.objects.create(
            tenant=system.tenant,
            name=f"Plant {number}",
            latitude=40 + number / 1000,
            longitude=29,
            timezone="Europe/Istanbul",
        ).pk
        for number in range(1, count)
    ]


def failed_mail(region_id: int, at: datetime) -> Event:
    schedule, _ = ReminderSchedule.objects.get_or_create(
        region_id=region_id, defaults={"effective_from": at}
    )
    delivery = NotificationDelivery.objects.create(
        schedule=schedule,
        region_revision=1,
        scheduled_for=at,
        preparation_deadline=at,
        available_at=at,
        status="failed",
    )
    return Event("failed_notifications", region_id, delivery.pk)


def test_a_fault_is_mailed_once_after_twenty_minutes_and_once_when_it_is_over() -> None:
    (plant,) = regions(1)
    operator = Operator()

    operator.reports(range(0, 600, 5), State(MISSING, plant))
    operator.reports(range(600, 900, 5))

    assert operator.mails == [(20, "began", {MISSING: 1}), (620, "over", {MISSING: 1})]


def test_a_fault_that_ends_within_twenty_minutes_is_only_on_the_page() -> None:
    (plant,) = regions(1)
    operator = Operator()

    operator.reports(range(0, 20, 5), State(MISSING, plant))
    assert standing_since() == {MISSING: START}
    operator.reports(range(20, 120, 5))

    assert operator.mails == []
    assert standing_since() == {}


def test_a_fault_that_keeps_returning_is_mailed_at_its_third_appearance() -> None:
    operator = Operator()
    for minute in range(0, 180, 5):
        operator.report(minute, *([State(LATE)] if minute % 60 == 0 else []))

    assert operator.mails == [(120, "began", {LATE: 0}), (145, "over", {LATE: 0})]


def test_a_told_fault_that_is_back_within_twenty_minutes_is_the_same_one() -> None:
    (plant,) = regions(1)
    state = State(MISSING, plant)
    operator = Operator()

    operator.reports(range(0, 30, 5), state)
    operator.reports((30, 35, 40))
    operator.reports(range(45, 300, 5), state)
    assert standing_since() == {MISSING: START}
    operator.reports(range(300, 400, 5))

    assert operator.mails == [(20, "began", {MISSING: 1}), (320, "over", {MISSING: 1})]


def test_a_state_the_report_could_not_read_is_not_over() -> None:
    operator = Operator()
    operator.reports(range(0, 30, 5), State(LATE))
    for minute in range(30, 200, 5):
        operator.report(minute, unread=[LATE])

    assert operator.mails == [(20, "began", {LATE: 0})]
    assert standing_since() == {LATE: START}


def test_a_refused_line_is_offered_until_the_log_takes_it() -> None:
    operator = Operator()
    operator.takes_lines = False
    operator.reports(range(0, 60, 5), State(LATE))
    assert operator.mails == []

    operator.takes_lines = True
    operator.reports((60, 65), State(LATE))
    operator.takes_lines = False
    operator.reports(range(70, 120, 5))
    operator.takes_lines = True
    operator.reports((120, 125))

    assert operator.mails == [(60, "began", {LATE: 0}), (120, "over", {LATE: 0})]


def test_a_lost_acknowledgement_repeats_the_line_under_the_same_number() -> None:
    operator = Operator()
    operator.acknowledges = False
    operator.reports(range(0, 60, 5), State(LATE))
    operator.acknowledges = True
    operator.reports((60, 65), State(LATE))

    assert operator.mails == [(20, "began", {LATE: 0})]
    assert len(operator.lines) == 9
    assert len(set(operator.lines)) == 1


def test_a_fault_over_before_the_log_took_its_beginning_is_still_told_with_its_end() -> None:
    operator = Operator()
    operator.takes_lines = False
    operator.reports(range(0, 30, 5), State(LATE))
    operator.takes_lines = True
    operator.reports(range(30, 90, 5))

    assert operator.mails == [(30, "began", {LATE: 0}), (50, "over", {LATE: 0})]


def test_a_fault_that_spreads_over_many_plants_is_mailed_at_most_once_an_hour() -> None:
    states = [State(MISSING, plant) for plant in regions(60)]
    operator = Operator()
    for index, minute in enumerate(range(0, 300, 5)):
        operator.report(minute, *states[: index + 1])
    operator.reports(range(300, 400, 5))

    began = [mail for mail in operator.mails if mail[1] == "began"]
    assert [minute for minute, _, _ in began] == [20, 80, 140, 200, 260, 320]
    assert [faults for _, _, faults in began][:2] == [{MISSING: 1}, {MISSING: 12}]
    assert [mail for mail in operator.mails if mail[1] == "over"] == [(325, "over", {MISSING: 56})]


def test_faults_piled_up_while_the_log_was_away_are_told_one_mail_in_a_report() -> None:
    (plant,) = regions(1)
    operator = Operator()
    operator.takes_lines = False
    operator.reports(range(0, 60, 5), State(MISSING, plant))
    operator.reports(range(60, 120, 5), State(MISSING, plant), State(LATE))
    waiting = [State(MISSING, plant), State(LATE), State(STEPS, plant, "code")]
    operator.reports(range(120, 180, 5), *waiting)
    operator.takes_lines = True
    operator.reports((180, 185, 190), *waiting)

    assert operator.mails == [
        (180, "began", {MISSING: 1}),
        (185, "began", {LATE: 0, STEPS: 1}),
    ]


def test_an_end_the_log_refused_is_withdrawn_when_the_fault_is_back() -> None:
    operator = Operator()
    operator.reports(range(0, 30, 5), State(LATE))
    operator.takes_lines = False
    operator.reports(range(30, 60, 5))
    assert HealthFault.objects.filter(ended_notice__isnull=False).exists()
    operator.takes_lines = True
    operator.reports(range(60, 180, 5), State(LATE))
    operator.reports(range(180, 240, 5))

    assert operator.mails == [
        (20, "began", {LATE: 0}),
        (80, "began", {LATE: 0}),
        (200, "over", {LATE: 0}),
    ]


def test_an_end_is_not_told_while_the_state_cannot_be_read() -> None:
    operator = Operator()
    operator.reports(range(0, 30, 5), State(LATE))
    operator.report(30)
    for minute in range(35, 90, 5):
        operator.report(minute, unread=[LATE])
    operator.report(90)

    assert operator.mails == [(20, "began", {LATE: 0}), (90, "over", {LATE: 0})]


def test_a_plant_whose_fault_ended_while_it_waited_for_its_mail_is_still_told() -> None:
    first, second = (State(MISSING, plant) for plant in regions(2))
    operator = Operator()
    operator.reports(range(0, 30, 5), first)
    operator.reports(range(30, 55, 5), first, second)
    operator.reports(range(55, 180, 5))

    assert operator.mails == [
        (20, "began", {MISSING: 1}),
        (80, "began", {MISSING: 1}),
        (85, "over", {MISSING: 2}),
    ]


def test_an_email_that_failed_and_is_then_found_missed_is_one_lost_email() -> None:
    (plant,) = regions(1)
    failed = failed_mail(plant, START)
    operator = Operator()
    operator.report(0, events=[failed])
    for minute in range(5, 100, 5):
        operator.report(minute, events=[failed._replace(key="missed_notifications")])

    assert operator.mails == [(0, "began", {"failed_notifications": 1})]


def test_a_second_report_waits_until_the_first_is_recorded() -> None:
    def free() -> bool:
        with (
            psycopg.connect(**connection.get_connection_params()) as other,
            other.cursor() as cursor,
        ):
            cursor.execute("SELECT pg_try_advisory_lock(%s)", [REPORT_LOCK])
            return cursor.fetchone() == (True,)

    with only_report():
        with transaction.atomic():
            assert not free()
        assert not free()
    assert free()


def test_the_end_waits_for_the_last_plant() -> None:
    first, second = (State(MISSING, plant) for plant in regions(2))
    operator = Operator()
    operator.reports(range(0, 60, 5), first, second)
    operator.reports(range(60, 200, 5), second)
    assert [mail[1] for mail in operator.mails] == ["began"]
    operator.reports(range(200, 260, 5))

    assert operator.mails[1:] == [(220, "over", {MISSING: 2})]


def test_another_fault_is_mailed_while_the_first_still_stands() -> None:
    (plant,) = regions(1)
    operator = Operator()
    operator.reports(range(0, 30, 5), State(MISSING, plant))
    operator.reports(range(30, 60, 5), State(MISSING, plant), State(LATE))

    assert operator.mails == [(20, "began", {MISSING: 1}), (50, "began", {LATE: 0})]


def test_faults_due_in_one_report_make_one_mail() -> None:
    (plant,) = regions(1)
    operator = Operator()
    operator.reports(range(0, 30, 5), State(MISSING, plant), State(LATE))

    assert operator.mails == [(20, "began", {MISSING: 1, LATE: 0})]


def test_each_step_a_customer_waits_for_is_told_and_its_end_never() -> None:
    (plant,) = regions(1)
    operator = Operator()
    operator.reports(range(0, 100, 5), State(STEPS, plant, "code"))
    operator.reports(range(100, 200, 5), State(STEPS, plant, "code"), State(STEPS, plant, "plan"))
    operator.reports(range(200, 300, 5))

    assert operator.mails == [(20, "began", {STEPS: 1}), (120, "began", {STEPS: 1})]


def test_a_failed_email_is_told_once_however_long_the_report_lists_it() -> None:
    (plant,) = regions(1)
    first = failed_mail(plant, START)
    operator = Operator()
    for minute in range(0, 100, 5):
        operator.report(minute, events=[first])
    second = failed_mail(plant, START + timedelta(minutes=100))
    for minute in range(100, 200, 5):
        operator.report(minute, events=[first, second])

    told = {"failed_notifications": 1}
    assert operator.mails == [(0, "began", told), (100, "began", told)]
    assert standing_since() == {}


def test_a_failed_email_older_than_a_day_when_first_offered_is_no_news() -> None:
    (plant,) = regions(1)
    old = failed_mail(plant, START)
    operator = Operator()
    record(Observation([], [old], [], [], []), START)
    operator.report(24 * 60, events=[old])

    assert operator.mails == []


def test_a_fault_over_for_thirty_days_is_forgotten() -> None:
    operator = Operator()
    operator.report(0, State(LATE))
    operator.report(5)
    operator.report(30 * 24 * 60 + 5)
    assert HealthFault.objects.count() == 1
    operator.report(30 * 24 * 60 + 10)

    assert not HealthFault.objects.exists()


@pytest.mark.parametrize("with_plant", [True, False])
def test_the_database_keeps_one_open_row_for_each_fault(with_plant: bool) -> None:
    plant = regions(1)[0] if with_plant else None
    HealthFault.objects.create(key=MISSING, region_id=plant, began_at=START)

    with pytest.raises(IntegrityError, match="healthfault_one_open_uniq"), transaction.atomic():
        HealthFault.objects.create(key=MISSING, region_id=plant, began_at=START)
    HealthFault.objects.create(key=MISSING, region_id=plant, detail="other", began_at=START)
