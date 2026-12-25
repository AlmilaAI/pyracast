from datetime import timedelta
from typing import Any

import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.state import StateApps

from tests.support.domain import NOW
from tests.support.plant_operations import make_plant

pytestmark = pytest.mark.django_db(transaction=True)

HOUR = timedelta(hours=1)
BEFORE = [("incidents", "0016_stop_decision")]
AFTER = [("incidents", "0018_drop_seasonal_reference_reason")]
BASELINE = {"factor": 0.8, "windows": [{"day": "2026-05-01", "ratio": 0.8}]}


def migrate(target: list[tuple[str, str]]) -> StateApps:
    executor = MigrationExecutor(connection)
    executor.migrate(target)
    return MigrationExecutor(connection).loader.project_state(target).apps


def card(apps: StateApps, plant_id: int, kind: str, **changes: Any) -> int:
    start = NOW - 48 * HOUR
    row: dict[str, Any] = {
        "plant_id": plant_id,
        "kind": kind,
        "status": "ongoing",
        "priority": "yellow",
        "starts_at": start,
        "observed_through": start + HOUR,
        "actual_mwh": 1,
        "expected_mwh": 2,
        "severity": 0.5,
        "evidence": {"reference_source": "dwd_mtg_open_meteo"},
        "evidence_start": start,
        "evidence_end": start + HOUR,
        "evaluated_at": NOW,
        "algorithm_version": "frozen-reference-derating-v1",
        "tracked_from": start,
        "tracked_through": start + HOUR,
        **changes,
    }
    pk: int = apps.get_model("incidents", "OutageCandidate").objects.create(**row).pk
    return pk


def scan(apps: StateApps, plant: Any, reason: str, **detector: Any) -> int:
    row = {
        "plant_id": plant.pk,
        "configuration_id": plant.current_configuration_id,
        "next_scan_at": NOW + HOUR,
        "processed_through": NOW.date(),
        "data_status": "available",
        "checkpoint": {
            "meter_identity": None,
            "detector": {"seed": [], "baseline": BASELINE, **detector},
        },
        "reference_unresolved_reason": reason,
        "reference_unresolved_configuration_id": plant.current_configuration_id,
        "reference_unresolved_models": {"dwd_mtg_open_meteo": "horizontal"},
        "reference_unresolved_at": NOW,
    }
    pk: int = apps.get_model("incidents", "OutageDetectionScan").objects.create(**row).pk
    return pk


def test_only_unanswered_partial_loss_cards_are_withdrawn_and_only_rule_state_is_forgotten(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, first = make_plant(monkeypatch, label="first")
    _, second = make_plant(monkeypatch, label="second")
    leaves = MigrationExecutor(connection).loader.graph.leaf_nodes()
    try:
        old = migrate(BEFORE)
        withdrawn = {card(old, plant.pk, "persistent_derating") for plant in (first, second)}
        withdrawn_earlier = card(old, first.pk, "persistent_derating", retired_at=NOW - HOUR)
        answered = card(
            old,
            first.pk,
            "persistent_derating",
            review_status="rejected",
            decision_reason="Clouds",
            reviewed_at=NOW,
            reviewed_by_id=system.member.pk,
        )
        stops = {
            card(old, plant.pk, kind)
            for plant in (first, second)
            for kind in ("short_stop", "full_stop")
        }
        seasonal = scan(
            old,
            first,
            "single_source_seasonal_refused",
            onset=[{"day": "2026-05-02"}],
            active={"start": "2026-05-02T09:00:00+00:00"},
            recovery=[],
            healthy_through=None,
        )
        inaccurate = scan(old, second, "single_source_accuracy_refused")
        cards = old.get_model("incidents", "OutageCandidate").objects
        scans = old.get_model("incidents", "OutageDetectionScan").objects
        cards_before = {row["id"]: row for row in cards.values()}
        scans_before = {row["id"]: row for row in scans.values()}
        new = migrate(AFTER)
        cards = new.get_model("incidents", "OutageCandidate").objects
        scans = new.get_model("incidents", "OutageDetectionScan").objects
        cards_after = {row["id"]: row for row in cards.values()}
        scans_after = {row["id"]: row for row in scans.values()}
    finally:
        migrate(leaves)

    assert {pk for pk, row in cards_after.items() if row != cards_before[pk]} == withdrawn
    for pk in withdrawn:
        retired_at = cards_after[pk]["retired_at"]
        assert retired_at is not None
        assert cards_after[pk] == cards_before[pk] | {"retired_at": retired_at}
    assert cards_after.keys() == withdrawn | {withdrawn_earlier, answered} | stops

    assert scans_after[inaccurate] == scans_before[inaccurate]
    assert scans_after[seasonal] == scans_before[seasonal] | {
        "checkpoint": {"meter_identity": None, "detector": {"seed": [], "baseline": BASELINE}},
        "reference_unresolved_reason": "",
        "reference_unresolved_configuration_id": None,
        "reference_unresolved_models": {},
        "reference_unresolved_at": None,
    }
