import json
from datetime import date, datetime, timedelta
from io import StringIO
from typing import Any

import pytest
from django.conf import LazySettings
from django.core.management import call_command

from pyracast.irradiance import local_day_bounds
from pyracast.plants.capacity import Row
from pyracast.plants.models import (
    MeasurementBasis,
    PlantConfiguration,
    ProductionObservation,
)
from tests.support.forecast_replay import (
    FIRST,
    READ_AT,
    ReplayPlant,
    replay_plant,
    rewrite,
    without,
)
from tests.support.method_issues import HISTORY_FROM, LIVE_SLOT, TRACKING_ARRAYS

HISTORY_DAYS = (date(2026, 11, 25), date(2026, 11, 26), date(2026, 11, 27))

pytestmark = pytest.mark.django_db(transaction=True)


def _run_replay_json(rp: ReplayPlant, day: date, records_known_at: datetime) -> dict[str, Any]:
    out = StringIO()
    call_command(
        "replay_forecast_method",
        *rp.arguments(day, day, "--records-known-at", records_known_at.isoformat(), "--json"),
        stdout=out,
    )
    return dict(json.loads(out.getvalue()))


def test_net_export_issue_without_publications_restores_cancelled_full_stop_hours(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    rp = replay_plant(monkeypatch, settings)
    rp.register()
    for day in HISTORY_DAYS:
        rp.meters(
            day, kind="realtime_generation", value="20", collected_at=LIVE_SLOT - timedelta(hours=2)
        )
    stop_day = HISTORY_DAYS[-1]
    start, _ = local_day_bounds(stop_day, rp.system.region.timezone)
    stop = rp.outage(
        start + timedelta(hours=10),
        start + timedelta(hours=14),
        recorded_at=LIVE_SLOT - timedelta(hours=1),
    )
    rp.morning(LIVE_SLOT)
    rp.meters(
        FIRST, kind="settlement_injection", value="20", collected_at=READ_AT - timedelta(hours=2)
    )

    # Cancel the full stop afterwards so training hours should be restored.
    cancel_at = LIVE_SLOT + timedelta(hours=3)
    rp.cancel(stop, cancel_at)
    rp.at(READ_AT)

    report = _run_replay_json(rp, FIRST, cancel_at + timedelta(minutes=1))
    [day_report] = report["days"]
    assert day_report["b"]["status"] == "issued"


def test_ac_generation_issue_restores_cancelled_full_stop_hours_under_cutoff(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    rp = replay_plant(monkeypatch, settings)
    rp.register()
    PlantConfiguration.objects.filter(pk=rp.configuration.pk).update(
        measurement_basis=MeasurementBasis.AC_GENERATION
    )
    rp.configuration.refresh_from_db()
    rp.capacity(
        (
            Row(1, HISTORY_FROM, None, 92, inverter_capacity_mw=75, arrays=TRACKING_ARRAYS),
            Row(2, date(2026, 11, 30), None, 100, inverter_capacity_mw=80, arrays=TRACKING_ARRAYS),
        ),
        LIVE_SLOT - timedelta(days=5),
    )
    for day in HISTORY_DAYS:
        day_start, _ = local_day_bounds(day, rp.system.region.timezone)
        for hour in range(24):
            ProductionObservation.objects.create(
                plant=rp.plant,
                configuration=rp.configuration,
                measurement_basis=MeasurementBasis.AC_GENERATION,
                starts_at=day_start + timedelta(hours=hour),
                ends_at=day_start + timedelta(hours=hour + 1),
                energy_mwh=20,
                quality="valid",
                source="manual",
                recorded_by=rp.system.member,
            )
    stop_day = HISTORY_DAYS[-1]
    start, _ = local_day_bounds(stop_day, rp.system.region.timezone)
    stop = rp.outage(
        start + timedelta(hours=10),
        start + timedelta(hours=14),
        recorded_at=LIVE_SLOT - timedelta(hours=1),
    )
    rp.morning(LIVE_SLOT)
    rp.at(READ_AT)
    day_start, _ = local_day_bounds(FIRST, rp.system.region.timezone)
    for hour in range(24):
        ProductionObservation.objects.create(
            plant=rp.plant,
            configuration=rp.configuration,
            measurement_basis=MeasurementBasis.AC_GENERATION,
            starts_at=day_start + timedelta(hours=hour),
            ends_at=day_start + timedelta(hours=hour + 1),
            energy_mwh=20,
            quality="valid",
            source="manual",
            recorded_by=rp.system.member,
        )

    cancel_at = LIVE_SLOT + timedelta(hours=3)
    rp.cancel(stop, cancel_at)
    rp.at(READ_AT)

    report = _run_replay_json(rp, FIRST, cancel_at + timedelta(minutes=1))
    [day_report] = report["days"]
    assert day_report["b"]["status"] == "issued"


def test_legacy_unpinned_net_export_issue_keeps_records_unavailable_on_restoration(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    rp = replay_plant(monkeypatch, settings)
    rp.register()
    for day in HISTORY_DAYS:
        rp.meters(
            day, kind="realtime_generation", value="20", collected_at=LIVE_SLOT - timedelta(hours=2)
        )
    stop_day = HISTORY_DAYS[-1]
    start, _ = local_day_bounds(stop_day, rp.system.region.timezone)
    stop = rp.outage(
        start + timedelta(hours=10),
        start + timedelta(hours=14),
        recorded_at=LIVE_SLOT - timedelta(hours=1),
    )
    rp.morning(LIVE_SLOT)
    issue = rp.issue_on(FIRST)
    # Verify fresh net_export issue pins meter_withdrawal_ids even without publications.
    assert "meter_withdrawal_ids" in issue.inputs
    # Strip meter_withdrawal_ids to emulate a legacy unpinned net_export issue.
    rewrite(issue, inputs=without(issue.inputs, "meter_withdrawal_ids"))
    rp.meters(
        FIRST, kind="settlement_injection", value="20", collected_at=READ_AT - timedelta(hours=2)
    )
    cancel_at = LIVE_SLOT + timedelta(hours=3)
    rp.cancel(stop, cancel_at)
    rp.at(READ_AT)
    report = _run_replay_json(rp, FIRST, cancel_at + timedelta(minutes=1))
    [day_report] = report["days"]
    assert day_report["b"]["status"] == "records_unavailable"
