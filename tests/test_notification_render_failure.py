from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from django.conf import settings
from django.core.mail import EmailMessage, EmailMultiAlternatives
from django.db import OperationalError
from django.template import TemplateSyntaxError
from django.template.loader import render_to_string

from pyracast.background.clock import Clock
from pyracast.mail.errors import NotSentError
from pyracast.notifications import jobs
from pyracast.notifications.models import NotificationDelivery
from pyracast.notifications.operations import recipient_limit
from pyracast.notifications.preparation import ProductionDays, prepare_delivery
from pyracast.notifications.scheduler import enqueue_due
from pyracast.notifications.stops import forecast_stop_url
from tests.support.method_email import TODAY, TOMORROW, enroll_reminder, issue
from tests.support.method_email import fixed_stop_token as fixed_stop_token
from tests.support.notification_transmission import replying
from tests.support.notifications import SLOT, configured, prepare_without_wait, ready
from tests.support.pinned_losses import pinned

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.mark.parametrize(
    "renderer",
    [
        "pyracast.notifications.jobs.build_message",
        "pyracast.notifications.preparation.render_message",
    ],
)
def test_unexpected_render_failure_sends_a_frozen_plain_unavailable_notice(
    renderer: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, _ = configured()
    facts = enroll_reminder(system, monkeypatch)
    issue(facts, TODAY, SLOT - timedelta(days=1), 40)
    issue(facts, TOMORROW, SLOT - timedelta(hours=1), 50)
    (delivery_id,) = enqueue_due(SLOT)
    delivery = NotificationDelivery.objects.get(pk=delivery_id)

    def broken(*args: object, **kwargs: object) -> EmailMultiAlternatives:
        raise RuntimeError("The shared renderer cannot be used.")

    monkeypatch.setattr(renderer, broken)
    messages: list[EmailMessage] = []

    def refuse_first(message: EmailMessage) -> None:
        messages.append(message)
        if len(messages) == 1:
            raise NotSentError

    with replying(refuse_first):
        delivered = jobs.process_notification(delivery.pk, SLOT)
        assert not delivered
        delivery.refresh_from_db()
        prepared = delivery.prepared_message
        assert prepared is not None
        assert delivery.status == "retry"
        assert delivery.forecast_kind == "unavailable"
        assert prepared["format"] == "plain"
        delivered = jobs.process_notification(delivery.pk, delivery.available_at)
        assert delivered
    delivery.refresh_from_db()
    assert delivery.prepared_message == prepared
    assert delivery.status == "sent"
    assert len(messages) == 2
    assert messages[0].body == messages[1].body
    assert "Tomorrow's forecast is not ready yet." in messages[0].body
    assert not messages[0].attachments
    assert delivery.method_issue_id is None
    assert delivery.today_issue_id is None


def test_a_broken_html_template_still_sends_the_same_frozen_plain_notice_on_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    delivery = ready()
    region = delivery.schedule.region
    notice = (
        "Site\nWorkspace: Tenant\n\n"
        "Tomorrow's forecast is not ready yet. If it becomes ready, we will email you again by "
        "15:25."
        "\n\nOpen plant in Pyracast:\n"
        f"{settings.PYRACAST_PUBLIC_ORIGIN}/app/w/{region.tenant_id}/plants/{region.pk}/forecast/"
        "\n\n--\n"
        "The workspace administrators choose the send time, the updates and the recipients.\n"
        f"{settings.PYRACAST_PUBLIC_ORIGIN}/app/w/{region.tenant_id}/plants/{region.pk}/settings/"
        "?view=reminders"
        "\n\nYou receive this email because Tenant added your address."
        f"\nPrivacy notice: {settings.PYRACAST_PUBLIC_ORIGIN}/privacy/"
        f"\nStop these emails: {forecast_stop_url(delivery)}"
    )

    def failing(name: str, context: dict[str, object]) -> str:
        if name.endswith(".html"):
            raise TemplateSyntaxError(f"{name} cannot be parsed.")
        return render_to_string(name, context)

    monkeypatch.setattr("pyracast.notifications.rendering.render_to_string", failing)
    messages: list[EmailMessage] = []

    def refuse_first(message: EmailMessage) -> None:
        messages.append(message)
        if len(messages) == 1:
            raise NotSentError

    with replying(refuse_first):
        delivered = jobs.process_notification(delivery.pk, SLOT)
        assert not delivered
        delivery.refresh_from_db()
        prepared = delivery.prepared_message
        assert delivery.status == "retry"
        assert prepared == {
            "format": "plain",
            "subject": "Site: no forecast for Wed 11 Nov · Tenant",
            "body": notice,
            "stop_footer": True,
        }
        delivered = jobs.process_notification(delivery.pk, delivery.available_at)
        assert delivered
    delivery.refresh_from_db()
    assert delivery.prepared_message == prepared
    assert delivery.status == "sent"
    assert [(message.subject, message.body) for message in messages] == [
        ("Site: no forecast for Wed 11 Nov · Tenant", notice)
    ] * 2
    assert all(message.body.count(forecast_stop_url(delivery)) == 1 for message in messages)
    assert not any(getattr(message, "alternatives", None) for message in messages)


def test_database_failures_during_preparation_spend_one_attempt_each_and_are_tried_again_soon(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    delivery = ready()
    failures = [OperationalError("The database cannot prepare the message.") for _ in range(2)]

    def unavailable_twice(
        record: NotificationDelivery, now: datetime, production: ProductionDays
    ) -> None:
        if failures:
            raise failures.pop()
        prepare_delivery(record, now, production)

    monkeypatch.setattr(jobs, "prepare_delivery", unavailable_twice)
    monkeypatch.setattr("pyracast.background.clock.time", SimpleNamespace(monotonic=lambda: 0.0))
    with replying(lambda _: None) as sent:
        for attempts, now in enumerate((SLOT, delivery.preparation_deadline), start=1):
            assert not jobs.process_notification(delivery.pk, now)
            delivery.refresh_from_db()
            assert (delivery.status, delivery.last_error, delivery.attempts) == (
                "retry",
                "mail_preparation_failed",
                attempts,
            )
            assert (delivery.prepared_message, delivery.interrupted_attempts) == (None, 0)
            assert now < delivery.available_at <= now + timedelta(minutes=5)
        delivered = jobs.process_notification(delivery.pk, delivery.available_at)
        assert delivered
    delivery.refresh_from_db()
    assert (delivery.status, delivery.attempts) == ("sent", 3)
    assert len(sent) == 1


def test_render_failure_on_retry_keeps_the_prepared_forecast_vintage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, _ = configured()
    issued = issue(enroll_reminder(system, monkeypatch), TOMORROW, SLOT - timedelta(hours=1), 75)
    (delivery_id,) = enqueue_due(SLOT)
    delivery = NotificationDelivery.objects.get(pk=delivery_id)
    prepare_without_wait(delivery, SLOT)
    assert isinstance(delivery.prepared_message, dict)
    assert delivery.method_issue_id == issued.pk

    def broken(*args: object, **kwargs: object) -> EmailMultiAlternatives:
        raise RuntimeError("Rendering became unavailable after the slot was prepared.")

    monkeypatch.setattr(jobs, "build_message", broken)
    delivered = jobs.process_notification(delivery.pk, SLOT)
    assert delivered
    stored = NotificationDelivery.objects.get(pk=delivery.pk)
    assert stored.status == "sent"
    assert stored.method_issue_id == issued.pk
    assert isinstance(stored.prepared_message, dict)
    assert stored.prepared_message["format"] == "plain"
    assert (stored.forecast_kind, stored.forecast_complete, stored.prepared_at) == (
        "unavailable",
        None,
        delivery.prepared_at,
    )


def test_a_plain_retry_drops_the_same_day_link_and_keeps_the_prepared_day_ahead_issue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, _ = configured()
    facts = enroll_reminder(system, monkeypatch)
    today = issue(facts, TODAY, SLOT - timedelta(days=1), 40)
    tomorrow = issue(facts, TOMORROW, SLOT - timedelta(hours=1), 50)
    (delivery_id,) = enqueue_due(SLOT)
    delivery = NotificationDelivery.objects.get(pk=delivery_id)
    prepare_without_wait(delivery, SLOT)
    delivery.refresh_from_db()
    assert delivery.today_issue_id == today.pk
    assert delivery.method_issue_id == tomorrow.pk

    def broken(*args: object, **kwargs: object) -> EmailMultiAlternatives:
        raise RuntimeError("The prepared figures could not be rendered.")

    monkeypatch.setattr(jobs, "build_message", broken)
    delivered = jobs.process_notification(delivery.pk, SLOT)
    assert delivered
    delivery.refresh_from_db()
    assert delivery.status == "sent"
    assert delivery.forecast_kind == "unavailable"
    assert delivery.prepared_message is not None
    assert delivery.prepared_message["format"] == "plain"
    assert delivery.method_issue_id == tomorrow.pk
    assert delivery.today_issue_id is None


def test_render_failure_of_a_message_without_a_preparation_time_dates_it_at_its_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    delivery = ready()
    prepare_without_wait(delivery, SLOT)
    delivery.forecast_kind, delivery.forecast_complete, delivery.prepared_at = "", None, None
    delivery.save()

    def broken(*args: object, **kwargs: object) -> EmailMultiAlternatives:
        raise RuntimeError("Rendering became unavailable after the slot was prepared.")

    monkeypatch.setattr(jobs, "build_message", broken)
    delivered = jobs.process_notification(delivery.pk, SLOT)
    assert delivered
    stored = NotificationDelivery.objects.get(pk=delivery.pk)
    assert (stored.status, stored.forecast_kind, stored.prepared_at) == (
        "sent",
        "unavailable",
        delivery.scheduled_for,
    )


def test_forecast_published_during_claim_lock_wait_is_available_to_preparation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, _ = configured()
    facts = enroll_reminder(system, monkeypatch)
    older = issue(facts, TOMORROW, SLOT - timedelta(hours=1), 50)
    newer = issue(facts, TOMORROW, SLOT, 75, delay=timedelta(minutes=1))
    delivery_id = enqueue_due(SLOT)[0]
    clock = [0.0]
    monkeypatch.setattr(
        "pyracast.background.clock.time", SimpleNamespace(monotonic=lambda: clock[0])
    )

    def wait_for_lock(*, lock: bool = False) -> int:
        clock[0] = 120
        return recipient_limit(lock=lock)

    monkeypatch.setattr(jobs, "recipient_limit", wait_for_lock)
    delivered = jobs.process_notification(delivery_id, SLOT)
    assert delivered
    delivery = NotificationDelivery.objects.get(pk=delivery_id)
    assert delivery.method_issue_id == newer.pk != older.pk


def test_open_loss_refresh_non_database_failure_keeps_frozen_forecast_and_logs(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from pyracast.accounts.authorization import Member
    from pyracast.incidents.open_losses import OpenLossQuestionKind
    from pyracast.incidents.operations import record_open_loss_answer, save_incident
    from pyracast.local_time import local_day_bounds
    from pyracast.plants.models import Plant
    from tests.support.invariants import stored_again
    from tests.support.method_issues import count_stations

    system, _ = configured()
    facts = enroll_reminder(system, monkeypatch)
    plant = facts.plant
    zone = system.region.timezone
    count_stations(plant, system.admin, SLOT - timedelta(hours=17))
    monkeypatch.setattr("django.utils.timezone.now", lambda: SLOT - timedelta(hours=16))
    loss = save_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        kind="inverter",
        title="Station outage",
        notes="",
        starts_at=local_day_bounds(TODAY - timedelta(days=2), zone)[0],
        ends_at=None,
        effect="stations_out",
        stations_out=[4],
        available_dc_mw=None,
    )
    pinned(issue(facts, TODAY, SLOT - timedelta(days=1), 40), loss)
    pinned(issue(facts, TOMORROW, SLOT - timedelta(hours=1), 50), loss)
    Plant.objects.filter(pk=plant.pk).update(forecast_updates_dirty_since=None)
    (delivery_id,) = enqueue_due(SLOT)
    delivery = NotificationDelivery.objects.get(pk=delivery_id)
    prepare_without_wait(delivery, SLOT)
    delivery.refresh_from_db()
    frozen = delivery.prepared_message
    assert frozen is not None
    assert frozen["format"] == "xlsx"

    # Case 1: damaged revision during refresh lookup logs notification_open_loss_refresh_failed and
    # keeps the original frozen forecast unchanged (never falling back to plain unavailable notice).
    revision = loss.revisions.get(revision=1)
    clean_snapshot = revision.snapshot
    stored_again(revision, snapshot={**clean_snapshot, "stations_out": []})
    caplog.clear()
    prepare_delivery(delivery, SLOT + timedelta(minutes=2))
    delivery.refresh_from_db()
    assert delivery.prepared_message == frozen
    assert "notification_open_loss_refresh_failed" in caplog.text

    # Case 1b: non-integer plant_id in frozen report_context hits the same fail-safe guard.
    stored_again(revision, snapshot=clean_snapshot)
    corrupted = {
        **frozen,
        "report_context": {**frozen["report_context"], "plant_id": None},
    }
    delivery.prepared_message = corrupted
    caplog.clear()
    prepare_delivery(delivery, SLOT + timedelta(minutes=2))
    assert delivery.prepared_message == corrupted
    assert "notification_open_loss_refresh_failed" in caplog.text

    # Case 1c: legacy string-list open_losses, missing report_context, and PLAIN format are skipped.
    for untouched in (
        {**frozen, "report_context": {**frozen["report_context"], "open_losses": ["stations_out"]}},
        {"format": "xlsx", "subject": "Old", "body": "Old", "html": "<p>Old</p>"},
        {"format": "plain", "subject": "Plain", "body": "Plain"},
    ):
        delivery.prepared_message = untouched
        caplog.clear()
        prepare_delivery(delivery, SLOT + timedelta(minutes=2))
        assert delivery.prepared_message == untouched
        assert "notification_open_loss_refresh_failed" not in caplog.text
    delivery.refresh_from_db()
    assert delivery.prepared_message == frozen

    # Case 2: re-render raises RuntimeError after answer -> logs and sends frozen forecast.
    stored_again(revision, snapshot=clean_snapshot)
    monkeypatch.setattr("django.utils.timezone.now", lambda: SLOT + timedelta(minutes=3))
    record_open_loss_answer(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        incident_id=loss.pk,
        expected_revision=1,
        question=OpenLossQuestionKind.STILL_SO,
        previous_answer_id=None,
    )

    def broken_render(*args: object, **kwargs: object) -> dict[str, str]:
        raise RuntimeError("Body re-render failed.")

    monkeypatch.setattr("pyracast.notifications.rendering.render_forecast_bodies", broken_render)
    monkeypatch.setattr(
        "pyracast.notifications.preparation.render_forecast_bodies",
        broken_render,
        raising=False,
    )
    caplog.clear()
    with replying(lambda _: None) as sent:
        assert jobs.process_notification(delivery.pk, SLOT + timedelta(minutes=4))
    delivery.refresh_from_db()
    assert delivery.status == "sent"
    assert delivery.forecast_kind != "unavailable"
    assert delivery.prepared_message == frozen
    assert len(sent) == 1
    assert sent[0].body == frozen["body"]
    assert len(sent[0].attachments) == 1
    assert "Tomorrow's forecast is not ready yet." not in str(sent[0].body)
    assert "notification_open_loss_refresh_failed" in caplog.text
    assert "notification_preparation_failed" not in caplog.text


def test_open_loss_refresh_database_failure_aborts_preparation_and_is_tried_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.accounts.authorization import Member
    from pyracast.incidents.operations import save_incident
    from pyracast.local_time import local_day_bounds
    from tests.support.method_issues import count_stations

    system, _ = configured()
    facts = enroll_reminder(system, monkeypatch)
    plant = facts.plant
    zone = system.region.timezone
    count_stations(plant, system.admin, SLOT - timedelta(hours=27))
    monkeypatch.setattr("django.utils.timezone.now", lambda: SLOT - timedelta(hours=26))
    loss = save_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        kind="inverter",
        title="Station outage",
        notes="",
        starts_at=local_day_bounds(TODAY - timedelta(days=2), zone)[0],
        ends_at=None,
        effect="stations_out",
        stations_out=[4],
        available_dc_mw=None,
    )
    pinned(issue(facts, TODAY, SLOT - timedelta(days=1), 40), loss)
    pinned(issue(facts, TOMORROW, SLOT - timedelta(hours=1), 50), loss)
    from pyracast.plants.models import Plant

    Plant.objects.filter(pk=plant.pk).update(forecast_updates_dirty_since=None)
    (delivery_id,) = enqueue_due(SLOT)
    delivery = NotificationDelivery.objects.get(pk=delivery_id)
    prepare_without_wait(delivery, SLOT)
    delivery.refresh_from_db()
    frozen = delivery.prepared_message
    assert frozen is not None

    assert frozen["report_context"]["open_losses"]

    def unavailable(*args: object, **kwargs: object) -> None:
        raise OperationalError("Database unavailable during open-loss refresh.")

    monkeypatch.setattr("pyracast.background.clock.time", SimpleNamespace(monotonic=lambda: 0.0))
    with replying(lambda _: None) as sent:
        with monkeypatch.context() as fault:
            fault.setattr(
                "pyracast.notifications.preparation.open_loss_prompts_known_at", unavailable
            )
            assert not jobs.process_notification(delivery.pk, SLOT + timedelta(minutes=1))
        delivery.refresh_from_db()
        assert (delivery.status, delivery.attempts, delivery.prepared_message) == (
            "retry",
            1,
            frozen,
        )
        assert delivery.last_error == "mail_preparation_failed"
        assert jobs.process_notification(delivery.pk, delivery.available_at)
    delivery.refresh_from_db()
    assert (delivery.status, delivery.attempts) == ("sent", 2)
    assert len(sent) == 1


def test_open_loss_refresh_write_failure_before_sql_keeps_frozen_forecast(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from base64 import b64decode

    from django.db.models.query import QuerySet

    from pyracast.accounts.authorization import Member
    from pyracast.incidents.open_losses import OpenLossQuestionKind
    from pyracast.incidents.operations import record_open_loss_answer, save_incident
    from pyracast.local_time import local_day_bounds
    from tests.support.method_issues import count_stations

    system, _ = configured()
    facts = enroll_reminder(system, monkeypatch)
    plant = facts.plant
    zone = system.region.timezone
    earliest_issue_at = SLOT - timedelta(days=1)
    count_stations(plant, system.admin, earliest_issue_at - timedelta(hours=2))
    monkeypatch.setattr("django.utils.timezone.now", lambda: earliest_issue_at - timedelta(hours=1))
    loss = save_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        kind="inverter",
        title="Station outage",
        notes="",
        starts_at=local_day_bounds(TODAY - timedelta(days=2), zone)[0],
        ends_at=None,
        effect="stations_out",
        stations_out=[4],
        available_dc_mw=None,
    )
    pinned(issue(facts, TODAY, earliest_issue_at, 40), loss)
    pinned(issue(facts, TOMORROW, SLOT - timedelta(hours=1), 50), loss)
    (delivery_id,) = enqueue_due(SLOT)
    delivery = NotificationDelivery.objects.get(pk=delivery_id)
    prepare_without_wait(delivery, SLOT)
    delivery.refresh_from_db()
    frozen = delivery.prepared_message
    assert frozen is not None
    assert frozen["format"] == "xlsx"
    assert "attachment_base64" in frozen

    monkeypatch.setattr("django.utils.timezone.now", lambda: SLOT + timedelta(minutes=1))
    record_open_loss_answer(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        incident_id=loss.pk,
        expected_revision=1,
        question=OpenLossQuestionKind.STILL_SO,
        previous_answer_id=None,
    )

    original_update = QuerySet.update
    write_attempts = 0

    def fail_refresh_write(self: QuerySet[NotificationDelivery], **kwargs: object) -> int:
        nonlocal write_attempts
        if self.model is NotificationDelivery and "prepared_message" in kwargs:
            write_attempts += 1
            raise RuntimeError("Refresh payload write failed before SQL.")
        return original_update(self, **kwargs)

    monkeypatch.setattr(QuerySet, "update", fail_refresh_write)
    caplog.clear()
    with replying(lambda _: None) as sent:
        assert jobs.process_notification(delivery.pk, SLOT + timedelta(minutes=2))
    assert write_attempts == 2
    delivery.refresh_from_db()
    assert delivery.status == "sent"
    assert delivery.forecast_kind != "unavailable"
    assert delivery.prepared_message == frozen
    assert len(sent) == 1
    delivered = sent[0]
    assert isinstance(delivered, EmailMultiAlternatives)
    assert str(delivered.subject) == frozen["subject"]
    assert "© 2024-6 Google LLC" in frozen["body"]
    assert "© 2024-6 Google LLC" in frozen["html"]
    assert str(delivered.body) == frozen["body"]
    assert str(delivered.alternatives[0][0]) == frozen["html"]
    ((attachment_name, attachment_bytes, _mime),) = delivered.attachments
    assert attachment_name == frozen["attachment_name"]
    assert attachment_bytes == b64decode(frozen["attachment_base64"])
    assert "Tomorrow's forecast is not ready yet." not in str(delivered.body)
    assert any(
        isinstance(r.msg, dict)
        and r.msg.get("event") == "notification_open_loss_refresh_failed"
        and r.msg.get("delivery_id") == delivery.pk
        for r in caplog.records
    )
    assert "notification_preparation_failed" not in caplog.text


@pytest.mark.parametrize(
    "failure_target",
    [
        "pyracast.notifications.report_data.open_loss_prompts_known_at",
        "pyracast.notifications.report_data.serialize_open_loss_prompt",
        "pyracast.notifications.rendering._loss_state",
        "pyracast.notifications.rendering._loss_line",
        "pyracast.notifications.rendering._loss_prompt",
    ],
)
def test_first_preparation_open_loss_failure_sends_ordinary_forecast_and_logs(
    fixed_stop_token: None,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failure_target: str,
) -> None:
    from pyracast.accounts.authorization import Member
    from pyracast.incidents.models import OpenLossAnswer
    from pyracast.incidents.open_losses import OpenLossQuestionKind
    from pyracast.incidents.operations import record_open_loss_answer, save_incident
    from pyracast.local_time import local_day_bounds
    from tests.support.method_issues import count_stations

    system, _ = configured()
    facts = enroll_reminder(system, monkeypatch)
    plant = facts.plant
    zone = system.region.timezone
    earliest_issue_at = SLOT - timedelta(days=1)
    count_stations(plant, system.admin, earliest_issue_at - timedelta(hours=2))
    monkeypatch.setattr("django.utils.timezone.now", lambda: earliest_issue_at - timedelta(hours=1))
    panels = failure_target.endswith("._loss_state")
    loss = save_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        kind="inverter",
        title="Station outage",
        notes="",
        starts_at=local_day_bounds(TODAY - timedelta(days=2), zone)[0],
        ends_at=None,
        effect="reduced_capacity" if panels else "stations_out",
        stations_out=[] if panels else [4],
        available_dc_mw=80 if panels else None,
    )
    pinned(issue(facts, TODAY, earliest_issue_at, 40), loss)
    pinned(issue(facts, TOMORROW, SLOT - timedelta(hours=1), 50), loss)

    # The workbook records preparation time to the second in its document properties.
    monkeypatch.setattr(Clock, "elapsed", lambda _clock: 0.0)
    # Capture the exact no-question control of this delivery by delivering with the loss resting.
    monkeypatch.setattr("django.utils.timezone.now", lambda: SLOT - timedelta(minutes=5))
    record_open_loss_answer(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        incident_id=loss.pk,
        expected_revision=1,
        question=OpenLossQuestionKind.STILL_SO,
        previous_answer_id=None,
    )
    (control_id,) = enqueue_due(SLOT)
    with replying(lambda _: None) as control_sent:
        assert jobs.process_notification(control_id, SLOT)
    assert len(control_sent) == 1
    control = control_sent[0]
    assert isinstance(control, EmailMultiAlternatives)
    control_html = str(control.alternatives[0][0])
    ((control_name, control_xlsx, _control_mime),) = control.attachments
    assert "/outages/" not in str(control.body)
    assert "/outages/" not in control_html

    NotificationDelivery.objects.filter(pk=control_id).delete()
    OpenLossAnswer.objects.filter(revision__incident=loss).delete()

    (delivery_id,) = enqueue_due(SLOT)
    delivery = NotificationDelivery.objects.get(pk=delivery_id)

    def broken(*args: object, **kwargs: object) -> object:
        raise RuntimeError(f"Injected failure in {failure_target}.")

    monkeypatch.setattr(failure_target, broken)
    caplog.clear()
    with replying(lambda _: None) as sent:
        assert jobs.process_notification(delivery.pk, SLOT)
    delivery.refresh_from_db()
    assert delivery.status == "sent"
    assert delivery.forecast_kind != "unavailable"
    assert delivery.prepared_message is not None
    assert delivery.prepared_message["format"] == "xlsx"
    assert delivery.prepared_message["report_context"]["open_losses"] == []
    assert len(sent) == 1
    delivered = sent[0]
    assert isinstance(delivered, EmailMultiAlternatives)
    delivered_html = str(delivered.alternatives[0][0])
    ((delivered_name, delivered_xlsx, _delivered_mime),) = delivered.attachments
    assert str(delivered.subject) == str(control.subject)
    assert str(delivered.body) == str(control.body)
    assert delivered_html == control_html
    assert delivered_name == control_name
    assert delivered_xlsx == control_xlsx
    assert "/outages/" not in str(delivered.body)
    assert "/outages/" not in delivered_html
    assert "Tomorrow's forecast is not ready yet." not in str(delivered.body)
    assert (
        sum(
            isinstance(r.msg, dict)
            and r.msg.get("event") == "notification_open_loss_prompt_failed"
            and r.msg.get("delivery_id") == delivery.pk
            for r in caplog.records
        )
        == 1
    )
    assert "notification_preparation_failed" not in caplog.text


def test_open_loss_guard_preserves_db_errors_other_prep_failures_and_retry_d2(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from pyracast.accounts.authorization import Member
    from pyracast.incidents.open_losses import (
        OpenLossPrompt,
        OpenLossQuestionKind,
        open_loss_prompts_known_at,
    )
    from pyracast.incidents.operations import record_open_loss_answer, save_incident
    from pyracast.local_time import local_day_bounds
    from tests.support.method_issues import count_stations

    system, _ = configured()
    facts = enroll_reminder(system, monkeypatch)
    plant = facts.plant
    zone = system.region.timezone
    earliest_issue_at = SLOT - timedelta(days=1)
    count_stations(plant, system.admin, earliest_issue_at - timedelta(hours=2))
    monkeypatch.setattr("django.utils.timezone.now", lambda: earliest_issue_at - timedelta(hours=1))
    first_loss = save_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        kind="inverter",
        title="First station outage",
        notes="",
        starts_at=local_day_bounds(TODAY - timedelta(days=2), zone)[0],
        ends_at=None,
        effect="stations_out",
        stations_out=[4],
        available_dc_mw=None,
    )
    loss = save_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        kind="inverter",
        title="Second station outage",
        notes="",
        starts_at=local_day_bounds(TODAY - timedelta(days=1), zone)[0],
        ends_at=None,
        effect="stations_out",
        stations_out=[5],
        available_dc_mw=None,
    )
    pinned(issue(facts, TODAY, earliest_issue_at, 40), first_loss, loss)
    pinned(issue(facts, TOMORROW, SLOT - timedelta(hours=1), 50), first_loss, loss)

    # 1. DatabaseError during first-preparation open-loss lookup costs only one attempt.
    (db_delivery_id,) = enqueue_due(SLOT)
    db_delivery = NotificationDelivery.objects.get(pk=db_delivery_id)
    db_failures = [OperationalError("Database unavailable during open-loss lookup.")]

    def fail_db_once(
        plant_id: int, known_at: datetime, tz_name: str, **read_before: Any
    ) -> tuple[OpenLossPrompt, ...]:
        if db_failures:
            raise db_failures.pop()
        return open_loss_prompts_known_at(plant_id, known_at, tz_name, **read_before)

    monkeypatch.setattr(
        "pyracast.notifications.report_data.open_loss_prompts_known_at", fail_db_once
    )
    monkeypatch.setattr("pyracast.background.clock.time", SimpleNamespace(monotonic=lambda: 0.0))
    caplog.clear()
    with replying(lambda _: None) as sent:
        assert not jobs.process_notification(db_delivery.pk, SLOT)
        db_delivery.refresh_from_db()
        assert (db_delivery.status, db_delivery.attempts, db_delivery.prepared_message) == (
            "retry",
            1,
            None,
        )
        assert "notification_open_loss_prompt_failed" not in caplog.text
        assert jobs.process_notification(db_delivery.pk, db_delivery.available_at)
    assert len(sent) == 1
    assert "/outages/" in str(sent[0].body)
    NotificationDelivery.objects.filter(pk=db_delivery_id).delete()

    # 2. A non-question failure (workbook failure) with active open losses still reaches
    # notification_preparation_failed and freezes the plain unavailable notice.
    (wb_delivery_id,) = enqueue_due(SLOT)
    with monkeypatch.context() as scoped:
        scoped.setattr(
            "pyracast.notifications.rendering.build_workbook",
            lambda _report: (_ for _ in ()).throw(RuntimeError("Workbook failed.")),
        )
        caplog.clear()
        with replying(lambda _: None) as wb_sent:
            assert jobs.process_notification(wb_delivery_id, SLOT)
    wb_delivery = NotificationDelivery.objects.get(pk=wb_delivery_id)
    assert wb_delivery.forecast_kind == "unavailable"
    assert wb_delivery.prepared_message is not None
    assert wb_delivery.prepared_message["format"] == "plain"
    assert "Tomorrow's forecast is not ready yet." in str(wb_sent[0].body)
    assert any(
        isinstance(r.msg, dict)
        and r.msg.get("event") == "notification_preparation_failed"
        and r.msg.get("delivery_id") == wb_delivery_id
        for r in caplog.records
    )
    assert "notification_open_loss_prompt_failed" not in caplog.text
    NotificationDelivery.objects.filter(pk=wb_delivery_id).delete()

    # 3. On a retry refresh, a formatting failure keeps BOTH frozen questions intact (D2) instead
    # of stripping unanswered questions.
    (retry_delivery_id,) = enqueue_due(SLOT)
    retry_delivery = NotificationDelivery.objects.get(pk=retry_delivery_id)
    prepare_without_wait(retry_delivery, SLOT)
    retry_delivery.refresh_from_db()
    frozen = retry_delivery.prepared_message
    assert frozen is not None
    assert len(frozen["report_context"]["open_losses"]) == 2

    monkeypatch.setattr("django.utils.timezone.now", lambda: SLOT + timedelta(minutes=1))
    record_open_loss_answer(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        incident_id=first_loss.pk,
        expected_revision=1,
        question=OpenLossQuestionKind.STILL_SO,
        previous_answer_id=None,
    )
    with monkeypatch.context() as scoped:
        scoped.setattr(
            "pyracast.notifications.rendering._loss_line",
            lambda _prompt, _units: (_ for _ in ()).throw(RuntimeError("Formatting broke.")),
        )
        caplog.clear()
        with replying(lambda _: None) as retry_sent:
            assert jobs.process_notification(retry_delivery.pk, SLOT + timedelta(minutes=2))
    retry_delivery.refresh_from_db()
    assert retry_delivery.status == "sent"
    assert retry_delivery.prepared_message == frozen
    assert len(retry_delivery.prepared_message["report_context"]["open_losses"]) == 2
    assert str(retry_sent[0].body) == frozen["body"]
    assert any(
        isinstance(r.msg, dict)
        and r.msg.get("event") == "notification_open_loss_refresh_failed"
        and r.msg.get("delivery_id") == retry_delivery.pk
        for r in caplog.records
    )
    assert "notification_open_loss_prompt_failed" not in caplog.text
    assert "notification_preparation_failed" not in caplog.text
