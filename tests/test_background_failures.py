import logging
from datetime import timedelta
from unittest.mock import MagicMock

import dramatiq
import pytest
from dramatiq.brokers.stub import StubBroker

from pyracast.accounts.security import normalize_client_ip
from pyracast.background import failures
from pyracast.background.failures import (
    Deferrals,
    ItemsFailedError,
    isolate,
    log_failure,
    publish_after,
)
from tests.support.domain import NOW

logger = logging.getLogger("pyracast.tests")


def wrapped_failure() -> RuntimeError:
    try:
        try:
            normalize_client_ip("secret-address")
        except ValueError as error:
            raise RuntimeError("secret wrapper") from error
    except RuntimeError as error:
        return error
    raise AssertionError("normalize_client_ip accepted an invalid address.")


def test_log_failure_names_innermost_pyracast_frame_without_message(
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    log_failure(logger, "metering_job_failed", wrapped_failure(), job=7, attempt=2)
    [record] = pyracast_logs.records
    assert record.levelno == logging.ERROR
    assert record.exc_info is None
    line = normalize_client_ip.__code__.co_firstlineno + 1
    assert record.getMessage() == (
        "metering_job_failed job=7 attempt=2 error_type=RuntimeError "
        f"origin=pyracast.accounts.security:{line}:normalize_client_ip"
    )
    assert "secret" not in pyracast_logs.text


def test_log_failure_without_pyracast_frame_names_no_origin(
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    log_failure(logger, "collection_attempt_failed", KeyError("secret"))
    assert [record.getMessage() for record in pyracast_logs.records] == [
        "collection_attempt_failed error_type=KeyError origin=unknown"
    ]


def test_log_failure_follows_the_implicit_exception_context(
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    implicit = KeyError("secret")
    try:
        normalize_client_ip("secret-address")
    except ValueError as error:
        implicit.__context__ = error
    log_failure(logger, "implicit_context", implicit)
    line = normalize_client_ip.__code__.co_firstlineno + 1
    assert [record.getMessage() for record in pyracast_logs.records] == [
        "implicit_context error_type=KeyError "
        f"origin=pyracast.accounts.security:{line}:normalize_client_ip"
    ]


def test_log_failure_honours_suppressed_context_and_stops_at_cycles(
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    hidden = wrapped_failure()
    try:
        try:
            raise hidden
        except RuntimeError:
            raise KeyError("secret") from None
    except KeyError as error:
        suppressed = error
    first, second = LookupError("secret"), LookupError("secret")
    first.__context__, second.__context__ = second, first
    log_failure(logger, "suppressed_context", suppressed)
    log_failure(logger, "cyclic_context", first)
    assert [record.getMessage() for record in pyracast_logs.records] == [
        "suppressed_context error_type=KeyError origin=unknown",
        "cyclic_context error_type=LookupError origin=unknown",
    ]


def test_a_failed_back_off_is_logged_and_the_remaining_items_still_run(
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    attempted: list[int] = []

    def operation(item: int) -> int:
        attempted.append(item)
        if item == 1:
            raise ValueError("secret item")
        return item * 10

    def back_off(item: int) -> None:
        raise LookupError("secret back-off")

    with pytest.raises(ItemsFailedError, match="1 item") as raised:
        isolate([1, 2], operation, logger=logger, event="phase_failed", name=str, back_off=back_off)
    assert attempted == [1, 2]
    assert raised.value.count == 1
    messages = [record.getMessage() for record in pyracast_logs.records]
    assert [message.split(" error_type")[0] for message in messages] == [
        "phase_failed item=1",
        "back_off_failed item=1",
    ]
    assert "secret" not in pyracast_logs.text
    back = MagicMock()
    assert isolate([2, 3], operation, logger=logger, event="e", name=str, back_off=back) == [20, 30]
    back.assert_not_called()


def test_a_full_queue_keeps_scheduled_work_waiting_in_the_database(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    broker = StubBroker()

    @dramatiq.actor(broker=broker)
    def deliver(_identifier: int) -> None: ...

    monkeypatch.setattr(failures, "QUEUE_DEPTH_LIMIT", 2)
    schedule, pending = MagicMock(), MagicMock(return_value=[1, 2])

    def publish() -> int:
        return publish_after(schedule, pending, deliver, logger=logger, phase="probe")

    assert publish() == 2
    assert publish() == 0
    assert schedule.call_count == 2
    pending.assert_called_once()
    assert broker.queues[deliver.queue_name].qsize() == 2


def test_deferrals_hold_only_items_that_failed_within_the_delay() -> None:
    deferrals = Deferrals(timedelta(minutes=15))
    deferrals.defer(7, NOW)
    deferrals.defer(8, NOW + timedelta(minutes=10))
    assert deferrals.active(NOW + timedelta(minutes=14)) == [7, 8]
    assert deferrals.active(NOW + timedelta(minutes=15)) == [8]
    assert deferrals.active(NOW + timedelta(minutes=25)) == []


@pytest.mark.django_db(transaction=True)
def test_reset_deferrals_clears_module_back_off_in_place_across_schedulers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast import purge_warning, trash
    from pyracast.metering import scheduler as metering_scheduler
    from pyracast.method_forecasts import scheduler as method_forecasts_scheduler
    from pyracast.notifications import scheduler as notifications_scheduler
    from pyracast.notifications.models import NotificationDelivery
    from tests.support.deferrals import reset_deferrals
    from tests.support.notifications import SLOT, configured

    _, schedule = configured()
    alias = notifications_scheduler._deferrals
    alias.defer(schedule.pk, SLOT)
    assert notifications_scheduler.enqueue_due(SLOT) == []

    reset = reset_deferrals(monkeypatch)

    expected = (
        notifications_scheduler._deferrals,
        metering_scheduler._deferrals,
        trash._deferrals,
        purge_warning._deferrals,
        method_forecasts_scheduler.DEFERRED,
        method_forecasts_scheduler.SHADOW_DEFERRED,
    )
    for instance in expected:
        assert any(found is instance for found in reset)
    assert alias is notifications_scheduler._deferrals
    assert alias.active(SLOT) == []

    deliveries = notifications_scheduler.enqueue_due(SLOT)
    assert len(deliveries) == 1
    assert NotificationDelivery.objects.get(pk=deliveries[0]).schedule_id == schedule.pk
# Run once beside this change.
