from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from django.db.models.query import QuerySet

from pyracast.incidents.evidence import IncidentInterval
from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts import retrospective_freshness
from pyracast.method_forecasts.retrospective_freshness import Slot, SlotState, _source_state
from pyracast.plants import present_version
from pyracast.plants.models import MethodIssue, Plant

DAY = date(2026, 10, 25)
NEXT_DAY = date(2026, 10, 26)
SLOT = datetime(2026, 10, 24, 5, 40, tzinfo=UTC)
NOW = datetime(2026, 11, 1, 10, 0, tzinfo=UTC)


def _capture_stored_sql(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    compiled: list[str] = []

    def fake_fetch(self: QuerySet[Any, Any]) -> None:
        if self.model is MethodIssue:
            compiled.append(str(self.query))
        self._result_cache = []

    monkeypatch.setattr(QuerySet, "_fetch_all", fake_fetch)
    retrospective_freshness._stored(Plant(pk=7), (Slot(DAY, SLOT), Slot(NEXT_DAY, SLOT)))
    return compiled


def test_stored_query_omits_stages_and_preserves_reserve_and_input_pins(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    queries = _capture_stored_sql(monkeypatch)
    assert len(queries) == 3

    estimates_sql = queries[1]
    assert '"stages"' not in estimates_sql
    assert '"diagnostics" ? reserve_for' in estimates_sql
    assert '"inputs" ? meter_known_by' in estimates_sql
    assert '"inputs" ->' in estimates_sql
    assert all('"stages"' not in sql for sql in queries)


def test_whole_plant_lookup_query_preserves_exact_key_presence_and_plant_scope() -> None:
    sql, params = retrospective_freshness._whole_plant_issues(7, {11, 22}).query.sql_with_params()
    assert '"plants_methodissue"."plant_id" = %s' in sql
    assert '"plants_methodissue"."id" IN (%s, %s)' in sql
    assert '"plants_methodissue"."stages" IS NOT NULL' in sql
    assert '"plants_methodissue"."stages" ? %s' in sql
    assert "whole_plant" in params
    assert 7 in params
    assert 11 in params
    assert 22 in params


def test_empty_whole_plant_issue_ids_skips_database_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def forbid_fetch(self: QuerySet[Any, Any]) -> None:
        raise AssertionError("Unexpected query executed for empty issue_ids")

    monkeypatch.setattr(QuerySet, "_fetch_all", forbid_fetch)
    assert retrospective_freshness._whole_plant_issue_ids(7, set()) == frozenset()


def test_partial_loss_days_selects_only_days_overlapping_partial_effects() -> None:
    zone = "Europe/Istanbul"
    day_before = DAY - timedelta(days=1)
    day_after = DAY + timedelta(days=1)
    bounds = {day: local_day_bounds(day, zone) for day in (day_before, DAY, day_after)}
    start_day, end_day = bounds[DAY]
    intervals = (
        # Whole-plant outage on DAY must not trigger a stages lookup.
        IncidentInterval(1, start_day, end_day, takes_a_part=False),
        # Partial loss ending exactly at day_after start does not overlap day_after.
        IncidentInterval(2, start_day, end_day, takes_a_part=True),
        # Partial loss starting exactly at end_day overlaps day_after only.
        IncidentInterval(3, end_day, None, takes_a_part=True),
    )

    assert retrospective_freshness._partial_loss_days(intervals[:1], bounds) == frozenset()
    assert retrospective_freshness._partial_loss_days(intervals[:2], bounds) == frozenset({DAY})
    assert retrospective_freshness._partial_loss_days(intervals, bounds) == frozenset(
        {DAY, day_after}
    )


def test_stored_meter_cutoff_distinguishes_missing_key_from_json_null() -> None:
    stamp = NOW.isoformat()
    missing_key = retrospective_freshness._Stored(
        pk=1,
        mode="paid",
        capacity_id=10,
        facts_id=20,
        pinned=True,
        as_of=stamp,
        has_meter_cutoff=False,
        meter_cutoff=None,
        incident_ids=[],
        false_zeros=[],
        measurement_basis="net_export",
        version=present_version.PRESENT_VERSION,
        reserve=False,
        calculated=True,
    )
    json_null = retrospective_freshness._Stored(
        pk=2,
        mode="paid",
        capacity_id=10,
        facts_id=20,
        pinned=True,
        as_of=stamp,
        has_meter_cutoff=True,
        meter_cutoff=None,
        incident_ids=[],
        false_zeros=[],
        measurement_basis="net_export",
        version=present_version.PRESENT_VERSION,
        reserve=False,
        calculated=True,
    )

    assert missing_key.meter_known_by == NOW
    assert json_null.meter_known_by is None


@pytest.mark.parametrize(
    ("version", "reserve", "calculated", "up_to_date", "expected"),
    [
        (present_version.PRESENT_VERSION, False, True, True, SlotState.CURRENT),
        (present_version.PRESENT_VERSION, False, True, False, SlotState.STALE),
        ("open-blend-v6", False, True, True, SlotState.OTHER_VERSION),
        ("open-blend-v6", False, True, False, SlotState.STALE),
        (present_version.PRESENT_VERSION, True, False, False, SlotState.OTHER_VERSION),
        (present_version.PRESENT_VERSION, True, True, True, SlotState.OTHER_VERSION),
        (present_version.PRESENT_VERSION, True, True, False, SlotState.STALE),
    ],
)
def test_source_state_preserves_version_reserve_and_calculated_distinctions(
    version: str,
    reserve: bool,
    calculated: bool,
    up_to_date: bool,
    expected: SlotState,
) -> None:
    row = retrospective_freshness._Stored(
        pk=1,
        mode="paid",
        capacity_id=10,
        facts_id=20,
        pinned=True,
        as_of=NOW.isoformat(),
        has_meter_cutoff=True,
        meter_cutoff=NOW.isoformat(),
        incident_ids=[],
        false_zeros=[],
        measurement_basis="net_export",
        version=version,
        reserve=reserve,
        calculated=calculated,
    )
    assert _source_state(row, up_to_date=up_to_date) == expected
