from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone

import pytest

from pyracast.incidents.evidence import IncidentEvidence
from pyracast.incidents.models import OutageEffect
from pyracast.plants.incident_policy import excluded_periods, excludes_meter_hours, impact_unknown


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


def test_exclusions_clip_merge_and_normalize_active_periods() -> None:
    start = datetime(2026, 11, 4, tzinfo=UTC)
    hour = timedelta(hours=1)
    end = start + 8 * hour
    offset = timezone(3 * hour)
    first = IncidentEvidence(
        incident_id=1,
        revision_id=1,
        revision=1,
        recorded_at=end,
        kind="grid",
        title="Grid outage",
        notes="",
        starts_at=start - hour,
        ends_at=start + 2 * hour,
        effect=OutageEffect.PLANT_STOPPED,
        stations_out=(),
        available_dc_mw=None,
        declared_configuration_id=1,
        cancelled_at=None,
    )
    overlapping = replace(first, starts_at=start + hour, ends_at=start + 3 * hour)
    touching = replace(
        first, starts_at=(start + 3 * hour).astimezone(offset), ends_at=start + 4 * hour
    )
    open_period = replace(first, starts_at=start + 6 * hour, ends_at=None)
    cancelled = replace(first, starts_at=start, ends_at=end, cancelled_at=end)
    before = replace(first, starts_at=start - hour, ends_at=start)
    after = replace(first, starts_at=end, ends_at=end + hour)

    periods = excluded_periods(
        (after, open_period, touching, overlapping, cancelled, first, before), start, end
    )

    assert periods == ((start, start + 4 * hour), (start + 6 * hour, end))
    assert all(moment.tzinfo is UTC for period in periods for moment in period)
    unsplit = replace(first, ends_at=start + 4 * hour)
    assert excluded_periods((unsplit, open_period), start, end) == periods
