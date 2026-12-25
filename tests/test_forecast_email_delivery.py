from datetime import timedelta

import pytest
from allauth.account.models import EmailAddress
from django.core.mail import EmailMessage
from django.utils import timezone

from pyracast.accounts.models import Membership
from pyracast.mail.errors import DeliveryUncertainError, NotSentError
from pyracast.notifications.jobs import process_notification
from pyracast.notifications.models import (
    NotificationDelivery,
    NotificationDeliveryError,
    RecipientRole,
)
from pyracast.notifications.operations import recipient_limit, set_recipient_limit
from pyracast.notifications.recipients import Headers, delivery_recipient_count
from pyracast.regions.models import AuditAction, AuditEvent
from tests.support.domain import NOW, System, make_system
from tests.support.notification_groups import member, second_workspace
from tests.support.notification_transmission import (
    OpeningBackend,
    assert_wire,
    replying,
    transmit_forecast,
)
from tests.support.notifications import (
    chosen,
    delivery_envelope,
    pending_address_change,
    queue_forecast_slot,
    save_forecast_schedule,
)

pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])

OWNER = "owner@example.com"
OLD = "team@example.com"
NEW = "person@example.com"
OUTSIDE = "supplier@example.net"


@pytest.fixture(autouse=True)
def application_time(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)


def expect_skip(delivery: NotificationDelivery, reason: NotificationDeliveryError) -> None:
    with replying(lambda _: None) as sent:
        assert not process_notification(delivery.pk, delivery.available_at)
    assert sent == []
    delivery.refresh_from_db()
    assert (delivery.status, delivery.last_error) == ("skipped", reason)


def verify_administrator(system: System, address: str) -> None:
    system.member.email = address
    system.member.save(update_fields=["email"])
    EmailAddress.objects.create(user=system.member, email=address, verified=True, primary=True)


@pytest.mark.parametrize("include", [False, True], ids=["typed", "members"])
@pytest.mark.parametrize(
    ("stage", "frozen_new"),
    [("pending", False), ("claimed", True)],
    ids=["pending", "connection-open"],
)
def test_email_replacement_removes_unmarked_candidate_before_worker_reads(
    include: bool, stage: str, frozen_new: bool
) -> None:
    system = make_system(approved=True)
    user = member(system, OLD)
    typed = [OUTSIDE, *([] if include else [OLD]), *([NEW] if frozen_new else [])]
    schedule = save_forecast_schedule(system, typed, include=include)
    delivery = queue_forecast_slot(schedule, 0)
    frozen = delivery_envelope(delivery)
    assert {row[1] for row in frozen} == {OLD, OUTSIDE, *([NEW] if frozen_new else [])}
    confirm = pending_address_change(user, NEW)
    observed: list[tuple[bool, str, list[tuple[int, str, str, bool]]]] = []

    def confirm_and_restore() -> None:
        delivery.refresh_from_db()
        assert delivery.transmit_started_at is None
        confirm()
        observed.append(
            (delivery.transmit_started_at is None, delivery.status, delivery_envelope(delivery))
        )
        save_forecast_schedule(system, [OUTSIDE, NEW, OLD], include=include)

    expected: Headers = ([], [], [OUTSIDE, *([NEW] if frozen_new else [])])
    if stage == "claimed":
        with replying(lambda _: None) as sent:
            OpeningBackend.action = confirm_and_restore
            try:
                result = process_notification(delivery.pk, delivery.available_at)
            finally:
                OpeningBackend.action = None
    else:
        confirm_and_restore()

    assert observed == [
        (
            True,
            "sending" if stage == "claimed" else "pending",
            [row for row in frozen if row[1] != OLD],
        )
    ]
    if stage == "claimed":
        assert result
        (message,) = sent
        assert_wire(message, expected)
    else:
        transmit_forecast(delivery, expected)
    assert not delivery.recipient_rows.filter(key=OLD).exists()
    transmit_forecast(queue_forecast_slot(schedule, 1), ([], [], [OUTSIDE, NEW, OLD]))


@pytest.mark.parametrize("include", [False, True], ids=["typed", "members"])
def test_email_replacement_after_a_pausing_save_leaves_the_cancelled_row_as_history(
    include: bool,
) -> None:
    system = make_system(approved=True)
    user = member(system, OLD)
    typed = [OUTSIDE, *([] if include else [OLD])]
    schedule = save_forecast_schedule(system, typed, include=include)
    delivery = queue_forecast_slot(schedule, 0)
    frozen = delivery_envelope(delivery)
    confirm = pending_address_change(user, NEW)
    save_forecast_schedule(system, typed, include=include, enabled=False)
    cancelled = ("cancelled", NotificationDeliveryError.CANCELLED_BY_SETTINGS_CHANGE)
    delivery.refresh_from_db()
    assert (delivery.status, delivery.last_error) == cancelled

    confirm()

    assert delivery_envelope(delivery) == frozen
    with replying(lambda _: None) as sent:
        assert not process_notification(delivery.pk, delivery.available_at)
    assert sent == []
    delivery.refresh_from_db()
    assert (delivery.status, delivery.last_error) == cancelled
    save_forecast_schedule(system, [OUTSIDE, NEW, OLD], include=include)
    transmit_forecast(queue_forecast_slot(schedule, 1), ([], [], [OUTSIDE, NEW, OLD]))


@pytest.mark.parametrize("outcome", ["accepted", "known-not-sent", "uncertain"])
def test_email_replacement_keeps_marked_headers_and_withdraws_old_from_safe_retry(
    outcome: str,
) -> None:
    system = make_system(approved=True)
    verify_administrator(system, OWNER)
    user = member(system, OLD)
    schedule = save_forecast_schedule(system, [OUTSIDE], include=True, hidden=False)
    chosen(schedule, user, RecipientRole.CC)
    first, marked = queue_forecast_slot(schedule, 0), queue_forecast_slot(schedule, 1)
    initial: Headers = ([OWNER], [OLD], [OUTSIDE])
    transmit_forecast(first, initial)
    history = delivery_envelope(first)
    confirm = pending_address_change(user, NEW)
    candidate = marked.recipient_rows.get(key=OLD)
    observed: list[tuple[bool, int | None, str, str, bool]] = []

    def complete_handoff(message: EmailMessage) -> None:
        assert_wire(message, initial)
        marked.refresh_from_db()
        assert marked.status == "sending"
        assert marked.transmit_started_at is not None
        confirm()
        current = marked.recipient_rows.get(pk=candidate.pk)
        observed.append(
            (
                marked.transmit_started_at is not None,
                delivery_recipient_count(marked),
                current.address,
                current.role,
                current.revoked,
            )
        )
        if outcome == "known-not-sent":
            raise NotSentError
        if outcome == "uncertain":
            raise DeliveryUncertainError

    with replying(complete_handoff):
        sent = process_notification(marked.pk, marked.available_at)

    assert observed == [(True, 3, OLD, RecipientRole.CC, True)]
    assert delivery_envelope(first) == history
    marked.refresh_from_db()
    statuses = {"accepted": "sent", "known-not-sent": "retry", "uncertain": "uncertain"}
    assert (sent, marked.status) == (outcome == "accepted", statuses[outcome])
    assert marked.transmit_started_at is not None
    assert delivery_recipient_count(marked) == 3
    save_forecast_schedule(system, [OUTSIDE, OLD], include=True, hidden=False)
    if outcome == "known-not-sent":
        transmit_forecast(marked, ([OWNER], [], [OUTSIDE]))
        marked.refresh_from_db()
        assert (marked.attempts, delivery_recipient_count(marked)) == (2, 2)
        assert not marked.recipient_rows.filter(key=OLD).exists()
    elif outcome == "uncertain":
        with replying(lambda _: None) as attempted:
            assert not process_notification(marked.pk, marked.scheduled_for + timedelta(minutes=30))
        assert attempted == []
        marked.refresh_from_db()
        assert (marked.status, marked.attempts, delivery_recipient_count(marked)) == (
            "uncertain",
            1,
            3,
        )
        assert marked.recipient_rows.filter(pk=candidate.pk, revoked=True, role="cc").exists()
    else:
        assert marked.recipient_rows.filter(pk=candidate.pk, revoked=True, role="cc").exists()
    transmit_forecast(queue_forecast_slot(schedule, 2), ([OWNER], [NEW], [OUTSIDE, OLD]))


@pytest.mark.parametrize("limit", [1, 2], ids=["over-limit", "within-limit"])
def test_email_replacement_keeps_frozen_key_still_shared_by_an_active_member(limit: int) -> None:
    system = make_system(approved=True)
    shared = "Team@example.com"
    user = member(system, OLD)
    confirm = pending_address_change(user, NEW)
    verify_administrator(system, shared)
    set_recipient_limit(system.admin, limit, expected=recipient_limit())
    schedule = save_forecast_schedule(system, [], include=True)
    waiting = queue_forecast_slot(schedule, 0)
    before = delivery_envelope(waiting)
    revision = schedule.revision
    events = AuditEvent.objects.filter(
        region=system.region, action=AuditAction.REMINDER_SCHEDULE_UPDATED
    )
    before_events = list(events.order_by("pk").values_list("pk", flat=True))
    assert [row[1] for row in before] == [shared]

    confirm()

    assert delivery_envelope(waiting) == before
    schedule.refresh_from_db()
    assert schedule.revision == revision
    assert list(events.order_by("pk").values_list("pk", flat=True)) == before_events
    fresh = queue_forecast_slot(schedule, 1)
    if limit == 1:
        expect_skip(waiting, NotificationDeliveryError.RECIPIENT_LIMIT_EXCEEDED)
        expect_skip(fresh, NotificationDeliveryError.RECIPIENT_LIMIT_EXCEEDED)
        assert delivery_envelope(waiting) == before
        assert not fresh.recipient_rows.exists()
    else:
        transmit_forecast(waiting, ([], [], [shared]))
        transmit_forecast(fresh, ([], [], [shared, NEW]))


def test_single_candidate_replacement_leaves_enabled_frozen_slot_empty() -> None:
    system = make_system(approved=True)
    user = member(system, OLD)
    schedule = save_forecast_schedule(system, [OLD], include=False)
    foreign = save_forecast_schedule(second_workspace(system), [OLD, OUTSIDE], include=False)
    waiting, foreign_waiting = queue_forecast_slot(schedule, 0), queue_forecast_slot(foreign, 0)
    foreign_before = delivery_envelope(foreign_waiting)

    pending_address_change(user, NEW)()

    assert delivery_envelope(waiting) == []
    assert delivery_envelope(foreign_waiting) == foreign_before
    schedule.refresh_from_db()
    assert schedule.enabled
    expect_skip(waiting, NotificationDeliveryError.NO_RECIPIENTS)
    transmit_forecast(foreign_waiting, ([], [], [OLD, OUTSIDE]))
    transmit_forecast(queue_forecast_slot(schedule, 1), ([], [], [NEW]))
    transmit_forecast(queue_forecast_slot(foreign, 1), ([], [], [OLD, OUTSIDE]))


def test_replacement_withdraws_a_previously_revoked_row_only_from_an_affected_schedule() -> None:
    system = make_system(approved=True)
    independent = second_workspace(system)
    user = member(system, OLD)
    Membership.objects.create(tenant=independent.tenant, user=user)
    affected = save_forecast_schedule(system, [OLD, OUTSIDE], include=False)
    other = save_forecast_schedule(independent, [OLD, OUTSIDE], include=False)
    frozen, unrelated = queue_forecast_slot(affected, 0), queue_forecast_slot(other, 0)
    assert frozen.recipient_rows.filter(key=OLD).update(revoked=True) == 1
    saved = save_forecast_schedule(independent, [OUTSIDE], include=False)
    before = delivery_envelope(unrelated)
    assert [row[1] for row in before] == [OLD, OUTSIDE]

    pending_address_change(user, NEW)()

    assert not frozen.recipient_rows.filter(key=OLD).exists()
    assert delivery_envelope(unrelated) == before
    other.refresh_from_db()
    assert other.revision == saved.revision
    save_forecast_schedule(independent, [OLD, OUTSIDE], include=False)
    transmit_forecast(unrelated, ([], [], [OLD, OUTSIDE]))
    transmit_forecast(frozen, ([], [], [OUTSIDE]))
# Run once beside this change.
