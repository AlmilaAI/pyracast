from collections.abc import Callable
from datetime import timedelta

import pytest
from django.apps.registry import Apps
from django.db import models

from pyracast.change_requests.models import IncidentChange, ProductionChangeItem
from pyracast.forecasts.models import CollectionJob, RequestAttempt
from pyracast.incidents.models import PlantIncident
from pyracast.notifications.models import NotificationDelivery, ReminderSchedule
from pyracast.plants.models import CalibrationRun, PlantEvent
from tests.support.domain import NOW, System
from tests.support.migrations import (
    checks,
    clear_migration_rows,
    forward,
    historical_create,
    historical_rows,
    legacy_configuration,
    legacy_epias_job,
    legacy_proposal,
    legacy_system,
    migrate,
    migrate_schema,
    record_cutover_facts,
)

pytestmark = pytest.mark.django_db(transaction=True)

SLOT = NOW - timedelta(days=30)

INITIAL = {
    "forecasts": ("forecasts", "0001_initial"),
    "plants": ("plants", "0001_initial"),
    "incidents": ("incidents", "0001_initial"),
    "metering": ("metering", "0001_initial"),
    "notifications": ("notifications", "0001_initial"),
    "change_requests": ("change_requests", "0001_initial"),
}
NEW_CHECKS = {
    ("forecasts_collectionjob", "endpoint"): "collectionjob_endpoint_chk",
    ("forecasts_requestattempt", "purpose"): "requestattempt_purpose_chk",
    ("forecasts_collectionjob", "last_error"): "collectionjob_last_error_chk",
    ("metering_epiascollectionjob", "last_error"): "epiascollectionjob_last_error_chk",
    ("plants_plantevent", "action"): "plantevent_action_chk",
    ("plants_calibrationrun", "last_error"): "calibrationrun_last_error_chk",
    (
        "change_requests_productionchangeitem",
        "baseline_source_kind",
    ): "productionchangeitem_baseline_source_kind_chk",
    ("change_requests_incidentchange", "kind"): "incidentchange_kind_chk",
    ("notifications_notificationdelivery", "last_error"): "notificationdelivery_last_error_chk",
    (
        "notifications_notificationdelivery",
        "prepared_message__format",
    ): "notificationdelivery_prepared_format_chk",
    (
        "notifications_notificationdelivery",
        "prepared_message__kind",
    ): "notificationdelivery_prepared_kind_chk",
}
# The kind leaves the message for a typed column, which carries its own check, at the leaf.
MOVED_KIND_CHECK = "notificationdelivery_prepared_kind_chk"
DELIVERY_VOCABULARY = ("notifications", "0002_delivery_vocabulary_checks")
VOCABULARIES = {
    "forecasts": ("forecasts", "0002_collection_endpoint_and_request_purpose_checks"),
    "metering": ("metering", "0002_epias_vocabulary_choices"),
    "plants": ("plants", "0002_plant_event_action_and_calibration_error_checks"),
    "change_requests": ("change_requests", "0002_change_vocabulary_checks"),
    "notifications": DELIVERY_VOCABULARY,
}
UNAVAILABLE_MESSAGE = {
    "format": "plain",
    "kind": "unavailable",
    "subject": "Pyracast forecast unavailable",
    "body": "Tomorrow's saved forecast could not be prepared.",
    "prepared_at": NOW.isoformat(),
}


def _installed() -> set[str]:
    return {name for (table, _), name in NEW_CHECKS.items() if name in checks(table)}


def _job_and_attempt(schema: Apps, system: System) -> tuple[CollectionJob, RequestAttempt]:
    job = historical_create(
        schema,
        CollectionJob,
        binding_id=system.binding.pk,
        scheduled_slot=SLOT,
        target_date=SLOT.date(),
        available_at=SLOT,
    )
    attempt = historical_create(
        schema,
        RequestAttempt,
        provider_account_id=system.account.pk,
        binding_id=system.binding.pk,
        utc_day=NOW.date(),
        created_at=NOW,
        purpose="validation",
    )
    return job, attempt


def _job(schema: Apps, system: System, plant_id: int, configuration_id: int) -> models.Model:
    return _job_and_attempt(schema, system)[0]


def _attempt(schema: Apps, system: System, plant_id: int, configuration_id: int) -> models.Model:
    return _job_and_attempt(schema, system)[1]


def _plant_event(schema: Apps, system: System, plant_id: int, configuration_id: int) -> PlantEvent:
    return historical_create(
        schema,
        PlantEvent,
        plant_id=plant_id,
        action="configuration_created",
        actor_id=system.member.pk,
        details={},
    )


def _calibration_run(
    schema: Apps, system: System, plant_id: int, configuration_id: int
) -> CalibrationRun:
    return historical_create(
        schema,
        CalibrationRun,
        plant_id=plant_id,
        configuration_id=configuration_id,
        binding_id=system.binding.pk,
        requested_by_id=system.member.pk,
        window_start=NOW.date() - timedelta(days=7),
        window_end=NOW.date() - timedelta(days=1),
        cutoff_at=NOW,
        status="failed",
        completed_at=NOW,
        last_error="attempt_limit",
    )


def _production_item(
    schema: Apps, system: System, plant_id: int, configuration_id: int
) -> ProductionChangeItem:
    request = legacy_proposal(
        schema,
        system,
        plant_id,
        configuration_id,
        proposer_id=system.member.pk,
        kind="production",
    )
    return historical_create(
        schema,
        ProductionChangeItem,
        request_id=request.pk,
        starts_at=NOW - timedelta(hours=1),
        ends_at=NOW,
        action="set",
        energy_mwh=1,
        quality="valid",
        source="operator",
        baseline_source_kind="",
    )


def _incident_change(
    schema: Apps, system: System, plant_id: int, configuration_id: int
) -> IncidentChange:
    request = legacy_proposal(
        schema,
        system,
        plant_id,
        configuration_id,
        proposer_id=system.member.pk,
        kind="incident",
    )
    return historical_create(
        schema,
        IncidentChange,
        request_id=request.pk,
        action="create",
        kind="inverter",
        title="Outage",
        starts_at=NOW - timedelta(hours=2),
        available_dc_mw=60,
    )


def _cancelled_incident_change(
    schema: Apps,
    system: System,
    plant_id: int,
    configuration_id: int,
) -> IncidentChange:
    request = legacy_proposal(
        schema,
        system,
        plant_id,
        configuration_id,
        proposer_id=system.member.pk,
        kind="incident",
    )
    target = historical_create(
        schema,
        PlantIncident,
        plant_id=plant_id,
        declared_configuration_id=configuration_id,
        kind="inverter",
        starts_at=NOW - timedelta(hours=2),
        title="Outage",
        created_by_id=system.member.pk,
        updated_by_id=system.member.pk,
        available_dc_mw=60,
    )
    return historical_create(
        schema,
        IncidentChange,
        request_id=request.pk,
        action="cancel",
        incident_id=target.pk,
        expected_revision=1,
        kind="",
        title="",
    )


def _delivery(
    schema: Apps, system: System, plant_id: int, configuration_id: int
) -> NotificationDelivery:
    schedule = historical_create(
        schema,
        ReminderSchedule,
        region_id=system.region.pk,
        effective_from=SLOT,
    )
    return historical_create(
        schema,
        NotificationDelivery,
        schedule_id=schedule.pk,
        binding_id=system.binding.pk,
        scheduled_for=SLOT,
        available_at=SLOT,
        preparation_deadline=SLOT,
        status="failed",
        last_error="mail_rejected",
        prepared_message=UNAVAILABLE_MESSAGE,
    )


@pytest.mark.usefixtures("leaf")
def test_vocabulary_migrations_keep_conforming_rows_and_reverse() -> None:
    schema = migrate_schema(*INITIAL.values())
    system = legacy_system(schema)
    plant_id, configuration_id = legacy_configuration(schema, system)
    site = schema, system, plant_id, configuration_id
    job, attempt = _job_and_attempt(schema, system)
    event = _plant_event(*site)
    item = _production_item(*site)
    created = _incident_change(*site)
    cancelled = _cancelled_incident_change(*site)
    delivery = _delivery(*site)
    assert not _installed()

    record_cutover_facts(plant_id, system.admin.pk, NOW)
    forward()

    assert _installed() == set(NEW_CHECKS.values()) - {MOVED_KIND_CHECK}
    assert CollectionJob.objects.get(pk=job.pk).endpoint == "forecasts"
    assert RequestAttempt.objects.get(pk=attempt.pk).purpose == "validation"
    assert PlantEvent.objects.get(pk=event.pk).action == event.action
    assert ProductionChangeItem.objects.get(pk=item.pk).baseline_source_kind == (
        item.baseline_source_kind
    )
    assert IncidentChange.objects.get(pk=created.pk).kind == "inverter"
    assert IncidentChange.objects.get(pk=cancelled.pk).kind == ""
    delivery = NotificationDelivery.objects.get(pk=delivery.pk)
    assert (
        delivery.last_error,
        delivery.prepared_message,
        delivery.forecast_kind,
        delivery.prepared_at,
    ) == (
        "mail_rejected",
        {key: UNAVAILABLE_MESSAGE[key] for key in ("format", "subject", "body")},
        "unavailable",
        NOW,
    )
    clear_migration_rows()
    migrate(*INITIAL.values())
    assert not _installed()


@pytest.mark.usefixtures("leaf")
@pytest.mark.parametrize(
    ("row", "field", "value", "target"),
    [
        (_job, "endpoint", "legacy_endpoint", INITIAL["forecasts"]),
        (_attempt, "purpose", "operator", INITIAL["forecasts"]),
        (_job, "last_error", "provider_timeout", INITIAL["forecasts"]),
        (legacy_epias_job, "last_error", "upstream_error", INITIAL["metering"]),
        (_plant_event, "action", "legacy_action", INITIAL["plants"]),
        (_calibration_run, "last_error", "ValueError", INITIAL["plants"]),
        (_production_item, "baseline_source_kind", "provider", INITIAL["change_requests"]),
        (_cancelled_incident_change, "kind", "legacy_kind", INITIAL["change_requests"]),
        (_delivery, "last_error", "smtp_failure", INITIAL["notifications"]),
    ],
)
def test_vocabulary_migration_refuses_stored_values_outside_the_vocabulary(
    row: Callable[[Apps, System, int, int], models.Model],
    field: str,
    value: str,
    target: tuple[str, str],
) -> None:
    schema = migrate_schema(target, INITIAL["plants"])
    system = legacy_system(schema)
    plant_id, configuration_id = legacy_configuration(schema, system)
    stored = row(schema, system, plant_id, configuration_id)
    model, allowed = type(stored), getattr(stored, field)
    table = model._meta.db_table
    model._default_manager.filter(pk=stored.pk).update(**{field: value})

    with pytest.raises(ValueError, match=rf"{table}\.{field} holds values outside") as refused:
        migrate(VOCABULARIES[target[0]])

    assert repr(value) in str(refused.value)
    assert NEW_CHECKS[table, field] not in checks(table)
    assert model._default_manager.filter(pk=stored.pk, **{field: value}).exists()
    model._default_manager.filter(pk=stored.pk).update(**{field: allowed})
    record_cutover_facts(plant_id, system.admin.pk, NOW)
    forward()
    assert NEW_CHECKS[table, field] in checks(table)


@pytest.mark.usefixtures("leaf")
@pytest.mark.parametrize(("key", "value"), [("format", "html"), ("kind", "legacy_kind")])
def test_vocabulary_migration_refuses_prepared_messages_outside_the_vocabulary(
    key: str,
    value: str,
) -> None:
    schema = migrate_schema(INITIAL["notifications"])
    system = legacy_system(schema)
    delivery = _delivery(schema, system, 0, 0)
    table, lookup = NotificationDelivery._meta.db_table, f"prepared_message__{key}"
    stored = historical_rows(schema, NotificationDelivery).filter(pk=delivery.pk)
    stored.update(prepared_message={**UNAVAILABLE_MESSAGE, key: value})

    with pytest.raises(ValueError, match=rf"{table}\.{lookup} holds values outside") as refused:
        migrate(DELIVERY_VOCABULARY)

    assert repr(value) in str(refused.value)
    assert NEW_CHECKS[table, lookup] not in checks(table)
    assert stored.values_list("prepared_message", flat=True).get() == {
        **UNAVAILABLE_MESSAGE,
        key: value,
    }
    stored.update(prepared_message=UNAVAILABLE_MESSAGE)
    migrate(DELIVERY_VOCABULARY)
    assert NEW_CHECKS[table, lookup] in checks(table)
