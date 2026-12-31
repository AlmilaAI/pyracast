import re
from collections.abc import Callable, Collection, Iterator
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from django.db import connection as database
from django.db.models import Exists, JSONField, OuterRef, Value

from pyracast.method_forecasts.models import MethodSlotJob
from pyracast.method_forecasts.refresh import Shown
from pyracast.method_forecasts.refresh_reads import _night_rank, newest_shown_issues
from pyracast.plants.issued_forecasts import issue_at_current_basis, issue_at_current_location
from pyracast.plants.models import (
    IssueVersionReason,
    MeasurementBasis,
    MethodIssue,
    MethodIssueOrigin,
    MethodIssueStatus,
    MethodIssueVersion,
    Plant,
    PlantCapacity,
    PlantConfiguration,
    PlantMethodFacts,
)
from pyracast.plants.morning_work import SlotPhase, SlotStatus
from tests.support.method_issues import VERSION, capacity_of, enrol_capacity, enroll
from tests.support.plant_operations import make_plant

pytestmark = pytest.mark.django_db

DAY = timedelta(days=1)
HOUR = timedelta(hours=1)
MORNING = datetime(2026, 11, 28, 5, 40, tzinfo=UTC)
BASE_DAY = date(2026, 11, 28)
NO_CLOCK = {"applied": None, "mapping": None, "days": None}


def _reference_pins(inputs: Any, capacity_id: int) -> dict[str, Any]:
    data = inputs if isinstance(inputs, dict) else {}
    centre = data.get("centre_runs")
    clock = data.get("provisional_clock")
    return {
        "target_runs": data.get("target_runs"),
        "centre_runs": {"target": centre.get("target") if isinstance(centre, dict) else None},
        "daylight": data.get("daylight"),
        "calculation": data.get("calculation"),
        "incident_revision_ids": data.get("incident_revision_ids"),
        "capacity_id": capacity_id,
        "meter_sha256": data.get("meter_sha256"),
        "age_hours_sha256": data.get("age_hours_sha256"),
        "provisional_clock": {
            key: clock.get(key) if isinstance(clock, dict) else None
            for key in ("applied", "mapping", "days")
        },
    }


def _reference_newest_shown_issues(
    plant_ids: Collection[int], days: Collection[date], morning: datetime | None = None
) -> dict[tuple[int, date], Shown]:
    live = MethodIssue.objects.customer_visible().filter(
        issue_at_current_location(),
        issue_at_current_basis(),
        origin=MethodIssueOrigin.LIVE,
        status=MethodIssueStatus.ISSUED,
        mode="paid",
    )
    rows = live.filter(plant_id__in=plant_ids, target_date__in=days)
    if morning:
        opened = live.filter(
            reference_at=morning, plant_id=OuterRef("plant_id"), target_date=OuterRef("target_date")
        )
        rows = rows.filter(Exists(opened))
    latest = (
        rows.order_by("plant_id", "target_date", "-reference_at", "-slot_at", "-issued_at", "-pk")
        .distinct("plant_id", "target_date")
        .values_list("pk", flat=True)
    )
    result: dict[tuple[int, date], Shown] = {}
    for issue in MethodIssue.objects.filter(pk__in=list(latest)).order_by(
        "plant_id", "target_date"
    ):
        version = (
            MethodIssueVersion.objects.filter(issue_id=issue.pk).order_by("-version_number").first()
        )
        source_inputs = version.inputs if version is not None else issue.inputs
        source_capacity = version.capacity_id if version is not None else issue.capacity_id
        meter_state = issue.inputs.get("meter_state") if isinstance(issue.inputs, dict) else None
        result[(issue.plant_id, issue.target_date)] = Shown(
            issue.reference_at,
            {"meter_state": meter_state} | _reference_pins(source_inputs, source_capacity),
        )
    return result


def _create_issue(
    plant: Plant,
    facts: PlantMethodFacts,
    capacity: PlantCapacity,
    *,
    day: date,
    reference_at: datetime = MORNING,
    slot_at: datetime | None = None,
    issued_at: datetime | None = None,
    configuration: PlantConfiguration | None = None,
    mode: str = "paid",
    origin: str = MethodIssueOrigin.LIVE,
    status: str = MethodIssueStatus.ISSUED,
    inputs: Any = None,
) -> MethodIssue:
    effective_slot = slot_at if slot_at is not None else reference_at
    effective_issued = issued_at if issued_at is not None else effective_slot + timedelta(minutes=1)
    is_issued = status == MethodIssueStatus.ISSUED
    cfg = configuration if configuration is not None else plant.current_configuration
    return MethodIssue.objects.create(
        plant=plant,
        capacity=capacity,
        facts=facts,
        configuration=cfg if is_issued else None,
        version=VERSION,
        slot_at=effective_slot,
        reference_at=reference_at,
        target_date=day,
        cutoff_at=effective_slot,
        issued_at=effective_issued,
        mode=mode,
        origin=origin,
        status=status,
        payloads={"60": {"complete": True, "energy_mwh": 10.0, "daylight": {}}}
        if is_issued
        else None,
        outage_scenarios={} if is_issued else None,
        steps=[] if is_issued else None,
        inputs={} if inputs is None else inputs,
    )


def _create_version(
    issue: MethodIssue,
    capacity: PlantCapacity,
    *,
    version_number: int,
    inputs: Any,
    incident_revision_ids: list[int] | None = None,
) -> MethodIssueVersion:
    fp = f"{version_number:064x}"
    return MethodIssueVersion.objects.create(
        issue=issue,
        plant_id=issue.plant_id,
        capacity=capacity,
        version_number=version_number,
        call_fingerprint=fp,
        day_fingerprint=fp,
        incident_revision_ids=[] if incident_revision_ids is None else incident_revision_ids,
        reason=IssueVersionReason.OUTAGE_RECORD,
        calculated_at=issue.issued_at + timedelta(minutes=version_number),
        committed_at=issue.issued_at + timedelta(minutes=version_number + 1),
        inputs=inputs,
        payloads={"60": {"complete": True, "energy_mwh": 9.0, "daylight": {}}},
        steps=[],
    )


def _full_inputs(tag: str, *, meter_value: int, corrected: bool = True) -> dict[str, Any]:
    return {
        "meter_state": {"2026-11-26": meter_value},
        "target_runs": {
            "icon_global": {"id": meter_value, "initialised_at": "2026-11-28T00:00:00+00:00"}
        },
        "centre_runs": {
            "target": {
                "weathernext": {
                    "id": meter_value + 100,
                    "starts_at": "2026-11-28T00:00:00+00:00",
                }
            },
            "history": {"should_not_leak": [1, 2, 3]},
        },
        "daylight": ["2026-11-28T05:00:00+00:00", "2026-11-28T06:00:00+00:00"],
        "calculation": {"corrected": corrected, "tag": tag},
        "incident_revision_ids": [meter_value],
        "meter_sha256": f"{tag}-meter",
        "age_hours_sha256": f"{tag}-age",
        "provisional_clock": {
            "applied": [["2026-11-20T05:00:00+00:00", "2026-11-20T06:00:00+00:00", meter_value]],
            "mapping": {"weights": [0.1, meter_value]},
            "days": {"2026-11-20": "settled_terms"},
            "support": {"should_not_leak": True},
        },
        "weather_ids": [1001, 1002, 1003],
    }


def _walk_plan(node: dict[str, Any]) -> Iterator[dict[str, Any]]:
    yield node
    for child in node.get("Plans", ()):
        yield from _walk_plan(child)


def test_newest_shown_issues_parses_inputs_once_per_winning_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Guard SQL shape and winning-row jsonb_to_record loop count (not disk TOAST I/O)."""
    system, plant = make_plant(monkeypatch, label="nsi-sql")
    facts = enroll(system, plant, monkeypatch)
    cap = capacity_of(plant)
    # Three candidates on the same (plant, day): only the newest winner should be parsed.
    for offset, tag in ((0, "first"), (1, "second"), (2, "winner")):
        _create_issue(
            plant,
            facts,
            cap,
            day=BASE_DAY,
            reference_at=MORNING,
            slot_at=MORNING + offset * HOUR,
            inputs=_full_inputs(tag, meter_value=11 + offset),
        )

    captured: list[tuple[str, Any]] = []

    def watch(
        execute: Callable[..., Any], sql: str, params: Any, many: bool, context: dict[str, Any]
    ) -> Any:
        captured.append((sql, params))
        return execute(sql, params, many, context)

    # Empty collections return immediately without hitting the database.
    with database.execute_wrapper(watch):
        assert newest_shown_issues([], [BASE_DAY], MORNING) == {}
        assert newest_shown_issues([plant.pk], [], MORNING) == {}
    assert captured == []

    # Non-empty call executes one query with a materialized winner CTE and single lateral parse.
    with database.execute_wrapper(watch):
        got = newest_shown_issues([plant.pk], [BASE_DAY], MORNING)
    assert len(captured) == 1
    query, params = captured[0]
    assert "jsonb_to_record" in query
    assert "MATERIALIZED" in query
    assert len(re.findall(r"\binputs\b", query)) <= 4
    assert len(re.findall(r"\binputs\s*(?:->|#>)", query)) <= 1
    with database.cursor() as cursor:
        cursor.execute(f"EXPLAIN (ANALYZE, FORMAT JSON) {query}", params)
        [[[plan]]] = cursor.fetchall()
    record_scans = [
        node
        for node in _walk_plan(plan["Plan"])
        if node.get("Node Type") == "Function Scan"
        and node.get("Function Name") == "jsonb_to_record"
    ]
    assert len(record_scans) == 1
    assert record_scans[0]["Actual Loops"] == 1
    assert got == _reference_newest_shown_issues([plant.pk], [BASE_DAY], MORNING)


def test_newest_shown_issues_matches_reference_across_versions_nulls_filters_and_ties(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system_a, plant_a = make_plant(monkeypatch, label="nsi-a")
    facts_a = enroll(system_a, plant_a, monkeypatch)
    cap_a0 = capacity_of(plant_a)
    cap_a1 = enrol_capacity(plant_a, system_a.admin, MORNING + timedelta(minutes=10))
    cap_a2 = enrol_capacity(plant_a, system_a.admin, MORNING + timedelta(minutes=20))

    system_b, plant_b = make_plant(monkeypatch, label="nsi-b")
    facts_b = enroll(system_b, plant_b, monkeypatch)
    cap_b = capacity_of(plant_b)

    system_no_cfg, plant_no_cfg = make_plant(monkeypatch, label="nsi-nocfg")
    facts_no_cfg = enroll(system_no_cfg, plant_no_cfg, monkeypatch)
    cap_no_cfg = capacity_of(plant_no_cfg)
    no_cfg_prior = plant_no_cfg.current_configuration
    assert no_cfg_prior is not None
    _create_issue(
        plant_no_cfg,
        facts_no_cfg,
        cap_no_cfg,
        day=BASE_DAY,
        configuration=no_cfg_prior,
        inputs=_full_inputs("nocfg", meter_value=999),
    )
    Plant.objects.filter(pk=plant_no_cfg.pk).update(current_configuration=None)

    cur_a = plant_a.current_configuration
    assert cur_a is not None
    # Older revision at the exact same location & measurement basis stays eligible.
    same_loc_basis_cfg = PlantConfiguration.objects.create(
        plant=plant_a,
        region=cur_a.region,
        revision=cur_a.revision + 1,
        region_revision=cur_a.region_revision,
        latitude=cur_a.latitude,
        longitude=cur_a.longitude,
        timezone=cur_a.timezone,
        production_start=cur_a.production_start,
        measurement_basis=cur_a.measurement_basis,
        created_by=system_a.admin,
    )
    wrong_loc_cfg = PlantConfiguration.objects.create(
        plant=plant_a,
        region=cur_a.region,
        revision=cur_a.revision + 2,
        region_revision=cur_a.region_revision,
        latitude=cur_a.latitude + 1,
        longitude=cur_a.longitude,
        timezone=cur_a.timezone,
        production_start=cur_a.production_start,
        measurement_basis=cur_a.measurement_basis,
        created_by=system_a.admin,
    )
    wrong_basis_cfg = PlantConfiguration.objects.create(
        plant=plant_a,
        region=cur_a.region,
        revision=cur_a.revision + 3,
        region_revision=cur_a.region_revision,
        latitude=cur_a.latitude,
        longitude=cur_a.longitude,
        timezone=cur_a.timezone,
        production_start=cur_a.production_start,
        measurement_basis=MeasurementBasis.AC_GENERATION,
        created_by=system_a.admin,
    )

    days = [BASE_DAY + offset * DAY for offset in range(11)]

    # Day 0: unversioned full inputs + extra keys that must not leak.
    _create_issue(
        plant_a, facts_a, cap_a0, day=days[0], inputs=_full_inputs("day0", meter_value=10)
    )

    # Day 1: versioned issue with v1 and v2; meter_state must stay from issue, pins from v2.
    issue_d1 = _create_issue(
        plant_a, facts_a, cap_a0, day=days[1], inputs=_full_inputs("d1-orig", meter_value=20)
    )
    _create_version(
        issue_d1,
        cap_a1,
        version_number=1,
        inputs=_full_inputs("d1-v1", meter_value=21),
        incident_revision_ids=[21],
    )
    _create_version(
        issue_d1,
        cap_a2,
        version_number=2,
        inputs=_full_inputs("d1-v2", meter_value=22, corrected=False),
        incident_revision_ids=[22],
    )

    # Day 2: versioned issue whose latest version omits every JSON key (no fallback to issue pins).
    issue_d2 = _create_issue(
        plant_a, facts_a, cap_a0, day=days[2], inputs=_full_inputs("d2-orig", meter_value=30)
    )
    _create_version(issue_d2, cap_a1, version_number=1, inputs={})

    # Day 3: unversioned empty inputs dict (all keys missing).
    _create_issue(plant_a, facts_a, cap_a0, day=days[3], inputs={})

    # Day 4: explicit JSON nulls on every top-level key.
    _create_issue(
        plant_a,
        facts_a,
        cap_a0,
        day=days[4],
        inputs={
            "meter_state": None,
            "target_runs": None,
            "centre_runs": None,
            "daylight": None,
            "calculation": None,
            "incident_revision_ids": None,
            "meter_sha256": None,
            "age_hours_sha256": None,
            "provisional_clock": None,
        },
    )

    # Day 5: nested JSON nulls under centre_runs and provisional_clock.
    _create_issue(
        plant_a,
        facts_a,
        cap_a0,
        day=days[5],
        inputs={"centre_runs": {"target": None}, "provisional_clock": {"applied": None}},
    )

    # Day 6: non-object nested values under centre_runs and provisional_clock.
    _create_issue(
        plant_a,
        facts_a,
        cap_a0,
        day=days[6],
        inputs={"centre_runs": ["bad"], "provisional_clock": 42},
    )

    # Day 7: falsy empty containers and False/empty string preserved verbatim.
    _create_issue(
        plant_a,
        facts_a,
        cap_a0,
        day=days[7],
        inputs={
            "meter_state": {},
            "target_runs": {},
            "centre_runs": {"target": {}},
            "daylight": [],
            "calculation": {"corrected": False},
            "incident_revision_ids": [],
            "meter_sha256": "",
            "age_hours_sha256": "",
            "provisional_clock": {"applied": []},
        },
    )

    # Day 8: tie-breaking and disqualification filters.
    # Earlier reference_at with later slot_at must lose to later reference_at.
    _create_issue(
        plant_a,
        facts_a,
        cap_a0,
        day=days[8],
        reference_at=MORNING - HOUR,
        slot_at=MORNING + 3 * HOUR,
        inputs=_full_inputs("d8-early-ref", meter_value=80),
    )
    # Same reference_at, earlier slot_at loses to later slot_at.
    _create_issue(
        plant_a,
        facts_a,
        cap_a0,
        day=days[8],
        reference_at=MORNING,
        slot_at=MORNING,
        inputs=_full_inputs("d8-morning-early-slot", meter_value=81),
    )
    _create_issue(
        plant_a,
        facts_a,
        cap_a0,
        day=days[8],
        reference_at=MORNING,
        slot_at=MORNING + HOUR,
        inputs=_full_inputs("d8-winner", meter_value=82),
    )
    # Disqualified rows with newer reference_at/slot_at must never win.
    _create_issue(
        plant_a,
        facts_a,
        cap_a0,
        day=days[8],
        reference_at=MORNING + 2 * HOUR,
        slot_at=MORNING + 4 * HOUR,
        mode="free",
        inputs=_full_inputs("d8-free", meter_value=83),
    )
    _create_issue(
        plant_a,
        facts_a,
        cap_a0,
        day=days[8],
        reference_at=MORNING + 2 * HOUR,
        slot_at=MORNING + 5 * HOUR,
        origin=MethodIssueOrigin.RETROSPECTIVE,
        inputs=_full_inputs("d8-retro", meter_value=84),
    )
    _create_issue(
        plant_a,
        facts_a,
        cap_a0,
        day=days[8],
        reference_at=MORNING + 2 * HOUR,
        slot_at=MORNING + 6 * HOUR,
        origin=MethodIssueOrigin.SHADOW,
        inputs=_full_inputs("d8-shadow", meter_value=85),
    )
    _create_issue(
        plant_a,
        facts_a,
        cap_a0,
        day=days[8],
        reference_at=MORNING + 2 * HOUR,
        slot_at=MORNING + 7 * HOUR,
        status=MethodIssueStatus.METHOD_ERROR,
        inputs=_full_inputs("d8-failed", meter_value=86),
    )
    _create_issue(
        plant_a,
        facts_a,
        cap_a0,
        day=days[8],
        reference_at=MORNING + 2 * HOUR,
        slot_at=MORNING + 8 * HOUR,
        configuration=wrong_loc_cfg,
        inputs=_full_inputs("d8-wrong-loc", meter_value=87),
    )
    _create_issue(
        plant_a,
        facts_a,
        cap_a0,
        day=days[8],
        reference_at=MORNING + 2 * HOUR,
        slot_at=MORNING + 9 * HOUR,
        configuration=wrong_basis_cfg,
        inputs=_full_inputs("d8-wrong-basis", meter_value=88),
    )

    # Day 9: no valid morning row (only disqualified morning rows + a valid non-morning row).
    _create_issue(
        plant_a,
        facts_a,
        cap_a0,
        day=days[9],
        reference_at=MORNING,
        slot_at=MORNING,
        mode="free",
        inputs=_full_inputs("d9-free-morning", meter_value=90),
    )
    _create_issue(
        plant_a,
        facts_a,
        cap_a0,
        day=days[9],
        reference_at=MORNING,
        slot_at=MORNING + timedelta(minutes=1),
        configuration=wrong_basis_cfg,
        inputs=_full_inputs("d9-basis-morning", meter_value=91),
    )
    _create_issue(
        plant_a,
        facts_a,
        cap_a0,
        day=days[9],
        reference_at=MORNING + HOUR,
        slot_at=MORNING + HOUR,
        inputs=_full_inputs("d9-later-only", meter_value=92),
    )

    # Day 10: valid morning row on matching older config revision + later refresh wins.
    _create_issue(
        plant_a,
        facts_a,
        cap_a0,
        day=days[10],
        reference_at=MORNING,
        slot_at=MORNING,
        configuration=same_loc_basis_cfg,
        inputs=_full_inputs("d10-morning", meter_value=100),
    )
    _create_issue(
        plant_a,
        facts_a,
        cap_a1,
        day=days[10],
        reference_at=MORNING + 2 * HOUR,
        slot_at=MORNING + 2 * HOUR,
        inputs=_full_inputs("d10-refresh", meter_value=101),
    )

    # Separate tenant plant_b on day 0 with distinct values.
    _create_issue(
        plant_b, facts_b, cap_b, day=days[0], inputs=_full_inputs("tenant-b", meter_value=500)
    )

    all_plants = [plant_a.pk, plant_b.pk, plant_no_cfg.pk]
    for morning in (None, MORNING):
        got = newest_shown_issues(all_plants, days, morning=morning)
        expected = _reference_newest_shown_issues(all_plants, days, morning=morning)
        assert got == expected
        assert list(got.keys()) == list(expected.keys())

    # Key behavioral assertions directly on returned Shown objects.
    with_morning = newest_shown_issues(all_plants, days, morning=MORNING)
    without_morning = newest_shown_issues(all_plants, days, morning=None)

    # Plant with current_configuration=None is excluded.
    assert (plant_no_cfg.pk, days[0]) not in without_morning

    # Extra unprojected keys never leak out of inputs.
    assert "weather_ids" not in with_morning[(plant_a.pk, days[0])].inputs
    assert set(with_morning[(plant_a.pk, days[0])].inputs["centre_runs"]) == {"target"}
    assert set(with_morning[(plant_a.pk, days[0])].inputs["provisional_clock"]) == {
        "applied",
        "mapping",
        "days",
    }

    # Versioned day 1: meter_state from issue (20), pins and capacity from v2 (22, cap_a2).
    d1 = with_morning[(plant_a.pk, days[1])]
    assert d1.inputs["meter_state"] == {"2026-11-26": 20}
    assert d1.inputs["capacity_id"] == cap_a2.pk
    assert d1.inputs["calculation"] == {"corrected": False, "tag": "d1-v2"}
    assert d1.inputs["meter_sha256"] == "d1-v2-meter"
    assert d1.inputs["age_hours_sha256"] == "d1-v2-age"

    # Sparse versioned day 2: meter_state from issue (30), version pins NULL (no fallback).
    d2 = with_morning[(plant_a.pk, days[2])]
    assert d2.inputs["meter_state"] == {"2026-11-26": 30}
    assert d2.inputs["capacity_id"] == cap_a1.pk
    assert d2.inputs["target_runs"] is None
    assert d2.inputs["centre_runs"] == {"target": None}
    assert d2.inputs["daylight"] is None
    assert d2.inputs["calculation"] is None
    assert d2.inputs["incident_revision_ids"] is None
    assert d2.inputs["meter_sha256"] is None
    assert d2.inputs["age_hours_sha256"] is None
    assert d2.inputs["provisional_clock"] == NO_CLOCK

    # Falsy empty containers on day 7 preserved verbatim.
    d7 = with_morning[(plant_a.pk, days[7])]
    assert d7.inputs["meter_state"] == {}
    assert d7.inputs["target_runs"] == {}
    assert d7.inputs["centre_runs"] == {"target": {}}
    assert d7.inputs["daylight"] == []
    assert d7.inputs["calculation"] == {"corrected": False}
    assert d7.inputs["incident_revision_ids"] == []
    assert d7.inputs["meter_sha256"] == ""
    assert d7.inputs["age_hours_sha256"] == ""
    assert d7.inputs["provisional_clock"] == NO_CLOCK | {"applied": []}

    # Day 8 winner is d8-winner (82); day 9 excluded with morning, included without morning.
    assert with_morning[(plant_a.pk, days[8])].inputs["meter_sha256"] == "d8-winner-meter"
    assert (plant_a.pk, days[9]) not in with_morning
    assert without_morning[(plant_a.pk, days[9])].inputs["meter_sha256"] == "d9-later-only-meter"
    assert with_morning[(plant_a.pk, days[10])].reference == MORNING + 2 * HOUR
    assert with_morning[(plant_a.pk, days[10])].inputs["meter_sha256"] == "d10-refresh-meter"

    # Tenant / plant scoping isolates plant_a and plant_b strictly.
    only_a = newest_shown_issues([plant_a.pk], days, morning=MORNING)
    only_b = newest_shown_issues([plant_b.pk], days, morning=MORNING)
    assert all(pk == plant_a.pk for pk, _ in only_a)
    assert list(only_b.keys()) == [(plant_b.pk, days[0])]
    assert only_b[(plant_b.pk, days[0])].inputs["meter_sha256"] == "tenant-b-meter"


def test_newest_shown_issues_handles_non_object_root_inputs_and_preserves_night_rank(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system_a, plant_a = make_plant(monkeypatch, label="nsi-bad-a")
    facts_a = enroll(system_a, plant_a, monkeypatch)
    cap_a0 = capacity_of(plant_a)
    cap_a1 = enrol_capacity(plant_a, system_a.admin, MORNING + timedelta(minutes=10))

    system_b, plant_b = make_plant(monkeypatch, label="nsi-bad-b")
    facts_b = enroll(system_b, plant_b, monkeypatch)
    cap_b = capacity_of(plant_b)

    malformed_values: tuple[Any, ...] = (
        [],
        [{"meter_state": {"2026-11-26": 77}, "target_runs": {"icon_global": {"id": 1}}}],
        Value(None, JSONField()),
        False,
        42,
        "scalar",
    )
    days: list[date] = []

    # Unversioned rows with every non-object JSONB root type.
    for index, raw_value in enumerate(malformed_values):
        day = BASE_DAY + index * DAY
        days.append(day)
        _create_issue(plant_a, facts_a, cap_a0, day=day, inputs=raw_value)

    # Versioned rows where the latest version has non-object inputs while the original is valid:
    # meter_state must still come from the original issue, capacity_id from the version, pins None.
    base_offset = len(malformed_values)
    for index, raw_value in enumerate(malformed_values):
        day = BASE_DAY + (base_offset + index) * DAY
        days.append(day)
        issue = _create_issue(
            plant_a,
            facts_a,
            cap_a0,
            day=day,
            inputs=_full_inputs(f"valid-orig-{index}", meter_value=200 + index),
        )
        _create_version(issue, cap_a1, version_number=1, inputs=raw_value)

    # Valid version on top of a malformed original issue: meter_state is None, version pins win.
    mixed_day = BASE_DAY + (2 * len(malformed_values)) * DAY
    days.append(mixed_day)
    mixed_issue = _create_issue(plant_a, facts_a, cap_a0, day=mixed_day, inputs=[])
    _create_version(
        mixed_issue,
        cap_a1,
        version_number=1,
        inputs=_full_inputs("valid-ver-over-bad-orig", meter_value=300),
    )

    for morning in (None, MORNING):
        got = newest_shown_issues([plant_a.pk], days, morning=morning)
        expected = _reference_newest_shown_issues([plant_a.pk], days, morning=morning)
        assert got == expected
        assert list(got.keys()) == list(expected.keys())

    # Spot-check versioned-over-valid and valid-over-malformed boundaries directly.
    shown_all = newest_shown_issues([plant_a.pk], days, morning=MORNING)
    for index in range(len(malformed_values)):
        unversioned = shown_all[(plant_a.pk, days[index])]
        assert unversioned.inputs["meter_state"] is None
        assert unversioned.inputs["target_runs"] is None
        assert unversioned.inputs["centre_runs"] == {"target": None}
        assert unversioned.inputs["provisional_clock"] == NO_CLOCK
        assert unversioned.inputs["capacity_id"] == cap_a0.pk

        malformed_ver = shown_all[(plant_a.pk, days[base_offset + index])]
        assert malformed_ver.inputs["meter_state"] == {"2026-11-26": 200 + index}
        assert malformed_ver.inputs["target_runs"] is None
        assert malformed_ver.inputs["centre_runs"] == {"target": None}
        assert malformed_ver.inputs["provisional_clock"] == NO_CLOCK
        assert malformed_ver.inputs["capacity_id"] == cap_a1.pk

    mixed = shown_all[(plant_a.pk, mixed_day)]
    assert mixed.inputs["meter_state"] is None
    assert mixed.inputs["capacity_id"] == cap_a1.pk
    assert mixed.inputs["meter_sha256"] == "valid-ver-over-bad-orig-meter"

    # Two-plant _night_rank: one plant with valid daylight and one with malformed root inputs
    # must rank cleanly instead of aborting the whole batch with DataError.
    night_morning = datetime(2026, 12, 17, 5, 40, tzinfo=UTC)
    night_day = date(2026, 12, 18)
    now = datetime(2026, 12, 18, 1, 0, tzinfo=UTC)
    refresh_slot = datetime(2026, 12, 18, 0, 30, tzinfo=UTC)
    valid_night_inputs = _full_inputs("night-ok", meter_value=401)
    valid_night_inputs["daylight"] = [
        datetime(2026, 12, 18, 5, 0, tzinfo=UTC).isoformat(),
        datetime(2026, 12, 18, 6, 0, tzinfo=UTC).isoformat(),
    ]
    _create_issue(
        plant_a,
        facts_a,
        cap_a0,
        day=night_day,
        reference_at=night_morning,
        inputs=valid_night_inputs,
    )
    _create_issue(plant_b, facts_b, cap_b, day=night_day, reference_at=night_morning, inputs=[])
    for plant in (plant_a, plant_b):
        MethodSlotJob.objects.create(
            plant=plant,
            slot_at=refresh_slot,
            status=SlotStatus.PENDING,
            phase=SlotPhase.WINDOW,
            available_at=now,
        )
    ranks = dict(
        MethodSlotJob.objects.filter(plant__in=(plant_a, plant_b))
        .annotate(rank=_night_rank(night_morning, night_day, now))
        .values_list("plant_id", "rank")
    )
    assert ranks == {plant_a.pk: 1, plant_b.pk: 2}
