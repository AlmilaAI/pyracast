from datetime import timedelta

import pytest
from django.contrib.auth.models import User
from django.core import mail
from django.core.mail import EmailMessage, EmailMultiAlternatives
from django.db import IntegrityError, connection, transaction
from django.db.models import ProtectedError
from django.test import Client
from django.test.utils import CaptureQueriesContext

from pyracast.accounts.models import Membership, WorkspaceRole
from pyracast.mail.errors import NotSentError
from pyracast.notifications.jobs import process_notification
from pyracast.notifications.models import NotificationDelivery
from pyracast.notifications.overview import reminder_overview
from pyracast.orchestration.delivery_health import delivery_health
from pyracast.plants.models import ForecastSeries, Plant, PlantMethodFacts, PublishedSeries
from tests.support.domain import System, with_provider_site
from tests.support.method_email import TOMORROW, issue
from tests.support.method_email import local_mail as local_mail
from tests.support.method_email import method_email as method_email
from tests.support.notification_preparation import complete_saved
from tests.support.notification_transmission import replying
from tests.support.notifications import SLOT, prepare_without_wait

pytestmark = pytest.mark.django_db(transaction=True)


def test_delivery_records_and_protects_its_tomorrow_issue(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
) -> None:
    system, _, delivery, facts = method_email
    issued = issue(facts, TOMORROW, SLOT - timedelta(hours=2), 70, delay=timedelta(minutes=2))
    prepare_without_wait(delivery, SLOT)
    delivery.refresh_from_db()
    assert delivery.method_issue_id == issued.pk
    assert delivery.snapshot_id is None
    assert delivery.prepared_message is not None
    assert (
        delivery.method_issue_id
        == delivery.prepared_message["report_context"]["days"][1]["issue_id"]
    )
    snapshot = complete_saved(with_provider_site(system), SLOT - timedelta(hours=1))
    with (
        pytest.raises(IntegrityError, match="notificationdelivery_one_forecast_source_chk"),
        transaction.atomic(),
    ):
        NotificationDelivery.objects.filter(pk=delivery.pk).update(snapshot=snapshot)
    with pytest.raises(ProtectedError):
        issued.delete()

    with CaptureQueriesContext(connection) as queries:
        (history,) = reminder_overview(delivery.schedule, SLOT, administrator=True).deliveries
    assert history.collected_at == issued.slot_at
    assert history.source_age_seconds == 7200
    assert history.forecast_complete is True
    assert any('"plants_methodissue"."slot_at"' in query["sql"] for query in queries)
    assert not any(
        column in query["sql"]
        for query in queries
        for column in ('"prepared_message"', '"plants_methodissue"."payloads"')
    )
    counts = delivery_health(SLOT).counts
    assert counts["saved_forecast_notifications"] == 1
    assert counts["unavailable_forecasts"] == counts["partial_forecasts"] == 0


def test_retry_reuses_the_frozen_issue_after_a_series_change(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
) -> None:
    system, plant, delivery, facts = method_email
    issued = issue(facts, TOMORROW, SLOT - timedelta(hours=1), 70)

    first: list[EmailMessage] = []

    def failed(message: EmailMessage) -> None:
        first.append(message)
        raise NotSentError

    with replying(failed):
        assert not process_notification(delivery.pk, SLOT)
    delivery.refresh_from_db()
    assert delivery.status == "retry"
    assert delivery.method_issue_id == issued.pk
    frozen = delivery.prepared_message
    PublishedSeries.objects.create(
        plant=plant,
        series=ForecastSeries.SOLCAST,
        first_day=TOMORROW,
        recorded_at=SLOT + timedelta(seconds=1),
        actor=system.admin,
        reason="Record the legacy series",
    )
    with replying(lambda _message: None) as second:
        assert process_notification(delivery.pk, delivery.available_at)
    delivery.refresh_from_db()
    assert delivery.status == "sent"
    assert delivery.method_issue_id == issued.pk
    assert delivery.prepared_message == frozen
    assert first[0].body == second[0].body
    assert first[0].attachments == second[0].attachments


def _broken_renderer(*args: object, **kwargs: object) -> EmailMultiAlternatives:
    raise RuntimeError("The shared renderer cannot be used.")


def test_first_render_failure_sends_an_unavailable_notice_without_a_forecast_source(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, delivery, facts = method_email
    issue(facts, TOMORROW, SLOT - timedelta(hours=1), 70)
    monkeypatch.setattr("pyracast.notifications.preparation.render_message", _broken_renderer)

    assert process_notification(delivery.pk, SLOT)

    delivery.refresh_from_db()
    assert delivery.status == "sent"
    assert delivery.forecast_kind == "unavailable"
    assert delivery.method_issue_id is None
    assert delivery.snapshot_id is None
    (notice,) = mail.outbox
    assert (
        "Tomorrow's forecast is not ready yet. If it becomes ready, we will email you again by "
        "15:25." in notice.body
    )
    assert not notice.attachments


@pytest.mark.parametrize("role", [WorkspaceRole.ADMIN, WorkspaceRole.VIEWER])
def test_retry_that_sends_an_unavailable_notice_keeps_the_issue_and_omits_its_time(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    monkeypatch: pytest.MonkeyPatch,
    role: WorkspaceRole,
) -> None:
    system, _, delivery, facts = method_email
    issued = issue(facts, TOMORROW, SLOT - timedelta(hours=1), 70)

    def refuse(_message: EmailMessage) -> None:
        raise NotSentError

    with replying(refuse):
        assert not process_notification(delivery.pk, SLOT)
    delivery.refresh_from_db()
    assert delivery.status == "retry"
    assert delivery.method_issue_id == issued.pk

    monkeypatch.setattr("pyracast.notifications.jobs.build_message", _broken_renderer)
    assert process_notification(delivery.pk, delivery.available_at)

    delivery.refresh_from_db()
    assert delivery.status == "sent"
    assert delivery.forecast_kind == "unavailable"
    assert delivery.method_issue_id == issued.pk
    (notice,) = mail.outbox
    assert (
        "Tomorrow's forecast is not ready yet. If it becomes ready, we will email you again by "
        "15:25." in notice.body
    )
    assert not notice.attachments

    actor = system.member
    if role == WorkspaceRole.VIEWER:
        actor = User.objects.create(username="viewer")
        Membership.objects.create(tenant=system.tenant, user=actor, role=role)
    client = Client()
    client.force_login(actor)
    response = client.get(f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/reminders/")
    assert response.status_code == 200, response.content
    (row,) = response.json()["deliveries"]
    assert row["id"] == delivery.pk
    assert row["forecast_status"] == "unavailable"
    assert (row["collected_at"], row["source_age_seconds"], row["stale"]) == (None, None, False)
