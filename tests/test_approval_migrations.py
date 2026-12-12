from datetime import UTC, datetime, timedelta

import pytest
from django.apps.registry import Apps
from django.db import connection, models
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone

from pyracast.accounts.authorization import Platform
from pyracast.connections.models import BindingHealth, ProviderAccount, SiteBinding
from pyracast.errors import ConflictError, ErrorCode
from pyracast.forecasts.models import CollectionEndpoint, CollectionJob
from pyracast.forecasts.scheduler import enqueue_due
from pyracast.forecasts.timing import update_start
from pyracast.forecasts.validation import validate_binding
from pyracast.notifications.models import NotificationDelivery, ReminderSchedule
from pyracast.plants.approval import approve_region
from pyracast.plants.models import Plant, PlantConfiguration, PlantMethodFacts
from pyracast.regions.models import Region, RegionStatus
from pyracast.regions.operations import configure_binding, correct_location
from tests.support.admin_setup import admin_system
from tests.support.domain import NOW, FakeAdapter, make_system
from tests.support.migrations import forward, leaf_nodes, migrate, row_values, table_columns

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.usefixtures("leaf")]

PREVIOUS = (
    ("forecasts", "0011_outage_dispatch_phase"),
    ("regions", "0011_plant_review_names"),
    ("plants", "0015_production_plans"),
    ("notifications", "0015_delivery_method_issue"),
)
LOCATION = ("latitude", "longitude", "timezone", "region_revision")


def _previous_schema() -> Apps:
    migrate(*PREVIOUS)
    return MigrationExecutor(connection).loader.project_state(list(PREVIOUS)).apps


def _legacy_delivery(apps: Apps, schedule_id: int, binding_id: int, when: datetime) -> int:
    model: type[models.Model] = apps.get_model("notifications", "NotificationDelivery")
    delivery = model._default_manager.create(
        schedule_id=schedule_id,
        binding_id=binding_id,
        scheduled_for=when,
        available_at=when,
        preparation_deadline=when,
    )
    return int(delivery.pk)


def _before_declaration_cutover() -> None:
    migrate(
        *(
            node
            for node in leaf_nodes()
            if node[0]
            not in {
                "plants",
                "notifications",
                "metering",
                "hosted_weather",
                "incidents",
                "method_forecasts",
            }
        ),
        ("hosted_weather", "0002_hostedrun_version"),
        ("incidents", "0009_outage_effect"),
        ("metering", "0011_official_schedule_job_refused_call"),
        ("method_forecasts", "0007_started_check"),
        ("plants", "0018_capacity_only_in_list"),
        ("notifications", "0017_drop_reminder_departure_mark"),
    )


def test_upgrade_keeps_the_live_approval_slot_and_each_historical_location(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    system = make_system()
    region_id = system.region.pk
    Region.objects.filter(pk=region_id).update(timezone="Europe/Berlin")
    SiteBinding.objects.filter(pk=system.binding.pk).update(timezone="Europe/Berlin")
    old_approval = NOW - timedelta(days=2)
    validate_binding(system.admin, system.binding.pk, FakeAdapter(), old_approval)
    approve_region(
        system.admin, region_id, system.binding.pk, old_approval, verified_market_code=False
    )

    correct_location(
        Platform(system.admin),
        region_id,
        expected_revision=1,
        latitude=39,
        longitude=35,
    )
    current = configure_binding(
        system.admin,
        region_id,
        provider_account_id=system.account.pk,
        site_id="moved-plant",
        capacity_kw=1,
        capacity_semantics_verified=True,
    )
    validate_binding(system.admin, current.pk, FakeAdapter(), NOW - timedelta(hours=1))
    first = approve_region(system.admin, region_id, current.pk, NOW, verified_market_code=False).job
    assert first is not None
    assert first.binding_id == current.pk
    assert first.endpoint == CollectionEndpoint.FORECASTS
    assert first.scheduled_for == NOW

    restored = CollectionJob.objects.create(
        binding=current, target_date=NOW.date(), scheduled_for=old_approval, available_at=NOW
    )
    assert restored.created_at == first.created_at
    other_endpoint = CollectionJob.objects.create(
        binding=current,
        endpoint=CollectionEndpoint.ESTIMATED_ACTUALS,
        target_date=NOW.date(),
        scheduled_for=old_approval,
        available_at=NOW,
    )
    CollectionJob.objects.filter(pk=other_endpoint.pk).update(created_at=old_approval)
    live = Region.objects.get(pk=region_id)
    assert live.approved_binding_id == current.pk
    before = update_start(live)
    assert before == NOW

    schedule = ReminderSchedule.objects.create(region_id=region_id, effective_from=NOW)
    apps = _previous_schema()
    legacy = apps.get_model("plants", "Plant")._default_manager.create(
        region_id=region_id, name="Plant"
    )
    configurations = apps.get_model("plants", "PlantConfiguration")._default_manager
    for revision, binding in enumerate((system.binding, current), start=1):
        legacy_configuration = configurations.create(
            **{
                "plant_id": legacy.pk,
                "mounting_type": "fixed",
                "region_id": region_id,
                "binding_id": binding.pk,
                "created_by_id": system.admin.pk,
                "revision": revision,
                "dc_capacity_mw": 13,
                "export_limit_mw": 13,
            }
        )
        legacy.current_configuration_id = legacy_configuration.pk
    legacy.save(update_fields=("current_configuration",))
    facts = apps.get_model("plants", "PlantMethodFacts")._default_manager
    facts.create(
        **{
            "plant_id": legacy.pk,
            "revision": 1,
            "altitude_m": 1000,
            "history_from": NOW.date(),
            "recorded_at": NOW,
            "actor_id": system.admin.pk,
            "reason": "Record history",
            "facts": [{"first_day": NOW.date().isoformat(), "dc_mw": 13, "export_limit_mw": 13}],
        }
    )
    old_delivery = _legacy_delivery(apps, schedule.pk, system.binding.pk, old_approval)
    new_delivery = _legacy_delivery(apps, schedule.pk, current.pk, NOW)
    _before_declaration_cutover()

    assert update_start(Region.objects.get(pk=region_id)) == before
    morning = datetime(2026, 11, 10, 5, 40, tzinfo=UTC)
    jobs = enqueue_due(morning + timedelta(seconds=5))
    assert CollectionJob.objects.filter(
        pk__in=jobs, binding=current, endpoint=CollectionEndpoint.FORECASTS, scheduled_for=morning
    ).exists()

    assert row_values(
        Region.objects.filter(pk=region_id), ("approved_revision", "approved_at")
    ) == {
        "approved_revision": 2,
        "approved_at": before,
    }
    assert (
        Plant.objects.values_list("current_configuration__region_revision", flat=True).get(
            pk=legacy.pk
        )
        == Region.objects.get(pk=region_id).revision
    )
    for binding in (system.binding, current):
        binding.refresh_from_db()
        assert row_values(
            PlantConfiguration.objects.filter(plant_id=legacy.pk, binding=binding), LOCATION
        ) == {
            "latitude": binding.latitude,
            "longitude": binding.longitude,
            "timezone": binding.timezone,
            "region_revision": binding.region_revision,
        }
    for delivery_id, revision in ((old_delivery, 1), (new_delivery, 2)):
        assert row_values(
            NotificationDelivery.objects.filter(pk=delivery_id), ("region_revision",)
        ) == {
            "region_revision": revision,
        }
    # The configured plant needs facts (plants 0017) and has been at two points.
    tables = ("plants_plantsubmission", "plants_plantconfiguration", "plants_plantmethodfacts")
    columns = {table: table_columns(table) for table in tables}
    recorded = PlantMethodFacts.objects.filter(plant_id=legacy.pk)
    stored = row_values(recorded)
    with pytest.raises(
        RuntimeError,
        match=f"Plant {legacy.pk}: forecast details of a plant that has been at more than one "
        "location",
    ):
        forward()
    assert {table: table_columns(table) for table in tables} == columns
    assert row_values(recorded) == stored


@pytest.mark.parametrize("trashed", [False, True], ids=["suspended", "trashed"])
def test_upgrade_refuses_a_bound_region_without_its_approval_job(trashed: bool) -> None:
    system = make_system(approved=True)
    _previous_schema()
    Region.objects.filter(pk=system.region.pk).update(
        status=RegionStatus.APPROVED if trashed else RegionStatus.SUSPENDED,
        deleted_at=NOW if trashed else None,
    )
    CollectionJob.objects.filter(
        binding=system.binding, endpoint=CollectionEndpoint.FORECASTS
    ).delete()
    CollectionJob.objects.create(
        binding=system.binding,
        endpoint=CollectionEndpoint.ESTIMATED_ACTUALS,
        target_date=NOW.date(),
        scheduled_for=NOW,
        available_at=NOW,
    )

    with pytest.raises(ValueError, match=r"(?i)\bforecast") as refusal:
        forward()

    assert system.region.name in str(refusal.value)
    assert str(system.region.pk) in str(refusal.value)
    CollectionJob.objects.create(
        binding=system.binding,
        endpoint=CollectionEndpoint.FORECASTS,
        target_date=NOW.date() + timedelta(days=1),
        scheduled_for=NOW,
        available_at=NOW,
    )
    forward()
    assert row_values(
        Region.objects.filter(pk=system.region.pk), ("approved_revision", "approved_at")
    ) == {"approved_revision": system.binding.region_revision, "approved_at": NOW}


def test_upgrade_refuses_a_delivery_bound_to_another_region() -> None:
    system = make_system(approved=True)
    other = Region.objects.create(
        tenant=system.tenant,
        name="Other plant",
        latitude=39,
        longitude=35,
        timezone="Europe/Istanbul",
    )
    schedule = ReminderSchedule.objects.create(region=other, effective_from=NOW)
    apps = _previous_schema()
    _legacy_delivery(apps, schedule.pk, system.binding.pk, NOW)

    with pytest.raises(ValueError, match=r"(?i)\bdelivery") as refusal:
        forward()

    assert other.name in str(refusal.value)
    assert str(other.pk) in str(refusal.value)


@pytest.mark.parametrize(
    ("account_changes", "binding_changes", "message"),
    [
        (
            {},
            {"validated_at": None, "validated_credential_revision": None},
            "Validate the current setup and key revision before approval.",
        ),
        (
            {},
            {"health": BindingHealth.ERROR},
            "The last validation failed. Validate the connection again before approval.",
        ),
        (
            {"authentication_failed_revision": 1},
            {},
            "The provider rejected this account's current key. Replace it, then validate again.",
        ),
        (
            {"enabled": False},
            {},
            "The provider account is disabled or not authorized for this service.",
        ),
        (
            {},
            {"installation_date": None},
            "Confirm the provider site settings and installation date before approval.",
        ),
    ],
    ids=["unvalidated", "last-validation-failed", "key-rejected", "disabled", "unconfirmed"],
)
def test_approval_with_a_provider_retains_all_five_blockers(
    account_changes: dict[str, object], binding_changes: dict[str, object], message: str
) -> None:
    system = admin_system()
    validate_binding(system.admin, system.binding.pk, FakeAdapter(), NOW)
    if account_changes:
        ProviderAccount.objects.filter(pk=system.account.pk).update(**account_changes)
    if binding_changes:
        SiteBinding.objects.filter(pk=system.binding.pk).update(**binding_changes)

    with pytest.raises(ConflictError) as refusal:
        approve_region(
            system.admin, system.region.pk, system.binding.pk, NOW, verified_market_code=False
        )

    assert refusal.value.code == ErrorCode.CONFLICT
    assert refusal.value.messages == [message]
    system.region.refresh_from_db()
    assert system.region.status == RegionStatus.PENDING
    assert system.region.approved_binding_id is None
    assert not CollectionJob.objects.filter(binding=system.binding).exists()
