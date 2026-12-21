from datetime import date, timedelta

import pytest
from django.conf import LazySettings
from django.db import connection
from django.test.utils import CaptureQueriesContext

from pyracast.incidents.models import IncidentRevision
from pyracast.irradiance import local_day_bounds
from pyracast.method_forecasts.inputs import prepare_recorded_issue
from pyracast.plants.models import MethodIssue, ProductionObservation
from tests.support.forecast_replay import replay_plant
from tests.support.method_issues import LIVE_SLOT

HISTORY_DAYS = (date(2026, 11, 25), date(2026, 11, 26), date(2026, 11, 27))

pytestmark = pytest.mark.django_db(transaction=True)


def test_same_day_counterfactual_replay_clamps_meter_window_before_reading_or_decoding(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    rp = replay_plant(monkeypatch, settings)
    rp.register()
    today = LIVE_SLOT.date()  # 2026-11-28
    today_start, _ = local_day_bounds(today, rp.system.region.timezone)
    for day in HISTORY_DAYS:
        rp.meters(
            day, kind="realtime_generation", value="20", collected_at=LIVE_SLOT - timedelta(hours=2)
        )
    # Insert pre-cutoff target-day meter observations and snapshot at 01:00 plant-local on today.
    rp.meters(
        today,
        kind="realtime_generation",
        value="35",
        collected_at=LIVE_SLOT - timedelta(minutes=20),
    )
    ProductionObservation.objects.create(
        plant=rp.plant,
        configuration=rp.configuration,
        measurement_basis=rp.configuration.measurement_basis,
        starts_at=today_start + timedelta(hours=1),
        ends_at=today_start + timedelta(hours=2),
        energy_mwh=35,
        quality="valid",
        source="manual",
        recorded_by=rp.system.member,
    )
    rp.morning(LIVE_SLOT)
    today_issue = MethodIssue.objects.get(plant=rp.plant, target_date=today, slot_at=LIVE_SLOT)

    # Record a late partial outage and prepare counterfactual inputs for today's issue.
    late_at = LIVE_SLOT + timedelta(hours=2)
    rp.outage(today_start, None, recorded_at=late_at, effect="reduced_capacity", panels_mw=60.0)
    rev_ids = list(
        IncidentRevision.objects.filter(incident__plant=rp.plant).values_list("pk", flat=True)
    )

    with CaptureQueriesContext(connection) as queries:
        prepared = prepare_recorded_issue(today_issue, incident_revision_ids=rev_ids)

    # Zero target-day or later meter hours may be present in prepared.inputs.meter.
    assert all(hour.start < today_start for hour in prepared.inputs.meter), (
        f"Target-day meter leaked into replay: "
        f"{[h.start.isoformat() for h in prepared.inputs.meter if h.start >= today_start]}"
    )
    # SQL queries against epias snapshots must bound target_date strictly before today.
    epias_sql = [q["sql"] for q in queries if "metering_epiassnapshot" in q["sql"]]
    assert epias_sql
    assert all(f"'{today.isoformat()}'::date" not in sql for sql in epias_sql), (
        f"SQL queried target-day snapshot {today}: {epias_sql}"
    )
