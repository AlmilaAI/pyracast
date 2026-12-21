import importlib
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import psycopg
import pytest
from django.apps import apps as django_apps
from django.conf import LazySettings
from django.db import connections
from django.db.migrations.executor import MigrationExecutor
from psycopg import sql

from pyracast.irradiance import local_day_bounds
from pyracast.method_forecasts import forecast_update_reconcile as reconcile_mod
from pyracast.method_forecasts.forecast_update_reconcile import reconcile_forecast_updates
from pyracast.method_forecasts.forecast_update_runtime import deliver_forecast_update
from pyracast.plants.models import ForecastUpdateState, MethodIssue, MethodIssueVersion, Plant
from tests.support.forecast_replay import (
    FIRST,
    HOUR,
    replay_plant,
    without_reconcile_time_budget,
)
from tests.support.method_issues import LIVE_SLOT

pytestmark = pytest.mark.django_db(transaction=True)
LEAF = ("plants", "0039_forecast_updates")
RELEASE_MIGRATION = importlib.import_module("pyracast.plants.migrations.0039_forecast_updates")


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
            ("incidents", "0013_expected_return_on"),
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


def test_release_reconciles_a_saved_return_and_settles_after_mid_year_interruption(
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
    template = changed.issue_on(FIRST)
    MethodIssue.objects.bulk_create(
        [
            MethodIssue(
                plant=changed.plant,
                configuration=template.configuration,
                capacity=template.capacity,
                facts=template.facts,
                version=template.version,
                slot_at=LIVE_SLOT - timedelta(days=offset + 1),
                reference_at=LIVE_SLOT - timedelta(days=offset + 1),
                target_date=LIVE_SLOT.date() - timedelta(days=offset),
                cutoff_at=LIVE_SLOT - timedelta(days=offset + 1) + timedelta(hours=6),
                issued_at=LIVE_SLOT - timedelta(days=offset + 1),
                mode="paid",
                origin=template.origin,
                status=template.status,
                inputs={
                    **template.inputs,
                    "target_days": [(LIVE_SLOT.date() - timedelta(days=offset)).isoformat()],
                    "incident_revision_ids": [],
                },
                diagnostics=template.diagnostics,
                payloads=template.payloads,
                outage_scenarios=template.outage_scenarios,
                steps=template.steps,
                stages=template.stages,
            )
            for offset in range(1, 366)
        ]
    )
    now = LIVE_SLOT + 2 * HOUR
    changed.cancel(loss, now)
    Plant.objects.update(forecast_updates_dirty_since=None, forecast_update_progress=None)
    with connections["default"].schema_editor() as editor:
        RELEASE_MIGRATION.mark_existing_forecasts(django_apps, editor)
    assert Plant.objects.filter(forecast_updates_dirty_since=now).count() == 2
    assert not ForecastUpdateState.objects.exists()

    with without_reconcile_time_budget():
        for _ in range(6):
            assert reconcile_forecast_updates(now)
    unchanged.plant.refresh_from_db()
    changed.plant.refresh_from_db()
    assert unchanged.plant.forecast_updates_dirty_since is None
    assert not ForecastUpdateState.objects.filter(plant=unchanged.plant).exists()
    assert changed.plant.forecast_updates_dirty_since == now
    assert changed.plant.forecast_update_progress is not None
    mid_progress = dict(changed.plant.forecast_update_progress)

    # Interruption half-way through the year: dropped connection and spent budget keep progress.
    connections["default"].close()
    clock = iter((0.0, 2.0))
    with patch.object(reconcile_mod, "time", SimpleNamespace(monotonic=lambda: next(clock))):
        assert not reconcile_forecast_updates(now)
    changed.plant.refresh_from_db()
    assert changed.plant.forecast_updates_dirty_since == now
    assert changed.plant.forecast_update_progress == mid_progress

    with without_reconcile_time_budget():
        for _ in range(10):
            if not reconcile_forecast_updates(now):
                break
    assert not Plant.objects.filter(forecast_updates_dirty_since__isnull=False).exists()
    changed.plant.refresh_from_db()
    assert changed.plant.forecast_update_progress is None
    assert not ForecastUpdateState.objects.filter(plant=unchanged.plant).exists()
    states = list(ForecastUpdateState.objects.order_by("priority_band", "-focus_date"))
    assert states
    assert states[0].priority_band == 0
    for state in states:
        deliver_forecast_update(state.pk, bypass_admission=True)
    assert MethodIssueVersion.objects.filter(issue=changed.issue_on(FIRST)).count() == 1
    assert not MethodIssueVersion.objects.filter(plant=unchanged.plant).exists()
    assert not ForecastUpdateState.objects.exists()
