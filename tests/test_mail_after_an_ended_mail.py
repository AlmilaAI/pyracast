from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, time, timedelta
from threading import Barrier
from zoneinfo import ZoneInfo

import pytest
from django.conf import LazySettings
from django.core import mail
from django.core.mail import EmailMessage
from django.db import connections

from pyracast.accounts.authorization import Member
from pyracast.background.clock import Clock
from pyracast.incidents.models import PlantIncident
from pyracast.incidents.operations import finish_incident
from pyracast.local_time import local_day_bounds
from pyracast.mail.errors import (
    DeliveryUncertainError,
    MailFailure,
    NotSentError,
    PermanentlyNotSentError,
)
from pyracast.method_forecasts.forecast_update_reconcile import reconcile_forecast_updates
from pyracast.method_forecasts.forecast_update_runtime import deliver_forecast_update
from pyracast.method_forecasts.models import MethodSlotJob, SlotStatus
from pyracast.notifications import jobs, preparation, scheduler, update_assessment
from pyracast.notifications.jobs import process_notification
from pyracast.notifications.models import NotificationDelivery as Delivery
from pyracast.notifications.models import NotificationDeliveryStatus, ReminderSchedule
from pyracast.notifications.preparation import FigureChangedError, ProductionDays
from pyracast.notifications.scheduler import enqueue_due
from pyracast.notifications.update_delivery import assess_delivery
from pyracast.orchestration import restore_hold
from pyracast.orchestration.delivery_health import Window, delivery_health
from pyracast.orchestration.fault_observation import observation
from pyracast.orchestration.standing_faults import record, standing_since
from pyracast.plants.models import ForecastUpdateState, MethodIssue, Plant
from tests.support.delivery_health import health_count
from tests.support.forecast_replay import (
    DAY,
    HOUR,
    reserve_method,
    rewrite,
    use_reserve,
    without_reconcile_time_budget,
)
from tests.support.invariants import stored_again
from tests.support.method_email import TOMORROW, issue
from tests.support.method_email import local_mail as local_mail
from tests.support.method_issues import LIVE_SLOT
from tests.support.notification_transmission import OpeningBackend, replying
from tests.support.notifications import SLOT, attached_sheet
from tests.support.priced_day import at, call_stop, plan_stop, publish_forecast
from tests.support.replay_mail import seed_replay_mail_plant
from tests.support.updated_forecast_mail import (
    BOB,
    CHANGE,
    DUE,
    MINUTE,
    PLAN,
    SALE,
    SECOND,
    Morning,
    lowered_version,
    on_record_days,
)
from tests.support.updated_forecast_mail import morning as morning

pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])
ISTANBUL = ZoneInfo("Europe/Istanbul")


@pytest.fixture
def transport(morning: Morning) -> Iterator[Morning]:
    with replying(lambda _: None):
        yield morning


def cycles(
    clock: Callable[[datetime], None],
    first: datetime,
    last: datetime,
    step: timedelta = MINUTE,
) -> list[str]:
    """The dispatcher from first to last; the clock of each forecast email that left. The
    calculation a record asks for never runs here, so an update may wait to its deadline."""
    left = []
    while first <= last:
        clock(first)
        for pk in enqueue_due(first):
            if process_notification(pk, first):
                left.append(f"{first.astimezone(ISTANBUL):%H:%M}")
        first += step
    return left


def day(m: Morning, first: str, last: str, step: int = 5) -> list[str]:
    return cycles(m.at, at(first), at(last), step * MINUTE)


def rows() -> list[tuple[str, str, str]]:
    return list(Delivery.objects.order_by("pk").values_list("gate", "status", "last_error"))


def end(m: Morning, stop: PlantIncident, clock: str) -> None:
    m.at(at(clock))
    finish_incident(
        Member(m.system.member),
        m.system.tenant.pk,
        m.system.region.pk,
        m.facts.plant_id,
        incident_id=stop.pk,
        expected_revision=stop.revision,
        ends_at=at(clock) - MINUTE,
    )


def test_the_systems_stop_at_low_prices_follows_the_regular_email_in_one_update(
    morning: Morning,
) -> None:
    m = morning
    publish_forecast(m, SLOT - HOUR)
    assert day(m, "09:00", "14:00") == ["09:00"]
    assert "550.00 MWh" in str(mail.outbox[-1].body)
    assert "expected to stand" not in str(mail.outbox[-1].body)
    call_stop(m, "14:05", (9, 12), (13, 18))

    assert day(m, "14:05", "15:29") == ["14:20"]

    body = str(mail.outbox[-1].body)
    assert "150.00 MWh" in body
    assert (
        "The plant is expected to stand in the low-price hours; the forecast is zero then.\n"
        "Without an outage: 550.00 MWh"
    ) in body
    assert "planned full outage" not in body
    notes = [row[0].value for row in attached_sheet(mail.outbox[-1]).iter_rows()]
    assert any(
        str(note).startswith("The Forecast column is zero in the low-price hours") for note in notes
    )
    call_stop(m, "14:30")
    assert day(m, "14:30", "15:29") == ["14:45"]
    assert "expected to stand" not in str(mail.outbox[-1].body)


def test_a_stop_after_a_small_update_reaches_the_plant_before_the_same_gate(
    morning: Morning,
) -> None:
    m = morning
    m.publish(SLOT - HOUR)
    m.sent()
    m.publish(at("09:56"), 45)
    assert day(m, "09:56", "10:11") == ["10:11"]
    m.outage(at("10:30"))

    assert day(m, "10:30", "15:29") == ["10:45"]

    body = str(mail.outbox[-1].body)
    assert " 0.00 MWh" in body
    assert "replaces the 10:11 email." in body
    assert "In the previous email: 90.00 MWh" in body
    first, second = Delivery.objects.filter(gate="sale").order_by("pk")
    assert second.predecessor_id == first.pk


def test_each_change_of_the_outage_records_is_mailed_once(morning: Morning) -> None:
    m = morning
    m.publish(SLOT - HOUR)
    assert day(m, "09:00", "09:55") == ["09:00"]
    stop = m.outage(at("10:00"))
    assert day(m, "10:00", "10:35") == ["10:15"]
    end(m, stop, "10:40")
    assert day(m, "10:40", "13:15") == ["10:55"]
    assert "100.00 MWh" in str(mail.outbox[-1].body)
    m.publish(at("13:20"), 40)
    assert day(m, "13:20", "13:50") == ["13:35"]
    m.publish(at("13:55"), 30)
    assert day(m, "13:55", "14:25") == []
    plan_stop(m, "14:30", (9, 12))

    assert day(m, "14:30", "15:29") == ["14:45"]

    assert rows() == [("", "sent", ""), *[("sale", "sent", "")] * 2, *[("plan", "sent", "")] * 2]


@pytest.mark.parametrize("cause", ["panels_out", "weather"])
def test_a_partial_loss_after_an_update_is_mailed_before_the_same_gate(
    morning: Morning, cause: str
) -> None:
    m = morning
    m.publish(SLOT - HOUR)
    m.sent()
    row = m.publish(at("13:00"), 45)
    assert day(m, "13:00", "13:15") == ["13:15"]
    loss = (m.outage(at("13:40"), effect="reduced_capacity"),) if cause == "panels_out" else ()
    lowered_version(row, at("13:45"), 3, outages=loss)
    Plant.objects.update(forecast_updates_dirty_since=None)

    left = day(m, "13:45", "15:29")

    assert len(left) == (1 if cause == "panels_out" else 0)
    if left:
        assert "replaces the 13:15 email." in str(mail.outbox[-1].body)
        assert "65.61 MWh" in str(mail.outbox[-1].body)


def test_a_stop_undone_before_its_further_update_leaves_sends_nothing(morning: Morning) -> None:
    m = morning
    m.publish(SLOT - HOUR)
    m.sent()
    m.publish(at("09:56"), 45)
    assert day(m, "09:56", "10:11") == ["10:11"]
    stop = m.outage(at("10:30"))
    m.publish(at("10:31"), 40)
    assert day(m, "10:31", "10:36") == []
    m.cancel(stop, at("10:40"))

    assert day(m, "10:40", "12:25") == []


def test_two_dispatchers_open_one_further_update(morning: Morning) -> None:
    m = morning
    m.change()
    assert cycles(m.at, DUE, DUE) == ["10:15"]
    m.outage(DUE + 5 * MINUTE)
    together = Barrier(2)

    def dispatch() -> list[int]:
        try:
            together.wait(10)
            return enqueue_due(DUE + 6 * MINUTE)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        for result in [pool.submit(dispatch) for _ in range(2)]:
            result.result(30)

    assert rows() == [("", "sent", ""), ("sale", "sent", ""), ("sale", "pending", "")]


class _WorkerDiedError(BaseException):
    pass


@pytest.mark.parametrize("answer", ["unread", "crashed"])
def test_a_change_after_an_uncertain_mail_is_mailed_without_claiming_that_it_arrived(
    transport: Morning, answer: str
) -> None:
    m = transport
    m.publish(SLOT - HOUR)
    attempted: list[EmailMessage] = []

    def reply(message: EmailMessage) -> None:
        attempted.append(message)
        raise DeliveryUncertainError if answer == "unread" else _WorkerDiedError

    OpeningBackend.reply = reply
    row = m.regular()
    if answer == "unread":
        assert not process_notification(row.pk, SLOT)
    else:
        with pytest.raises(_WorkerDiedError):
            process_notification(row.pk, SLOT)
    OpeningBackend.reply = None
    assert day(m, "09:35", "10:55") == []
    m.outage(at("11:00"))

    assert day(m, "11:00", "15:29") == ["11:15"]

    row.refresh_from_db()
    assert row.status == "uncertain"
    assert len(attempted) == 1
    (update,) = OpeningBackend.sent
    assert "If you received the 09:00 email, use this one instead." in str(update.body)
    assert "In the previous email" not in str(update.body)


@pytest.mark.parametrize("followed", ["not", "waiting", "sent"])
def test_a_late_refusal_never_sends_what_a_later_update_replaces(
    transport: Morning, followed: str
) -> None:
    m = transport
    sale = m.change()
    claim = jobs._claim(sale.pk, Clock(DUE))
    assert claim is not None
    prepared = jobs._prepare(claim, Clock(DUE))
    assert prepared is not None
    message, _ = prepared
    assessment = assess_delivery(sale, DUE)
    assert jobs._mark_transmit(sale.pk, claim.token, DUE, message, ProductionDays({}), assessment)
    late = DUE + jobs.LEASE_DURATION + SECOND
    assert not process_notification(sale.pk, late)
    if followed != "not":
        m.outage(late)
        assert cycles(m.at, late, late) == []
    if followed == "sent":
        assert len(cycles(m.at, late, late + 30 * MINUTE, 15 * MINUTE)) == 1

    recorded = late + 31 * MINUTE
    jobs._record_outcome(
        sale.pk, claim.token, NotificationDeliveryStatus.RETRY, MailFailure.NOT_SENT, recorded
    )

    sale.refresh_from_db()
    assert (sale.status, sale.last_error) == (
        "retry" if followed == "not" else "failed",
        "mail_not_sent",
    )
    left = cycles(m.at, recorded, SALE, 5 * MINUTE)
    assert len(left) == (0 if followed == "sent" else 1)
    assert (" 0.00 MWh" in str(OpeningBackend.sent[-1].body)) is (followed != "not")


def test_a_stop_is_mailed_after_an_update_whose_morning_mail_was_refused_late(
    transport: Morning,
) -> None:
    m = transport
    m.publish(SLOT - HOUR)
    row = m.regular()
    claim = jobs._claim(row.pk, Clock(SLOT))
    assert claim is not None
    prepared = jobs._prepare(claim, Clock(SLOT))
    assert prepared is not None
    message, _ = prepared
    assert jobs._mark_transmit(row.pk, claim.token, SLOT, message, ProductionDays({}), None)
    late = SLOT + jobs.LEASE_DURATION + SECOND
    assert not process_notification(row.pk, late)
    m.publish(at("10:00"), 45)
    assert day(m, "10:00", "10:15") == ["10:15"]
    jobs._record_outcome(
        row.pk,
        claim.token,
        NotificationDeliveryStatus.FAILED,
        MailFailure.REJECTED,
        at("10:20"),
    )
    m.outage(at("13:00"))

    assert day(m, "13:00", "15:29") == ["13:15"]

    assert rows()[0] == ("", "failed", "mail_rejected")
    assert "replaces the 10:15 email." in str(OpeningBackend.sent[-1].body)


def test_an_update_no_longer_needed_after_eight_refusals_raises_no_alarm(
    transport: Morning,
) -> None:
    m = transport
    row = m.change()
    Delivery.objects.filter(pk=row.pk).update(attempts=8)
    m.publish(DUE - MINUTE, 50)

    assert cycles(m.at, DUE, DUE) == []

    row.refresh_from_db()
    assert row.update_decision_reason == "no_longer_material"
    Delivery.objects.filter(pk=row.pk).update(status="retry", last_error="mail_not_sent")
    assert health_count("failed_notifications", DUE) == 0


def test_a_tried_mail_is_late_by_its_own_time_whenever_it_is_tried_next(
    transport: Morning,
) -> None:
    row = transport.change()
    due = row.scheduled_for
    Delivery.objects.filter(pk=row.pk).update(
        attempts=1, status="retry", available_at=due + timedelta(hours=1)
    )

    assert health_count("overdue_notifications", due + 5 * MINUTE) == 0
    assert health_count("overdue_notifications", due + 6 * MINUTE) == 1


def test_a_postponed_update_with_zero_attempts_is_overdue_past_its_scheduled_time(
    transport: Morning,
) -> None:
    row = transport.change()
    due = row.scheduled_for
    late = due + 6 * MINUTE

    with transport.patch.context() as fault:
        fault.setattr(jobs._unread_outages, "met_by", lambda *_args, **_kwargs: True)
        transport.at(late)
        assert not process_notification(row.pk, late)

    row.refresh_from_db()
    assert (row.status, row.attempts, row.last_error) == ("retry", 0, "mail_preparation_failed")
    assert timedelta(seconds=30) <= row.available_at - late <= timedelta(seconds=60)
    assert health_count("overdue_notifications", due + 5 * MINUTE) == 0

    first_window = Window(late, 5 * MINUTE)
    first_report = delivery_health(late, 5 * MINUTE, window=first_window)
    assert first_report.counts["overdue_notifications"] == 1
    assert first_report.counts["failed_notifications"] == 0
    record(observation(first_report, first_window), late)
    assert standing_since()["overdue_notifications"] == late

    again = row.available_at
    with transport.patch.context() as fault:
        fault.setattr(jobs._unread_outages, "met_by", lambda *_args, **_kwargs: True)
        transport.at(again)
        assert not process_notification(row.pk, again)
    row.refresh_from_db()
    assert (row.status, row.attempts) == ("retry", 0)
    assert row.available_at > again
    second_window = Window(again, 5 * MINUTE)
    second_report = delivery_health(again, 5 * MINUTE, window=second_window)
    assert second_report.counts["overdue_notifications"] == 1
    record(observation(second_report, second_window), again)
    assert standing_since()["overdue_notifications"] == late

    sent_at = row.available_at
    transport.at(sent_at)
    assert process_notification(row.pk, sent_at)
    row.refresh_from_db()
    assert row.status == "sent"
    done_window = Window(sent_at, 5 * MINUTE)
    done_report = delivery_health(sent_at, 5 * MINUTE, window=done_window)
    assert done_report.counts["overdue_notifications"] == 0
    assert done_report.counts["failed_notifications"] == 0
    record(observation(done_report, done_window), sent_at)
    assert "overdue_notifications" not in standing_since()


def test_an_unparked_zero_attempt_update_clears_stale_retry_for_a_new_change(
    transport: Morning,
) -> None:
    row = transport.change()
    due = row.scheduled_for

    with transport.patch.context() as fault:
        fault.setattr(jobs._unread_outages, "met_by", lambda *_args, **_kwargs: True)
        transport.at(due)
        assert not process_notification(row.pk, due)
    row.refresh_from_db()
    assert (row.status, row.attempts, row.last_error) == ("retry", 0, "mail_preparation_failed")

    t_park = row.available_at + MINUTE
    transport.publish(t_park - SECOND, 50)
    transport.at(t_park)
    enqueue_due(t_park)
    row.refresh_from_db()
    assert (row.status, row.attempts, row.update_decision_reason) == (
        "retry",
        0,
        "no_longer_material",
    )

    new_change = t_park + 5 * MINUTE
    transport.publish(new_change, 40)
    transport.at(new_change)
    enqueue_due(new_change)
    row.refresh_from_db()
    assert (row.status, row.attempts, row.last_error, row.update_decision_reason) == (
        "pending",
        0,
        "",
        "",
    )

    # Waiting for the new forecast to prepare moves `available_at` forward and must not trigger a
    # false overdue alarm from the cleared pre-park deferral.
    wait_at = row.scheduled_for + 6 * MINUTE
    with transport.patch.context() as wait:
        wait.setattr(preparation, "method_waiting", lambda *_args, **_kwargs: True)
        transport.at(wait_at)
        assert not process_notification(row.pk, wait_at)
    row.refresh_from_db()
    assert (row.status, row.attempts) == ("pending", 0)
    assert row.available_at > wait_at
    assert health_count("overdue_notifications", wait_at) == 0


def test_a_mail_that_never_matches_its_figures_slows_down_and_raises_an_alarm(
    transport: Morning,
) -> None:
    m = transport
    m.publish(SLOT - HOUR)

    def differs(*_: object) -> bool:
        raise FigureChangedError

    with m.patch.context() as fault:
        fault.setattr(jobs, "revalidate_before_transmit", differs)
        assert day(m, "09:00", "11:30", 1) == []
    row = Delivery.objects.get()
    assert row.attempts < 25
    assert health_count("overdue_notifications", at("11:30")) == 1

    assert len(day(m, "11:31", "11:42", 1)) == 1


def test_a_stop_is_mailed_after_an_update_skipped_for_its_recipients(morning: Morning) -> None:
    m = morning
    m.change()
    m.configure(CHANGE + MINUTE, addresses=(BOB,))
    assert day(m, "10:15", "10:20") == []
    assert rows()[-1] == ("sale", "skipped", "no_recipients")
    m.configure(at("10:25"))
    assert day(m, "10:25", "10:55") == []
    m.outage(at("11:00"))

    assert day(m, "11:00", "15:29") == ["11:15"]
    assert " 0.00 MWh" in str(mail.outbox[-1].body)


def test_a_worker_that_dies_after_seven_refusals_leaves_the_mail_to_the_next(
    transport: Morning,
) -> None:
    m = transport
    m.publish(SLOT - HOUR)
    row = m.regular()

    def refuse() -> None:
        raise NotSentError

    def die() -> None:
        raise _WorkerDiedError

    OpeningBackend.action = refuse
    for _ in range(7):
        assert not process_notification(row.pk, row.available_at)
        row.refresh_from_db()
    assert (row.status, row.attempts) == ("retry", 7)
    OpeningBackend.action = die
    with pytest.raises(_WorkerDiedError):
        process_notification(row.pk, row.available_at)
    OpeningBackend.action = None
    ended = row.available_at + jobs.LEASE_DURATION + SECOND
    assert not process_notification(row.pk, ended)
    row.refresh_from_db()
    assert (row.status, row.attempts, row.interrupted_attempts) == ("retry", 8, 1)

    assert process_notification(row.pk, ended)

    row.refresh_from_db()
    assert (row.status, row.interrupted_attempts) == ("sent", 0)


@pytest.mark.parametrize("trouble", ["short_refusal", "revoked", "long_refusal"])
def test_the_days_mail_leaves_soon_after_the_mail_service_works_again(
    transport: Morning, trouble: str
) -> None:
    m = transport
    m.publish(SLOT - HOUR)
    back = SLOT + {"short_refusal": 20, "revoked": 10, "long_refusal": 160}[trouble] * MINUTE

    def refuse() -> None:
        if trouble == "revoked":
            raise PermanentlyNotSentError(code=MailFailure.AUTHORIZATION_REVOKED)
        raise NotSentError(code=MailFailure.RATE_LIMITED)

    OpeningBackend.action = refuse
    assert cycles(m.at, SLOT, back - MINUTE) == []
    health = delivery_health(back - MINUTE).counts
    assert (health["overdue_notifications"], health["failed_notifications"]) == (1, 0)
    assert health["mail_authentication_failures"] == (trouble == "revoked")
    OpeningBackend.action = None

    assert len(cycles(m.at, back, back + 11 * MINUTE)) == 1
    assert cycles(m.at, back + 12 * MINUTE, PLAN, 15 * MINUTE) == []
    assert health_count("failed_notifications", PLAN) == 0


def test_a_refused_update_is_tried_once_more_just_before_its_gate_closes(
    transport: Morning,
) -> None:
    row = transport.change(at=SALE - 20 * MINUTE)

    def refuse(_message: EmailMessage) -> None:
        raise NotSentError

    OpeningBackend.reply = refuse
    Delivery.objects.filter(pk=row.pk).update(attempts=9)
    assert cycles(transport.at, SALE - 5 * MINUTE, SALE - 5 * MINUTE) == []
    row.refresh_from_db()
    assert row.available_at == SALE - MINUTE
    OpeningBackend.reply = None

    assert cycles(transport.at, SALE - 4 * MINUTE, SALE) == ["12:24"]


@pytest.mark.parametrize("ended", ["refused", "cancelled"])
def test_an_update_that_ended_unsent_gives_way_only_to_a_newer_change(
    transport: Morning, ended: str
) -> None:
    m = transport
    row = m.change()
    if ended == "refused":

        def refuse(_message: EmailMessage) -> None:
            raise PermanentlyNotSentError

        OpeningBackend.reply = refuse
        assert cycles(m.at, DUE, DUE) == []
        OpeningBackend.reply = None
    else:
        m.configure(CHANGE + MINUTE, enabled=False)
        m.configure(CHANGE + 2 * MINUTE)
    row.refresh_from_db()
    assert row.status == ("failed" if ended == "refused" else "cancelled")
    assert cycles(m.at, DUE, DUE + 40 * MINUTE, 5 * MINUTE) == []
    m.outage(at("11:00"))

    assert day(m, "11:00", "15:29") == ["11:15"]
    assert "replaces the 09:00 email." in str(OpeningBackend.sent[-1].body)


def _skipped_as_provisional(m: Morning) -> MethodIssue:
    row = on_record_days(m.publish(SLOT - HOUR), 13)
    assert day(m, "09:00", "09:45") == []
    assert rows() == [("", "skipped", "provisional_forecast")]
    return row


def _settle(row: MethodIssue, moment: datetime) -> None:
    stored_again(lowered_version(row, moment), diagnostics={"method": {"record_days": 14}})


def test_a_forecast_that_settles_after_the_skipped_mail_is_mailed_once(morning: Morning) -> None:
    m = morning
    row = _skipped_as_provisional(m)
    skipped = Delivery.objects.get()
    _settle(row, at("09:50"))
    together = Barrier(2)

    def dispatch() -> bool:
        try:
            together.wait(10)
            return any(process_notification(pk, at("09:50")) for pk in enqueue_due(at("09:50")))
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [pool.submit(dispatch) for _ in range(2)]
        assert sorted(result.result(30) for result in results) in ([False, False], [False, True])
    day(m, "09:55", "15:29")

    assert len(mail.outbox) == 1
    sent = Delivery.objects.get()
    assert (sent.pk, sent.status) == (skipped.pk, "sent")


@pytest.mark.parametrize("reason", ["too_late", "restored", "off_and_on"])
def test_a_skipped_mail_stays_skipped(morning: Morning, reason: str) -> None:
    m = morning
    row = _skipped_as_provisional(m)
    first = "15:26" if reason == "too_late" else "10:00"
    if reason == "restored":
        hold = restore_hold.hold_after_restore("recovery", at("09:55")).hold
        restore_hold.lift(m.system.admin, hold.recovery, at("09:55"), at("09:55"))
    if reason == "off_and_on":
        m.configure(at("09:50"), enabled=False)
        m.configure(at("09:55"))
    _settle(row, at(first) - MINUTE)

    assert day(m, first, "15:29") == []
    assert rows() == [("", "skipped", "provisional_forecast")]


def test_a_wrong_stop_withdrawn_the_same_day_brings_the_mail(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    rp, _ = seed_replay_mail_plant(monkeypatch, settings, label="provisional")
    today, _ = local_day_bounds(LIVE_SLOT.date(), "Europe/Istanbul")
    wrong = rp.outage(today - 3 * DAY, today - 2 * DAY, recorded_at=LIVE_SLOT + 5 * MINUTE)
    use_reserve(monkeypatch, reserve_method([], 13))
    for row in MethodIssue.objects.filter(plant=rp.plant):
        rewrite(
            row,
            version="open-blend-v6",
            diagnostics={**row.diagnostics, "method": {"record_days": 13}},
        )

    def corrected(moment: datetime) -> None:
        rp.at(moment)
        with without_reconcile_time_budget():
            reconcile_forecast_updates(moment)
        for state in ForecastUpdateState.objects.filter(plant=rp.plant):
            deliver_forecast_update(state.pk, bypass_admission=True)

    def clock(hour: int, minute: int) -> datetime:
        return datetime.combine(LIVE_SLOT.date(), time(hour, minute), ISTANBUL)

    corrected(LIVE_SLOT + 10 * MINUTE)
    assert cycles(rp.at, clock(9, 0), clock(9, 50), 5 * MINUTE) == []
    assert rows() == [("", "skipped", "provisional_forecast")]
    rp.cancel(wrong, clock(9, 50))
    use_reserve(monkeypatch, reserve_method([], 14))
    corrected(clock(9, 50) + 30 * SECOND)

    assert len(cycles(rp.at, clock(9, 51), clock(15, 29), 5 * MINUTE)) == 1, rows()


def test_a_late_morning_forecast_that_is_settled_is_mailed(morning: Morning) -> None:
    """Yesterday's forecast for tomorrow stood on 13 counted days, this morning's stands on 14."""
    m = morning
    on_record_days(issue(m.facts, TOMORROW, SLOT - DAY - HOUR, 50), 13)
    MethodSlotJob.objects.update(
        status=SlotStatus.RETRY, available_at=SLOT - HOUR, finished_at=None
    )
    assert day(m, "09:00", "09:05") == []
    on_record_days(m.publish(at("09:05")), 14)
    MethodSlotJob.objects.update(status=SlotStatus.SUCCEEDED, finished_at=at("09:05"))

    assert day(m, "09:06", "15:29") == ["09:06"]


def test_a_change_refused_while_it_is_assessed_opens_no_second_update(transport: Morning) -> None:
    m = transport
    row = m.change()
    m.at(DUE)
    compare = update_assessment.compare_tomorrow_figure

    def refuse(_message: EmailMessage) -> None:
        raise PermanentlyNotSentError

    def refused_meanwhile(evidence: update_assessment.Evidence) -> update_assessment.Assessment:
        m.patch.setattr(update_assessment, "compare_tomorrow_figure", compare)
        OpeningBackend.reply = refuse
        assert not process_notification(row.pk, DUE)
        return compare(evidence)

    m.patch.setattr(update_assessment, "compare_tomorrow_figure", refused_meanwhile)
    enqueue_due(DUE)

    assert rows() == [("", "sent", ""), ("sale", "failed", "mail_rejected")]


@pytest.mark.parametrize("change", [{"enabled": False}, {"effective_from": SLOT + MINUTE}])
def test_a_skipped_mail_stays_skipped_when_email_is_turned_off_meanwhile(
    morning: Morning, change: dict[str, object]
) -> None:
    m = morning
    row = _skipped_as_provisional(m)
    _settle(row, at("09:50"))

    def turned_off_meanwhile(*_: object) -> bool:
        ReminderSchedule.objects.update(**change)
        return False

    m.patch.setattr(scheduler, "record_too_short", turned_off_meanwhile)

    assert enqueue_due(at("09:55")) == [Delivery.objects.get().pk]
    assert rows() == [("", "skipped", "provisional_forecast")]
