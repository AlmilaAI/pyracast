from datetime import datetime

import pytest
from django.utils import timezone

from pyracast.metering.code_runs import next_code_run_start
from pyracast.metering.models import EpiasConnection, EpiasConnectionRevision
from pyracast.plants.models import PlantEvent
from tests.support.meter_periods import seed_meter_evidence


def record_identity(
    monkeypatch: pytest.MonkeyPatch, connection: EpiasConnection, stamp: datetime
) -> PlantEvent:
    monkeypatch.setattr(timezone, "now", lambda: stamp)
    connection.save()
    previous = (
        EpiasConnectionRevision.objects.filter(connection=connection).order_by("-revision").first()
    )
    code_run_start = next_code_run_start(previous, connection.eic, connection.revision)
    seed_meter_evidence(
        EpiasConnectionRevision.objects.create(
            connection=connection,
            revision=connection.revision,
            meter_period_start=connection.revision,
            code_run_start=code_run_start,
            provider_plant_id=connection.provider_plant_id,
            eic=connection.eic,
            connected_at=stamp,
        )
    )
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
