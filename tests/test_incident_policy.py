from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone

import pytest

from pyracast.incidents.evidence import IncidentEvidence
from pyracast.plants.incident_policy import excluded_periods, excludes_meter_hours, impact_unknown


@pytest.mark.parametrize(
    ("dc_mw", "inverter_mw", "export_mw", "excludes"),
    [
        (None, None, None, False),
        (0, None, None, True),
        (65, None, None, True),
        (130, None, None, True),
        (None, 0, None, True),
        (None, 85, None, True),
        (None, None, 0, True),
        (None, None, 50, True),
    ],
    ids=[
        "unknown",
        "zero-dc",
        "partial-dc",
        "full-dc",
        "zero-inverter",
        "inverter",
        "zero-export",
        "export",
    ],
)
def test_an_outage_with_any_stated_capacity_excludes_its_meter_hours_and_one_without_is_unknown(
    dc_mw: float | None, inverter_mw: float | None, export_mw: float | None, excludes: bool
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
        available_dc_mw=dc_mw,
        available_inverter_mw=inverter_mw,
        available_export_mw=export_mw,
        declared_configuration_id=1,
        declared_dc_mw=130,
        cancelled_at=None,
    )

    assert excludes_meter_hours(record) is excludes
    assert impact_unknown(record) is not excludes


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
        available_dc_mw=None,
        available_inverter_mw=None,
        available_export_mw=0,
        declared_configuration_id=1,
        declared_dc_mw=130,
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
