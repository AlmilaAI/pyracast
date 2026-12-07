from datetime import time, timedelta

import pytest
from django.core import mail
from django.test import Client
from django.utils.translation import override

from pyracast.forecasts.models import CollectionJob, ForecastSnapshot
from pyracast.notifications.formats import energy_number
from pyracast.notifications.jobs import process_notification
from pyracast.notifications.models import NotificationDelivery
from pyracast.notifications.preparation import prepare_delivery
from pyracast.notifications.scheduler import enqueue_due
from pyracast.plants.models import (
    CalibrationRun,
    ForecastIssuance,
    ForecastSeries,
    Plant,
    PlantMethodFacts,
    PublishedSeries,
)
from tests.support.domain import NOW, System
from tests.support.method_email import (
    SENDS,
    TODAY,
    TOMORROW,
    UPDATE_LEAD,
    issue,
    morning_sends,
    prepared_message,
)
from tests.support.method_email import local_mail as local_mail
from tests.support.method_email import stable_workbook as stable_workbook
from tests.support.method_issues import enroll
from tests.support.notification_preparation import complete_saved
from tests.support.notification_report_data import report_delivery
from tests.support.notifications import attached_sheet, cache_saved_days, ready
from tests.support.performance_history import activated_calibration, estimated_actuals
from tests.support.plant_operations import publish_snapshot, snapshot_for
from tests.support.series_reads import SeriesReads, local_day

pytestmark = pytest.mark.django_db(transaction=True)

NO_FIGURES = "This email contains no figures."


@pytest.fixture
def morning_email(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[System, Plant, tuple[NotificationDelivery, NotificationDelivery], PlantMethodFacts]:
    system, plant, delivery = report_delivery(monkeypatch, with_snapshot=False)
    return system, plant, morning_sends(system, delivery), enroll(system, plant, monkeypatch)


def add_provider_data(system: System, plant: Plant) -> tuple[ForecastSnapshot, ...]:
    configuration = plant.current_configuration
    assert configuration is not None
    training_start = TODAY - timedelta(days=20)
    active = activated_calibration(system, configuration, 0.8, training_start, NOW)
    CalibrationRun.objects.create(
        plant=plant,
        configuration=configuration,
        binding=system.binding,
        requested_by=system.member,
        window_start=training_start,
        window_end=training_start + timedelta(days=7),
        cutoff_at=NOW,
        completed_at=NOW,
        status="ready",
        factor=0.9,
    )
    Plant.objects.filter(pk=plant.pk).update(
        automatic_calibration_enabled=True,
        automatic_calibration_enabled_by=system.member,
        next_calibration_check_at=NOW,
    )
    snapshots = tuple(
        publish_snapshot(snapshot_for(system, day, collected_at=NOW, power_kw=power))
        for day, power in ((TODAY, 0.43), (TOMORROW, 0.57))
    )
    actuals = estimated_actuals(system, TODAY, 0.68, SENDS[0] - timedelta(minutes=1))
    cache_saved_days(actuals, NOW)
    assert ForecastIssuance.objects.filter(plant=plant, snapshot__in=snapshots).count() == 2
    assert active.factor == 0.8
    for send in SENDS:
        CollectionJob.objects.create(
            binding=system.binding,
            scheduled_for=send,
            available_at=send,
            target_date=TOMORROW,
            status="succeeded",
        )
    return (*snapshots, actuals)


def test_both_messages_depend_only_on_live_issues(
    morning_email: tuple[
        System, Plant, tuple[NotificationDelivery, NotificationDelivery], PlantMethodFacts
    ],
    stable_workbook: None,
) -> None:
    system, plant, deliveries, facts = morning_email
    tomorrow = []
    for index, delivery in enumerate(deliveries):
        slot = delivery.scheduled_for - UPDATE_LEAD
        issue(facts, TODAY, slot - timedelta(days=1), 60 + index)
        tomorrow.append(issue(facts, TOMORROW, slot, 71 + index))
    before = [prepared_message(delivery.pk, delivery.scheduled_for) for delivery in deliveries]

    add_provider_data(system, plant)
    retrospective = SeriesReads(system, plant, facts, Client())
    retrospective.retrospective((TODAY - local_day(0)).days, time(10, 50), calculated_at=SENDS[0])
    PublishedSeries.objects.create(
        plant=plant,
        series=ForecastSeries.SOLCAST,
        first_day=TODAY,
        recorded_at=SENDS[1],
        actor=system.admin,
        reason="Record the legacy series",
    )

    after = [prepared_message(delivery.pk, delivery.scheduled_for) for delivery in deliveries]
    assert after == before
    for delivery, selected, expected in zip(deliveries, tomorrow, (142, 144), strict=True):
        assert prepare_delivery(delivery, delivery.scheduled_for)
        assert delivery.method_issue_id == selected.pk
        assert delivery.prepared_message is not None
        assert (
            delivery.prepared_message["report_context"]["days"][1]["normal"]["energy_mwh"]
            == expected
        )


@pytest.mark.parametrize("language", ["en", "tr"])
def test_provider_data_cannot_supply_figures_without_an_issue(
    morning_email: tuple[
        System, Plant, tuple[NotificationDelivery, NotificationDelivery], PlantMethodFacts
    ],
    language: str,
) -> None:
    system, plant, deliveries, _ = morning_email
    snapshots = add_provider_data(system, plant)
    irradiance_totals = {
        value
        for snapshot in snapshots
        for payload in snapshot.forecastresult.daily_payloads.values()
        if (value := payload.get("energy_kwh_m2")) is not None
    }
    electrical_totals = {
        value
        for issuance in ForecastIssuance.objects.filter(plant=plant, snapshot__in=snapshots)
        for payload in issuance.payloads.values()
        for daily in (payload, payload.get("daylight") or {})
        if (value := daily.get("energy_mwh")) is not None and value > 0
    }
    assert irradiance_totals
    assert electrical_totals
    with override(language):
        rendered_totals = {energy_number(total) for total in irradiance_totals | electrical_totals}
    for delivery in deliveries:
        delivery.language = language
        assert prepare_delivery(delivery, delivery.scheduled_for)
        assert delivery.prepared_message is not None
        frozen = delivery.prepared_message
        assert delivery.forecast_kind == "unavailable"
        expected = {
            "en": NO_FIGURES,
            "tr": "Bu e-postada rakam yoktur.",
        }
        assert expected[language] in frozen["body"]
        assert "attachment_base64" not in frozen
        assert delivery.method_issue_id is delivery.snapshot_id is None
        for field in ("subject", "body", "html", "report_context"):
            assert all(total not in str(frozen[field]) for total in rendered_totals)


def test_region_without_plant_receives_the_no_figures_message() -> None:
    delivery = ready()
    assert prepare_delivery(delivery, delivery.scheduled_for)
    assert delivery.prepared_message is not None
    assert "Generation forecast" in delivery.prepared_message["html"]
    assert NO_FIGURES in delivery.prepared_message["body"]
    assert "attachment_base64" not in delivery.prepared_message
    assert delivery.forecast_kind == "unavailable"
    assert delivery.method_issue_id is delivery.snapshot_id is None


def test_both_emails_send_with_the_update_figure_while_provider_jobs_are_pending(
    morning_email: tuple[
        System, Plant, tuple[NotificationDelivery, NotificationDelivery], PlantMethodFacts
    ],
) -> None:
    system, _, deliveries, facts = morning_email
    assert not ForecastSnapshot.objects.exists()
    for index, delivery in enumerate(deliveries):
        send = delivery.scheduled_for
        CollectionJob.objects.create(
            binding=system.binding,
            scheduled_for=send - UPDATE_LEAD,
            available_at=send - UPDATE_LEAD,
            target_date=TOMORROW,
            status="pending",
        )
        CollectionJob.objects.create(
            binding=system.binding,
            scheduled_for=send,
            available_at=send,
            target_date=TOMORROW,
            status="pending",
        )
        issue(facts, TOMORROW, send - UPDATE_LEAD, 70 + index)
    for delivery, expected in zip(deliveries, (140, 142), strict=True):
        assert process_notification(delivery.pk, delivery.scheduled_for)
        message = mail.outbox[-1]
        assert f"{expected}.00 MWh" in message.body
        assert attached_sheet(message)["C11"].value == expected
    assert len(mail.outbox) == 2


def test_enqueue_leaves_the_delivery_without_a_snapshot(
    morning_email: tuple[
        System, Plant, tuple[NotificationDelivery, NotificationDelivery], PlantMethodFacts
    ],
) -> None:
    system, _, deliveries, _ = morning_email
    snapshot = complete_saved(system)
    deliveries[1].delete()
    (delivery,) = NotificationDelivery.objects.filter(pk__in=enqueue_due(SENDS[1])).exclude(
        pk=deliveries[0].pk
    )
    assert snapshot.collected_at < delivery.scheduled_for
    assert delivery.snapshot_id is None


def test_preparing_a_pending_delivery_replaces_its_snapshot_with_an_issue(
    morning_email: tuple[
        System, Plant, tuple[NotificationDelivery, NotificationDelivery], PlantMethodFacts
    ],
) -> None:
    system, _, deliveries, facts = morning_email
    delivery = deliveries[1]
    delivery.snapshot = complete_saved(system)
    delivery.save(update_fields=("snapshot",))
    selected = issue(facts, TOMORROW, delivery.scheduled_for - UPDATE_LEAD, 70)
    assert prepare_delivery(delivery, delivery.scheduled_for)
    delivery.refresh_from_db()
    assert delivery.snapshot_id is None
    assert delivery.method_issue_id == selected.pk
