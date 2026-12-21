from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta
from uuid import uuid4

import psycopg
import pytest
from django.conf import LazySettings
from django.db import connections
from django.db.migrations.executor import MigrationExecutor
from psycopg import sql

from pyracast.irradiance import local_day_bounds
from pyracast.method_forecasts.forecast_update_reconcile import reconcile_forecast_updates
from pyracast.method_forecasts.forecast_update_runtime import deliver_forecast_update
from pyracast.plants.models import ForecastUpdateState, MethodIssueVersion, Plant
from tests.support.forecast_replay import FIRST, HOUR, replay_plant
from tests.support.method_issues import LIVE_SLOT

pytestmark = pytest.mark.django_db(transaction=True)
LEAF = ("plants", "0039_forecast_updates")


@contextmanager
def _pre_release_database() -> Iterator[str]:
    base = connections["default"]
    alias = "release_" + uuid4().hex[:10]
    name = str(base.settings_dict["NAME"]).removeprefix("test_")[:24] + "_" + alias
    params = {**base.get_connection_params(), "dbname": "postgres"}
    with psycopg.connect(**params, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        connections.databases[alias] = {**base.settings_dict, "NAME": name}
        try:
            connections[alias].connect()
            yield alias
        finally:
            connections[alias].close()
            del connections[alias]
            del connections.databases[alias]
            admin.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(name)))


def test_release_stamps_only_approved_active_plants_once() -> None:
    with _pre_release_database() as alias:
        db = connections[alias]
        before = [
            ("plants", "0038_plant_forecast_interval"),
            ("incidents", "0012_open_loss_answer"),
        ]
        executor = MigrationExecutor(db)
        executor.migrate(before)
        apps = executor.loader.project_state(before).apps
        tenant = apps.get_model("accounts", "Tenant").objects.using(alias).create(name="Workspace")
        user = apps.get_model("auth", "User").objects.using(alias).create(username="owner")
        for offset, label in enumerate(("returned", "unchanged", "pending", "trashed")):
            approved = label != "pending"
            region = (
                apps.get_model("regions", "Region")
                .objects.using(alias)
                .create(
                    tenant=tenant,
                    name=label,
                    latitude=39 + offset,
                    longitude=32,
                    timezone="Europe/Istanbul",
                    status="approved" if approved else "pending",
                    revision=1,
                    approved_revision=1 if approved else None,
                    approved_at=LIVE_SLOT if approved else None,
                    deleted_at=LIVE_SLOT if label == "trashed" else None,
                )
            )
            plant = (
                apps.get_model("plants", "Plant")
                .objects.using(alias)
                .create(region=region, name=label)
            )
            if label == "returned":
                config = (
                    apps.get_model("plants", "PlantConfiguration")
                    .objects.using(alias)
                    .create(
                        plant=plant,
                        region=region,
                        revision=1,
                        region_revision=1,
                        latitude=39,
                        longitude=32,
                        timezone=region.timezone,
                        production_start=LIVE_SLOT.date(),
                        created_by=user,
                    )
                )
                apps.get_model("incidents", "PlantIncident").objects.using(alias).create(
                    plant=plant,
                    declared_configuration=config,
                    kind="grid",
                    title="Return",
                    starts_at=LIVE_SLOT,
                    ends_at=LIVE_SLOT + timedelta(days=1),
                    effect="plant_stopped",
                    created_by=user,
                    updated_by=user,
                )
        MigrationExecutor(db).migrate([LEAF])
        marked = Plant.objects.using(alias).filter(forecast_updates_dirty_since__isnull=False)
        assert set(marked.values_list("name", flat=True)) == {"returned", "unchanged"}
        assert len(set(marked.values_list("forecast_updates_dirty_since", flat=True))) == 1
        assert not ForecastUpdateState.objects.using(alias).exists()


def test_release_reconciles_a_saved_return_without_another_edit(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    changed = replay_plant(monkeypatch, settings, label="returned")
    unchanged = replay_plant(monkeypatch, settings, label="unchanged")
    changed.register()
    start, _ = local_day_bounds(LIVE_SLOT.date(), changed.system.region.timezone)
    loss = changed.outage(
        start, None, recorded_at=LIVE_SLOT - HOUR, effect="reduced_capacity", panels_mw=60
    )
    changed.morning()
    unchanged.morning()
    now = LIVE_SLOT + 2 * HOUR
    changed.cancel(loss, now)
    Plant.objects.update(forecast_updates_dirty_since=None)
    db = connections["default"]
    executor = MigrationExecutor(db)
    migration = executor.loader.get_migration(*LEAF)
    before = executor.loader.project_state([LEAF])
    with db.schema_editor() as editor:
        for op in migration.operations:
            if op.__class__.__name__ == "RunPython":
                op.database_forwards("plants", editor, before, before)
    assert Plant.objects.filter(forecast_updates_dirty_since=now).count() == 2
    reconcile_forecast_updates(now)
    assert not Plant.objects.filter(forecast_updates_dirty_since__isnull=False).exists()
    assert not ForecastUpdateState.objects.filter(plant=unchanged.plant).exists()
    states = ForecastUpdateState.objects.order_by("priority_band", "-focus_date")
    assert states[0].priority_band == 0
    for state in states:
        deliver_forecast_update(state.pk, bypass_admission=True)
    assert MethodIssueVersion.objects.filter(issue=changed.issue_on(FIRST)).count() == 1
    assert not MethodIssueVersion.objects.filter(plant=unchanged.plant).exists()
    assert not ForecastUpdateState.objects.exists()
