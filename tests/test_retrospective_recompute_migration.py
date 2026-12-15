import pytest
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor

from pyracast.db import violated_constraint
from pyracast.method_forecasts.models import RetrospectiveRequest, RetrospectiveUnit
from tests.support.method_issues import capacity_of
from tests.support.migrations import forward, historical_rows, historical_state, migrate
from tests.support.retrospective import DAY, NOW, SLOT, TIMES, retrospective_plant

pytestmark = pytest.mark.django_db(transaction=True)
PREVIOUS = ("method_forecasts", "0009_layout_refusal_reasons")
NEXT = ("method_forecasts", "0010_retrospective_replacements")


def test_upgrade_preserves_manual_requests_and_refuses_lossy_rollback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert NEXT in MigrationExecutor(connection).loader.graph.nodes
    system, plant, facts = retrospective_plant(monkeypatch)
    migrate(PREVIOUS)
    try:
        state = historical_state(PREVIOUS)
        request = historical_rows(state, RetrospectiveRequest).create(
            actor_id=system.admin.pk,
            plant_id=plant.pk,
            capacity_id=capacity_of(plant).pk,
            facts_id=facts.pk,
            first_day=DAY,
            last_day=DAY,
            times=list(TIMES),
            created_at=NOW,
        )
        unit = historical_rows(state, RetrospectiveUnit).create(
            request_id=request.pk, target_date=DAY, slot_at=SLOT, available_at=NOW
        )
        migrate(NEXT)
        requests = RetrospectiveRequest.objects.filter(pk=request.pk)
        units = RetrospectiveUnit.objects.filter(pk=unit.pk)
        assert requests.values_list("origin", "actor_id").get() == ("manual", system.admin.pk)
        assert units.values_list("replaces_issue_id", "replacement_key").get() == (None, "")
        for constraint, changes in (
            ("retrospectiverequest_origin_chk", {"origin": "other"}),
            ("retrospectiverequest_origin_actor_chk", {"actor_id": None}),
            ("retrospectiveunit_replacement_chk", {"replaces_issue_id": 1}),
            (
                "retrospectiveunit_replacement_chk",
                {"replaces_issue_id": 0, "replacement_key": "a" * 64},
            ),
            (
                "retrospectiveunit_replacement_chk",
                {"replaces_issue_id": 1, "replacement_key": "g" * 64},
            ),
            (
                "retrospectiveunit_outcome_kind_chk",
                {"status": "done", "outcome": "replaced", "finished_at": NOW},
            ),
            (
                "retrospectiveunit_reason_chk",
                {
                    "status": "done",
                    "outcome": "not_computed",
                    "reason": "other",
                    "finished_at": NOW,
                },
            ),
        ):
            rows = requests if constraint.startswith("retrospectiverequest") else units
            with pytest.raises(IntegrityError) as error, transaction.atomic():
                rows.update(**changes)
            assert violated_constraint(error.value) == constraint
        requests.update(origin="automatic", actor_id=None)
        with pytest.raises(RuntimeError, match="Cannot reverse"):
            migrate(PREVIOUS)
        requests.update(origin="manual", actor_id=system.admin.pk)
        units.update(replaces_issue_id=1, replacement_key="a" * 64)
        with pytest.raises(RuntimeError, match="Cannot reverse"):
            migrate(PREVIOUS)
        units.update(replaces_issue_id=None, replacement_key="")
        migrate(PREVIOUS)
        assert historical_rows(state, RetrospectiveUnit).filter(pk=unit.pk).exists()
    finally:
        forward()
