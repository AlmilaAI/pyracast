"""The reason why tomorrow has no forecast is an extra of the daily email."""

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta
from typing import Any, Never
from uuid import uuid4

import psycopg
import pytest
from django.core import mail
from django.core.mail import EmailMultiAlternatives
from django.db import connection
from psycopg import sql

from pyracast.mail.errors import NotSentError
from pyracast.metering.models import PlantCodeProposal
from pyracast.method_forecasts.readiness import (
    ForecastReason,
    ForecastReasonActor,
    ForecastWaitCode,
    ProductionDataRemedy,
    plant_forecast_reasons,
)
from pyracast.notifications import event_messages, preparation
from pyracast.notifications.jobs import process_notification
from pyracast.notifications.models import NotificationDelivery
from pyracast.plants.models import ForecastUpdateState, Plant
from tests.support.method_email import HOUR, TODAY, issue
from tests.support.method_email import fixed_stop_token as fixed_stop_token
from tests.support.method_email import local_mail as local_mail
from tests.support.notification_transmission import replying
from tests.support.notifications import SLOT
from tests.support.updated_forecast_mail import MINUTE, Morning
from tests.support.updated_forecast_mail import morning as morning

pytestmark = pytest.mark.django_db(transaction=True)

DAY = timedelta(days=1)
READ_BY_THE_REASON_ALONE = sql.Identifier(PlantCodeProposal._meta.db_table)
FILE_WANTED = ForecastReason(
    ForecastWaitCode.NO_PRODUCTION_DATA,
    ForecastReasonActor.WORKSPACE_ADMIN,
    remedy=ProductionDataRemedy.PRODUCTION_FILE,
)
REASON = "This email has no forecast for tomorrow. Upload your past production file."


def _file_wanted(plant: Plant, **options: Any) -> tuple[ForecastReason, ...]:
    plant_forecast_reasons(plant, **options)
    return (FILE_WANTED,)


@pytest.fixture
def due(morning: Morning) -> NotificationDelivery:
    """Today has a figure and an outage to ask about; tomorrow has no forecast."""
    from tests.support.pinned_losses import pinned

    loss = morning.outage(SLOT - 26 * HOUR, effect="reduced_capacity", since=TODAY - 2 * DAY)
    pinned(issue(morning.facts, TODAY, SLOT - DAY, 50), loss)
    Plant.objects.update(forecast_updates_dirty_since=None)
    ForecastUpdateState.objects.filter(plant_id=morning.facts.plant_id).delete()
    morning.patch.setattr(event_messages, "plant_forecast_reasons", _file_wanted)
    return morning.regular()


def _sent(due: NotificationDelivery) -> tuple[str, str]:
    assert process_notification(due.pk, SLOT)
    due.refresh_from_db()
    assert (due.status, due.attempts) == ("sent", 1)
    message = mail.outbox[-1]
    assert isinstance(message, EmailMultiAlternatives)
    return str(message.body), str(message.alternatives[0][0])


@contextmanager
def _revoked() -> Iterator[None]:
    role = sql.Identifier(f"mail_reason_{uuid4().hex}")
    with connection.cursor() as cursor:
        cursor.execute(sql.SQL("CREATE ROLE {}").format(role))
        for objects in ("TABLES", "SEQUENCES"):
            grant = f"GRANT ALL ON ALL {objects} IN SCHEMA public TO {{}}"
            cursor.execute(sql.SQL(grant).format(role))
        cursor.execute(sql.SQL("REVOKE ALL ON {} FROM {}").format(READ_BY_THE_REASON_ALONE, role))
        cursor.execute(sql.SQL("SET ROLE {}").format(role))
    try:
        yield
    finally:
        with connection.cursor() as cursor:
            cursor.execute("RESET ROLE")
            cursor.execute(sql.SQL("DROP OWNED BY {}").format(role))
            cursor.execute(sql.SQL("DROP ROLE {}").format(role))


@contextmanager
def _locked() -> Iterator[None]:
    with psycopg.connect(**connection.get_connection_params()) as other:
        other.execute(
            sql.SQL("LOCK TABLE {} IN ACCESS EXCLUSIVE MODE").format(READ_BY_THE_REASON_ALONE)
        )
        yield


@contextmanager
def _broken() -> Iterator[None]:
    def fail(plant: Plant, **options: Any) -> Never:
        raise ValueError("private detail")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(event_messages, "plant_forecast_reasons", fail)
        yield


@pytest.mark.parametrize(
    ("fault", "error"),
    [
        pytest.param(_revoked, "ProgrammingError", id="permission-revoked"),
        pytest.param(_locked, "OperationalError", id="table-locked"),
        pytest.param(_broken, "ValueError", id="ordinary-error"),
    ],
)
def test_an_unreadable_reason_leaves_the_email_as_it_is_without_one(
    fixed_stop_token: None,
    morning: Morning,
    due: NotificationDelivery,
    caplog: pytest.LogCaptureFixture,
    fault: Any,
    error: str,
) -> None:
    morning.patch.setattr(preparation, "READ_LIMIT", timedelta(milliseconds=200))
    caplog.clear()
    with fault():
        body, html = _sent(due)

    assert "100.00 MWh" in body
    assert "Only 60 MWp of panel capacity in service since 8 Nov 2026. Still so?" in body
    assert (
        "This email has no forecast for tomorrow; the latest is in Pyracast. If it is ready" in body
    )
    failures = [row for row in caplog.records if row.levelname == "ERROR"]
    assert len(failures) == 1
    payload = failures[0].msg
    assert isinstance(payload, dict)
    assert payload.get("event") == "missing_forecast_read_failed"
    assert payload.get("error_type") == error

    NotificationDelivery.objects.filter(pk=due.pk).delete()
    morning.patch.setattr(event_messages, "plant_forecast_reasons", lambda plant, **options: ())
    assert _sent(morning.regular()) == (body, html)


def test_the_reason_is_read_once_and_stays_with_the_email_that_is_tried_again(
    morning: Morning, due: NotificationDelivery
) -> None:
    reads: list[int] = []

    def counted(plant: Plant, **options: Any) -> tuple[ForecastReason, ...]:
        reads.append(plant.pk)
        return _file_wanted(plant, **options)

    def refuse(message: Any) -> None:
        raise NotSentError

    morning.patch.setattr(event_messages, "plant_forecast_reasons", counted)
    with replying(refuse):
        assert not process_notification(due.pk, SLOT)
    assert len(reads) == 1

    due.refresh_from_db()
    retry_at = max(due.available_at, SLOT + 2 * MINUTE)
    morning.at(retry_at)
    assert process_notification(due.pk, retry_at)

    body = str(mail.outbox[-1].body)
    assert REASON in body
    assert "100.00 MWh" in body


def test_an_email_with_a_forecast_for_tomorrow_reads_no_reason(
    morning: Morning, due: NotificationDelivery, caplog: pytest.LogCaptureFixture
) -> None:
    from pyracast.incidents.models import PlantIncident
    from tests.support.pinned_losses import pinned

    pinned(morning.publish(SLOT - HOUR), PlantIncident.objects.get(plant_id=morning.facts.plant_id))
    with _broken():
        body, _ = _sent(due)

    assert "being prepared" not in body
    assert "missing_forecast_read_failed" not in caplog.text
