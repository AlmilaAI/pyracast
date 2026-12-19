import importlib
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from django.apps import apps
from django.apps.registry import Apps
from django.db import connection
from django.utils import timezone

from pyracast.metering.models import (
    EpiasCollectionJob,
    EpiasConnection,
    EpiasSnapshot,
)
from pyracast.plants.measurements import production_identity_at
from pyracast.plants.models import CalibrationRun, Plant, PlantEvent, PlantSubmission
from pyracast.regions.models import Region
from tests.support.domain import NOW
from tests.support.meter_periods import seed_revision
from tests.support.migrations import (
    forward,
    historical_create,
    historical_rows,
    legacy_configuration,
    legacy_system,
    migrate_schema,
    record_cutover_facts,
)
from tests.support.provisional_measurements import DAY, hourly_readings

pytestmark = pytest.mark.django_db(transaction=True)

RECONNECTED_EIC = "40W000000000841Z"
OTHER_EIC = "40W000000000842Z"
SWITCHED_EIC = "40W000000000843Z"
MIGRATION = "pyracast.metering.migrations.0005_epias_connection_revisions"


def event(
    monkeypatch: pytest.MonkeyPatch,
    schema: Apps,
    plant_id: int,
    at: datetime,
    details: dict[str, object],
) -> None:
    with monkeypatch.context() as clock:
        clock.setattr(timezone, "now", lambda: at)
        historical_create(
            schema,
            PlantEvent,
            plant_id=plant_id,
            action="epias_connected",
            details=details,
        )


def stored() -> list[tuple[int, int, int, str, datetime]]:
    return list(
        apps.get_model("metering", "EpiasConnectionRevision")
        .objects.order_by("connection_id", "revision")
        .values_list("connection_id", "revision", "provider_plant_id", "eic", "connected_at")
    )


@pytest.mark.usefixtures("leaf")
def test_the_revision_table_replays_every_connection_event_once(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    moment = NOW
    monkeypatch.setattr(timezone, "now", lambda: moment)
    schema = migrate_schema(
        ("metering", "0004_schema_naming_convention"),
        ("plants", "0016_configuration_location"),
    )
    system = legacy_system(schema)
    reconnected, configuration_id = legacy_configuration(schema, system)
    other_region = historical_create(
        schema,
        Region,
        tenant_id=system.tenant.pk,
        name="Other",
        latitude=38,
        longitude=28,
        timezone="Europe/Istanbul",
    )
    other = historical_create(schema, Plant, region_id=other_region.pk, name="Other")
    unconnected = historical_create(
        schema,
        Plant,
        region_id=historical_rows(schema, Region)
        .create(
            tenant_id=system.tenant.pk,
            name="Unconnected",
            latitude=38,
            longitude=27,
            timezone="Europe/Istanbul",
        )
        .pk,
        name="Unconnected",
    )
    first = historical_create(
        schema,
        EpiasConnection,
        plant_id=reconnected,
        provider_plant_id=3,
        eic=RECONNECTED_EIC,
        name="Plant",
        revision=3,
        connected_by_id=system.admin.pk,
    )
    second = historical_create(
        schema,
        EpiasConnection,
        plant_id=other.pk,
        provider_plant_id=9,
        eic=OTHER_EIC,
        name="Other",
        connected_by_id=system.admin.pk,
    )
    moments = [NOW - timedelta(days=10), NOW - timedelta(days=5), NOW + timedelta(hours=2)]
    event(
        monkeypatch,
        schema,
        reconnected,
        moments[0],
        {"provider_plant_id": 2, "eic": RECONNECTED_EIC, "revision": 1},
    )
    moment = moments[0] + timedelta(days=1)
    historical_create(
        schema,
        PlantEvent,
        plant_id=reconnected,
        action="epias_disconnected",
        details={"provider_plant_id": 2, "eic": RECONNECTED_EIC, "revision": 1},
    )
    event(
        monkeypatch,
        schema,
        reconnected,
        moments[1],
        {"provider_plant_id": 2, "eic": RECONNECTED_EIC, "revision": 2},
    )
    event(
        monkeypatch,
        schema,
        reconnected,
        moments[2],
        {"provider_plant_id": 3, "eic": RECONNECTED_EIC, "revision": 3},
    )
    event(
        monkeypatch,
        schema,
        other.pk,
        moments[0],
        {"provider_plant_id": 9, "eic": OTHER_EIC, "revision": 1},
    )
    event(
        monkeypatch,
        schema,
        other.pk,
        moments[1],
        {"provider_plant_id": 9, "eic": OTHER_EIC, "revision": 1},
    )
    for malformed in (
        {},
        {"provider_plant_id": 2, "eic": RECONNECTED_EIC, "revision": "4"},
        {"provider_plant_id": True, "eic": RECONNECTED_EIC, "revision": 4},
        {"provider_plant_id": 2, "eic": "", "revision": 4},
        {"provider_plant_id": 10, "eic": OTHER_EIC, "revision": 1},
        {"provider_plant_id": 2, "eic": RECONNECTED_EIC, "revision": 2**31},
        {"provider_plant_id": 2**63, "eic": RECONNECTED_EIC, "revision": 4},
    ):
        event(
            monkeypatch,
            schema,
            other.pk if malformed.get("eic") == OTHER_EIC else reconnected,
            NOW,
            malformed,
        )
    event(
        monkeypatch,
        schema,
        unconnected.pk,
        NOW,
        {"provider_plant_id": 5, "eic": RECONNECTED_EIC, "revision": 1},
    )
    moment = NOW
    identity = {"id": 2, "eic": RECONNECTED_EIC, "name": "Plant"}
    job = historical_create(
        schema,
        EpiasCollectionJob,
        plant_id=reconnected,
        connection_id=first.pk,
        configuration_id=configuration_id,
        connection_revision=2,
        provider_plant=identity,
        target_date=DAY,
        scheduled_for=NOW,
        available_at=NOW,
        status="succeeded",
    )
    snapshot = historical_create(
        schema,
        EpiasSnapshot,
        job_id=job.pk,
        attempt=1,
        connection_id=first.pk,
        configuration_id=configuration_id,
        target_date=DAY,
        provider_plant=identity,
        collected_at=NOW,
        available_at=NOW,
        readings=hourly_readings(["26"] * 24),
        raw_payload={},
        content_sha256="a" * 64,
    )
    for plant in (other, unconnected):
        historical_create(
            schema,
            PlantSubmission,
            plant_id=plant.pk,
            submitted_by_id=system.member.pk,
            dc_capacity_mw=10,
            export_limit_mw=10,
        )
    record_cutover_facts(reconnected, system.admin.pk, NOW)
    forward()

    expected = [
        (first.pk, 1, 2, RECONNECTED_EIC, moments[0]),
        (first.pk, 2, 2, RECONNECTED_EIC, moments[1]),
        (first.pk, 3, 3, RECONNECTED_EIC, moments[2]),
        (second.pk, 1, 9, OTHER_EIC, moments[0]),
    ]
    assert stored() == expected
    assert "EPIAS connection revisions: 4 written, 8 skipped." in capsys.readouterr().out
    run = CalibrationRun(
        plant_id=reconnected,
        configuration_id=configuration_id,
        production_snapshot_ids=[snapshot.pk],
    )
    assert production_identity_at(run, NOW + timedelta(hours=1))
    assert production_identity_at(run, NOW + timedelta(hours=3))

    backfill: Any = importlib.import_module(MIGRATION).copy_connection_events
    backfill(apps, SimpleNamespace(connection=connection))
    assert stored() == expected
    assert "EPIAS connection revisions: 0 written, 8 skipped." in capsys.readouterr().out

    EpiasConnection.objects.filter(pk=first.pk).update(revision=4)
    seed_revision(
        connection_id=first.pk,
        revision=4,
        meter_period_start=4,
        code_run_start=4,
        provider_plant_id=4,
        eic=SWITCHED_EIC,
        connected_at=NOW + timedelta(hours=4),
    )
    assert not production_identity_at(run, NOW + timedelta(hours=5))
