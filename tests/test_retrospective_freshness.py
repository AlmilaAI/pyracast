from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from django.db import connection
from django.db.models.query import QuerySet
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from pyracast.accounts.authorization import Member as WorkspaceMember
from pyracast.incidents.evidence import IncidentInterval
from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts import retrospective_freshness
from pyracast.method_forecasts.retrospective_freshness import (
    Slot,
    SlotState,
    _source_state,
    classify_slots,
)
from pyracast.plants import present_version
from pyracast.plants.capacity import Values
from pyracast.plants.models import MethodIssueOrigin, Plant
from pyracast.plants.operations import create_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.regions.models import Region, RegionStatus
from pyracast.regions.review import set_review_status
from tests.support.budgets import captured_statements
from tests.support.domain import NOW as DOMAIN_NOW
from tests.support.method_issues import capacity_of, enroll
from tests.support.retrospective import held_issue, retrospective_plant

DAY = date(2026, 10, 25)
NEXT_DAY = date(2026, 10, 26)
SLOT = datetime(2026, 10, 24, 5, 40, tzinfo=UTC)
NOW = datetime(2026, 11, 1, 10, 0, tzinfo=UTC)


@pytest.mark.django_db
def test_stored_query_omits_stages_and_preserves_input_pins(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, plant, _ = retrospective_plant(monkeypatch)
    with CaptureQueriesContext(connection) as queries:
        retrospective_freshness._stored(plant, (Slot(DAY, SLOT), Slot(NEXT_DAY, SLOT)), NOW)
    sqls = [query["sql"] for query in queries]
    estimates_queries = [sql for sql in sqls if "jsonb_path_query_first" in sql]
    assert len(estimates_queries) == 1
    estimates_sql = estimates_queries[0]
    assert "stages" not in estimates_sql
    assert estimates_sql.count("inputs") == 1
    assert "? 'meter_known_by'" in estimates_sql
    assert "? 'weather_until'" in estimates_sql
    assert "?| ARRAY['incident_revision_ids', 'facts_sha256']" in estimates_sql
    assert all('"stages"' not in sql for sql in sqls)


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
        fit=None,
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
        fit=None,
    )

    assert missing_key.meter_known_by == NOW
    assert json_null.meter_known_by is None


@pytest.mark.parametrize(
    ("version", "up_to_date", "expected"),
    [
        (present_version.PRESENT_VERSION, True, SlotState.CURRENT),
        (present_version.PRESENT_VERSION, False, SlotState.STALE),
        ("open-blend-v6", True, SlotState.OTHER_VERSION),
        ("open-blend-v6", False, SlotState.STALE),
    ],
)
def test_an_outdated_estimate_is_stale_whichever_version_made_it(
    version: str, up_to_date: bool, expected: SlotState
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
        fit=None,
    )
    assert _source_state(row, up_to_date=up_to_date) == expected


@pytest.mark.django_db
def test_estimates_unpacks_wide_inputs_once_and_preserves_missing_vs_explicit_null(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, plant, facts = retrospective_plant(monkeypatch)
    capacity = capacity_of(plant)
    now = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
    stamp = now.isoformat()
    # Incompressible payload large enough to be stored out-of-line in PostgreSQL TOAST.
    wide_weather_ids = list(range(100_000, 104_000))
    base_day = date(2026, 11, 10)
    cases: tuple[tuple[str, dict[str, object], SlotState, bool, bool, bool], ...] = (
        (
            "missing_meter_cutoff_uses_as_of",
            {
                "as_of": stamp,
                "incident_revision_ids": [],
                "facts_sha256": "a" * 64,
                "weather_ids": wide_weather_ids,
            },
            SlotState.CURRENT,
            True,
            False,
            False,
        ),
        (
            "explicit_null_meter_cutoff_is_stale",
            {
                "as_of": stamp,
                "meter_known_by": None,
                "incident_revision_ids": [],
                "facts_sha256": "a" * 64,
                "weather_ids": wide_weather_ids,
            },
            SlotState.STALE,
            True,
            True,
            False,
        ),
        (
            "explicit_null_weather_until_marks_for_closing",
            {
                "as_of": stamp,
                "meter_known_by": stamp,
                "incident_revision_ids": [],
                "facts_sha256": "a" * 64,
                "weather_until": None,
                "weather_ids": wide_weather_ids,
            },
            SlotState.CURRENT,
            True,
            True,
            True,
        ),
        (
            "explicit_null_incident_ids_counts_as_pinned_and_stale",
            {
                "as_of": stamp,
                "meter_known_by": stamp,
                "incident_revision_ids": None,
                "weather_ids": wide_weather_ids,
            },
            SlotState.STALE,
            True,
            True,
            False,
        ),
        (
            "missing_pin_keys_stays_unpinned_and_current",
            {
                "as_of": stamp,
                "meter_known_by": stamp,
                "calculation": 123,
                "weather_ids": wide_weather_ids,
            },
            SlotState.CURRENT,
            False,
            True,
            False,
        ),
        (
            "explicit_null_fit_is_none",
            {
                "as_of": stamp,
                "meter_known_by": stamp,
                "incident_revision_ids": [],
                "facts_sha256": "a" * 64,
                "calculation": {"fit": None},
                "weather_ids": wide_weather_ids,
            },
            SlotState.CURRENT,
            True,
            True,
            False,
        ),
    )

    slots: list[Slot] = []
    for index, (_label, inputs, *_expected) in enumerate(cases):
        day = base_day + timedelta(days=index)
        slot_at = datetime(day.year, day.month, day.day, 5, 40, tzinfo=UTC) - timedelta(days=1)
        slots.append(Slot(day, slot_at))
        held_issue(
            facts,
            day=day,
            slot=slot_at,
            origin=MethodIssueOrigin.RETROSPECTIVE,
            issued_at=now,
            inputs=inputs,
        )

    with CaptureQueriesContext(connection) as queries:
        assessments = classify_slots(plant, facts, capacity, slots, now, archive=lambda *_: False)

    assert [a.state for a in assessments] == [case[2] for case in cases]

    days_state = retrospective_freshness._stored(plant, slots, now)
    for slot, (_label, _inputs, _state, exp_pinned, exp_has_mc, exp_closing) in zip(
        slots, cases, strict=True
    ):
        stored = days_state.sources[slot]
        assert stored.pinned is exp_pinned
        assert stored.has_meter_cutoff is exp_has_mc
        assert stored.for_closing is exp_closing

    inputs_queries = [q["sql"] for q in queries if "inputs" in q["sql"]]
    assert len(inputs_queries) == 1
    assert inputs_queries[0].count("inputs") == 1


@pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])
def test_classify_slots_statement_count_is_invariant_at_5_and_50_plants(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, target_plant, target_facts = retrospective_plant(monkeypatch)
    capacity = capacity_of(target_plant)
    now = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
    stamp = now.isoformat()
    base_day = date(2026, 11, 1)

    target_slots: list[Slot] = []
    for offset in range(5):
        day = base_day + timedelta(days=offset)
        slot_at = datetime(day.year, day.month, day.day, 5, 40, tzinfo=UTC) - timedelta(days=1)
        target_slots.append(Slot(day, slot_at))
        held_issue(
            target_facts,
            day=day,
            slot=slot_at,
            origin=MethodIssueOrigin.RETROSPECTIVE,
            issued_at=now,
            inputs={
                "as_of": stamp,
                "meter_known_by": stamp,
                "incident_revision_ids": [],
                "facts_sha256": "a" * 64,
            },
        )

    def add_plants(count: int) -> None:
        start_index = Region.objects.count()
        for offset in range(count):
            index = start_index + offset
            region = Region.objects.create(
                tenant=system.tenant,
                name=f"Retro Site {index}",
                latitude=38.0 + index / 100,
                longitude=34.0,
                timezone="Europe/Istanbul",
            )
            set_review_status(region, RegionStatus.APPROVED, now=DOMAIN_NOW - timedelta(days=100))
            with monkeypatch.context() as clock:
                clock.setattr(timezone, "now", lambda: DOMAIN_NOW - timedelta(days=100))
                other_plant = create_plant(
                    WorkspaceMember(system.member),
                    system.tenant.pk,
                    region.pk,
                    PlantParameters(production_start=date(2025, 10, 23), name=f"Plant {index}"),
                    Values(100, 130, date(2025, 10, 23)),
                )
            other_facts = enroll(system, other_plant, monkeypatch, with_feed=False)
            day = base_day
            slot_at = datetime(day.year, day.month, day.day, 5, 40, tzinfo=UTC) - timedelta(days=1)
            held_issue(
                other_facts,
                day=day,
                slot=slot_at,
                origin=MethodIssueOrigin.RETROSPECTIVE,
                issued_at=now,
                inputs={
                    "as_of": stamp,
                    "meter_known_by": stamp,
                    "incident_revision_ids": [],
                    "facts_sha256": "a" * 64,
                },
            )

    def measure() -> list[str]:
        # Warm up first, then capture statements.
        classify_slots(target_plant, target_facts, capacity, target_slots, now)
        with captured_statements() as statements:
            result = classify_slots(target_plant, target_facts, capacity, target_slots, now)
        assert all(a.state == SlotState.CURRENT for a in result)
        return statements

    add_plants(4)
    assert Plant.objects.count() == 5
    at_5 = measure()

    add_plants(45)
    assert Plant.objects.count() == 50
    at_50 = measure()

    assert len(at_5) == len(at_50)


@pytest.mark.django_db
def test_estimates_unpack_matches_old_operators_for_all_jsonb_types_and_sql_null(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json

    from django.db.models import JSONField, Q, Value

    from pyracast.json_transforms import KeyTransform
    from pyracast.plants.models import MethodIssue

    _, plant, facts = retrospective_plant(monkeypatch)
    capacity = capacity_of(plant)
    now = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
    stamp = now.isoformat()
    base_day = date(2026, 11, 10)

    # 1. Prove SQL-level equivalence across object, array, bare string, number, JSON null, SQL NULL.
    sql_cases: tuple[tuple[str, str | None], ...] = (
        (
            "object",
            json.dumps(
                {
                    "as_of": stamp,
                    "meter_known_by": None,
                    "incident_revision_ids": [1, 2],
                    "false_zeros": [],
                    "calculation": {"fit": {"v": "abc"}},
                    "weather_until": stamp,
                }
            ),
        ),
        ("array_matching_keys", json.dumps(["weather_until", "meter_known_by", "facts_sha256"])),
        ("array_non_matching", json.dumps([1, "other"])),
        ("bare_string_weather_until", json.dumps("weather_until")),
        ("bare_string_meter_known_by", json.dumps("meter_known_by")),
        ("bare_string_incident_ids", json.dumps("incident_revision_ids")),
        ("bare_string_other", json.dumps("other")),
        ("number", json.dumps(42)),
        ("json_null", "null"),
        ("sql_null", None),
    )

    old_sql = """
        SELECT
            COALESCE(v.inputs ?| ARRAY['incident_revision_ids', 'facts_sha256'], FALSE),
            v.inputs -> 'as_of',
            COALESCE(v.inputs ? 'meter_known_by', FALSE),
            v.inputs -> 'meter_known_by',
            v.inputs -> 'incident_revision_ids',
            v.inputs -> 'false_zeros',
            v.inputs #> ARRAY['calculation', 'fit'],
            COALESCE(v.inputs ? 'weather_until', FALSE)
        FROM (SELECT %s::jsonb AS inputs) v
    """
    new_sql = """
        SELECT jsonb_build_object(
            'pinned', COALESCE(u.j ?| ARRAY['incident_revision_ids', 'facts_sha256'], FALSE),
            'as_of', u.j -> 'as_of',
            'has_meter_cutoff', COALESCE(u.j ? 'meter_known_by', FALSE),
            'meter_cutoff', u.j -> 'meter_known_by',
            'incidents', u.j -> 'incident_revision_ids',
            'zeros', u.j -> 'false_zeros',
            'fit', (u.j -> 'calculation') -> 'fit',
            'for_closing', COALESCE(u.j ? 'weather_until', FALSE)
        )
        FROM (SELECT %s::jsonb AS inputs) v
        CROSS JOIN LATERAL (
            SELECT jsonb_path_query_first(v.inputs, 'strict $') AS j
            OFFSET 0
        ) u
    """
    assert "jsonb_path_query_first(m.inputs, 'strict $') AS j" in (
        retrospective_freshness._ESTIMATES_SQL
    )

    with connection.cursor() as cursor:
        for label, raw_json in sql_cases:
            cursor.execute(old_sql, [raw_json])
            old_row = cursor.fetchone()
            assert old_row is not None
            old_dict = {
                "pinned": old_row[0],
                "as_of": json.loads(old_row[1]) if old_row[1] is not None else None,
                "has_meter_cutoff": old_row[2],
                "meter_cutoff": json.loads(old_row[3]) if old_row[3] is not None else None,
                "incidents": json.loads(old_row[4]) if old_row[4] is not None else None,
                "zeros": json.loads(old_row[5]) if old_row[5] is not None else None,
                "fit": json.loads(old_row[6]) if old_row[6] is not None else None,
                "for_closing": old_row[7],
            }
            cursor.execute(new_sql, [raw_json])
            new_row = cursor.fetchone()
            assert new_row is not None
            assert json.loads(new_row[0]) == old_dict, f"mismatch for {label}"

    # 2. Prove end-to-end `_estimates` matches the old Django ORM query on real MethodIssue rows.
    row_cases: tuple[tuple[str, Any], ...] = (
        (
            "object",
            {
                "as_of": stamp,
                "meter_known_by": stamp,
                "incident_revision_ids": [],
                "weather_until": stamp,
            },
        ),
        ("array", ["weather_until", "meter_known_by", "facts_sha256"]),
        ("bare_string", "weather_until"),
        ("number", 42),
        ("json_null", Value(None, output_field=JSONField())),
    )
    slots: list[Slot] = []
    for index, (_label, inputs) in enumerate(row_cases):
        day = base_day + timedelta(days=index)
        slot_at = datetime(day.year, day.month, day.day, 5, 40, tzinfo=UTC) - timedelta(days=1)
        slots.append(Slot(day, slot_at))
        MethodIssue.objects.create(
            plant=plant,
            capacity=capacity,
            configuration=plant.current_configuration,
            facts=facts,
            version=present_version.PRESENT_VERSION,
            slot_at=slot_at,
            reference_at=slot_at,
            target_date=day,
            cutoff_at=slot_at + timedelta(days=1),
            issued_at=now,
            mode="paid",
            origin=MethodIssueOrigin.RETROSPECTIVE,
            status="issued",
            inputs=inputs,
            diagnostics={},
            payloads={"60": {}},
            outage_scenarios={"60": {}},
            steps=[{}],
        )

    days = [slot.target_date for slot in slots]
    old_rows = list(
        MethodIssue.objects.filter(
            plant=plant, origin=MethodIssueOrigin.RETROSPECTIVE, target_date__in=days
        )
        .annotate(
            pinned=Q(inputs__has_any_keys=["incident_revision_ids", "facts_sha256"]),
            as_of=KeyTransform("as_of", "inputs"),
            has_meter_cutoff=Q(inputs__has_key="meter_known_by"),
            meter_cutoff=KeyTransform("meter_known_by", "inputs"),
            incidents=KeyTransform("incident_revision_ids", "inputs"),
            zeros=KeyTransform("false_zeros", "inputs"),
            fit=KeyTransform("fit", KeyTransform("calculation", "inputs")),
            for_closing=Q(inputs__has_key="weather_until"),
        )
        .order_by("issued_at", "slot_at", "pk")
        .values_list(
            "target_date",
            "slot_at",
            "pk",
            "mode",
            "capacity_id",
            "facts_id",
            "pinned",
            "as_of",
            "has_meter_cutoff",
            "meter_cutoff",
            "incidents",
            "zeros",
            "configuration__measurement_basis",
            "version",
            "fit",
            "for_closing",
        )
    )
    expected = [(day, at, retrospective_freshness._Stored(*pins)) for day, at, *pins in old_rows]
    actual = retrospective_freshness._estimates(plant.pk, days)
    assert actual == expected
    assert retrospective_freshness._estimates(plant.pk, ()) == []
    # Confirm non-object rows with "weather_until" keep for_closing=True through classify_slots.
    by_day = {day: row for day, _at, row in actual}
    assert by_day[slots[1].target_date].for_closing is True
    assert by_day[slots[1].target_date].pinned is True
    assert by_day[slots[1].target_date].has_meter_cutoff is True
    assert by_day[slots[2].target_date].for_closing is True
    assert by_day[slots[3].target_date].for_closing is False
    assert by_day[slots[4].target_date].for_closing is False
    assessments = classify_slots(plant, facts, capacity, slots, now, archive=lambda *_: True)
    assert len(assessments) == len(slots)
