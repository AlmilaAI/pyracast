from datetime import datetime

import httpx
import pytest
from django.core import mail

from pyracast.forecast_method.contract import Member
from pyracast.method_forecasts.runtime import deliver_method_issue
from pyracast.notifications.jobs import process_notification
from pyracast.notifications.models import NotificationDelivery, ReminderSchedule
from pyracast.notifications.preparation import compose
from pyracast.plants.models import MethodIssue
from tests.support.late_morning import (
    FINAL,
    LAST_LABEL_DEADLINE,
    LATE,
    SECOND,
    ComputeClock,
    Provider,
    assert_labelled_by_their_weather,
    assert_labels_never_decrease,
    catch_up_job,
    fail_access_once,
    reminder,
    retry_after_a_minute,
    send_reminders_at,
    stop,
    used_weather,
)
from tests.support.morning import (
    CATCH_UP,
    DAY,
    DAYS,
    MINUTE,
    REFERENCE,
    TICK,
    TOMORROW,
    WINDOW,
    Morning,
    is_gate,
    morning_version,
    weather,
)
from tests.support.morning import morning as morning
from tests.support.weather_loads import verified_absence

pytestmark = pytest.mark.django_db(transaction=True)
DATA_LINE = {
    "en": "Forecast data: 3 Dec 2026, 13:00 (UTC+3)",
    "tr": "Tahmin verisi: 3 Aral\u0131k 2026, 13:00 (UTC+3)",
}


def late_icon(request: httpx.Request) -> httpx.Response:
    return verified_absence(request) if is_gate(request, Member.ICON_GLOBAL) else weather(request)


def yesterdays_morning(morning: Morning, *clocks: str) -> MethodIssue:
    morning_version(morning)
    morning.hold_previous()
    send_reminders_at(morning, *clocks)
    morning.cycle(REFERENCE - DAY + TICK)
    return morning.rows().get(reference_at=REFERENCE - DAY, target_date=TOMORROW)


def sent(morning: Morning, send: datetime) -> NotificationDelivery:
    morning.cycle(max(morning.now, send), deliver=False)
    morning.cycle(max(morning.now, reminder(send).available_at), deliver=False)
    assert process_notification(reminder(send).pk, morning.now)
    delivery = reminder(send)
    assert delivery.status == "sent"
    assert delivery.method_issue is not None
    assert delivery.prepared_at is not None
    assert all(
        run.fetched_at <= delivery.prepared_at for run in used_weather(delivery.method_issue)
    )
    return delivery


@pytest.mark.parametrize("language", ["en", "tr"])
def test_reminders_around_a_recovered_morning_select_the_weather_read_by_their_composition(
    morning: Morning, language: str
) -> None:
    yesterdays_morning(morning, "12:55", "13:00", "13:15")
    ReminderSchedule.objects.filter(region=morning.system.region).update(language=language)
    early, on_time, later = LATE - 5 * MINUTE, LATE, LATE + 15 * MINUTE
    Provider(morning, answer_takes=SECOND)
    morning.cycle(LATE, deliver=False)
    for send in (early, on_time):
        assert not process_notification(reminder(send).pk, LATE)
    deliver_method_issue(morning.job().pk)
    recovered = morning.rows().get(reference_at=REFERENCE, target_date=TOMORROW)
    assert recovered.slot_at > LATE
    assert_labelled_by_their_weather([recovered], LATE + SECOND)
    for send in (early, on_time, later):
        delivery = sent(morning, send)
        assert (delivery.method_issue_id, delivery.forecast_kind) == (recovered.pk, "current")
        assert delivery.prepared_message is not None
        assert DATA_LINE[language] in delivery.prepared_message["body"]
    for send in (early, on_time):
        assert compose(reminder(send), LATE.replace(hour=12)).issue == recovered
    assert len(mail.outbox) == 3
    assert_labels_never_decrease(morning)


def test_a_reminder_waits_for_a_late_final_check_whose_weather_was_read_before_its_slot(
    morning: Morning,
) -> None:
    saved = yesterdays_morning(morning, "13:15")
    send = LATE + 15 * MINUTE
    retry_after_a_minute(morning)
    clock = ComputeClock(spent_after_requests=len(Member))
    clock.install(morning)
    Provider(morning, clock.counted(weather), answer_takes=SECOND)
    catch_up_job(morning, CATCH_UP[-2])
    morning.cycle(send - 10 * SECOND)
    assert (morning.job().phase, morning.job().status) == ("catch_up", "retry")
    clock.elapsed, clock.spent_after_requests = 0.0, None

    morning.cycle(send, deliver=False)
    assert not process_notification(reminder(send).pk, send)
    morning.cycle(morning.job().available_at)

    recovered = morning.rows().get(reference_at=REFERENCE, target_date=TOMORROW)
    assert recovered.slot_at < send
    delivery = sent(morning, send)
    assert (delivery.method_issue_id, delivery.forecast_kind) == (recovered.pk, "current")
    assert delivery.method_issue_id != saved.pk
    assert len(mail.outbox) == 1


def test_a_reminder_after_an_interrupted_window_end_selects_no_unpaid_row(
    morning: Morning,
) -> None:
    yesterdays_morning(morning, "09:20", "10:00")
    provider = Provider(morning, late_icon)
    for check in WINDOW[:-1]:
        morning.cycle(check + TICK)
    provider.answer = stop
    with pytest.raises(SystemExit):
        morning.cycle(WINDOW[-1] + TICK)
    provider.answer = weather
    early = CATCH_UP[0] - 5 * MINUTE

    morning.cycle(CATCH_UP[0] + 5 * MINUTE)

    assert list(
        morning.rows().filter(reference_at=REFERENCE).values_list("target_date", "slot_at")
    ) == [(day, CATCH_UP[0]) for day in DAYS]
    assert morning.job().status == "succeeded"
    delivery = sent(morning, early)
    assert delivery.method_issue is not None
    before = compose(delivery, early).issue
    assert before is not None
    assert before.reference_at < REFERENCE
    assert before.slot_at <= early
    assert delivery.method_issue.reference_at == REFERENCE
    assert delivery.method_issue.slot_at == CATCH_UP[0]
    assert delivery.method_issue.issued_at <= morning.now
    morning.cycle(CATCH_UP[1] + TICK)
    assert list(
        morning.rows().filter(reference_at=REFERENCE).values_list("target_date", "slot_at")
    ) == [(day, CATCH_UP[0]) for day in DAYS]
    later = sent(morning, CATCH_UP[1] + 5 * MINUTE)
    assert later.forecast_kind == "current"
    assert later.method_issue is not None
    assert later.method_issue.slot_at == CATCH_UP[0]
    assert len(mail.outbox) == 2
    assert_labels_never_decrease(morning)


@pytest.mark.parametrize("cause", ["interrupted", "failed"])
def test_a_window_end_missed_past_the_grid_is_paid_once_at_the_final_check(
    morning: Morning, cause: str
) -> None:
    yesterdays_morning(morning, "12:30")
    provider = Provider(morning, late_icon)
    for check in WINDOW[:-1]:
        morning.cycle(check + TICK)
    if cause == "interrupted":
        provider.answer = stop
        with pytest.raises(SystemExit):
            morning.cycle(WINDOW[-1] + TICK)
    else:
        fail_access_once(morning)
        morning.cycle(WINDOW[-1] + TICK)
        assert (morning.job().status, morning.job().check_retry) == ("retry", None)
    provider.answer = weather
    before = len(provider.requests)
    rows = morning.rows().filter(reference_at=REFERENCE)

    morning.cycle(FINAL + 5 * MINUTE)
    if cause == "interrupted":
        assert list(rows.values_list("target_date", "slot_at")) == [(day, FINAL) for day in DAYS]
        assert len(provider.requests) == before + 1
    morning.cycle(FINAL + 5 * MINUTE + 30 * SECOND)

    assert 0 < len(provider.requests) - before <= len(Member)
    assert list(rows.values_list("target_date", "slot_at")) == [(day, FINAL) for day in DAYS]
    delivery = sent(morning, LAST_LABEL_DEADLINE + 5 * MINUTE)
    assert delivery.forecast_kind == "current"
    assert delivery.method_issue == rows.get(target_date=TOMORROW)
    assert len(mail.outbox) == 1
    assert_labels_never_decrease(morning)
