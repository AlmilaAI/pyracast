from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from pyracast.forecasts.models import (
    CollectionJob,
    DispatcherPhase,
    DispatcherStatus,
    ForecastResult,
    ForecastSnapshot,
)
from pyracast.plants.models import MethodIssue, Plant, PlantMethodFacts
from tests.support.domain import ProviderSystem
from tests.support.method_issues import capacity_of

NOW = datetime(2026, 11, 12, 13, tzinfo=UTC)


def dispatched(at: datetime = NOW) -> None:
    for phase in DispatcherPhase.values:
        DispatcherStatus.objects.update_or_create(
            phase=phase, defaults={"attempted_at": at, "succeeded_at": at, "last_error": ""}
        )


def weather_issue(
    plant: Plant,
    facts: PlantMethodFacts,
    at: datetime,
    *,
    refused: bool,
    offset: int = 1,
    retrospective: bool = False,
) -> MethodIssue:
    return MethodIssue.objects.create(
        plant=plant,
        capacity=capacity_of(plant),
        facts=facts,
        configuration_id=plant.current_configuration_id,
        version="open-blend-v2",
        slot_at=at,
        reference_at=at,
        target_date=at.date() + timedelta(days=offset),
        cutoff_at=at,
        issued_at=at,
        mode="paid",
        origin="retrospective" if retrospective else "live",
        status="issued" if retrospective else "too_few_members",
        payloads={} if retrospective else None,
        steps=[] if retrospective else None,
        outage_scenarios={} if retrospective else None,
        inputs={"provider_outcomes": {"access": "provider_access_denied"} if refused else {}},
    )


def recent_forecast(system: ProviderSystem, at: datetime = NOW) -> ForecastSnapshot:
    job = CollectionJob.objects.get(binding=system.binding)
    job.status = "succeeded"
    job.save(update_fields=("status",))
    snapshot = ForecastSnapshot.objects.create(
        job=job,
        binding=system.binding,
        raw_payload={},
        normalized_intervals=[],
        source_kind="forecast",
        collected_at=at,
        available_at=at,
    )
    ForecastResult.objects.create(snapshot=snapshot, payload={}, published_at=at)
    return snapshot


class _EmptyQueues:
    def queue_declare(self, queue: str, passive: bool = False) -> SimpleNamespace:
        return SimpleNamespace(method=SimpleNamespace(message_count=0, consumer_count=1))


class AnsweringBroker:
    channel = _EmptyQueues()

    def close(self) -> None:
        pass


def answering_broker(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("pyracast.background.broker.make_broker", AnsweringBroker)
