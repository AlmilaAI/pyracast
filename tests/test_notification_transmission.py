import uuid
from collections.abc import Iterator
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from django.core.mail import EmailMessage, EmailMultiAlternatives
from django.db import OperationalError
from django.test import override_settings

from pyracast.accounts.authorization import Platform
from pyracast.irradiance import local_day_bounds
from pyracast.mail.errors import MailFailure, NotSentError
from pyracast.notifications import jobs
from pyracast.notifications.jobs import LEASE_DURATION, process_notification
from pyracast.notifications.mail import build_message
from pyracast.notifications.models import (
    NotificationDelivery,
    NotificationSettings,
)
from pyracast.notifications.operations import recipient_limit
from pyracast.notifications.recipients import Headers, carries_exactly
from pyracast.regions.models import Region
from pyracast.regions.operations import correct_location
from tests.support.api import verified_admin
from tests.support.notification_transmission import BACKEND, OpeningBackend
from tests.support.notifications import SLOT, candidates, ready, store

pytestmark = pytest.mark.django_db(transaction=True)
LAST_SECOND = local_day_bounds(SLOT.date(), "Europe/Istanbul")[1] - timedelta(seconds=1)


@pytest.fixture(autouse=True)
def opening_backend() -> Iterator[None]:
    OpeningBackend.action, OpeningBackend.reply, OpeningBackend.sent = None, None, []
    try:
        with override_settings(MAILERS={"default": {"BACKEND": BACKEND}}):
            yield
    finally:
        OpeningBackend.action, OpeningBackend.reply = None, None


def test_reclaimed_connection_cannot_transmit_after_a_new_lease(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    delivery = ready()
    clock = [0.0]
    monkeypatch.setattr(
        "pyracast.background.clock.time", SimpleNamespace(monotonic=lambda: clock[0])
    )

    def reclaim() -> None:
        clock[0] = LEASE_DURATION.total_seconds() + 1
        assert not process_notification(delivery.pk, SLOT + LEASE_DURATION + timedelta(seconds=1))
        delivery.refresh_from_db()
        assert delivery.status == "retry"
        assert delivery.transmit_started_at is None

    OpeningBackend.action = reclaim
    assert not process_notification(delivery.pk, SLOT)
    assert not OpeningBackend.sent
    delivery.refresh_from_db()
    assert delivery.lease_token is None
    OpeningBackend.action = None
    assert process_notification(delivery.pk, SLOT + LEASE_DURATION + timedelta(seconds=2))
    assert len(OpeningBackend.sent) == 1
    delivery.refresh_from_db()
    assert delivery.status == "sent"
    assert delivery.attempts == 2


@pytest.mark.parametrize("failure", [False, True])
def test_late_smtp_response_resolves_the_original_uncertain_lease(
    failure: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    delivery = ready()
    clock = [0.0]
    monkeypatch.setattr(
        "pyracast.background.clock.time", SimpleNamespace(monotonic=lambda: clock[0])
    )

    def late_response(message: EmailMessage) -> None:
        delivery.refresh_from_db()
        token = delivery.lease_token
        assert delivery.transmit_started_at is not None
        clock[0] = LEASE_DURATION.total_seconds() + 1
        assert not process_notification(delivery.pk, SLOT + LEASE_DURATION + timedelta(seconds=1))
        delivery.refresh_from_db()
        assert delivery.status == "uncertain"
        assert delivery.lease_token == token
        if failure:
            raise NotSentError("The server explicitly rejected DATA temporarily.")

    OpeningBackend.reply = late_response
    assert process_notification(delivery.pk, SLOT) is not failure
    delivery.refresh_from_db()
    assert delivery.status == ("retry" if failure else "sent")
    assert delivery.lease_token is None
    assert delivery.transmit_started_at is not None


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ("authority", "schedule_or_authority_changed"),
        ("settings", "cancelled_by_settings_change"),
        ("limit", "recipient_limit_exceeded"),
        ("deadline", "delivery_deadline_exceeded"),
        ("deleted", ""),
        ("token", ""),
    ],
)
def test_open_connection_does_not_authorize_a_changed_delivery(
    change: str,
    code: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    delivery = ready()
    clock = [0.0]
    monkeypatch.setattr(
        "pyracast.background.clock.time", SimpleNamespace(monotonic=lambda: clock[0])
    )
    start = LAST_SECOND if change == "deadline" else SLOT

    def change_delivery() -> None:
        if change == "authority":
            Region.objects.filter(pk=delivery.schedule.region_id).update(status="suspended")
        elif change == "settings":
            delivery.schedule.enabled = False
            delivery.schedule.save(update_fields=("enabled",))
        elif change == "limit":
            NotificationSettings.objects.filter(pk=1).update(max_recipients=1)
            store(delivery.schedule, [*candidates(delivery), "other@example.com"])
        elif change == "deadline":
            clock[0] = 2
        elif change == "deleted":
            NotificationDelivery.objects.filter(pk=delivery.pk).delete()
        else:
            NotificationDelivery.objects.filter(pk=delivery.pk).update(lease_token=uuid.uuid4())

    OpeningBackend.action = change_delivery
    assert not process_notification(delivery.pk, start)
    assert not OpeningBackend.sent
    if code:
        delivery.refresh_from_db()
        assert (delivery.status, delivery.last_error) == ("skipped", code)


@pytest.mark.parametrize("latitude", [40.5, 41.0])
def test_prepared_delivery_stops_after_a_location_move(latitude: float) -> None:
    delivery = ready()
    _, operator = verified_admin()
    region_id = delivery.schedule.region_id

    def move() -> None:
        current = NotificationDelivery.objects.get(pk=delivery.pk)
        assert current.prepared_message is not None
        correct_location(
            Platform(operator),
            region_id,
            expected_revision=1,
            latitude=latitude,
            longitude=29,
            reason="Correct the plant location.",
        )

    OpeningBackend.action = move
    assert not process_notification(delivery.pk, SLOT)
    assert not OpeningBackend.sent
    delivery.refresh_from_db()
    assert (delivery.status, delivery.last_error) == ("skipped", "schedule_or_authority_changed")
    assert delivery.transmit_started_at is None


@pytest.mark.parametrize("exhausted", [False, True])
def test_expired_connection_is_retried_only_within_its_delivery_budget(
    exhausted: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    delivery = ready()
    if exhausted:
        NotificationDelivery.objects.filter(pk=delivery.pk).update(attempts=7)
    clock = [0.0]
    monkeypatch.setattr(
        "pyracast.background.clock.time", SimpleNamespace(monotonic=lambda: clock[0])
    )

    def expire() -> None:
        clock[0] = LEASE_DURATION.total_seconds() + 1

    OpeningBackend.action = expire
    assert not process_notification(delivery.pk, SLOT)
    assert not OpeningBackend.sent
    delivery.refresh_from_db()
    assert delivery.status == ("failed" if exhausted else "retry")
    assert delivery.last_error == "interrupted_connection"


def test_a_lease_that_expires_during_preparation_cannot_transmit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    delivery = ready()
    clock = [0.0]
    monkeypatch.setattr(
        "pyracast.background.clock.time", SimpleNamespace(monotonic=lambda: clock[0])
    )

    def slow_preparation(record: NotificationDelivery) -> EmailMultiAlternatives:
        clock[0] = LEASE_DURATION.total_seconds() + 1
        return build_message(record)

    monkeypatch.setattr(jobs, "build_message", slow_preparation)
    assert not process_notification(delivery.pk, SLOT)
    assert not OpeningBackend.sent


def test_mail_authentication_failure_remains_retryable_and_visible() -> None:
    delivery = ready()

    def fail(message: EmailMessage) -> None:
        raise NotSentError("Authentication failed.", code=MailFailure.CREDENTIALS_REJECTED)

    OpeningBackend.reply = fail
    assert not process_notification(delivery.pk, SLOT)
    delivery.refresh_from_db()
    assert delivery.status == "retry"
    assert delivery.last_error == "mail_credentials_rejected"


@pytest.mark.parametrize("slow", ["authority lock", "message check"])
@pytest.mark.parametrize(
    ("start", "passed", "outcome"),
    [
        pytest.param(
            LAST_SECOND,
            timedelta(seconds=2),
            ("skipped", "delivery_deadline_exceeded"),
            id="deadline",
        ),
        pytest.param(
            SLOT,
            LEASE_DURATION + timedelta(seconds=1),
            ("retry", "interrupted_connection"),
            id="lease",
        ),
    ],
)
def test_waiting_for_the_authority_or_checking_the_message_cannot_move_transmission_past_a_cutoff(
    monkeypatch: pytest.MonkeyPatch,
    slow: str,
    start: datetime,
    passed: timedelta,
    outcome: tuple[str, str],
) -> None:
    delivery = ready()
    clock = [0.0]
    monkeypatch.setattr(
        "pyracast.background.clock.time", SimpleNamespace(monotonic=lambda: clock[0])
    )
    limit, check = recipient_limit, carries_exactly
    calls = 0

    def slow_lock(*, lock: bool = False) -> int:
        nonlocal calls
        calls += 1
        if calls == 2:
            clock[0] = passed.total_seconds()
        return limit(lock=lock)

    def slow_check(message: EmailMessage, placed: Headers) -> bool:
        carried = check(message, placed)
        clock[0] = passed.total_seconds()
        return carried

    if slow == "authority lock":
        monkeypatch.setattr(jobs, "recipient_limit", slow_lock)
    else:
        monkeypatch.setattr(jobs, "carries_exactly", slow_check)
    assert not process_notification(delivery.pk, start)
    assert not OpeningBackend.sent
    delivery.refresh_from_db()
    assert (delivery.status, delivery.last_error) == outcome
    assert delivery.transmit_started_at is None
    assert delivery.lease_token is None


def test_database_failure_before_transmission_is_a_known_non_send(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    delivery = ready()
    original = recipient_limit
    calls = 0

    def unavailable(*, lock: bool = False) -> int:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OperationalError("The database is temporarily unavailable.")
        return original(lock=lock)

    monkeypatch.setattr(jobs, "recipient_limit", unavailable)
    assert not process_notification(delivery.pk, SLOT)
    assert not OpeningBackend.sent
    delivery.refresh_from_db()
    assert delivery.status == "retry"
    assert delivery.last_error == "mail_preparation_failed"
    assert delivery.transmit_started_at is None
