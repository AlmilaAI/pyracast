import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.state import StateApps

from pyracast.orchestration.models import DispatcherPhase, DispatcherStatus
from tests.support.domain import NOW

pytestmark = pytest.mark.django_db(transaction=True)

BEFORE = [("forecasts", "0014_remove_calibration_phase")]
AFTER = [("forecasts", "0015_remove_collection_phase")]


def migrate(target: list[tuple[str, str]]) -> StateApps:
    MigrationExecutor(connection).migrate(target)
    return MigrationExecutor(connection).loader.project_state(target).apps


def test_only_the_state_of_the_removed_collection_phase_is_forgotten() -> None:
    DispatcherStatus.objects.all().delete()
    leaves = MigrationExecutor(connection).loader.graph.leaf_nodes()
    try:
        states = migrate(BEFORE).get_model("forecasts", "DispatcherStatus").objects
        for phase in ("collection", *DispatcherPhase.values):
            states.create(phase=phase, attempted_at=NOW, succeeded_at=NOW, published=3)
        migrate(AFTER)
    finally:
        migrate(leaves)

    kept = DispatcherStatus.objects.values_list("phase", "succeeded_at", "published")
    assert set(kept) == {(phase, NOW, 3) for phase in DispatcherPhase.values}
# Run once beside this change.
