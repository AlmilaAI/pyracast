from datetime import time, timedelta

import pytest
from django.core import mail
from django.test import Client

from pyracast.notifications.jobs import process_notification
from pyracast.notifications.models import NotificationDelivery
from pyracast.plants.models import Plant, PlantMethodFacts
from tests.support.domain import System
from tests.support.method_email import (
    HOUR,
    TODAY,
    TOMORROW,
    UPDATE_LEAD,
    issue,
    prepared_message,
)
from tests.support.method_email import local_mail as local_mail
from tests.support.method_email import stable_workbook as stable_workbook
from tests.support.method_issues import enroll
from tests.support.notification_report_data import report_delivery
from tests.support.notifications import (
    SLOT,
    attached_sheet,
    prepare_without_wait,
    ready,
)
from tests.support.series_reads import SeriesReads, local_day

pytestmark = pytest.mark.django_db(transaction=True)

NO_FIGURES = "Tomorrow's forecast is not ready yet."


@pytest.fixture
def morning_email(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[System, Plant, NotificationDelivery, PlantMethodFacts]:
    system, plant, delivery = report_delivery(monkeypatch)
    return system, plant, delivery, enroll(system, plant, monkeypatch)


def test_the_message_depends_only_on_live_issues(
    morning_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    stable_workbook: None,
) -> None:
    system, plant, delivery, facts = morning_email
    slot = delivery.scheduled_for - UPDATE_LEAD
    issue(facts, TODAY, slot - timedelta(days=1), 60)
    selected = issue(facts, TOMORROW, slot, 71)
    before = prepared_message(delivery.pk, delivery.scheduled_for)

    retrospective = SeriesReads(system, plant, facts, Client())
    retrospective.retrospective(
        (TODAY - local_day(0)).days, time(10, 50), calculated_at=SLOT - HOUR
    )

    assert prepared_message(delivery.pk, delivery.scheduled_for) == before
    prepare_without_wait(delivery, delivery.scheduled_for)
    assert delivery.method_issue_id == selected.pk
    assert delivery.prepared_message is not None
    assert delivery.prepared_message["report_context"]["days"][1]["normal"]["energy_mwh"] == 142


def test_region_without_plant_receives_the_no_figures_message() -> None:
    delivery = ready()
    prepare_without_wait(delivery, delivery.scheduled_for)
    assert delivery.prepared_message is not None
    assert "Generation forecast" in delivery.prepared_message["html"]
    assert NO_FIGURES in delivery.prepared_message["body"]
    assert "attachment_base64" not in delivery.prepared_message
    assert delivery.forecast_kind == "unavailable"
    assert delivery.method_issue_id is None


def test_the_email_sends_the_update_figure(
    morning_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
) -> None:
    _, _, delivery, facts = morning_email
    issue(facts, TOMORROW, SLOT - UPDATE_LEAD, 70)
    assert process_notification(delivery.pk, SLOT)
    (message,) = mail.outbox
    assert "140.00 MWh" in message.body
    assert attached_sheet(message)["C7"].value == 140
# Run once beside this change.
