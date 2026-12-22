from collections.abc import Callable, Mapping
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from django.db import OperationalError, connection
from dramatiq import Actor
from dramatiq.brokers.stub import StubBroker

from pyracast.background import actor as actor_module
from pyracast.background.actor import job_actor
from pyracast.background.deadlines import ACTORS, DRAIN, LEASE, STOP_GRACE, TIME_LIMIT, ActorBound
from pyracast.background.failures import ItemsFailedError, PhaseOutcome
from pyracast.forecasts.models import DispatcherPhase
from pyracast.method_forecasts.background_admission import BackgroundKind
from pyracast.orchestration import dispatcher, kinds
from pyracast.orchestration.kinds import KINDS, QUEUES, WORKER_QUEUES, register_actors
from tests.support.domain import NOW


@pytest.mark.parametrize("name", ["refresh_market_directory", "acquire_meter_period"])
def test_directory_checks_run_on_the_meter_queue_with_a_bounded_lease(name: str) -> None:
    actors = register_actors(StubBroker())

    assert name in actors
    assert actors[name].queue_name == "epias"
    assert actors[name].options["max_retries"] == 0
    limit = ACTORS[name].time_limit
    assert limit is not None
    assert actors[name].options["time_limit"] == limit.total_seconds() * 1000
    assert ACTORS[name].longest_run <= ACTORS[name].lease


def test_each_job_kind_has_one_actor_on_its_queue_that_dramatiq_never_retries() -> None:
    actors = register_actors(StubBroker())

    assert len(actors) == 22
    assert actors["collect_morning_weather"].queue_name == "method"
    assert ACTORS["collect_morning_weather"] == ActorBound(LEASE, TIME_LIMIT)
    assert set(actors) == {kind.actor for kind in KINDS} == set(ACTORS)
    for kind in KINDS:
        assert actors[kind.actor].queue_name == kind.queue
        assert actors[kind.actor].options["max_retries"] == 0
    assert set(QUEUES) == {kind.queue for kind in KINDS}
    assert set(WORKER_QUEUES) == set(QUEUES) - {kinds.MAIL_QUEUE}
    assert (
        kinds.METERING.queue
        == kinds.OFFICIAL_PUBLICATION.queue
        == kinds.OFFICIAL_SCHEDULE.queue
        == kinds.OFFICIAL_SCHEDULE_DISCOVERY.queue
        == "epias"
    )
    assert kinds.OUTAGE_DETECTION.queue == kinds.OUTAGE_SHADOW.queue == "outages"


def test_weather_history_uses_the_bounded_retrospective_worker() -> None:
    actors = register_actors(StubBroker())

    assert (timedelta(seconds=600), timedelta(seconds=660)) == (DRAIN, STOP_GRACE)
    assert actors["import_production_history"].queue_name == "retrospective"
    assert ACTORS["import_production_history"] == ActorBound(LEASE, TIME_LIMIT)
    assert "deliver_weather_feed" in actors
    actor = actors["deliver_weather_feed"]
    assert actor.queue_name == "retrospective"
    assert actor.options["max_retries"] == 0
    assert actor.options["time_limit"] == 210_000
    assert ACTORS["deliver_weather_feed"] == ActorBound(LEASE, TIME_LIMIT)


def test_the_dispatcher_routes_actors_through_their_stored_phases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    received: dict[str, list[str]] = {}

    def publisher(name: str, result: object) -> Callable[..., object]:
        def publish(*actors: object, **_kwargs: object) -> object:
            received[name] = [actor.actor_name for actor in actors if isinstance(actor, Actor)]
            return result

        return publish

    def publish_background(
        actors: Mapping[BackgroundKind, Actor[[int], None]], **_kwargs: object
    ) -> int:
        assert set(actors) == set(BackgroundKind)
        received["dispatch_background"] = [actors[kind].actor_name for kind in BackgroundKind]
        return 1

    def publish_market(actors: Mapping[str, Actor[[int], None]], **_kwargs: object) -> int:
        received["dispatch_epias"] = [actor.actor_name for actor in actors.values()]
        return 0

    monkeypatch.setattr(dispatcher, "dispatch_epias", publish_market)
    for name, result in (
        ("dispatch_notifications", 0),
        ("dispatch_collections", PhaseOutcome(published=0)),
        ("dispatch_revalidations", 0),
        ("dispatch_method_issues", PhaseOutcome(published=0)),
        ("dispatch_forward_forecast_updates", 0),
        ("dispatch_stop_judgements", 0),
        ("dispatch_outage_detection", 0),
        ("dispatch_outage_shadow", 0),
        ("dispatch_calibrations", 0),
    ):
        monkeypatch.setattr(dispatcher, name, publisher(name, result))
    monkeypatch.setattr(dispatcher, "reconcile", publisher("reconcile", PhaseOutcome()))
    monkeypatch.setattr(dispatcher, "dispatch_background", publish_background)
    for step in ("purge_expired", "warn_before_purge"):
        monkeypatch.setattr(dispatcher, step, MagicMock())
    monkeypatch.setattr(dispatcher, "RETENTION", ())
    actors = register_actors(StubBroker())

    phases = dispatcher.phases(actors, NOW)
    assert [name for name, _operation in phases] == [
        "method",
        "notifications",
        "collection",
        "calibration",
        "retention",
        "metering",
        "reconcile",
        "background",
        "outage_detection",
    ]
    assert {name for name, _operation in phases} == set(DispatcherPhase.values)
    outcomes = {name: operation() for name, operation in phases}
    assert outcomes["metering"] == PhaseOutcome(published=0)
    assert outcomes["reconcile"] == PhaseOutcome()
    assert outcomes["background"] == PhaseOutcome(published=1)
    assert received == {
        "dispatch_method_issues": ["collect_morning_weather", "issue_method_forecast"],
        "dispatch_notifications": ["send_forecast_reminder", "send_outbound_mail"],
        "dispatch_collections": ["collect_forecast"],
        "dispatch_revalidations": ["revalidate_provider_account"],
        "dispatch_calibrations": ["calibrate_plant"],
        "dispatch_epias": [
            "collect_epias",
            "acquire_meter_period",
            "refresh_market_directory",
            "collect_first_kgup",
            "collect_official_publication",
            "discover_first_kgup",
            "collect_market_price",
        ],
        "reconcile": [],
        "dispatch_forward_forecast_updates": ["update_forecast_forward"],
        "dispatch_background": [
            "import_production_history",
            "deliver_weather_feed",
            "acquire_meter_period",
            "update_forecast_background",
            "compute_retrospective_unit",
        ],
        "dispatch_stop_judgements": ["judge_stops"],
        "dispatch_outage_detection": ["detect_outages"],
        "dispatch_outage_shadow": ["evaluate_outage_shadow"],
    }


@pytest.mark.django_db(transaction=True)
def test_kgup_dispatch_failure_preserves_production_publications(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    actors = register_actors(StubBroker())
    monkeypatch.setattr(dispatcher, "reconcile_market_directory", MagicMock())
    nightly = MagicMock()
    monkeypatch.setattr(dispatcher, "enqueue_due_epias_jobs", nightly)
    for name in ("reconcile_production", "expire_meter_jobs"):
        monkeypatch.setattr(dispatcher, name, MagicMock())
    monkeypatch.setattr(
        dispatcher, "enqueue_official_schedule_jobs", MagicMock(side_effect=ItemsFailedError(2))
    )
    discovery = MagicMock()
    monkeypatch.setattr(dispatcher, "enqueue_discovery", discovery)
    monkeypatch.setattr(dispatcher, "pending_epias_ids", lambda *args, **kwargs: [])
    monkeypatch.setattr(
        dispatcher, "reserve", lambda now, **kwargs: (kinds.METER_ACQUISITION.actor, 42)
    )
    monkeypatch.setattr(dispatcher, "close_old_connections", MagicMock())
    metering = dict(dispatcher.phases(actors, NOW))["metering"]
    with pytest.raises(ItemsFailedError) as failed:
        metering()
    assert (failed.value.count, failed.value.published) == (2, 1)
    nightly.assert_called_once_with(now=NOW, turn=None)
    discovery.assert_called_once_with(NOW)


@pytest.mark.django_db(transaction=True)
def test_an_unexpected_market_scheduler_failure_allows_busy_phases_to_finish(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    actors = register_actors(StubBroker())
    monkeypatch.setattr(
        dispatcher, "reconcile_production", MagicMock(side_effect=RuntimeError("stale connection"))
    )
    for name in ("enqueue_due_epias_jobs", "enqueue_official_schedule_jobs", "enqueue_discovery"):
        monkeypatch.setattr(dispatcher, name, MagicMock())
    monkeypatch.setattr(dispatcher, "reconcile_market_directory", MagicMock())
    expiry = MagicMock()
    monkeypatch.setattr(dispatcher, "expire_meter_jobs", expiry)
    monkeypatch.setattr(dispatcher, "close_old_connections", MagicMock())
    monkeypatch.setattr(dispatcher, "pending_epias_ids", lambda *args, **kwargs: [])
    monkeypatch.setattr(
        dispatcher, "reserve", lambda now, **kwargs: (kinds.METER_ACQUISITION.actor, 42)
    )
    with pytest.raises(ItemsFailedError) as failed:
        dispatcher.dispatch_epias(actors, now=NOW)
    expiry.assert_called_once_with(NOW)
    assert (failed.value.count, failed.value.published) == (1, 1)


def test_every_job_starts_without_a_stale_connection_and_leaves_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    monkeypatch.setattr(
        actor_module, "close_old_connections", lambda: calls.append("close_old_connections")
    )
    monkeypatch.setattr(
        actor_module, "connections", SimpleNamespace(close_all=lambda: calls.append("close_all"))
    )
    actor = job_actor(StubBroker(), "collect_forecast", "default", lambda _job: calls.append("job"))

    actor.fn(7)

    assert calls == ["close_old_connections", "job", "close_all"]


@pytest.mark.django_db(transaction=True)
def test_a_method_job_after_a_database_error_starts_on_a_usable_connection() -> None:
    with pytest.raises(OperationalError), connection.cursor() as cursor:
        cursor.execute("SELECT pg_terminate_backend(pg_backend_pid())")
    assert connection.errors_occurred
    assert connection.connection is not None
    assert connection.connection.closed

    register_actors(StubBroker())["issue_method_forecast"].fn(-1)
