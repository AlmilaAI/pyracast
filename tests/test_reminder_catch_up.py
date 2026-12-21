from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from email.message import EmailMessage as ParsedMessage
from functools import partial
from threading import Barrier
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import pytest
from django.conf import LazySettings
from django.contrib.auth.models import User
from django.core import mail
from django.core.mail import EmailMessage, EmailMultiAlternatives
from django.db import close_old_connections, connections
from django.db.models import F
from django.test import Client, override_settings
from django.utils import timezone

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import Membership, Tenant, WorkspaceRole
from pyracast.background.clock import Clock
from pyracast.incidents.models import IncidentRevision
from pyracast.incidents.operations import save_incident
from pyracast.mail.errors import NotSentError
from pyracast.mail.smtp import EmailBackend as SmtpBackend
from pyracast.method_forecasts.models import MethodSlotJob, SlotPhase, SlotStatus
from pyracast.notifications import jobs
from pyracast.notifications.jobs import (
    LEASE_DURATION,
    pending_notification_ids,
    process_notification,
)
from pyracast.notifications.models import NotificationDelivery, ReminderSchedule
from pyracast.notifications.operations import configure_reminders, recipient_limit
from pyracast.notifications.preparation import compose
from pyracast.notifications.scheduler import enqueue_due
from pyracast.plants.models import MethodIssue, PlantConfiguration, PlantMethodFacts
from pyracast.regions.models import Region
from pyracast.trash import restore_region, trash_region
from tests.support.concurrency import behind_held_statement, paused_in
from tests.support.domain import System
from tests.support.method_email import MORNING, TODAY, TOMORROW, enroll_reminder, issue
from tests.support.notification_transmission import BACKEND, OpeningBackend
from tests.support.notifications import (
    LOCAL_MAIL,
    attached_sheet,
    configured,
    member_set,
    parsed,
    reminder_schedule_payload,
    smtp_wire,
)

pytestmark = pytest.mark.django_db(transaction=True)

ISTANBUL = ZoneInfo("Europe/Istanbul")
DAY = timedelta(days=1)
SECOND = timedelta(seconds=1)
DUE = {
    "en": "This email was due at {} (UTC+3).",
    "tr": "Bu e-postan\u0131n planlanan g\u00f6nderim saati {} (UTC+3) idi.",
}
STALE = "Newer forecast data was not available."


def local(clock: str, *, day: int = 0) -> datetime:
    moment = datetime.combine(TODAY + timedelta(days=day), time.fromisoformat(clock), ISTANBUL)
    return moment.astimezone(UTC)


def due_line(clock: str, language: str = "en") -> str:
    return DUE[language].format(clock)


@dataclass
class Monotonic:
    seconds: float = 0.0


@pytest.fixture(autouse=True)
def monotonic(monkeypatch: pytest.MonkeyPatch, settings: LazySettings) -> Monotonic:
    settings.MAILERS = LOCAL_MAIL
    clock = Monotonic()
    monkeypatch.setattr(
        "pyracast.background.clock.time", SimpleNamespace(monotonic=lambda: clock.seconds)
    )
    return clock


@dataclass(frozen=True)
class Site:
    system: System
    schedule: ReminderSchedule
    facts: PlantMethodFacts


@pytest.fixture
def site(monkeypatch: pytest.MonkeyPatch) -> Site:
    system, schedule = configured()
    Region.objects.filter(pk=system.region.pk).update(approved_at=MORNING - 2 * DAY)
    return Site(system, schedule, enroll_reminder(system, monkeypatch, at=MORNING - 2 * DAY))


def reminder(schedule: ReminderSchedule, clock: str, created: datetime | None = None) -> int:
    ReminderSchedule.objects.filter(pk=schedule.pk).update(times=[clock])
    slot = local(clock)
    ids = enqueue_due(created or slot)
    return NotificationDelivery.objects.get(pk__in=ids, scheduled_for=slot).pk


def stored(delivery_id: int) -> NotificationDelivery:
    return NotificationDelivery.objects.get(pk=delivery_id)


def morning_job(
    site: Site,
    status: SlotStatus,
    *,
    phase: SlotPhase = SlotPhase.WINDOW,
    due: datetime = MORNING,
    morning: datetime = MORNING,
) -> MethodSlotJob:
    running = status == SlotStatus.RUNNING
    return MethodSlotJob.objects.create(
        plant=site.facts.plant,
        slot_at=morning,
        status=status,
        phase=phase,
        available_at=due,
        lease_token=uuid4() if running else None,
        lease_expires_at=local("23:59:59") if running else None,
    )


def finish(job: MethodSlotJob, at: datetime) -> None:
    MethodSlotJob.objects.filter(pk=job.pk).update(
        status=SlotStatus.SUCCEEDED, finished_at=at, lease_token=None, lease_expires_at=None
    )


def yesterdays(site: Site) -> MethodIssue:
    return issue(site.facts, TOMORROW, MORNING - DAY, 50)


def todays(
    site: Site, issued: datetime, *, label: datetime = MORNING, **values: Any
) -> MethodIssue:
    return issue(site.facts, TOMORROW, label, 70, delay=issued - label, reference=MORNING, **values)


def only_mail() -> EmailMultiAlternatives:
    (message,) = mail.outbox
    assert isinstance(message, EmailMultiAlternatives)
    return message


def html(message: EmailMultiAlternatives) -> str:
    content = message.alternatives[0][0]
    assert isinstance(content, str)
    return content


def assert_sent(
    delivery_id: int, *, issue_id: int | None, kind: str, due: str | None, stale: bool
) -> EmailMultiAlternatives:
    delivery = stored(delivery_id)
    assert delivery.status == "sent"
    assert (delivery.method_issue_id, delivery.forecast_kind) == (issue_id, kind)
    message = only_mail()
    for part in (message.body, html(message)):
        assert (due is not None and due_line(due) in part) or (
            due is None and "This email was due" not in part
        )
        assert (STALE in part) is stale
    return message


def wire_part(message: ParsedMessage, kind: str) -> str:
    part = message.get_body((kind,))
    assert part is not None
    return str(part.get_content())


def plain_text(data: bytes) -> str:
    return wire_part(parsed(data), "plain")


def record_outage(site: Site, monkeypatch: pytest.MonkeyPatch, at: datetime) -> list[int]:
    monkeypatch.setattr(timezone, "now", lambda: at)
    incident = save_incident(
        Member(site.system.member),
        site.system.tenant.pk,
        site.system.region.pk,
        site.facts.plant_id,
        kind="grid",
        title="Grid outage",
        notes="",
        starts_at=at,
        ends_at=None,
        effect="plant_stopped",
        stations_out=[],
        available_dc_mw=None,
    )
    return list(
        IncidentRevision.objects.filter(incident=incident)
        .order_by("pk")
        .values_list("pk", flat=True)
    )


def report_day(delivery_id: int, index: int) -> dict[str, Any]:
    message = stored(delivery_id).prepared_message
    assert message is not None
    return cast(list[dict[str, Any]], message["report_context"]["days"])[index]


@contextmanager
def recording(
    *,
    action: Callable[[], object] | None = None,
    reply: Callable[[EmailMessage], None] | None = None,
) -> Iterator[list[EmailMessage]]:
    OpeningBackend.action, OpeningBackend.reply, OpeningBackend.sent = action, reply, []
    try:
        with override_settings(MAILERS={"default": {"BACKEND": BACKEND}}):
            yield OpeningBackend.sent
    finally:
        OpeningBackend.action, OpeningBackend.reply = None, None


def refuse(*_: object) -> None:
    raise NotSentError("The server refused the message temporarily.")


def save_times(
    system: System, times: list[str], now: datetime, *, enabled: bool = True, language: str = "en"
) -> None:
    configure_reminders(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        expected_member_set=member_set(system.tenant.pk),
        language=language,
        enabled=enabled,
        recipients=["default@example.com"],
        times=times,
        now=now,
    )


def cycle(now: datetime) -> list[bool]:
    ids = dict.fromkeys([*enqueue_due(now), *pending_notification_ids(now)])
    return [process_notification(delivery_id, now) for delivery_id in ids]


@pytest.mark.parametrize("created", ["at-recovery", "before-the-outage"])
def test_a_reminder_missed_by_hours_is_sent_once_at_recovery_with_its_due_time(
    created: str,
) -> None:
    _, schedule = configured()
    recovery = local("13:00")
    if created == "before-the-outage":
        (early,) = enqueue_due(local("10:00:05"))
        assert stored(early).status == "pending"
    with smtp_wire() as script:
        (delivery_id,) = enqueue_due(recovery)
        assert process_notification(delivery_id, recovery)
        assert cycle(recovery + 30 * SECOND) == [False]
        assert not process_notification(delivery_id, recovery + 31 * SECOND)
    delivery = stored(delivery_id)
    assert (delivery.status, delivery.attempts) == ("sent", 1)
    assert NotificationDelivery.objects.filter(schedule=schedule).count() == 1
    (transaction,) = script.transactions
    message = parsed(transaction.data)
    for kind in ("plain", "html"):
        assert due_line("10:00") in wire_part(message, kind)


@pytest.mark.parametrize("published", [True, False], ids=["published", "job-still-pending"])
@pytest.mark.parametrize("first_handled", ["deferred-on-time", "created-late"])
def test_a_late_reminder_waits_once_to_a_fixed_deadline_and_sends_the_data_of_its_attempt(
    site: Site, published: bool, first_handled: str
) -> None:
    older = yesterdays(site)
    job = morning_job(site, SlotStatus.PENDING)
    if first_handled == "deferred-on-time":
        delivery_id = reminder(site.schedule, "09:00")
        assert not process_notification(delivery_id, local("09:01"))
        assert stored(delivery_id).available_at == local("09:01:30")
    else:
        delivery_id = reminder(site.schedule, "09:00", local("10:30"))
    assert not process_notification(delivery_id, local("10:30"))
    delivery = stored(delivery_id)
    assert (delivery.status, delivery.preparation_deadline) == ("pending", local("10:45"))
    assert (delivery.available_at, delivery.attempts, delivery.prepared_at) == (
        local("10:30:30"),
        0,
        None,
    )
    if published:
        fresh = todays(site, local("10:35"))
        finish(job, local("10:35"))
        assert process_notification(delivery_id, local("10:36"))
        assert_sent(delivery_id, issue_id=fresh.pk, kind="current", due="09:00", stale=False)
    else:
        assert process_notification(delivery_id, local("10:45"))
        assert_sent(delivery_id, issue_id=older.pk, kind="saved_complete", due="09:00", stale=True)
    assert stored(delivery_id).preparation_deadline == local("10:45")


@pytest.mark.parametrize(
    ("clock", "claimed", "issued", "late"),
    [
        pytest.param("08:00", "09:30", "08:50", True, id="late"),
        pytest.param("08:24", "08:43", "08:42", False, id="composed-after-its-deadline"),
        pytest.param("08:35", "08:46", "08:43", False, id="composed-within-its-grace"),
    ],
)
def test_a_reminder_composed_after_its_slot_uses_the_issue_published_by_then(
    site: Site, clock: str, claimed: str, issued: str, late: bool
) -> None:
    yesterdays(site)
    fresh = todays(site, local(issued))
    finish(morning_job(site, SlotStatus.PENDING), local(issued))
    delivery_id = reminder(site.schedule, clock, local(claimed))
    assert process_notification(delivery_id, local(claimed))
    assert_sent(
        delivery_id, issue_id=fresh.pk, kind="current", due=clock if late else None, stale=False
    )
    assert stored(delivery_id).prepared_at == local(claimed)


def test_without_todays_issue_yesterdays_figure_is_never_labelled_current(site: Site) -> None:
    older = yesterdays(site)
    delivery_id = reminder(site.schedule, "08:24")
    assert process_notification(delivery_id, local("08:43"))
    assert_sent(delivery_id, issue_id=older.pk, kind="saved_complete", due=None, stale=True)


def test_a_retry_frozen_before_an_outage_is_recomposed_once_overdue(site: Site) -> None:
    older = yesterdays(site)
    delivery_id = reminder(site.schedule, "09:00")
    with recording(reply=refuse):
        assert not process_notification(delivery_id, local("09:00"))
    assert (stored(delivery_id).status, stored(delivery_id).method_issue_id) == ("retry", older.pk)
    fresh = todays(site, local("09:10"))
    finish(morning_job(site, SlotStatus.PENDING), local("09:10"))
    with recording() as sent:
        assert process_notification(delivery_id, local("10:30"))
    (message,) = sent
    delivery = stored(delivery_id)
    assert (delivery.status, delivery.method_issue_id, delivery.forecast_kind) == (
        "sent",
        fresh.pk,
        "current",
    )
    assert (delivery.preparation_deadline, delivery.prepared_at, delivery.attempts) == (
        local("10:45"),
        local("10:30"),
        2,
    )
    assert due_line("09:00") in message.body


def test_a_refused_freeze_is_resent_within_its_window_and_recomposed_once_overdue(
    site: Site,
) -> None:
    older = yesterdays(site)
    delivery_id = reminder(site.schedule, "08:00")
    refused: list[str] = []

    def note_and_refuse(message: EmailMessage) -> None:
        refused.append(str(message.body))
        refuse()

    with recording(reply=note_and_refuse):
        assert not process_notification(delivery_id, local("08:00"))
        first = stored(delivery_id)
        assert (first.method_issue_id, first.forecast_kind) == (older.pk, "current")
        fresh = todays(site, local("08:50"))
        finish(morning_job(site, SlotStatus.PENDING), local("08:50"))
        assert not process_notification(delivery_id, local("08:19"))
    assert first.prepared_message is not None
    assert refused == [first.prepared_message["body"]] * 2
    assert stored(delivery_id).prepared_at == local("08:00")
    with recording() as sent:
        assert process_notification(delivery_id, local("09:31"))
    (message,) = sent
    delivery = stored(delivery_id)
    assert (delivery.method_issue_id, delivery.forecast_kind) == (fresh.pk, "current")
    assert due_line("08:00") in message.body


@pytest.mark.parametrize("job_state", ["published", "still-pending"])
def test_a_refused_freeze_is_recomposed_when_the_morning_changed(
    site: Site, job_state: str
) -> None:
    older = yesterdays(site)
    job = morning_job(site, SlotStatus.PENDING, due=local("08:45"))
    delivery_id = reminder(site.schedule, "08:35")
    with recording(reply=refuse):
        assert not process_notification(delivery_id, local("08:35"))
    assert (stored(delivery_id).method_issue_id, stored(delivery_id).forecast_kind) == (
        older.pk,
        "current",
    )
    if job_state == "published":
        fresh = todays(site, local("08:43"))
        finish(job, local("08:43"))
        assert process_notification(delivery_id, local("08:46"))
        assert_sent(delivery_id, issue_id=fresh.pk, kind="current", due=None, stale=False)
        return
    assert not process_notification(delivery_id, local("08:46"))
    delivery = stored(delivery_id)
    assert (delivery.available_at, delivery.prepared_at, delivery.attempts) == (
        local("08:46:30"),
        None,
        1,
    )
    assert process_notification(delivery_id, local("08:50"))
    assert_sent(delivery_id, issue_id=older.pk, kind="saved_complete", due=None, stale=True)


def test_an_on_time_reminder_deferred_to_its_deadline_keeps_it(site: Site) -> None:
    older = yesterdays(site)
    morning_job(site, SlotStatus.PENDING)
    delivery_id = reminder(site.schedule, "09:00")
    assert not process_notification(delivery_id, local("09:14:50"))
    assert stored(delivery_id).available_at == local("09:15")
    assert process_notification(delivery_id, local("09:19"))
    assert_sent(delivery_id, issue_id=older.pk, kind="saved_complete", due=None, stale=True)
    delivery = stored(delivery_id)
    assert (delivery.preparation_deadline, delivery.prepared_at) == (local("09:15"), local("09:19"))


def test_an_outage_recorded_before_a_late_composition_is_in_its_figures(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.support.invariants import stored_again

    fresh = todays(site, local("08:50"))
    fresh = stored_again(fresh, inputs={**fresh.inputs, "meter_known_by": fresh.inputs["as_of"]})
    finish(morning_job(site, SlotStatus.PENDING), local("08:50"))
    revisions = record_outage(site, monkeypatch, local("09:20"))
    delivery_id = reminder(site.schedule, "08:00", local("09:30"))
    assert process_notification(delivery_id, local("09:30"))
    message = assert_sent(delivery_id, issue_id=fresh.pk, kind="current", due="08:00", stale=False)
    assert "Includes the recorded full outage. Without it: 140.00 MWh." in message.body
    assert report_day(delivery_id, 1)["incident_revision_ids"] == revisions


def test_a_restarted_reminder_waits_for_a_catch_up_issue_and_reports_it_whole(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.support.invariants import stored_again

    same_day = issue(site.facts, TODAY, MORNING - DAY, 40)
    same_day = stored_again(
        same_day, inputs={**same_day.inputs, "meter_known_by": same_day.inputs["as_of"]}
    )
    yesterdays(site)
    job = morning_job(site, SlotStatus.PENDING, phase=SlotPhase.CATCH_UP, due=local("10:55"))
    delivery_id = reminder(site.schedule, "10:00", local("10:50"))
    assert not process_notification(delivery_id, local("10:50"))
    assert stored(delivery_id).preparation_deadline == local("11:05")
    revisions = record_outage(site, monkeypatch, local("10:54"))
    catch_up = todays(site, local("10:55"), label=local("10:55"))
    catch_up = stored_again(
        catch_up, inputs={**catch_up.inputs, "meter_known_by": catch_up.inputs["as_of"]}
    )
    finish(job, local("10:55"))
    assert process_notification(delivery_id, local("10:56"))
    message = assert_sent(
        delivery_id, issue_id=catch_up.pk, kind="current", due="10:00", stale=False
    )
    assert "Tomorrow (Wed 11 Nov 2026): 0.00 MWh" in message.body
    assert "Includes the recorded full outage. Without it: 140.00 MWh." in message.body
    sheet = attached_sheet(message)
    row = next(cell.row for cell in sheet["A"] if cell.value == datetime(2026, 11, 11))
    assert (sheet.cell(row, 3).value, sheet.cell(row, 4).value) == (0, 140)
    assert report_day(delivery_id, 1)["incident_revision_ids"] == revisions
    assert stored(delivery_id).today_issue_id == same_day.pk
    payload = reminder_schedule_payload(site.schedule, local("10:57"))
    (history,) = [row for row in payload["deliveries"] if row["id"] == delivery_id]
    assert history["forecast_status"] == "current"


def test_a_restarted_reminder_waits_for_a_catch_up_check_due_before_its_deadline(
    site: Site,
) -> None:
    yesterdays(site)
    job = morning_job(site, SlotStatus.PENDING, phase=SlotPhase.CATCH_UP, due=local("10:25"))
    delivery_id = reminder(site.schedule, "09:00", local("10:20"))
    assert not process_notification(delivery_id, local("10:20"))
    assert (stored(delivery_id).preparation_deadline, stored(delivery_id).available_at) == (
        local("10:35"),
        local("10:20:30"),
    )
    catch_up = todays(site, local("10:26"), label=local("10:25"))
    finish(job, local("10:26"))
    assert process_notification(delivery_id, local("10:26"))
    assert_sent(delivery_id, issue_id=catch_up.pk, kind="current", due="09:00", stale=False)


def test_a_restarted_reminder_waits_for_the_job_the_dispatcher_would_open_without_writing_it(
    site: Site,
) -> None:
    yesterdays(site)
    delivery_id = reminder(site.schedule, "09:00", local("10:20"))
    assert not process_notification(delivery_id, local("10:20"))
    assert stored(delivery_id).available_at == local("10:20:30")
    assert not MethodSlotJob.objects.exists()
    finish(morning_job(site, SlotStatus.PENDING), local("10:22"))
    fresh = todays(site, local("10:22"))
    assert process_notification(delivery_id, local("10:23"))
    assert_sent(delivery_id, issue_id=fresh.pk, kind="current", due="09:00", stale=False)


def test_a_late_deferral_claimed_after_its_deadline_is_sent_without_a_second_wait(
    site: Site,
) -> None:
    older = yesterdays(site)
    morning_job(site, SlotStatus.PENDING)
    delivery_id = reminder(site.schedule, "09:00", local("10:30"))
    assert not process_notification(delivery_id, local("10:30"))
    assert process_notification(delivery_id, local("10:51"))
    assert_sent(delivery_id, issue_id=older.pk, kind="saved_complete", due="09:00", stale=True)
    delivery = stored(delivery_id)
    assert (delivery.preparation_deadline, delivery.attempts) == (local("10:45"), 1)


@pytest.mark.parametrize("language", ["en", "tr"])
def test_a_failed_recomposition_sends_the_plain_notice_with_its_due_time(
    site: Site, monkeypatch: pytest.MonkeyPatch, language: str
) -> None:
    ReminderSchedule.objects.filter(pk=site.schedule.pk).update(language=language)
    yesterdays(site)
    finish(morning_job(site, SlotStatus.PENDING), local("08:50"))
    delivery_id = reminder(site.schedule, "09:00")
    with recording(reply=refuse):
        assert not process_notification(delivery_id, local("09:00"))

    def broken(*_: object) -> None:
        raise RuntimeError("The template could not be rendered.")

    monkeypatch.setattr(jobs, "prepare_delivery", broken)
    with recording() as sent:
        assert process_notification(delivery_id, local("10:30"))
    (message,) = sent
    delivery = stored(delivery_id)
    assert (delivery.forecast_kind, delivery.method_issue_id, delivery.prepared_at) == (
        "unavailable",
        None,
        local("10:30"),
    )
    assert due_line("09:00", language) in message.body
    assert "MWh" not in message.body
    assert not message.attachments


@pytest.mark.parametrize("missing", ["tomorrow", "today"])
def test_a_late_reminder_with_one_day_missing_says_when_it_was_due(
    site: Site, missing: str
) -> None:
    if missing == "tomorrow":
        issue(site.facts, TODAY, MORNING - DAY, 40)
    else:
        todays(site, local("08:50"))
    finish(morning_job(site, SlotStatus.PENDING), local("08:50"))
    delivery_id = reminder(site.schedule, "08:00", local("09:30"))
    assert process_notification(delivery_id, local("09:30"))
    message = only_mail()
    assert due_line("08:00") in message.body
    assert due_line("08:00") in html(message)
    assert "No forecast data for this day." in message.body
    assert ("140.00 MWh" in message.body) is (missing == "today")


def test_at_its_slot_a_reminder_never_selects_a_figure_labelled_after_it(site: Site) -> None:
    window = todays(site, local("08:45"))
    todays(site, local("09:00:01"), label=local("09:00:01"))
    finish(morning_job(site, SlotStatus.PENDING), local("08:45"))
    delivery_id = reminder(site.schedule, "09:00")
    assert process_notification(delivery_id, local("09:00"))
    assert_sent(delivery_id, issue_id=window.pk, kind="current", due=None, stale=False)
    delivery = stored(delivery_id)
    assert compose(delivery, delivery.scheduled_for).issue == window


@pytest.mark.parametrize(
    ("status", "due", "waits"),
    [
        pytest.param(SlotStatus.PENDING, "11:45", False, id="pending-at-the-deadline"),
        pytest.param(SlotStatus.RETRY, "11:45", False, id="retry-at-the-deadline"),
        pytest.param(SlotStatus.PENDING, "11:40", True, id="pending-before-the-deadline"),
    ],
)
def test_a_late_reminder_waits_only_for_a_job_due_before_its_deadline(
    site: Site, status: SlotStatus, due: str, waits: bool
) -> None:
    older = yesterdays(site)
    morning_job(site, status, phase=SlotPhase.CATCH_UP, due=local(due))
    delivery_id = reminder(site.schedule, "09:00", local("11:30"))
    if waits:
        assert not process_notification(delivery_id, local("11:30"))
        delivery = stored(delivery_id)
        assert (delivery.status, delivery.available_at) == ("pending", local("11:30:30"))
        assert delivery.preparation_deadline == local("11:45")
        return
    assert process_notification(delivery_id, local("11:30"))
    assert_sent(delivery_id, issue_id=older.pk, kind="saved_complete", due="09:00", stale=True)


@pytest.mark.parametrize(
    ("status", "due"),
    [
        pytest.param(SlotStatus.RETRY, local("00:02", day=1), id="retry-after-midnight"),
        pytest.param(SlotStatus.PENDING, local("00:02", day=1), id="pending-after-midnight"),
        pytest.param(SlotStatus.PENDING, local("23:57"), id="pending-after-the-wait-cutoff"),
    ],
)
def test_a_late_evening_reminder_does_not_wait_for_a_job_that_cannot_publish_in_time(
    site: Site, status: SlotStatus, due: datetime
) -> None:
    older = yesterdays(site)
    morning_job(site, status, phase=SlotPhase.CATCH_UP, due=due)
    delivery_id = reminder(site.schedule, "21:00", local("23:50"))
    assert process_notification(delivery_id, local("23:50"))
    assert_sent(delivery_id, issue_id=older.pk, kind="saved_complete", due="21:00", stale=True)


@pytest.mark.parametrize("published", ["issued", "old-location", "not-issued"])
def test_a_late_reminder_does_not_wait_when_its_figure_is_already_published(
    site: Site, published: str
) -> None:
    catch_up = todays(
        site,
        local("11:10"),
        label=local("11:05"),
        **({"status": "too_few_members"} if published == "not-issued" else {}),
    )
    if published == "old-location":
        assert catch_up.configuration_id is not None
        PlantConfiguration.objects.filter(pk=catch_up.configuration_id).update(latitude=41.5)
    morning_job(site, SlotStatus.PENDING, phase=SlotPhase.CATCH_UP, due=local("11:35"))
    delivery_id = reminder(site.schedule, "09:00", local("11:30"))
    if published != "issued":
        assert not process_notification(delivery_id, local("11:30"))
        assert stored(delivery_id).available_at == local("11:30:30")
        return
    assert process_notification(delivery_id, local("11:30"))
    assert_sent(delivery_id, issue_id=catch_up.pk, kind="current", due="09:00", stale=False)


@pytest.mark.parametrize(
    ("last_wait", "sent_at"),
    [
        pytest.param("23:54:29", "23:54:59", id="last-wait-before-the-cutoff"),
        pytest.param("23:54:00", "23:54:30", id="sent-at-the-cutoff"),
    ],
)
def test_an_on_time_reminder_stops_waiting_before_its_day_ends(
    site: Site, last_wait: str, sent_at: str
) -> None:
    older = yesterdays(site)
    morning_job(site, SlotStatus.RUNNING, phase=SlotPhase.CATCH_UP)
    delivery_id = reminder(site.schedule, "23:50")
    assert not process_notification(delivery_id, local("23:50"))
    assert (stored(delivery_id).available_at, stored(delivery_id).attempts) == (
        local("23:50:30"),
        0,
    )
    assert not process_notification(delivery_id, local(last_wait))
    assert stored(delivery_id).available_at == local(sent_at)
    assert process_notification(delivery_id, local(sent_at))
    assert_sent(delivery_id, issue_id=older.pk, kind="saved_complete", due=None, stale=True)
    assert stored(delivery_id).preparation_deadline == local("00:05", day=1)


def test_a_late_evening_reminder_stops_waiting_for_a_running_job_before_its_day_ends(
    site: Site,
) -> None:
    older = yesterdays(site)
    morning_job(site, SlotStatus.RUNNING, phase=SlotPhase.CATCH_UP)
    delivery_id = reminder(site.schedule, "21:00", local("23:50"))
    assert not process_notification(delivery_id, local("23:50"))
    assert stored(delivery_id).preparation_deadline == local("00:05", day=1)
    assert process_notification(delivery_id, local("23:54:30"))
    assert_sent(delivery_id, issue_id=older.pk, kind="saved_complete", due="21:00", stale=True)


@pytest.mark.parametrize(
    ("claimed", "status", "due"),
    [
        pytest.param("06:00", SlotStatus.RUNNING, MORNING - DAY, id="on-time-running"),
        pytest.param("07:00", SlotStatus.RUNNING, MORNING - DAY, id="late-running"),
        pytest.param("07:00", SlotStatus.PENDING, local("23:00", day=-1), id="late-pending"),
        pytest.param("07:00", SlotStatus.RETRY, local("23:00", day=-1), id="late-retry"),
    ],
)
def test_a_reminder_before_the_morning_does_not_wait_for_yesterdays_unfinished_job(
    site: Site, claimed: str, status: SlotStatus, due: datetime
) -> None:
    morning_job(site, status, phase=SlotPhase.CATCH_UP, due=due, morning=MORNING - DAY)
    delivery_id = reminder(site.schedule, "06:00", local(claimed))
    assert process_notification(delivery_id, local(claimed))
    delivery = stored(delivery_id)
    assert (delivery.status, delivery.attempts) == ("sent", 1)


@pytest.mark.parametrize("change", ["turned-off", "time-removed"])
def test_a_reminder_taken_away_while_queued_is_cancelled_and_not_revived(change: str) -> None:
    system, schedule = configured()
    (delivery_id,) = enqueue_due(local("10:00"))
    if change == "turned-off":
        save_times(system, ["10:00"], local("10:10"), enabled=False)
    else:
        save_times(system, ["11:00"], local("10:10"))
    delivery = stored(delivery_id)
    assert (delivery.status, delivery.last_error) == ("cancelled", "cancelled_by_settings_change")
    assert delivery.lease_token is None
    save_times(system, ["10:00"], local("10:40"))
    assert cycle(local("10:41")) == []
    assert not process_notification(delivery_id, local("10:41"))
    assert stored(delivery_id).status == "cancelled"
    assert NotificationDelivery.objects.filter(schedule=schedule).count() == 1
    assert not mail.outbox


@pytest.mark.parametrize("change", ["recipients", "language"])
def test_an_edit_that_keeps_every_time_cancels_nothing(change: str) -> None:
    system, _ = configured()
    (delivery_id,) = enqueue_due(local("10:00"))
    configure_reminders(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        expected_member_set=member_set(system.tenant.pk),
        language="tr" if change == "language" else "en",
        enabled=True,
        recipients=["default@example.com", *(["other@example.com"] * (change == "recipients"))],
        times=["10:00"],
        now=local("10:01"),
    )
    assert stored(delivery_id).status == "pending"
    assert process_notification(delivery_id, local("10:02"))


def test_a_time_removed_before_the_marker_transmits_nothing() -> None:
    system, _ = configured()
    (delivery_id,) = enqueue_due(local("10:00"))
    with recording(action=lambda: save_times(system, ["11:00"], local("10:00"))) as sent:
        assert not process_notification(delivery_id, local("10:00"))
    assert not sent
    delivery = stored(delivery_id)
    assert (delivery.status, delivery.last_error) == ("cancelled", "cancelled_by_settings_change")
    assert (delivery.lease_token, delivery.transmit_started_at) == (None, None)


@pytest.mark.parametrize("refused", [False, True], ids=["accepted", "refused"])
def test_a_time_removed_after_the_marker_stays_a_possible_send(refused: bool) -> None:
    system, _ = configured()
    (delivery_id,) = enqueue_due(local("10:00"))

    def remove_then_answer(_: EmailMessage) -> None:
        save_times(system, ["11:00"], local("10:00"))
        delivery = stored(delivery_id)
        assert (delivery.status, delivery.last_error) == (
            "uncertain",
            "cancelled_by_settings_change",
        )
        assert delivery.lease_token is not None
        if refused:
            refuse()

    with recording(reply=remove_then_answer) as sent:
        assert process_notification(delivery_id, local("10:00")) is not refused
    delivery = stored(delivery_id)
    assert (delivery.status, delivery.last_error) == (
        ("cancelled", "cancelled_by_settings_change") if refused else ("sent", "")
    )
    save_times(system, ["10:00"], local("10:40"))
    with recording() as later:
        assert not any(cycle(local("10:41")))
    assert (len(sent), later) == (0 if refused else 1, [])


def expire_and_recover(delivery_id: int, monotonic: Monotonic) -> None:
    token = stored(delivery_id).lease_token
    monotonic.seconds = LEASE_DURATION.total_seconds() + 1
    assert not process_notification(delivery_id, local("10:00") + LEASE_DURATION + SECOND)
    delivery = stored(delivery_id)
    assert (delivery.status, delivery.last_error) == ("uncertain", "interrupted_send")
    assert delivery.lease_token == token


@pytest.mark.parametrize("refused", [False, True], ids=["accepted", "refused"])
def test_a_time_removed_after_an_interrupted_send_cancels_its_late_refusal(
    monotonic: Monotonic, refused: bool
) -> None:
    system, _ = configured()
    (delivery_id,) = enqueue_due(local("10:00"))
    later = local("10:00") + LEASE_DURATION + 2 * SECOND

    def interrupted(_: EmailMessage) -> None:
        expire_and_recover(delivery_id, monotonic)
        save_times(system, ["11:00"], later)
        save_times(system, ["10:00"], later)
        delivery = stored(delivery_id)
        assert (delivery.status, delivery.last_error) == (
            "uncertain",
            "cancelled_by_settings_change",
        )
        assert delivery.lease_token is not None
        if refused:
            refuse()

    with recording(reply=interrupted) as sent:
        process_notification(delivery_id, local("10:00"))
    delivery = stored(delivery_id)
    assert (delivery.status, delivery.last_error) == (
        ("cancelled", "cancelled_by_settings_change") if refused else ("sent", "")
    )
    with recording() as resent:
        assert not any(cycle(later + timedelta(minutes=5)))
    assert (len(sent), resent) == (0 if refused else 1, [])


def outcome_update(sql: str) -> bool:
    return sql.startswith('UPDATE "notifications_notificationdelivery"') and (
        '"lease_token" = ' in sql.partition(" WHERE ")[2]
    )


def refused_at(
    stage: str, delivery_id: int, monotonic: Monotonic
) -> tuple[Callable[[], object] | None, Callable[[EmailMessage], None] | None]:
    if stage == "before-the-marker":
        return refuse, None

    def reply(_: EmailMessage) -> None:
        if stage == "interrupted":
            expire_and_recover(delivery_id, monotonic)
        refuse()

    return None, reply


@pytest.mark.parametrize("stage", ["before-the-marker", "after-the-marker", "interrupted"])
def test_a_refusal_committed_during_a_settings_save_leaves_nothing_to_retry(
    monotonic: Monotonic, stage: str
) -> None:
    system, _ = configured()
    (delivery_id,) = enqueue_due(local("10:00"))
    action, reply = refused_at(stage, delivery_id, monotonic)
    later = local("10:00") + LEASE_DURATION + 2 * SECOND
    with recording(action=action, reply=reply) as sent:
        behind_held_statement(
            outcome_update,
            lambda: process_notification(delivery_id, local("10:00")),
            lambda: save_times(system, ["11:00"], later),
        )
        delivery = stored(delivery_id)
        assert (delivery.status, delivery.last_error) == (
            "cancelled",
            "cancelled_by_settings_change",
        )
        save_times(system, ["10:00"], later)
        assert not any(cycle(later + timedelta(minutes=5)))
    assert sent == []


@pytest.mark.parametrize("stage", ["before-the-marker", "interrupted"])
def test_a_refusal_committed_during_a_trash_leaves_nothing_to_send_after_a_restore(
    monkeypatch: pytest.MonkeyPatch, monotonic: Monotonic, stage: str
) -> None:
    system, _ = configured()
    (delivery_id,) = enqueue_due(local("10:00"))
    monkeypatch.setattr(timezone, "now", lambda: local("10:00") + LEASE_DURATION + 2 * SECOND)
    action, reply = refused_at(stage, delivery_id, monotonic)
    access = (Member(system.member), system.tenant.pk, system.region.pk)
    with recording(action=action, reply=reply) as sent:
        behind_held_statement(
            outcome_update,
            lambda: process_notification(delivery_id, local("10:00")),
            lambda: trash_region(*access),
        )
        delivery = stored(delivery_id)
        assert (delivery.status, delivery.last_error) == ("cancelled", "definition_trashed")
        restore_region(*access)
        assert not any(cycle(local("10:00") + LEASE_DURATION + timedelta(minutes=5)))
    assert sent == []


@pytest.mark.parametrize("refused", [False, True], ids=["accepted", "refused"])
def test_a_trash_marks_an_interrupted_send_so_a_late_refusal_is_not_resent(
    monkeypatch: pytest.MonkeyPatch, monotonic: Monotonic, refused: bool
) -> None:
    system, _ = configured()
    (delivery_id,) = enqueue_due(local("10:00"))
    monkeypatch.setattr(timezone, "now", lambda: local("10:00") + LEASE_DURATION + 2 * SECOND)
    access = (Member(system.member), system.tenant.pk, system.region.pk)

    def interrupted(_: EmailMessage) -> None:
        expire_and_recover(delivery_id, monotonic)
        token = stored(delivery_id).lease_token
        trash_region(*access)
        delivery = stored(delivery_id)
        assert (delivery.status, delivery.last_error) == ("uncertain", "definition_trashed")
        assert delivery.lease_token == token
        if refused:
            refuse()

    with recording(reply=interrupted) as sent:
        process_notification(delivery_id, local("10:00"))
    delivery = stored(delivery_id)
    assert (delivery.status, delivery.last_error) == (
        ("cancelled", "definition_trashed") if refused else ("sent", "")
    )
    restore_region(*access)
    with recording() as resent:
        assert not any(cycle(local("10:00") + LEASE_DURATION + timedelta(minutes=5)))
    assert (len(sent), resent) == (0 if refused else 1, [])


def interrupted_send(delivery_id: int) -> UUID:
    token = uuid4()
    NotificationDelivery.objects.filter(pk=delivery_id).update(
        status="uncertain",
        last_error="interrupted_send",
        prepared_message={"kind": "unavailable"},
        transmit_started_at=F("scheduled_for"),
        attempts=1,
        lease_token=token,
        lease_expires_at=F("scheduled_for") + LEASE_DURATION,
    )
    return token


def take_away(system: System, change: str, at: datetime, monkeypatch: pytest.MonkeyPatch) -> str:
    if change == "trashed":
        monkeypatch.setattr(timezone, "now", lambda: at)
        trash_region(Member(system.member), system.tenant.pk, system.region.pk)
        return "definition_trashed"
    if change == "turned-off":
        save_times(system, ["10:00"], at, enabled=False)
    elif change == "time-removed":
        save_times(system, ["11:00"], at)
    else:
        save_times(system, ["11:00"], at - timedelta(minutes=10))
        save_times(system, ["11:00"], at, language="tr")
    return "cancelled_by_settings_change"


@pytest.mark.parametrize(
    "change",
    ["turned-off", "time-removed", "no-time-removed-after-an-earlier-removal", "trashed"],
)
@pytest.mark.parametrize(
    ("day", "kept"), [(1, True), (0, False)], ids=["earlier-day", "same-day-control"]
)
def test_an_interrupted_send_of_an_earlier_day_keeps_its_reason_when_taken_away(
    monkeypatch: pytest.MonkeyPatch, change: str, day: int, kept: bool
) -> None:
    system, _ = configured()
    (delivery_id,) = enqueue_due(local("10:00"))
    token = interrupted_send(delivery_id)

    reason = take_away(system, change, local("10:30", day=day), monkeypatch)

    delivery = stored(delivery_id)
    assert (delivery.status, delivery.last_error, delivery.lease_token) == (
        "uncertain",
        "interrupted_send" if kept else reason,
        token,
    )


@pytest.mark.parametrize("zone", ["Europe/Istanbul", "America/New_York"])
@pytest.mark.parametrize(
    ("before_midnight", "kept"),
    [(timedelta(microseconds=1), False), (timedelta(), True)],
    ids=["last-moment-of-its-day", "its-local-midnight"],
)
def test_a_save_reaches_an_interrupted_send_until_the_local_midnight_of_its_slot(
    monkeypatch: pytest.MonkeyPatch, zone: str, before_midnight: timedelta, kept: bool
) -> None:
    system, _ = configured()
    Region.objects.filter(pk=system.region.pk).update(timezone=zone)
    slot = datetime.combine(TODAY, time(10), ZoneInfo(zone))
    delivery_id = NotificationDelivery.objects.get(pk__in=enqueue_due(slot), scheduled_for=slot).pk
    token = interrupted_send(delivery_id)
    midnight = datetime.combine(TODAY + DAY, time(), ZoneInfo(zone))
    monkeypatch.setattr(timezone, "now", lambda: midnight + timedelta(minutes=1))

    save_times(system, ["11:00"], midnight - before_midnight)

    delivery = stored(delivery_id)
    assert (delivery.status, delivery.last_error, delivery.lease_token) == (
        "uncertain",
        "interrupted_send" if kept else "cancelled_by_settings_change",
        token,
    )


def in_parallel[T](*actions: Callable[[], T]) -> list[T]:
    barrier = Barrier(len(actions))

    def together(action: Callable[[], T]) -> T:
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            return action()
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=len(actions)) as pool:
        return list(pool.map(together, actions))


def test_parallel_schedulers_at_recovery_create_one_row_per_slot() -> None:
    configured()
    enqueue = partial(enqueue_due, local("13:00"))
    first, second = in_parallel(enqueue, enqueue)
    assert first == second
    assert NotificationDelivery.objects.get().status == "pending"


def test_two_claims_and_a_dispatcher_cycle_at_recovery_send_one_email() -> None:
    configured()
    (delivery_id,) = enqueue_due(local("10:00"))
    recovery = local("13:00")
    claim = partial(process_notification, delivery_id, recovery)
    with smtp_wire() as script:
        in_parallel(claim, claim, partial(cycle, recovery))
    assert stored(delivery_id).status == "sent"
    (transaction,) = script.transactions
    assert plain_text(transaction.data).count(due_line("10:00")) == 1


def test_a_crash_after_the_marker_is_never_resent(monkeypatch: pytest.MonkeyPatch) -> None:
    configured()
    (delivery_id,) = enqueue_due(local("13:00"))

    def crash(*_: object) -> int:
        raise SystemExit

    with smtp_wire() as script:
        with monkeypatch.context() as patched:
            patched.setattr(SmtpBackend, "send_messages", crash)
            with pytest.raises(SystemExit):
                process_notification(delivery_id, local("13:00"))
        assert stored(delivery_id).transmit_started_at is not None
        recovery = local("13:00") + LEASE_DURATION + SECOND
        assert not any(cycle(recovery))
        assert stored(delivery_id).status == "uncertain"
        assert not any(cycle(recovery + timedelta(minutes=5)))
    assert script.transactions == []


def test_a_lost_acknowledgement_stays_uncertain_and_is_never_resent() -> None:
    configured()
    (delivery_id,) = enqueue_due(local("13:00"))
    with smtp_wire() as script:
        script.drop_at = "data_end"
        assert not process_notification(delivery_id, local("13:00"))
        assert stored(delivery_id).status == "uncertain"
        script.drop_at = ""
        assert not any(cycle(local("13:00") + timedelta(minutes=5)))
    assert len(script.transactions) == 1


def test_a_temporary_refusal_then_an_acceptance_sends_one_late_email() -> None:
    configured()
    (delivery_id,) = enqueue_due(local("13:00"))
    with smtp_wire() as script:
        script.data_reply = "451 4.3.0 try again later"
        assert not process_notification(delivery_id, local("13:00"))
        assert stored(delivery_id).status == "retry"
        script.data_reply = "250 2.0.0 queued"
        assert process_notification(delivery_id, stored(delivery_id).available_at)
    delivery = stored(delivery_id)
    assert (delivery.status, delivery.attempts) == ("sent", 2)
    accepted = script.transactions[1:]
    assert len(accepted) == 1
    assert due_line("10:00") in plain_text(accepted[0].data)


def test_a_freeze_whose_lease_expired_in_an_outage_is_recomposed_once() -> None:
    configured()
    (delivery_id,) = enqueue_due(local("10:00"))

    def crash() -> None:
        raise SystemExit

    with recording(action=crash), pytest.raises(SystemExit):
        process_notification(delivery_id, local("10:00"))
    frozen = stored(delivery_id)
    assert (frozen.status, frozen.prepared_at, frozen.transmit_started_at) == (
        "sending",
        local("10:00"),
        None,
    )
    recovery = local("11:30")
    assert not process_notification(delivery_id, recovery)
    delivery = stored(delivery_id)
    assert (delivery.status, delivery.available_at, delivery.attempts) == ("retry", recovery, 1)
    with recording() as sent:
        assert process_notification(delivery_id, recovery)
    (message,) = sent
    delivery = stored(delivery_id)
    assert (delivery.preparation_deadline, delivery.prepared_at, delivery.attempts) == (
        local("11:45"),
        recovery,
        2,
    )
    assert due_line("10:00") in message.body


@pytest.mark.parametrize("state", ["pending", "retry"])
def test_parallel_claims_of_a_late_reminder_move_its_deadline_and_send_once(
    monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    configured()
    (delivery_id,) = enqueue_due(local("10:00"))
    recovery = local("13:00")
    with smtp_wire() as script:
        if state == "retry":
            script.data_reply = "451 4.3.0 try again later"
            assert not process_notification(delivery_id, local("10:00"))
            assert stored(delivery_id).prepared_at == local("10:00")
            script.data_reply = "250 2.0.0 queued"
        before = stored(delivery_id).attempts
        first, second = paused_in(
            monkeypatch,
            jobs,
            "_readiness",
            lambda: process_notification(delivery_id, recovery),
            lambda: process_notification(delivery_id, recovery),
        )
    assert sorted((first, second)) == [False, True]
    delivery = stored(delivery_id)
    assert (delivery.status, delivery.attempts) == ("sent", before + 1)
    assert (delivery.preparation_deadline, delivery.prepared_at) == (local("13:15"), recovery)
    accepted = script.transactions[1:] if state == "retry" else script.transactions
    (transaction,) = accepted
    assert plain_text(transaction.data).count(due_line("10:00")) == 1


def evening() -> int:
    _, schedule = configured()
    return reminder(schedule, "23:00")


@pytest.mark.parametrize(
    ("claimed", "status", "outcome"),
    [
        pytest.param(local("23:59:59"), "pending", ("sent", ""), id="last-second"),
        pytest.param(
            local("00:00", day=1), "pending", ("skipped", "missed_schedule"), id="midnight"
        ),
        pytest.param(local("00:00", day=1), "retry", ("skipped", "missed_schedule"), id="retry"),
        pytest.param(local("00:30", day=1), "pending", ("skipped", "missed_schedule"), id="00:30"),
    ],
)
def test_a_reminder_can_be_sent_until_its_local_day_ends(
    claimed: datetime, status: str, outcome: tuple[str, str]
) -> None:
    delivery_id = evening()
    NotificationDelivery.objects.filter(pk=delivery_id).update(status=status)
    assert process_notification(delivery_id, claimed) is (outcome[0] == "sent")
    delivery = stored(delivery_id)
    assert (delivery.status, delivery.last_error) == outcome
    assert len(mail.outbox) == (outcome[0] == "sent")


def test_a_slot_of_yesterday_is_created_missed() -> None:
    delivery_id = evening()
    NotificationDelivery.objects.filter(pk=delivery_id).delete()
    ids = enqueue_due(local("00:00", day=1))
    delivery = NotificationDelivery.objects.get(pk__in=ids, scheduled_for=local("23:00"))
    assert (delivery.status, delivery.last_error) == ("skipped", "missed_schedule")


def test_a_marker_after_midnight_exceeds_the_delivery_deadline(
    monkeypatch: pytest.MonkeyPatch, monotonic: Monotonic
) -> None:
    delivery_id = evening()
    limit = recipient_limit
    calls = 0

    def slow_lock(*, lock: bool = False) -> int:
        nonlocal calls
        calls += 1
        if calls == 2:
            monotonic.seconds = 2
        return limit(lock=lock)

    monkeypatch.setattr(jobs, "recipient_limit", slow_lock)
    assert not process_notification(delivery_id, local("23:59:59"))
    delivery = stored(delivery_id)
    assert (delivery.status, delivery.last_error) == ("skipped", "delivery_deadline_exceeded")
    assert not mail.outbox


@pytest.mark.parametrize(
    ("claimed", "status", "expected_available_at"),
    [
        (local("23:58:59"), "retry", local("23:59:59")),
        (local("23:59"), "failed", local("23:59")),
    ],
    ids=["retry-before-midnight", "retry-at-midnight"],
)
def test_a_refusal_retries_only_before_its_local_day_ends(
    monkeypatch: pytest.MonkeyPatch,
    claimed: datetime,
    status: str,
    expected_available_at: datetime,
) -> None:
    monkeypatch.setattr(Clock, "elapsed", lambda _clock: 0.0)
    delivery_id = evening()
    with recording(reply=refuse):
        assert not process_notification(delivery_id, claimed)
    delivery = stored(delivery_id)
    assert (delivery.status, delivery.available_at) == (status, expected_available_at)


@pytest.mark.parametrize(
    ("claimed", "status", "expected_available_at"),
    [
        (local("23:58:29"), "retry", local("23:59:59")),
        (local("23:58:30"), "failed", local("23:58:30")),
    ],
    ids=["retry-before-midnight-with-max-jitter", "retry-at-midnight-with-max-jitter"],
)
def test_a_refusal_adds_boundary_jitter_before_checking_midnight(
    monkeypatch: pytest.MonkeyPatch,
    retry_jitter: Callable[[int], None],
    claimed: datetime,
    status: str,
    expected_available_at: datetime,
) -> None:
    monkeypatch.setattr(Clock, "elapsed", lambda _clock: 0.0)
    retry_jitter(30)
    delivery_id = evening()
    with recording(reply=refuse):
        assert not process_notification(delivery_id, claimed)
    delivery = stored(delivery_id)
    assert (delivery.status, delivery.available_at) == (status, expected_available_at)


@pytest.mark.parametrize(
    ("marked", "status"), [(False, "failed"), (True, "uncertain")], ids=["unmarked", "marked"]
)
def test_a_lease_that_expires_after_midnight_is_never_retried(marked: bool, status: str) -> None:
    delivery_id = evening()
    NotificationDelivery.objects.filter(pk=delivery_id).update(
        status="sending",
        prepared_message={"kind": "unavailable"},
        transmit_started_at=local("23:58") if marked else None,
        lease_token=uuid4(),
        lease_expires_at=local("00:00", day=1),
    )
    assert not process_notification(delivery_id, local("00:00:01", day=1))
    delivery = stored(delivery_id)
    assert (delivery.status, delivery.attempts) == (status, 0)


@pytest.mark.parametrize("language", ["en", "tr"])
@pytest.mark.parametrize("data", ["saved", "none"])
def test_a_late_email_says_when_it_was_due_in_its_language_and_not_in_its_workbook(
    site: Site, language: str, data: str
) -> None:
    ReminderSchedule.objects.filter(pk=site.schedule.pk).update(language=language)
    if data == "saved":
        yesterdays(site)
    finish(morning_job(site, SlotStatus.PENDING), local("08:50"))
    delivery_id = reminder(site.schedule, "08:00", local("09:30"))
    assert process_notification(delivery_id, local("09:30"))
    message = only_mail()
    line = due_line("08:00", language)
    assert message.body.count(line) == 1
    assert html(message).count(line) == 1
    if data == "saved":
        sheet = attached_sheet(message)
        assert all(line not in str(cell.value) for row in sheet.iter_rows() for cell in row)
    else:
        assert not message.attachments


def viewer_of(system: System) -> User:
    viewer = User.objects.create(username="viewer")
    Membership.objects.create(user=viewer, tenant=system.tenant, role=WorkspaceRole.VIEWER)
    return viewer


def outsider() -> User:
    other = User.objects.create(username="outsider")
    tenant = Tenant.objects.create(name="Other")
    Membership.objects.create(user=other, tenant=tenant, role=WorkspaceRole.ADMIN)
    return other


def test_a_reminder_cancelled_at_a_save_is_in_the_history_by_role() -> None:
    system, _ = configured()
    (delivery_id,) = enqueue_due(local("10:00"))
    save_times(system, ["11:00"], local("10:10"))
    delivery = stored(delivery_id)
    assert (delivery.status, delivery.last_error) == ("cancelled", "cancelled_by_settings_change")
    path = f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/reminders/"
    rows = {}
    for name, user in (("administrator", system.member), ("viewer", viewer_of(system))):
        client = Client()
        client.force_login(user)
        response = client.get(path)
        assert response.status_code == 200
        (rows[name],) = [row for row in response.json()["deliveries"] if row["id"] == delivery_id]
    for row in rows.values():
        assert (row["status"], row["last_error"], row["recipient_count"]) == (
            "cancelled",
            "cancelled_by_settings_change",
            1,
        )
    assert rows["administrator"]["recipients"] == ["default@example.com"]
    assert rows["viewer"]["recipients"] is None
    client = Client()
    client.force_login(outsider())
    assert client.get(path).status_code == 403
