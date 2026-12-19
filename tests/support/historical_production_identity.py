from datetime import datetime

import pytest
from django.utils import timezone

from pyracast.metering.code_runs import next_code_run_start
from pyracast.metering.models import EpiasConnection, EpiasConnectionRevision
from pyracast.plants.models import PlantEvent
from tests.support.meter_periods import seed_activation


def record_identity(
    monkeypatch: pytest.MonkeyPatch, connection: EpiasConnection, stamp: datetime
) -> PlantEvent:
    monkeypatch.setattr(timezone, "now", lambda: stamp)
    connection.save()
    previous = (
        EpiasConnectionRevision.objects.filter(connection=connection).order_by("-revision").first()
    )
    code_run_start = next_code_run_start(previous, connection.eic, connection.revision)
    seed_activation(connection, stamp, code_run_start=code_run_start)
    return PlantEvent.objects.create(
        plant=connection.plant,
        actor=connection.connected_by,
        action="epias_connected",
        details={
            "provider_plant_id": connection.provider_plant_id,
            "eic": connection.eic,
            "revision": connection.revision,
        },
    )
