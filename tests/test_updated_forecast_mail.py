import re
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from html import unescape
from threading import Event
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from allauth.account.models import EmailAddress
from django.conf import LazySettings
from django.core import mail
from django.core.mail import EmailMessage, EmailMultiAlternatives
from django.core.management import call_command
from django.db import IntegrityError, connection, connections, transaction
from django.test import Client, override_settings
from django.urls import reverse
from django.utils import translation

from pyracast import trash
from pyracast.accounts.authorization import Member
from pyracast.background.clock import Clock
from pyracast.incidents import open_losses
from pyracast.incidents.evidence import pinned_incidents
from pyracast.incidents.models import StopDecision
from pyracast.incidents.open_losses import OpenLossQuestionKind
from pyracast.incidents.operations import record_open_loss_answer
from pyracast.local_time import local_day_bounds
from pyracast.mail.errors import (
    DeliveryUncertainError,
    MailFailure,
    NotSentError,
)
from pyracast.method_forecasts import issue_basis
from pyracast.method_forecasts.forecast_update_reconcile import reconcile_forecast_updates
from pyracast.method_forecasts.forecast_update_runtime import deliver_forecast_update
from pyracast.notifications import jobs
from pyracast.notifications.formats import assumed_day, subject_day
from pyracast.notifications.jobs import process_notification
from pyracast.notifications.models import DEFAULT_SEND_TIME
from pyracast.notifications.models import NotificationDelivery as Delivery
from pyracast.notifications.overview import reminder_overview, reminder_summaries
from pyracast.notifications.reminder_slot import edition, slot_days
from pyracast.notifications.scheduler import enqueue_due
from pyracast.notifications.send_window import regular_slot
from pyracast.orchestration import restore_hold
from pyracast.plants.capacity import Row
from pyracast.plants.method_outlook import has_settled_forecast
from pyracast.plants.models import (
    ForecastUpdateState,
    MethodIssue,
    MethodIssueOrigin,
    MethodIssueVersion,
    Plant,
    PlantConfiguration,
)
from pyracast.plants.operations import set_plant_forecast_interval
from pyracast.regions.models import Region
from pyracast.update_clock import morning_of
from pyracast.weather_centres.runs import bid_run
from tests.support.admin_setup import setup_url
from tests.support.api import verified_admin
from tests.support.delivery_health import health_count
from tests.support.domain import NOW, System
from tests.support.forecast_replay import (
    DAY,
    FIRST,
    HOUR,
    fixed_history,
    replay_plant,
    without_reconcile_time_budget,
)
from tests.support.immutable_rows import replace_rows
from tests.support.invariants import stored_again
from tests.support.lock_order import lock_order
from tests.support.method_email import TODAY, TOMORROW, earlier_forecast, issue
from tests.support.method_email import local_mail as local_mail
from tests.support.method_issues import HISTORY_FROM, LIVE_SLOT
from tests.support.notification_transmission import BACKEND, OpeningBackend
from tests.support.notifications import SLOT, attached_sheet
from tests.support.outage_cards import outage_card
from tests.support.production_changes import edit, write
from tests.support.updated_forecast_mail import (
    ALICE,
    BOB,
    CAROL,
    CHANGE,
    DUE,
    MINUTE,
    NOON,
    PLAN,
    SALE,
    SECOND,
    YESTERDAY,
    Morning,
    lowered_version,
    mail_plant,
    mail_schedule,
    on_record_days,
    worked_into,
)
from tests.support.updated_forecast_mail import morning as morning

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture(autouse=True)
def _hold_reconcile_time_budget() -> Iterator[None]:
    with without_reconcile_time_budget():
        yield


@pytest.fixture
def transport(morning: Morning) -> Iterator[Morning]:
    OpeningBackend.action, OpeningBackend.reply, OpeningBackend.sent = None, None, []
    try:
        with override_settings(MAILERS={"default": {"BACKEND": BACKEND}}):
            yield morning
    finally:
        OpeningBackend.action, OpeningBackend.reply, OpeningBackend.sent = None, None, []


def _no_change(morning: Morning, at: datetime) -> None:
    enqueue_due(at)
    assert Delivery.objects.filter(schedule=morning.schedule).count() == 1


def test_only_visible_changes_outside_the_hourly_band_or_at_the_daily_threshold_send(
    morning: Morning,
) -> None:
    morning.publish(SLOT - HOUR, hours=(10, 90))
    first = morning.sent()
    for index, hours in enumerate(((9.7001, 87.3009), (12, 90), (8, 90), (10, 90))):
        at = SLOT + (index + 1) * MINUTE
        morning.publish(at, hours=hours)
        _no_change(morning, at)
    morning.publish(CHANGE, hours=(9.7, 87.3))
    sale = morning.update(CHANGE)
    assert sale.predecessor_id == first.pk
    assert process_notification(sale.pk, DUE)
    # Over 20% of the hour (+1.94 MWh) but under 2% of the 100 MW plant (2.0 MWh): stays silent.
    morning.publish(NOON, hours=(11.640097, 87.3))
    enqueue_due(SALE + 4 * MINUTE)
    assert Delivery.objects.filter(schedule=morning.schedule, gate="plan").count() == 0
    # Over 20% of the hour AND over 2% of the 100 MW plant (+2.01 MWh), under 3% of the day: sends.
    morning.publish(NOON + MINUTE, hours=(11.71, 87.3))
    plan = morning.update(SALE + 5 * MINUTE, "plan")
    assert process_notification(plan.pk, plan.scheduled_for)


def test_dim_hour_weather_move_waits_for_two_percent_of_power_while_outages_keep_eight_percent(
    morning: Morning,
) -> None:
    morning.publish(SLOT - HOUR, hours=(1, 99))
    morning.sent()
    # +150% on a dim hour (+1.5 MWh), but under 2% of the 100 MW plant (2.0 MWh): no weather mail.
    morning.publish(CHANGE, hours=(2.5, 99))
    _no_change(morning, CHANGE)
    # Outage record changed on that same dim hour: >8% rule still sends without the 2% floor.
    recorded = CHANGE + MINUTE
    outage = morning.outage(recorded, effect="reduced_capacity", since=TODAY, until=None)
    worked_into(morning.publish(recorded, hours=(2.5, 99)), outage)
    assert morning.update(recorded).source_changed_at == recorded


@pytest.mark.parametrize(
    ("effect", "since", "until"),
    [
        ("reduced_capacity", TODAY, None),
        ("plant_stopped", TOMORROW, local_day_bounds(TOMORROW, "Europe/Istanbul")[0] + 3 * HOUR),
    ],
)
def test_an_hour_of_tomorrow_counts_from_a_lower_limit_once_an_outage_record_changed(
    morning: Morning, effect: str, since: date, until: datetime | None
) -> None:
    m = morning
    m.publish(SLOT - HOUR, hours=(10, 90))
    m.sent()
    m.publish(CHANGE, hours=(9, 90))
    _no_change(m, CHANGE)
    recorded = CHANGE + MINUTE
    outage = m.outage(recorded, effect=effect, since=since, until=until)
    worked_into(m.publish(recorded, hours=(9, 90)), outage)
    assert m.update(recorded).source_changed_at == recorded


def test_only_a_forecast_that_the_customer_sees_sends_an_update(morning: Morning) -> None:
    hidden = datetime.combine(TODAY, time(10, 15), UTC)
    morning.publish(SLOT - HOUR)
    morning.sent()
    issue(
        morning.facts,
        TOMORROW,
        hidden,
        20,
        reference=morning_of(hidden),
        origin=MethodIssueOrigin.SHADOW,
    )
    _no_change(morning, hidden)
    issue(morning.facts, TOMORROW, hidden, 20, reference=morning_of(hidden))
    assert morning.update(hidden, "plan").source_changed_at == hidden


def _later_round(morning: Morning, at: datetime, power: float = 20) -> MethodIssue:
    return issue(
        morning.facts,
        TOMORROW,
        at,
        power,
        reference=at,
        inputs={
            "centre_runs": {
                "target": {"weathernext": {"starts_at": bid_run(TOMORROW).starts_at.isoformat()}}
            }
        },
    )


def test_the_daily_email_keeps_the_forecast_of_its_send_time_and_the_update_takes_the_newest(
    morning: Morning,
) -> None:
    own = morning.publish(SLOT - 10 * MINUTE)
    first = morning.regular()
    later = _later_round(morning, CHANGE)
    morning.at(CHANGE)

    assert process_notification(first.pk, CHANGE)

    first.refresh_from_db()
    assert (first.method_issue_id, first.forecast_kind) == (own.pk, "current")
    update = morning.update(CHANGE)
    assert process_notification(update.pk, DUE)
    update.refresh_from_db()
    assert (update.method_issue_id, update.forecast_kind) == (later.pk, "current")


def test_a_daily_email_due_after_a_later_round_carries_that_round(morning: Morning) -> None:
    morning.publish(SLOT - HOUR)
    morning.configure(SLOT - HOUR, send_time=time(14))
    later = _later_round(morning, CHANGE)

    first = morning.sent(SLOT + 5 * HOUR)

    assert (first.method_issue_id, first.forecast_kind) == (later.pk, "current")


def test_a_forecast_that_turns_provisional_sends_no_second_email(morning: Morning) -> None:
    row = on_record_days(morning.publish(SLOT - HOUR), 14)
    first = morning.sent()
    assert first.method_issue_id == row.pk

    stored_again(lowered_version(row, CHANGE), diagnostics={"method": {"record_days": 13}})
    _no_change(morning, CHANGE)
    on_record_days(morning.publish(NOON, 20), 13)
    _no_change(morning, NOON)

    on_record_days(morning.publish(NOON + HOUR, 20), 14)
    assert morning.update(NOON + HOUR, "plan").predecessor_id == first.pk


@pytest.mark.parametrize("provisional_before", [False, True])
def test_the_email_starts_with_the_first_settled_forecast(
    morning: Morning, provisional_before: bool
) -> None:
    if provisional_before:
        on_record_days(earlier_forecast(morning.facts), 9)
    row = morning.regular()
    assert not process_notification(row.pk, SLOT)
    row.refresh_from_db()
    assert (row.status, row.last_error) == ("skipped", "provisional_forecast")
    assert mail.outbox == []

    morning.publish(SLOT + HOUR)
    morning.at(SLOT + HOUR)
    enqueue_due(SLOT + HOUR)

    row.refresh_from_db()
    assert row.status == "pending"
    assert process_notification(row.pk, SLOT + HOUR)
    assert len(mail.outbox) == 1


def test_the_first_email_waits_for_a_settled_forecast_that_it_may_carry(morning: Morning) -> None:
    row = morning.regular()
    assert not process_notification(row.pk, SLOT)

    _later_round(morning, CHANGE)
    morning.at(CHANGE)
    enqueue_due(CHANGE)

    row.refresh_from_db()
    assert (row.status, row.last_error) == ("skipped", "provisional_forecast")
    assert mail.outbox == []


@pytest.mark.parametrize("quarters", [False, True])
def test_the_first_email_leaves_out_a_provisional_today(morning: Morning, quarters: bool) -> None:
    today = issue(morning.facts, TODAY, SLOT - 24 * HOUR, 40)
    on_record_days(today, 13)
    on_record_days(morning.publish(SLOT - HOUR, quarters=quarters), 14)

    first = morning.sent()

    (message,) = mail.outbox
    assert isinstance(message, EmailMultiAlternatives)
    assert "100.00 MWh" in message.body
    for text in (str(message.body), unescape(str(message.alternatives[0][0]))):
        assert "Tomorrow" in text
        assert "Today" not in text
        assert "No forecast data" not in text
    cells = [cell.value for row in attached_sheet(message).iter_rows() for cell in row]
    assert not any("no forecast data" in str(value) for value in cells)
    assert not any(isinstance(value, datetime) and value.date() == TODAY for value in cells)
    assert first.today_issue_id is None


@pytest.mark.parametrize(("issued_on", "updated_on"), [(13, 14), (14, 13)])
def test_the_email_has_begun_when_the_last_update_was_settled(
    morning: Morning, issued_on: int, updated_on: int
) -> None:
    row = on_record_days(earlier_forecast(morning.facts), issued_on)
    stored_again(
        lowered_version(row, row.issued_at + MINUTE),
        diagnostics={"method": {"record_days": updated_on}},
    )

    assert has_settled_forecast(row.plant_id, SLOT) is (updated_on == 14)
    assert has_settled_forecast(row.plant_id, row.issued_at) is (issued_on == 14)


def test_a_forecast_that_turns_provisional_before_sending_is_not_mailed(
    morning: Morning, monkeypatch: pytest.MonkeyPatch
) -> None:
    morning.publish(SLOT - HOUR)
    answers = iter((False, True))
    monkeypatch.setattr(jobs, "record_too_short", lambda *_: next(answers))
    row = morning.regular()

    assert not process_notification(row.pk, SLOT)

    row.refresh_from_db()
    assert (row.status, row.last_error) == ("skipped", "provisional_forecast")
    assert mail.outbox == []


def test_quarter_hours_offset_and_invisible_shoulder_changes(morning: Morning) -> None:
    morning.publish(SLOT - HOUR, hours=(0.0036, 50))
    morning.sent()
    morning.publish(SLOT + MINUTE, hours=(0.0044, 50))
    _no_change(morning, SLOT + MINUTE)
    # Dim shoulder hour below 2% of 100 MW AC capacity stays suppressed.
    morning.publish(SLOT + 2 * MINUTE, hours=(0, 50))
    _no_change(morning, SLOT + 2 * MINUTE)
    morning.publish(CHANGE, hours=(2.1, 50))
    row = morning.update(CHANGE)
    assert process_notification(row.pk, DUE)
    p = morning.system
    set_plant_forecast_interval(
        Member(p.member), p.tenant.pk, p.region.pk, morning.facts.plant_id, 15
    )
    morning.publish(NOON, hours=(0, 50), quarters=True)
    plan = morning.update(SALE + 5 * MINUTE, "plan")
    assert process_notification(plan.pk, plan.scheduled_for)
    plan.refresh_from_db()
    assert plan.tomorrow_served_minutes == 15


def test_offsetting_hours_and_unchanged_unknown_outage(morning: Morning) -> None:
    stop = morning.outage(SLOT - MINUTE, effect="unknown")
    morning.publish(SLOT - HOUR)
    morning.sent()
    morning.publish(CHANGE, hours=(61, 39))
    _no_change(morning, CHANGE)
    morning.cancel(stop, CHANGE + MINUTE)
    update = morning.update(CHANGE + MINUTE)
    assert update.source_changed_at == CHANGE + MINUTE
    assert process_notification(update.pk, DUE + MINUTE)
    morning.publish(NOON, hours=(50, 50))
    assert process_notification(morning.update(SALE + 5 * MINUTE, "plan").pk, SALE + 5 * MINUTE)


def test_small_unlicensed_plant_gets_an_update_without_the_previous_mail_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    m = mail_plant(monkeypatch, small=True)
    m.publish(SLOT - HOUR, 0.005)
    m.sent()
    Delivery.objects.filter(schedule__region__plant=m.facts.plant_id).update(prepared_message=None)
    m.publish(CHANGE, 0.0052)
    update = m.update(CHANGE)
    assert process_notification(update.pk, DUE)
    assert "10.4 kWh" in str(mail.outbox[-1].body)


def test_market_cutoffs_are_independent_of_local_midnight_and_dst() -> None:
    from pyracast.notifications.send_window import can_open_gate_send, update_due_at
    from pyracast.plants.plan_source import MarketGate, gate_window

    for day, hours in ((date(2027, 1, 8), 24), (date(2027, 3, 28), 23), (date(2027, 10, 31), 25)):
        start, end = local_day_bounds(day, "Europe/Berlin")
        assert end - start == hours * HOUR
        cutoff = datetime.combine(day - DAY, time(9, 25), UTC)
        sale = gate_window(MarketGate.SALE, day)
        plan = gate_window(MarketGate.PLAN, day)
        assert (sale.cutoff_at, plan.cutoff_at) == (cutoff, cutoff + 3 * HOUR)
        assert plan.window_start == cutoff + 5 * MINUTE
        for zone in (ZoneInfo("Europe/Berlin"), ZoneInfo("Europe/Istanbul")):
            edit = (cutoff - 10 * MINUTE).astimezone(zone)
            assert update_due_at(sale, edit) == cutoff - MINUTE
            assert not can_open_gate_send(sale, cutoff - 30 * SECOND, cutoff)
            assert can_open_gate_send(plan, cutoff - 30 * SECOND, plan.window_start)


def test_cosmetic_edits_and_a_stop_entered_again_send_nothing(morning: Morning) -> None:
    from pyracast.notifications import update_assessment
    from pyracast.notifications.preparation import overlay_record_signature

    m = morning
    stop = m.outage(SLOT - 2 * HOUR)
    reconcile_forecast_updates(SLOT - HOUR)
    m.publish(SLOT - HOUR)
    m.sent()
    calls = []
    compare = update_assessment.compare_tomorrow_figure

    def traced(*args: Any, **kwargs: Any) -> Any:
        calls.append(connection.in_atomic_block)
        return compare(*args, **kwargs)

    m.patch.setattr(update_assessment, "compare_tomorrow_figure", traced)
    edited = m.outage(CHANGE, previous=stop, title="Different title")
    _no_change(m, CHANGE)
    _no_change(m, CHANGE + 30 * SECOND)
    assert calls == [False]
    m.cancel(edited, CHANGE + MINUTE)
    new = m.outage(CHANGE + 2 * MINUTE)
    m.outage(CHANGE + 3 * MINUTE, previous=new, title="Correction")
    _no_change(m, CHANGE + 4 * MINUTE)
    assert calls == [False, False]
    start, end = local_day_bounds(TOMORROW, "Europe/Istanbul")
    old, other = pinned_incidents(
        m.facts.plant_id, [stop.revisions.get(revision=1).pk, new.revisions.get(revision=1).pk]
    )
    night = replace(old, starts_at=start, ends_at=start + HOUR)
    split = replace(other, starts_at=start + HOUR, ends_at=end)
    assert overlay_record_signature((night,), start, end)
    assert overlay_record_signature((night, split), start, end) != overlay_record_signature(
        (old,), start, end
    )
    assert not overlay_record_signature((replace(old, ends_at=start),), start, end)


def test_quiet_time_reversion_and_reopening(morning: Morning) -> None:
    m = morning
    m.publish(SLOT - HOUR)
    m.sent()
    stop = m.outage(CHANGE)
    row = m.update(CHANGE)
    assert row.scheduled_for == DUE
    m.cancel(stop, CHANGE + MINUTE)
    parked = m.update(CHANGE + MINUTE)
    assert parked.pk == row.pk
    assert parked.available_at > SALE
    assert parked.update_decision_reason == "no_longer_material"
    assert not process_notification(row.pk, DUE)
    again = m.outage(CHANGE + 5 * MINUTE)
    m.outage(CHANGE + 6 * MINUTE, previous=again, title="Correction")
    reopened = m.update(CHANGE + 6 * MINUTE)
    assert reopened.pk == row.pk
    assert reopened.scheduled_for == DUE + 5 * MINUTE
    assert not process_notification(row.pk, DUE + 5 * MINUTE - SECOND)
    assert process_notification(row.pk, DUE + 5 * MINUTE)


def test_a_changed_weather_forecast_sends_one_update_per_gate(morning: Morning) -> None:
    m = morning
    row = m.change()
    assert row.scheduled_for == DUE
    assert row.source_changed_at == CHANGE
    assert not process_notification(row.pk, DUE - SECOND)
    m.at(DUE)
    assert process_notification(row.pk, DUE)
    m.publish(CHANGE + HOUR, 40)
    enqueue_due(SALE + MINUTE)
    assert Delivery.objects.count() == 2
    plan = m.update(SALE + 5 * MINUTE, "plan")
    assert plan.scheduled_for == SALE + 5 * MINUTE
    assert plan.predecessor_id == row.pk
    assert process_notification(plan.pk, plan.scheduled_for)
    assert "replaces the 10:15 email." in str(mail.outbox[-1].body)
    m.publish(PLAN - HOUR, 35)
    enqueue_due(PLAN)
    assert Delivery.objects.count() == 3
    assert len(mail.outbox) == 3


@pytest.mark.parametrize("gate", ["sale", "plan"])
def test_transmit_start_is_inclusive_but_connection_time_counts(
    transport: Morning, gate: str
) -> None:
    m = transport
    cutoff = SALE if gate == "sale" else PLAN
    m.publish(SLOT - HOUR)
    m.sent()
    m.publish(cutoff - 10 * MINUTE, 45)
    row = m.update(cutoff - 10 * MINUTE, gate)
    assert row.preparation_deadline == row.scheduled_for == cutoff - MINUTE
    assert row.pk in enqueue_due(cutoff - MINUTE)
    assert process_notification(row.pk, cutoff)
    row.refresh_from_db()
    assert row.transmit_started_at == cutoff


def test_crossing_cutoff_during_connect_skips_without_transmitting(transport: Morning) -> None:
    m = transport
    row = m.change(at=SALE - 10 * MINUTE)
    OpeningBackend.action = lambda: m.patch.setattr(Clock, "elapsed", lambda self: 1.0)
    assert not process_notification(row.pk, SALE)
    row.refresh_from_db()
    assert row.status == "skipped"
    assert row.last_error == "delivery_deadline_exceeded"
    assert row.update_decision_reason == "cutoff_passed"
    assert len(OpeningBackend.sent) == 1


@pytest.mark.parametrize("state", ["new", "reverted"])
def test_late_edit_skips_sale_and_reaches_plan(morning: Morning, state: str) -> None:
    m = morning
    if state == "new":
        m.publish(SLOT - HOUR)
        m.sent()
    else:
        m.change()
        m.publish(CHANGE + 5 * MINUTE, 50)
        assert m.update(DUE).update_decision_reason == "no_longer_material"
    late = SALE - 30 * SECOND
    m.publish(late, 40)
    row = m.update(late)
    assert (row.status, row.update_decision_reason, row.last_error) == (
        "skipped",
        "after_last_safe_dispatch",
        "",
    )
    assert not process_notification(row.pk, late)
    assert health_count("missed_notifications", SALE) == 0
    plan = m.update(SALE + 5 * MINUTE, "plan")
    assert plan.scheduled_for == late + 15 * MINUTE
    assert process_notification(plan.pk, plan.scheduled_for)


@pytest.mark.parametrize("seconds_past", [0, 30])
def test_the_email_names_the_last_time_that_still_brings_another(
    morning: Morning, seconds_past: int
) -> None:
    m = morning
    m.publish(SLOT - HOUR, partial=True)
    m.sent()
    assert "If it is completed by 15:24, a new email follows." in str(mail.outbox[-1].body)
    ready = PLAN - MINUTE + seconds_past * SECOND
    m.publish(ready)
    row = m.update(ready, "plan")
    assert process_notification(row.pk, ready) is (seconds_past == 0)
    row.refresh_from_db()
    assert (row.status == "sent") is (seconds_past == 0)
    assert (row.update_decision_reason == "after_last_safe_dispatch") is (seconds_past > 0)


@pytest.mark.parametrize("anchor", ["unavailable", "plain", "partial", "complete"])
def test_first_complete_day_after_notice_and_no_replacement_with_gaps(
    morning: Morning, anchor: str
) -> None:
    m = morning
    earlier_forecast(m.facts)
    if anchor in {"partial", "complete"}:
        m.publish(SLOT - HOUR, hours=(50, 0), partial=anchor == "partial")
    with m.patch.context() as patch:
        if anchor == "plain":
            patch.setattr(jobs, "prepare_delivery", _fail)
        first = m.sent()
    if anchor == "complete":
        assert first.forecast_kind == "saved_complete"
        assert first.forecast_complete
    elif anchor == "partial":
        assert first.forecast_complete is False
        assert "If it is completed by 15:24, a new email follows." in str(mail.outbox[-1].body)
    else:
        assert first.forecast_kind == "unavailable"
        assert first.prepared_message
        assert first.prepared_message["format"] == ("plain" if anchor == "plain" else "xlsx")
    m.publish(SLOT + MINUTE, hours=(60, 0), partial=True)
    _no_change(m, SLOT + MINUTE)
    candidate = m.publish(CHANGE, hours=(60 if anchor == "complete" else 50, 0))
    row = m.update(CHANGE)
    assert row.predecessor_id == first.pk
    assert process_notification(row.pk, DUE)
    row.refresh_from_db()
    assert row.method_issue_id == candidate.pk
    assert mail.outbox[-1].attachments
    body = str(mail.outbox[-1].body)
    assert "replaces the 09:00 email." in body
    assert ("In the previous email: 50.00 MWh" in body) is (anchor == "complete")
    assert ("In the previous email" in body) is (anchor == "complete")


def test_an_update_leaves_without_the_previous_total_when_the_replaced_mail_is_damaged(
    morning: Morning, caplog: pytest.LogCaptureFixture
) -> None:
    row = morning.change()
    replaced = row.predecessor
    assert replaced
    assert replaced.prepared_message
    del replaced.prepared_message["report_context"]["days"]
    Delivery.objects.filter(pk=replaced.pk).update(prepared_message=replaced.prepared_message)

    assert process_notification(row.pk, DUE)

    body = str(mail.outbox[-1].body)
    assert "replaces the 09:00 email." in body
    assert "In the previous email" not in body
    assert any(
        isinstance(r.msg, dict)
        and r.msg.get("event") == "notification_previous_total_failed"
        and r.msg.get("delivery_id") == row.pk
        for r in caplog.records
    )


def _fail(*args: Any, **kwargs: Any) -> None:
    raise ValueError("Unable to prepare")


def _send_worker(pk: int, at: datetime) -> bool:
    try:
        return process_notification(pk, at)
    finally:
        connections.close_all()


def test_preparation_and_definite_refusal_consume_attempts_without_plain_fallback(
    transport: Morning,
) -> None:
    m = transport
    row = m.change()
    with m.patch.context() as patch:
        patch.setattr(jobs, "prepare_delivery", _fail)
        assert not process_notification(row.pk, DUE)
    row.refresh_from_db()
    assert row.status == "retry"
    assert row.last_error == MailFailure.PREPARATION_FAILED
    assert row.attempts == 1
    assert row.prepared_message is None

    def refuse(message: EmailMessage) -> None:
        raise NotSentError

    OpeningBackend.reply = refuse
    assert not process_notification(row.pk, row.available_at)
    row.refresh_from_db()
    assert row.status == "retry"
    assert row.last_error == MailFailure.NOT_SENT
    assert row.attempts == 2
    for delay in (SECOND, 2 * SECOND):
        checked = m.update(row.available_at - delay)
        assert (checked.available_at, checked.attempts, checked.last_error) == (
            row.available_at,
            2,
            MailFailure.NOT_SENT,
        )
    OpeningBackend.reply = None
    assert process_notification(row.pk, row.available_at)
    assert len(OpeningBackend.sent) == 2
    assert OpeningBackend.sent[-1].attachments
    m.publish(PLAN - 10 * MINUTE, 40)
    plan = m.update(PLAN - MINUTE, "plan")
    OpeningBackend.reply = refuse
    assert not process_notification(plan.pk, PLAN)
    plan.refresh_from_db()
    assert plan.status == "failed"


def test_restart_records_missed_gates_but_never_transfers_the_sale_row(morning: Morning) -> None:
    m = morning
    row = m.change()
    plan = m.update(SALE + 5 * MINUTE, "plan")
    row.refresh_from_db()
    assert row.pk != plan.pk
    assert (row.status, row.update_decision_reason, row.last_error) == (
        "skipped",
        "cutoff_passed",
        "missed_schedule",
    )
    assert not process_notification(row.pk, SALE + 5 * MINUTE)
    assert health_count("missed_notifications", SALE + 5 * MINUTE) == 1
    assert process_notification(plan.pk, plan.scheduled_for)


def test_downtime_classifies_a_missed_edit_and_ignores_changes_in_the_gap(morning: Morning) -> None:
    m = morning
    m.publish(SLOT - HOUR)
    m.sent()
    m.publish(CHANGE, 45)
    opened = m.update(CHANGE)
    assert opened.source_changed_at == CHANGE
    m.publish(SALE + MINUTE, 40)
    row = m.update(SALE + 5 * MINUTE)
    assert row.last_error == "missed_schedule"
    assert row.source_changed_at == CHANGE
    plan = m.update(SALE + 5 * MINUTE, "plan")
    assert plan.scheduled_for == SALE + 16 * MINUTE
    assert process_notification(plan.pk, plan.scheduled_for)

    unopened = mail_plant(m.patch, label="unopened")
    unopened.publish(SLOT - HOUR)
    unopened.sent()
    unopened.publish(CHANGE, 45)
    unopened.publish(SALE + MINUTE, 40)
    plan_only = unopened.update(SALE + 5 * MINUTE, "plan")
    assert not Delivery.objects.filter(schedule=unopened.schedule, gate="sale").exists()
    assert plan_only.scheduled_for == SALE + 16 * MINUTE
    assert process_notification(plan_only.pk, plan_only.scheduled_for)


def test_the_next_update_replaces_one_that_may_have_gone_out(transport: Morning) -> None:
    m = transport
    sale = m.change()

    def lose_confirmation(message: EmailMessage) -> None:
        raise DeliveryUncertainError

    OpeningBackend.reply = lose_confirmation
    assert not process_notification(sale.pk, DUE)
    OpeningBackend.reply = None
    changed_at = SALE + 5 * MINUTE
    m.publish(changed_at, 20)
    plan = m.update(changed_at, "plan")
    assert plan.predecessor_id == sale.pk
    assert process_notification(plan.pk, changed_at + 15 * MINUTE)
    assert len(OpeningBackend.sent) == 2
    assert "replaces the 10:15 email" in str(OpeningBackend.sent[-1].body)
    sale.refresh_from_db()
    assert sale.status == "uncertain"


def test_recovery_on_either_side_of_the_marker_and_a_late_confirmation(transport: Morning) -> None:
    m = transport
    row = m.change()
    claim = jobs._claim(row.pk, Clock(DUE))
    assert claim
    assert jobs._prepare(claim, Clock(DUE))
    expired_at = DUE + jobs.LEASE_DURATION + SECOND
    assert expired_at < SALE
    assert not process_notification(row.pk, expired_at)
    row.refresh_from_db()
    assert row.status == "retry"
    assert row.attempts == 1
    latest = m.publish(DUE, 40)
    at = max(expired_at, DUE + 15 * MINUTE)
    m.update(at)
    marked, release = Event(), Event()

    def pause(message: EmailMessage) -> None:
        marked.set()
        assert release.wait(10)

    OpeningBackend.reply = pause
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(_send_worker, row.pk, at)
        try:
            assert marked.wait(10)
            row.refresh_from_db()
            assert row.method_issue_id == latest.pk
            assert row.transmit_started_at == at
            lowered_version(latest, at + SECOND)
            assert not process_notification(row.pk, at + jobs.LEASE_DURATION + SECOND)
            row.refresh_from_db()
            assert row.status == "uncertain"
            assert row.method_issue_version_id is None
            assert not process_notification(row.pk, at + jobs.LEASE_DURATION + 2 * SECOND)
        finally:
            release.set()
        assert future.result(10)
    row.refresh_from_db()
    assert row.status == "sent"
    assert row.attempts == 2
    assert row.method_issue_version_id is None
    assert len(OpeningBackend.sent) == 2


def test_assessment_repeeks_at_claim_and_defers_at_transmit_without_a_lock_or_refund(
    morning: Morning,
) -> None:
    from pyracast.notifications import update_assessment

    m = morning
    compare = update_assessment.compare_tomorrow_figure
    observations: list[bool] = []

    def traced(*args: Any, **kwargs: Any) -> Any:
        result = compare(*args, **kwargs)
        observations.append(connection.in_atomic_block)
        if len(observations) == 2:
            m.publish(CHANGE + SECOND, 40)
        if len(observations) == 4:
            m.publish(CHANGE + 2 * SECOND, 35)
        return result

    m.patch.setattr(update_assessment, "compare_tomorrow_figure", traced)
    at = DUE + MINUTE
    with lock_order() as order:
        row = m.change()
        assert not process_notification(row.pk, at)
    assert order.late == []
    row.refresh_from_db()
    assert row.status == "retry"
    assert row.attempts == 1
    assert row.available_at == at
    assert observations == [False] * 4
    assert len(mail.outbox) == 1
    assert process_notification(row.pk, at)
    assert "70.00 MWh" in str(mail.outbox[-1].body)


def test_unknown_legacy_evidence_blocks_and_empty_lists_never_receive_updates(
    morning: Morning,
) -> None:
    from pyracast.accounts.operations import remove_workspace_member
    from tests.support.notification_groups import member

    m = morning
    m.publish(SLOT - HOUR)
    first = m.sent()
    Delivery.objects.filter(pk=first.pk).update(
        tomorrow_overlay_revision_ids=None, tomorrow_served_minutes=None
    )
    m.publish(CHANGE, 45)
    parked = m.update(CHANGE)
    assert (parked.status, parked.update_decision_reason) == (
        "pending",
        "uncomparable_predecessor",
    )
    assert parked.available_at > SALE
    skipped = m.update(SALE + SECOND)
    assert (skipped.status, skipped.update_decision_reason) == (
        "skipped",
        "uncomparable_predecessor",
    )
    other = mail_plant(m.patch, label="empty")
    user = member(other.system, BOB)
    other.configure(NOW, addresses=(BOB,))
    other.publish(SLOT - HOUR)
    regular = other.regular()
    remove_workspace_member(Member(other.system.member), other.system.tenant.pk, user.pk)
    assert not process_notification(regular.pk, SLOT)
    other.publish(CHANGE, 40)
    _no_change(other, CHANGE)
    assert len(mail.outbox) == 1


def test_recipient_intersection_cannot_expose_a_blind_copy_or_expand(morning: Morning) -> None:
    m = morning
    m.configure(NOW, addresses=(ALICE, BOB), visible=True)
    m.publish(SLOT - HOUR)
    m.sent()
    assert mail.outbox[-1].to == [ALICE]
    assert mail.outbox[-1].bcc == [BOB]
    m.configure(SLOT + MINUTE, addresses=(ALICE, CAROL))
    m.publish(CHANGE, 45)
    row = m.update(CHANGE)
    m.configure(CHANGE + MINUTE, addresses=(ALICE, CAROL))
    assert process_notification(row.pk, DUE)
    assert (mail.outbox[-1].to, mail.outbox[-1].cc, mail.outbox[-1].bcc) == ([], [], [ALICE])
    m.publish(NOON, 40)
    plan = m.update(SALE + 5 * MINUTE, "plan")
    m.configure(SALE + 6 * MINUTE, enabled=False)
    plan.refresh_from_db()
    assert plan.status == "cancelled"


def test_revocation_during_connection_open_removes_the_last_recipient(transport: Morning) -> None:
    row = transport.change()
    OpeningBackend.action = lambda: transport.configure(DUE, addresses=(CAROL,))
    assert not process_notification(row.pk, DUE)
    row.refresh_from_db()
    assert row.last_error == "no_recipients"
    assert not row.recipient_rows.exists()
    assert len(OpeningBackend.sent) == 1


@pytest.mark.parametrize("archive", [True, False])
def test_recovery_suppression_is_visible_only_to_operators_and_plan_can_still_send(
    morning: Morning, archive: bool
) -> None:
    m = morning
    m.publish(SLOT - HOUR)
    m.sent()
    m.publish(CHANGE, 45)
    if archive:
        m.update(CHANGE)
    at = CHANGE + HOUR
    hold = restore_hold.hold_after_restore("recovery", at).hold
    restore_hold.lift(m.system.admin, hold.recovery, at, at)
    row = m.update(at)
    assert (row.status, row.update_decision_reason, row.last_error) == ("skipped", "restored", "")
    assert len(reminder_overview(m.schedule, at, administrator=True).deliveries) == 1
    assert health_count("missed_notifications", at) == 0
    client, _ = verified_admin()
    with translation.override("en"):
        page = client.get(reverse("admin:workspace_operations"), HTTP_ACCEPT_LANGUAGE="en")
        assert page.status_code == 200
        assert b"Not confirmed" in page.content
    plan = m.update(SALE + 5 * MINUTE, "plan")
    assert process_notification(plan.pk, plan.scheduled_for)


def test_database_guards_the_delivery_chain_and_purge_deletes_children_first(
    morning: Morning,
) -> None:
    m = morning
    sale = m.change()
    duplicate = Delivery.objects.get(pk=sale.pk)
    duplicate.pk = None
    duplicate.message_token = uuid4()
    assert sale.predecessor
    with pytest.raises(IntegrityError), transaction.atomic():
        duplicate.save(force_insert=True)
    other = mail_plant(m.patch, label="other")
    other.publish(SLOT - HOUR)
    foreign = other.sent()
    wrong = issue(m.facts, TODAY, SLOT - HOUR, 20)
    for change in (
        dict(gate="plan"),
        dict(target_date=TODAY),
        dict(cutoff_at=PLAN),
        dict(schedule_id=other.schedule.pk),
        dict(predecessor_id=foreign.pk),
        dict(region_revision=sale.region_revision + 1),
        dict(predecessor_id=sale.pk),
        dict(method_issue_id=wrong.pk),
        dict(today_issue_id=sale.predecessor.method_issue_id),
    ):
        with pytest.raises(IntegrityError), transaction.atomic():
            Delivery.objects.filter(pk=sale.pk).update(**change)
    assert process_notification(sale.pk, DUE)
    m.publish(NOON, 40)
    plan = m.update(SALE + 5 * MINUTE, "plan")
    assert process_notification(plan.pk, plan.scheduled_for)
    for change in (
        dict(scheduled_for=plan.scheduled_for + MINUTE),
        dict(predecessor_id=sale.predecessor_id),
    ):
        with pytest.raises(IntegrityError), transaction.atomic():
            Delivery.objects.filter(pk=plan.pk).update(**change)
    with connection.cursor() as cursor:
        cursor.execute(
            """INSERT INTO notifications_notificationdelivery
        (schedule_id,region_revision,scheduled_for,available_at,preparation_deadline,
        status,attempts,message_token,forecast_kind,today_update_status,
        tomorrow_update_status,language,last_error)
        SELECT schedule_id, region_revision,scheduled_for + interval '1 day',
        available_at,preparation_deadline,
        'pending',0,%s,'','','',language,''
        FROM notifications_notificationdelivery WHERE id=%s
        RETURNING gate, update_decision_reason""",
            [uuid4(), sale.pk],
        )
        assert cursor.fetchone() == ("", "")
    m.patch.setattr(trash, "PURGE_CHUNK_SIZE", 1)
    trash.trash_region(Member(m.system.member), m.system.tenant.pk, m.system.region.pk)
    expired = SALE + trash.RETENTION + DAY
    m.at(expired)
    trash.purge_expired(expired)
    assert not Delivery.objects.filter(schedule=m.schedule).exists()
    assert Delivery.objects.filter(pk=foreign.pk).exists()


def test_a_market_midnight_dispatch_keeps_the_target_day_across_a_local_date_boundary(
    morning: Morning,
) -> None:
    m = morning
    earlier_forecast(m.facts)
    zone = "Europe/Berlin"
    Region.objects.filter(pk=m.system.region.pk).update(timezone=zone)
    assert m.facts.plant.current_configuration_id is not None
    replace_rows(
        PlantConfiguration.objects.filter(pk=m.facts.plant.current_configuration_id), timezone=zone
    )
    m.system.region.refresh_from_db()
    m.configure(NOW)
    sent_at = regular_slot(TODAY, zone, DEFAULT_SEND_TIME)
    first = m.sent(sent_at)
    assert first.forecast_kind == "unavailable"
    today = issue(m.facts, TODAY, SLOT - HOUR, 20)
    candidate = m.publish(sent_at + MINUTE, 45)
    update = m.update(sent_at + MINUTE)
    midnight = datetime.combine(TODAY, time.min, ZoneInfo("Europe/Istanbul")).astimezone(UTC)
    Delivery.objects.filter(pk=update.pk).update(
        scheduled_for=midnight, method_issue=candidate, today_issue=today
    )
    update.refresh_from_db()
    assert slot_days(update) == (TODAY, TOMORROW)
    Region.objects.filter(pk=m.system.region.pk).update(timezone="Pacific/Honolulu")
    jobs.settle_archive_deliveries()
    update.refresh_from_db()
    assert update.update_decision_reason == "restored"


def _forecast(system: System, plant_id: int, day: date) -> dict[str, Any]:
    client = Client()
    client.force_login(system.member)
    response = client.get(
        f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant_id}/forecast/",
        {"date": day.isoformat()},
    )
    assert response.status_code == 200
    return dict(response.json())


@pytest.mark.parametrize("language", ["en", "tr"])
def test_replacement_identifies_the_prior_mail_and_preserves_the_lead_when_a_prompt_closes(
    transport: Morning, language: str
) -> None:
    m = transport
    m.configure(NOW, language=language)
    loss = m.outage(NOW + HOUR, effect="reduced_capacity", since=YESTERDAY)
    reconcile_forecast_updates(SLOT - HOUR)
    worked_into(m.publish(SLOT - HOUR), loss)
    prior = m.sent()
    worked_into(m.publish(CHANGE, 45), loss)
    row = m.update(CHANGE)
    assert row.predecessor_id == prior.pk

    def fail_once(message: EmailMessage) -> None:
        raise NotSentError

    OpeningBackend.reply = fail_once
    m.at(DUE)
    assert not process_notification(row.pk, DUE)
    row.refresh_from_db()
    assert row.prepared_message
    assert row.prepared_message["report_context"]["open_losses"]
    with translation.override(language):
        short, day = subject_day(TOMORROW), assumed_day(TOMORROW)
    if language == "en":
        subject = f"Site: updated forecast for {short} · Tenant"
        lead = f"The forecast for {day} was updated and replaces the 09:00 email."
    else:
        subject = f"Site: {short} için güncellenmiş tahmin · Tenant"
        lead = f"{day} tahmini güncellendi; 09:00 e-postas\u0131n\u0131n yerine geçer."
    assert row.prepared_message["body"].startswith(lead)
    s = m.system
    m.at(row.available_at)
    record_open_loss_answer(
        Member(s.member),
        s.tenant.pk,
        s.region.pk,
        m.facts.plant_id,
        incident_id=loss.pk,
        expected_revision=1,
        question=OpenLossQuestionKind.STILL_SO,
    )
    OpeningBackend.reply = None
    assert process_notification(row.pk, row.available_at)
    row.refresh_from_db()
    assert row.prepared_message
    assert not row.prepared_message["report_context"]["open_losses"]
    msg = OpeningBackend.sent[-1]
    assert isinstance(msg, EmailMultiAlternatives)
    assert msg.subject == subject
    assert str(msg.body).startswith(lead)
    html = unescape(str(msg.alternatives[0][0]))
    assert lead in html
    assert str(msg.attachments[0][0]).endswith("2026-11-11-1015.xlsx")
    api = _forecast(s, m.facts.plant_id, TOMORROW)
    sheet = attached_sheet(msg)
    assert sheet["C7"].value == api["result"]["energy_mwh"] == 90
    content = f"{msg.subject} {msg.body} {html} {list(sheet.values)}".casefold()
    # A signed link holds random letters, any short word among them.
    content = re.sub(r'https://testserver[^\s"<]*', "", content)
    for word in (
        "private breaker",
        "private notes",
        "open-blend",
        "solcast",
        "gfs",
        "ecmwf",
        "3 %",
        "8 %",
    ):
        assert word not in content


@pytest.mark.parametrize("language", ["en", "tr"])
def test_stale_production_warning_matches_forecast_in_regular_preview_and_replacement(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings, language: str
) -> None:
    rp = replay_plant(monkeypatch, settings)
    rp.register()
    fixed_history(FIRST - 9 * DAY, 8)
    rp.meters(FIRST - 6 * DAY, kind="realtime_generation", value="20")
    rp.morning()
    at = LIVE_SLOT.replace(hour=7, minute=0)
    Region.objects.filter(pk=rp.system.region.pk).update(approved_at=LIVE_SLOT - DAY)
    rp.at(at)
    mail_schedule(rp.system, LIVE_SLOT, language=language)
    forecast = _forecast(rp.system, rp.plant.pk, FIRST)
    assert forecast["forecast_basis"]["latest_usable_production_day"] == "2026-11-23"
    with translation.override(language):
        day = assumed_day(FIRST - 6 * DAY)
    lines = (
        (
            f"Latest usable production: {day}",
            "The forecast updates automatically as new production data arrives.",
        )
        if language == "en"
        else (
            f"Son kullan\u0131labilir üretim: {day}",
            "Yeni üretim verisi geldikçe tahmin otomatik güncellenir.",
        )
    )

    def check() -> None:
        msg = mail.outbox[-1]
        assert isinstance(msg, EmailMultiAlternatives)
        for text in (str(msg.body), unescape(str(msg.alternatives[0][0]))):
            for line in lines:
                assert line in text
            assert "/production/" not in text

    (pk,) = enqueue_due(at)
    assert process_notification(pk, at)
    check()
    admin = rp.system.admin
    EmailAddress.objects.create(user=admin, email=BOB, primary=True, verified=True)
    call_command(
        "preview_forecast_email",
        "--username",
        admin.username,
        "--plant-id",
        str(rp.plant.pk),
        "--to",
        BOB,
    )
    check()
    rp.outage(*local_day_bounds(FIRST, "Europe/Istanbul"), recorded_at=at + MINUTE)
    enqueue_due(at + MINUTE)
    update = Delivery.objects.get(gate="sale")
    rp.at(at + 16 * MINUTE)
    assert process_notification(update.pk, at + 16 * MINUTE)
    check()


def test_production_is_read_outside_locks_and_a_second_change_defers_the_marker(
    transport: Morning,
) -> None:
    m = transport
    old = m.publish(SLOT - HOUR)
    row = m.regular()
    calls: list[bool] = []

    def latest(*args: Any, **kwargs: Any) -> date:
        calls.append(connection.in_atomic_block)
        if len(calls) == 2:
            lowered_version(old, SLOT, 2)
        return TOMORROW - 5 * DAY

    m.patch.setattr(issue_basis, "latest_usable_production_day", latest)
    OpeningBackend.action = lambda: lowered_version(old, SLOT)
    assert not process_notification(row.pk, SLOT)
    row.refresh_from_db()
    assert calls == [False, False]
    assert not OpeningBackend.sent
    assert row.status == "retry"
    assert row.available_at == SLOT
    assert row.lease_token is None
    OpeningBackend.action = None
    assert process_notification(row.pk, SLOT)
    assert calls == [False] * 3
    assert "Latest usable production" not in str(OpeningBackend.sent[-1].body)
    row.refresh_from_db()
    assert row.method_issue_version_id == MethodIssueVersion.objects.get(version_number=2).pk


def test_a_production_read_fault_does_not_replace_figures_with_an_error_notice(
    morning: Morning, caplog: pytest.LogCaptureFixture
) -> None:
    from pyracast.stored_data import DamagedStoredDataError

    m = morning
    row = m.publish(SLOT - HOUR)

    def damaged(*args: Any, **kwargs: Any) -> None:
        raise DamagedStoredDataError("method_issue", row.pk, "missing history")

    m.patch.setattr(issue_basis, "latest_usable_production_day", damaged)
    m.sent()
    assert "step=latest_usable_production" in caplog.text
    assert "100.00 MWh" in str(mail.outbox[0].body)
    assert "Latest usable production" not in str(mail.outbox[0].body)


@pytest.mark.parametrize("ready", [True, False])
def test_slow_replay_keeps_the_record_clock_and_waits_spend_no_attempt(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings, ready: bool
) -> None:
    from tests.support.method_issues import TRACKING_ARRAYS, enrol_capacity

    rp = replay_plant(monkeypatch, settings)
    rp.register()
    fixed_history(FIRST - 9 * DAY, 8)
    rp.morning()
    at = LIVE_SLOT.replace(hour=7, minute=0)
    Region.objects.filter(pk=rp.system.region.pk).update(approved_at=LIVE_SLOT - DAY)
    mail_schedule(rp.system, LIVE_SLOT)
    rp.at(at)
    (pk,) = enqueue_due(at)
    assert process_notification(pk, at)
    edit = at + MINUTE
    rp.at(edit)
    enrol_capacity(
        rp.plant, rp.system.admin, edit, (Row(1, HISTORY_FROM, 50, 92, arrays=TRACKING_ARRAYS),)
    )
    from pyracast.plants.models import Plant

    Plant.objects.filter(pk=rp.plant.pk).update(forecast_updates_dirty_since=edit)
    commit = edit + 9 * MINUTE
    rp.at(commit)
    reconcile_forecast_updates(commit)
    for job in ForecastUpdateState.objects.filter(plant=rp.plant):
        deliver_forecast_update(job.pk, bypass_admission=True)
    enqueue_due(commit)
    row = Delivery.objects.get(gate="sale")
    assert row.source_changed_at == edit
    assert row.scheduled_for == edit + 15 * MINUTE
    rp.outage(
        local_day_bounds(FIRST - DAY, "Europe/Istanbul")[0],
        None,
        recorded_at=commit + MINUTE,
        effect="reduced_capacity",
        panels_mw=40,
    )
    reconcile_forecast_updates(commit + MINUTE)
    enqueue_due(commit + MINUTE)
    row.refresh_from_db()
    assert row.scheduled_for == commit + 16 * MINUTE
    rp.at(row.scheduled_for)
    assert not process_notification(row.pk, row.scheduled_for)
    row.refresh_from_db()
    assert row.attempts == 0
    assert row.forecast_update_waited_at is not None
    deadline = row.preparation_deadline
    rp.at(deadline + 2 * MINUTE)
    if not ready:
        # Past the wait deadline, a missing total still cannot replace a sent forecast.
        assert not process_notification(row.pk, deadline + 2 * MINUTE)
        row.refresh_from_db()
        assert (row.status, row.last_error) == ("retry", "mail_preparation_failed")
        assert row.preparation_deadline == deadline
        assert row.attempts == 1
        assert row.prepared_message is None
        assert len(mail.outbox) == 1
        return
    for job in ForecastUpdateState.objects.filter(plant=rp.plant):
        deliver_forecast_update(job.pk, bypass_admission=True)
    assert process_notification(row.pk, deadline + 2 * MINUTE)
    row.refresh_from_db()
    assert row.preparation_deadline == deadline
    assert row.attempts == 1


def test_console_history_and_health_distinguish_reversions_from_missed_mail(
    morning: Morning,
) -> None:
    m = morning
    row = m.change()
    m.publish(CHANGE + MINUTE, 50)
    parked = m.update(DUE)
    assert parked.available_at > SALE
    assert health_count("overdue_notifications", NOON) == 0
    assert [
        d.scheduled_for for d in reminder_overview(m.schedule, DUE, administrator=False).deliveries
    ] == [SLOT]
    m.update(SALE + SECOND)
    row.refresh_from_db()
    assert (row.status, row.update_decision_reason, row.last_error) == (
        "skipped",
        "no_longer_material",
        "",
    )
    assert health_count("missed_notifications", SALE + SECOND) == 0
    region = m.system.region
    summary = reminder_summaries(region.tenant_id, [region.pk], DUE)[region.pk]
    assert summary.last_delivery
    assert summary.last_delivery.scheduled_for == SLOT
    client, _ = verified_admin()
    for url in (
        reverse("admin:notifications_notificationdelivery_changelist") + "?gate=sale",
        reverse("admin:notifications_notificationdelivery_change", args=(row.pk,)),
        reverse("admin:workspace_operations"),
        setup_url(m.system),
    ):
        page = client.get(url, HTTP_ACCEPT_LANGUAGE="en")
        assert page.status_code == 200
        assert b"Before 12:30 bids" in page.content
        assert b"Change no longer material" in page.content
        if "notificationdelivery" in url:
            assert b'name="_save"' not in page.content
        assert b'name="resend"' not in page.content
    m.publish(SALE + MINUTE, 45)
    plan = m.update(SALE + 5 * MINUTE, "plan")
    m.at(plan.scheduled_for + 2 * MINUTE)
    assert process_notification(plan.pk, plan.scheduled_for + 2 * MINUTE)
    latest, first = reminder_overview(m.schedule, PLAN, administrator=False).deliveries
    assert latest.late is None
    assert latest.recipients is None
    assert latest.recipient_count == 1
    assert first.id == row.predecessor_id


def test_a_parked_update_never_changes_the_only_regular_edition(morning: Morning) -> None:
    m = morning
    row = m.change()
    m.publish(CHANGE + MINUTE, 50)
    m.update(DUE)
    assert row.predecessor
    assert edition(row.predecessor) is None


def test_only_the_regular_mail_asks_about_a_stop_nobody_recorded(morning: Morning) -> None:
    question = "Is it producing again?"
    dusk = local_day_bounds(TODAY, "Europe/Istanbul")[0] - 8 * HOUR
    judged_at = SLOT - 2 * HOUR
    StopDecision.objects.create(
        plant_id=morning.facts.plant_id,
        starts_at=dusk - 3 * HOUR,
        ends_at=dusk,
        still_standing=True,
        verdict="asked",
        evidence={},
        engine_version="stops-1",
        candidate=outage_card(
            Plant.objects.get(pk=morning.facts.plant_id), (dusk - 3 * HOUR, dusk)
        ),
        decided_at=judged_at,
    )
    update = morning.change()
    regular = update.predecessor
    assert regular is not None
    assert question in str(regular.prepared_message)
    assert process_notification(update.pk, DUE)
    update.refresh_from_db()
    assert update.status == "sent"
    assert question not in str(update.prepared_message)


def test_only_the_regular_mail_repeats_the_weekly_question_about_a_passed_end(
    morning: Morning,
) -> None:
    m = morning
    m.patch.setattr(open_losses, "ENDS_ASKED_FROM", TODAY - timedelta(days=30))
    ended = local_day_bounds(TODAY - timedelta(days=7), "Europe/Istanbul")[0]
    m.outage(ended - 48 * HOUR, effect="reduced_capacity", since=ended - 72 * HOUR, until=ended)
    update = m.change()
    regular = update.predecessor
    assert regular is not None
    assert regular.prepared_message
    assert regular.prepared_message["report_context"]["open_losses"]
    assert process_notification(update.pk, DUE)
    update.refresh_from_db()
    assert (update.status, update.is_update) == ("sent", True)
    assert update.prepared_message
    assert update.prepared_message["report_context"]["open_losses"] == []


def test_a_stop_that_production_ended_sends_one_update_with_the_full_forecast(
    morning: Morning,
) -> None:
    m = morning
    stop = m.outage(NOW + HOUR, since=YESTERDAY)
    reconcile_forecast_updates(SLOT - HOUR)
    m.publish(SLOT - HOUR)
    m.sent()
    asked = "Has production resumed?"
    assert asked in str(mail.outbox[-1].body)
    assert "Includes the recorded full outage." in str(mail.outbox[-1].body)
    m.at(CHANGE)
    eight = local_day_bounds(TODAY, "Europe/Istanbul")[0] + 8 * HOUR
    plant = Plant.objects.get(pk=m.facts.plant_id)
    write(m.system, plant, [edit(eight - HOUR, 0), edit(eight, 30), edit(eight + HOUR, 40)])
    stop.refresh_from_db()
    assert stop.ends_at == eight
    row = m.update(CHANGE)
    assert row.scheduled_for == DUE
    # The replay that the new readings ask for never runs here, so the email waits to its deadline.
    m.at(row.preparation_deadline)
    assert process_notification(row.pk, row.preparation_deadline)
    body = str(mail.outbox[-1].body)
    assert "100.00 MWh" in body
    assert asked not in body
    assert "recorded full outage" not in body
    assert "Reason: the outage record changed." in body
    for moment in (SALE + MINUTE, PLAN - HOUR):
        m.at(moment)
        enqueue_due(moment)
    assert len(mail.outbox) == 2
