from dataclasses import replace
from datetime import UTC, datetime

import pytest

from pyracast.incidents.evidence import IncidentEvidence
from pyracast.incidents.models import OutageEffect
from pyracast.plants.incident_policy import excludes_meter_hours, impact_unknown


@pytest.mark.parametrize(
    ("effect", "stations", "panels_mw", "excludes", "unknown"),
    [
        ("plant_stopped", (), None, True, False),
        ("unknown", (), None, False, True),
        ("stations_out", (10, 12), None, False, False),
        ("reduced_capacity", (), 120, False, False),
    ],
    ids=["stop", "unknown", "stations", "panels"],
)
def test_only_a_stop_excludes_its_meter_hours_and_only_an_unknown_effect_is_unknown(
    effect: str, stations: tuple[int, ...], panels_mw: float | None, excludes: bool, unknown: bool
) -> None:
    start = datetime(2026, 11, 4, tzinfo=UTC)
    record = IncidentEvidence(
        incident_id=1,
        revision_id=1,
        revision=1,
        recorded_at=start,
        kind="grid",
        title="Grid outage",
        notes="",
        starts_at=start,
        ends_at=None,
        effect=OutageEffect(effect),
        stations_out=stations,
        available_dc_mw=panels_mw,
        declared_configuration_id=1,
        cancelled_at=None,
    )

    assert excludes_meter_hours(record) is excludes
    assert impact_unknown(record) is unknown
    assert excludes_meter_hours(replace(record, cancelled_at=start)) is False
