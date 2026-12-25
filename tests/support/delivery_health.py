from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from pyracast.forecasts.models import (
    DispatcherPhase,
    DispatcherStatus,
)
from pyracast.orchestration.delivery_health import DISPATCH_LAG, Window, check, listed
from pyracast.plants.models import MethodIssue, Plant, PlantMethodFacts
from tests.support.method_issues import capacity_of

NOW = datetime(2026, 11, 12, 13, tzinfo=UTC)


def dispatched(at: datetime = NOW) -> None:
    for phase in DispatcherPhase.values:
        DispatcherStatus.objects.update_or_create(
            phase=phase, defaults={"attempted_at": at, "succeeded_at": at, "last_error": ""}
        )


def health_count(key: str, now: datetime, lag: timedelta = DISPATCH_LAG) -> int:
    """One count of the health report, read alone: the whole report counts everything else too."""
    return listed(check(key), Window(now, lag)).count()


def weather_issue(plant: Plant, facts: PlantMethodFacts, at: datetime) -> MethodIssue:
    return MethodIssue.objects.create(
        plant=plant,
        capacity=capacity_of(plant),
        facts=facts,
        configuration_id=plant.current_configuration_id,
        version="open-blend-v2",
        slot_at=at,
        reference_at=at,
        target_date=at.date() + timedelta(days=1),
        cutoff_at=at,
        issued_at=at,
        mode="paid",
        origin="live",
        status="too_few_members",
        inputs={"provider_outcomes": {}},
    )


class _EmptyQueues:
    def queue_declare(self, queue: str, passive: bool = False) -> SimpleNamespace:
        return SimpleNamespace(method=SimpleNamespace(message_count=0, consumer_count=1))


class AnsweringBroker:
    channel = _EmptyQueues()

    def close(self) -> None:
        pass


def answering_broker(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("pyracast.background.broker.make_broker", AnsweringBroker)
