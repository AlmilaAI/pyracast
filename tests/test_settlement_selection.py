from datetime import date, timedelta

import pytest

from pyracast.local_time import local_day_bounds
from pyracast.plants.measurement_policy import V3_MEASUREMENT_POLICY
from pyracast.plants.measurements import (
    select_measurements,
)
from pyracast.plants.models import ProductionObservation
from tests.support.domain import NOW
from tests.support.invariants import stored_again
from tests.support.meter_periods import (
    meter_source,
)
from tests.support.plant_operations import make_plant
from tests.support.settlement_snapshots import settlement

pytestmark = pytest.mark.django_db(transaction=True)


def test_istanbul_snapshots_cover_a_london_local_day(monkeypatch: pytest.MonkeyPatch) -> None:
    system, plant = make_plant(monkeypatch)
    config = plant.current_configuration
    assert config is not None
    connection = meter_source(plant, system.member)
    first = settlement(connection, config, date(2026, 11, 7))
    second = settlement(connection, config, date(2026, 11, 8))
    config.timezone = "Europe/London"
    start, end = local_day_bounds(date(2026, 11, 7), "Europe/London")
    rows, ids = select_measurements(config, start, end, NOW)
    assert len(rows) == 24
    assert ids == [first.pk, second.pk]
    assert rows[0].starts_at == start
    assert rows[-1].ends_at == end


def test_selection_keeps_quality_override_and_excludes_stale_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    config = plant.current_configuration
    assert config is not None
    connection = meter_source(plant, system.member)
    day = date(2026, 11, 1)
    start, end = local_day_bounds(day, config.timezone)
    old = settlement(connection, config, day)
    manual = ProductionObservation.objects.create(
        plant=plant,
        configuration=config,
        measurement_basis=config.measurement_basis,
        starts_at=start + timedelta(hours=12),
        ends_at=start + timedelta(hours=12, minutes=30),
        energy_mwh=3,
        quality="invalid",
        source="manual",
        recorded_by=system.member,
    )
    rows, ids = select_measurements(config, start, end, NOW)
    assert ids == [old.pk]
    assert len(rows) == 24
    assert [(r.starts_at, r.quality) for r in rows if r.pk == manual.pk] == [
        (manual.starts_at, "invalid")
    ]
    assert not any(r.snapshot and r.starts_at == manual.starts_at for r in rows)
    later = settlement(connection, config, day, minute=1)
    pinned, pinned_ids = select_measurements(
        config, start, end, NOW, production_snapshot_ids=[old.pk]
    )
    assert pinned_ids == [old.pk]
    assert pinned[0].snapshot is not None
    assert pinned[0].snapshot.pk == old.pk
    changed = settlement(connection, config, day, value=27, minute=2)
    _, ids = select_measurements(config, start, end, NOW)
    assert ids == [changed.pk]
    connection.eic = "40X000000000002P"
    connection.save()
    assert select_measurements(config, start, end, NOW)[1] == []
    assert later.pk != changed.pk


@pytest.mark.parametrize("earlier_complete", [False, True])
def test_partial_latest_settlement_preserves_missing_and_rejects_invalid_rows(
    monkeypatch: pytest.MonkeyPatch, earlier_complete: bool
) -> None:
    system, plant = make_plant(monkeypatch)
    config = plant.current_configuration
    assert config is not None
    day = date(2026, 11, 1)
    start, end = local_day_bounds(day, config.timezone)
    assert select_measurements(config, start, end, NOW) == ([], [])
    connection = meter_source(plant, system.member)
    earlier = settlement(
        connection, config, day, value=17, hours=range(24) if earlier_complete else range(1, 2)
    )
    latest = settlement(connection, config, day, minute=1)
    valid = latest.readings[0]
    readings = [
        None,
        {},
        {"total_mwh": "1", "period_start": "bad", "period_end": "bad"},
        {
            "total_mwh": "-1",
            "period_start": valid["period_start"],
            "period_end": valid["period_end"],
        },
        {
            "total_mwh": "1",
            "period_start": "2026-11-01T00:00:00",
            "period_end": "2026-11-01T01:00:00",
        },
        valid,
    ]
    stored_again(latest, readings=readings, complete=False)
    rows, ids = select_measurements(config, start, end, NOW)
    if earlier_complete:
        assert ids == [earlier.pk]
        assert [(row.starts_at, row.energy_mwh) for row in rows] == [
            (start + timedelta(hours=hour), 17) for hour in range(24)
        ]
        rows, ids = select_measurements(config, start, end, NOW, policy=V3_MEASUREMENT_POLICY)
    assert ids == [latest.pk]
    assert len(rows) == 1
    assert rows[0].starts_at == start
    assert rows[0].energy_mwh == 26
    config.measurement_basis = "ac_generation"
    assert select_measurements(config, start, end, NOW) == ([], [])
    config.measurement_basis = "net_export"
    from tests.support.meter_periods import Meter, attach

    attach(monkeypatch, plant, system.admin, NOW, Meter(3))
    assert select_measurements(config, start, end, NOW) == ([], [])
