from collections.abc import Sequence
from datetime import timedelta
from typing import Any
from uuid import uuid4

import pytest
from django.db import connection, models
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.state import StateApps

from pyracast.incidents.models import OutageCandidate, OutageCandidateEvidence, StopDecision
from pyracast.notifications.models import NotificationDelivery
from pyracast.orchestration.models import DispatcherStatus, RestoreHold
from pyracast.plants.models import PlantEvent
from pyracast.regions.models import AuditEvent
from tests.support.domain import NOW
from tests.support.plant_operations import make_plant

pytestmark = pytest.mark.django_db(transaction=True)

type Row = dict[str, Any]

HOUR = timedelta(hours=1)
BEFORE = [
    ("connections", "0005_provider_account_key_fingerprint"),
    ("contenttypes", "0002_remove_content_type_name"),
    ("forecasts", "0015_remove_collection_phase"),
    ("incidents", "0018_drop_seasonal_reference_reason"),
    ("notifications", "0032_updates_throughout_the_day"),
    ("plants", "0047_open_blend_v6"),
    ("regions", "0013_region_purge_not_before"),
]
# A release may stop between two of the migrations; the next one goes on from there.
STOPPED = [("regions", "0014_drop_provider_records")]
MESSAGE = {
    "format": "plain",
    "kind": "unavailable",
    "subject": "Pyracast forecast unavailable",
    "body": "Tomorrow's saved forecast could not be prepared.",
    "prepared_at": NOW.isoformat(),
}


def migrate(target: Sequence[tuple[str, str | None]]) -> None:
    MigrationExecutor(connection).migrate(target)


def kept(model: type[models.Model]) -> dict[Any, Row]:
    return {row[model._meta.pk.attname]: row for row in model._default_manager.values()}


class Earlier:
    """Rows as the release before the drop stored them."""

    def __init__(self, apps: StateApps, system: Any, plant: Any) -> None:
        self.apps, self.system, self.plant = apps, system, plant
        self.configuration = plant.current_configuration_id

    def add(self, label: str, **values: Any) -> Any:
        return self.apps.get_model(label)._default_manager.create(**values)

    def provider(self) -> Any:
        system, plant = self.system, self.plant
        account = self.add(
            "connections.ProviderAccount", provider="fixture", external_account_id="customer"
        )
        binding = self.add(
            "connections.SiteBinding",
            region_id=system.region.pk,
            region_revision=system.region.revision,
            provider_account=account,
            site_id="site",
            capacity_kw=1,
            latitude=system.region.latitude,
            longitude=system.region.longitude,
            timezone=system.region.timezone,
        )
        self.apps.get_model("regions.Region").objects.update(approved_binding=binding)
        self.apps.get_model("plants.PlantConfiguration").objects.update(binding=binding)
        job = self.add(
            "forecasts.CollectionJob",
            binding=binding,
            scheduled_for=NOW,
            available_at=NOW,
            target_date=NOW.date(),
        )
        self.add(
            "forecasts.RequestAttempt",
            provider_account=account,
            binding=binding,
            job=job,
            utc_day=NOW.date(),
            created_at=NOW,
            purpose="forecast",
        )
        self.add(
            "forecasts.HistoricalReferenceImport",
            binding=binding,
            content_sha256="a" * 64,
            source_name="sheet",
            source_settings={},
            imported_by_id=system.admin.pk,
            created_at=NOW,
            interval_count=1,
        )
        snapshot = self.add(
            "forecasts.ForecastSnapshot",
            job=job,
            binding=binding,
            raw_payload={},
            normalized_intervals=[],
            collected_at=NOW,
            source_kind="forecast",
        )
        self.add("forecasts.ForecastResult", snapshot=snapshot, payload={}, published_at=NOW)
        run = self.add(
            "plants.CalibrationRun",
            plant_id=plant.pk,
            configuration_id=self.configuration,
            binding=binding,
            requested_by_id=system.member.pk,
            window_start=NOW.date(),
            window_end=NOW.date(),
            cutoff_at=NOW,
            completed_at=NOW,
            status="ready",
            assessment="provisional",
            factor=0.5,
        )
        activation = self.add(
            "plants.CalibrationActivation",
            plant_id=plant.pk,
            configuration_id=self.configuration,
            calibration=run,
            actor_id=system.member.pk,
        )
        self.apps.get_model("plants.CalibrationRun").objects.update(
            comparison_activation=activation
        )
        self.add(
            "plants.ForecastIssuance",
            plant_id=plant.pk,
            configuration_id=self.configuration,
            snapshot=snapshot,
            target_date=NOW.date(),
            published_at=NOW,
            cutoff_at=NOW + HOUR,
            model_version="v1",
            factor=1,
            payloads={},
            outage_scenarios={},
        )
        self.add(
            "plants.PublishedSeries",
            plant_id=plant.pk,
            series="solcast",
            first_day=NOW.date(),
            recorded_at=NOW,
            actor_id=system.admin.pk,
            reason="First series",
        )
        self.add(
            "incidents.OutageDetectionScan",
            plant_id=plant.pk,
            configuration_id=self.configuration,
            next_scan_at=NOW,
        )
        self.add(
            "incidents.OutageReferenceDecision",
            configuration_id=self.configuration,
            source="solcast_estimated_actuals",
            evidence={},
        )
        return snapshot

    def region_event(self, action: str, details: Row, **values: Any) -> int:
        region = self.system.region.pk
        row = {"region_id": region, "revision": 1, "actor_id": self.system.admin.pk} | values
        pk: int = self.add("regions.AuditEvent", action=action, details=details, **row).pk
        return pk

    def plant_event(self, action: str, details: Row) -> int:
        pk: int = self.add(
            "plants.PlantEvent", plant_id=self.plant.pk, action=action, details=details
        ).pk
        return pk

    def delivery(self, slot: int, **values: Any) -> int:
        schedules = self.apps.get_model("notifications.ReminderSchedule").objects
        schedule, _ = schedules.get_or_create(
            region_id=self.system.region.pk, defaults={"effective_from": NOW}
        )
        at = NOW + slot * HOUR
        row: Row = {
            "schedule": schedule,
            "region_revision": 1,
            "scheduled_for": at,
            "available_at": at,
            "preparation_deadline": at,
            "status": "failed",
            "last_error": "mail_rejected",
            "prepared_message": MESSAGE,
            "prepared_at": NOW,
        }
        pk: int = self.add("notifications.NotificationDelivery", **row | values).pk
        return pk

    def card(self, day: int, kind: str, source: str = "dwd_mtg_open_meteo", **values: Any) -> int:
        start = NOW - day * 24 * HOUR
        card = self.add(
            "incidents.OutageCandidate",
            plant_id=self.plant.pk,
            kind=kind,
            status="ongoing",
            priority="red",
            starts_at=start,
            observed_through=start + HOUR,
            actual_mwh=0,
            expected_mwh=2,
            severity=1,
            evidence={"reference_source": source},
            evidence_start=start,
            evidence_end=start + HOUR,
            evaluated_at=NOW,
            algorithm_version="v1",
            tracked_from=start,
            tracked_through=start + HOUR,
            **values,
        )
        self.add(
            "incidents.OutageCandidateEvidence",
            candidate=card,
            revision=1,
            support={},
        )
        pk: int = card.pk
        return pk

    def decision(self, day: int, verdict: str, **values: Any) -> None:
        start = NOW - day * 24 * HOUR
        self.add(
            "incidents.StopDecision",
            plant_id=self.plant.pk,
            starts_at=start,
            ends_at=start + HOUR,
            still_standing=False,
            verdict=verdict,
            evidence={"proven": [start.isoformat()]},
            engine_version="v1",
            decided_at=NOW,
            **values,
        )


def test_the_providers_rows_go_and_every_other_stored_value_stays(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    leaves = MigrationExecutor(connection).loader.graph.leaf_nodes()
    try:
        migrate([("orchestration", None), *BEFORE])
        old = Earlier(
            MigrationExecutor(connection).loader.project_state(BEFORE).apps, system, plant
        )
        snapshot = old.provider()
        account_id = snapshot.binding.provider_account_id
        approval = old.region_event("region_approved", {"binding_id": 3, "market_code": None})
        old.region_event("binding_configured", {"binding_id": 3})
        old.region_event(
            "provider_account_created", {}, region_id=None, provider_account_id=account_id
        )
        changed = old.plant_event(
            "configuration_created", {"changed_fields": ["binding", "ac_capacity_mw"]}
        )
        only_binding = old.plant_event("configuration_created", {"changed_fields": ["binding"]})
        old.plant_event("calibration_requested", {"calibration_id": 1})
        cleared = {
            old.delivery(
                0,
                snapshot=snapshot,
                forecast_kind="current",
                forecast_complete=True,
                status="sent",
                last_error="",
                transmit_started_at=NOW,
                sent_at=NOW,
            ),
            old.delivery(1, forecast_kind="saved_partial", forecast_complete=False),
        }
        old.delivery(2, forecast_kind="unavailable")
        full_stop = old.card(1, "full_stop")
        old.card(2, "short_stop")
        rejected = {
            "review_status": "rejected",
            "decision_reason": "Clouds",
            "reviewed_at": NOW,
            "reviewed_by_id": system.member.pk,
        }
        old.card(3, "full_stop", "solcast_estimated_actuals", **rejected)
        old.decision(1, "asked", candidate_id=full_stop)
        old.decision(4, "answered", withdrawn_at=NOW)
        old.decision(5, "open_question")
        old.add("forecasts.DispatcherStatus", phase="metering", attempted_at=NOW, published=2)
        times = {"held_since": NOW - HOUR, "restored_at": NOW, "archive_last_mail_id": 4}
        old.add("forecasts.RestoreHold", archive="standing.dump", recovery=uuid4(), **times)
        old.add(
            "forecasts.RestoreHold",
            archive="lifted.dump",
            recovery=uuid4(),
            lifted_at=NOW,
            lifted_by_id=system.admin.pk,
            suppress_through=NOW,
            **times,
        )
        types = old.apps.get_model("contenttypes.ContentType").objects
        for label in (
            "connections.sitebinding",
            "forecasts.dispatcherstatus",
            "plants.calibrationrun",
        ):
            app, model = label.split(".")
            types.get_or_create(app_label=app, model=model)
        moved = types.get(app_label="forecasts", model="dispatcherstatus").pk
        permission = old.add(
            "auth.Permission",
            content_type=types.get(app_label="plants", model="calibrationrun"),
            codename="view_calibrationrun",
            name="Can view calibration run",
        ).pk
        before = {
            name: {row["id"]: row for row in old.apps.get_model(name)._default_manager.values()}
            for name in (
                "regions.AuditEvent",
                "plants.PlantEvent",
                "notifications.NotificationDelivery",
                "incidents.OutageCandidate",
                "incidents.StopDecision",
                "forecasts.RestoreHold",
            )
        }
        status = old.apps.get_model("forecasts.DispatcherStatus").objects.values().get()
        # The upgrade.
        migrate(STOPPED)
    finally:
        migrate(leaves)

    def expected(name: str, model: type[models.Model], gone: Any) -> dict[Any, Row]:
        fields = {field.attname for field in model._meta.concrete_fields}
        return {
            pk: {key: value for key, value in row.items() if key in fields}
            for pk, row in before[name].items()
            if not gone(row)
        }

    events = expected(
        "regions.AuditEvent",
        AuditEvent,
        lambda row: row["action"] in {"binding_configured", "provider_account_created"},
    )
    events[approval]["details"] = {"market_code": None}
    assert kept(AuditEvent) == events

    plant_events = expected(
        "plants.PlantEvent", PlantEvent, lambda row: row["action"] == "calibration_requested"
    )
    plant_events[changed]["details"] = {"changed_fields": ["ac_capacity_mw"]}
    plant_events[only_binding]["details"] = {"changed_fields": []}
    assert kept(PlantEvent) == plant_events

    deliveries = expected(
        "notifications.NotificationDelivery", NotificationDelivery, lambda _: False
    )
    for pk in cleared:
        deliveries[pk] |= {
            "prepared_message": None,
            "forecast_kind": "",
            "forecast_complete": None,
            "prepared_at": None,
        }
    assert kept(NotificationDelivery) == deliveries

    assert kept(OutageCandidate) == expected(
        "incidents.OutageCandidate", OutageCandidate, lambda row: row["id"] != full_stop
    )
    assert OutageCandidateEvidence.objects.get().candidate_id == full_stop
    assert kept(StopDecision) == before["incidents.StopDecision"]
    assert kept(RestoreHold) == before["forecasts.RestoreHold"]
    assert DispatcherStatus.objects.values().get() == status

    with connection.cursor() as cursor:
        cursor.execute("SELECT id, app_label, model FROM django_content_type")
        stored = {(app, model): pk for pk, app, model in cursor.fetchall()}
        cursor.execute("SELECT count(*) FROM auth_permission WHERE id = %s", [permission])
        assert cursor.fetchone() == (0,)
    assert stored["orchestration", "dispatcherstatus"] == moved
    assert not {app for app, _ in stored} & {"connections", "forecasts"}
    assert ("plants", "calibrationrun") not in stored
    tables = connection.introspection.table_names()
    assert not [name for name in tables if name.startswith(("connections_", "forecasts_"))]
# Run once beside this change.
