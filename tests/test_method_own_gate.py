from datetime import datetime, timedelta
from uuid import uuid4

import pytest
from django.conf import LazySettings
from django.db import connection
from django.db.models import F
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from dramatiq import Message
from dramatiq.brokers.stub import StubBroker

from pyracast.accounts.authorization import Member
from pyracast.forecasts.models import CollectionJob
from pyracast.method_forecasts.models import MethodSlotJob
from pyracast.method_forecasts.runtime import Scope, _claim, deliver_method_issue
from pyracast.method_forecasts.scheduler import dispatch_method_issues
from pyracast.orchestration.kinds import METHOD_ISSUE, MORNING_WEATHER, register_actors
from pyracast.plants.models import MethodIssue
from pyracast.regions.models import Region
from pyracast.trash import trash_region
from tests.support.domain import NOW
from tests.support.method_issues import (
    SLOT,
    enroll,
    fake_version,
    neutral_plant,
    pending_slot,
    recorded_access,
    weather_transport,
)
from tests.support.morning import weather
from tests.support.provider_rows import with_provider_rows
from tests.support.trash_operations import provider_sibling_plant

pytestmark = pytest.mark.django_db(transaction=True)

MORNING = SLOT.replace(hour=5, minute=40)
EARLY = SLOT - timedelta(hours=1)
FIVE_SECONDS = timedelta(seconds=5)


@pytest.fixture
def worker(monkeypatch: pytest.MonkeyPatch, settings: LazySettings) -> None:
    recorded_access(monkeypatch, settings)
    weather_transport(monkeypatch, weather)
    fake_version(monkeypatch)


@pytest.mark.parametrize(
    "fault",
    ["disabled", "unauthorized", "rotated", "quota-one", "quota-two", "refused", "blocked"],
)
def test_forecasts_issue_once_in_the_morning_during_provider_faults(
    monkeypatch: pytest.MonkeyPatch, worker: None, fault: str
) -> None:
    system, plant = neutral_plant(monkeypatch)
    system = with_provider_rows(system)
    enroll(system, plant, monkeypatch)
    account = system.account
    changes: dict[str, dict[str, object]] = {
        "disabled": {"enabled": False},
        "unauthorized": {"authorized_at": None},
        "rotated": {"credential_revision": account.credential_revision + 1},
        "quota-one": {"daily_quota": 1},
        "quota-two": {"daily_quota": 2},
        "refused": {"authentication_failed_revision": account.credential_revision},
        "blocked": {"request_blocked_until": SLOT + timedelta(days=1)},
    }
    type(account).objects.filter(pk=account.pk).update(**changes[fault])
    broker = StubBroker()
    actors = register_actors(broker)
    point_actor, actor = actors[MORNING_WEATHER.actor], actors[METHOD_ISSUE.actor]

    now = MORNING + FIVE_SECONDS
    monkeypatch.setattr(timezone, "now", lambda: now)
    assert dispatch_method_issues(point_actor, actor, now).published == 2
    assert list(MethodSlotJob.objects.filter(plant=plant).values_list("slot_at", flat=True)) == [
        MORNING
    ]
    job = MethodSlotJob.objects.get(plant=plant, slot_at=MORNING)
    assert (
        Message.decode(broker.queues[actor.queue_name].get_nowait()).actor_name
        == MORNING_WEATHER.actor
    )
    assert Message.decode(broker.queues[actor.queue_name].get_nowait()).args == (job.pk,)
    deliver_method_issue(job.pk)
    job.refresh_from_db()
    assert job.status == "succeeded"
    assert list(
        MethodIssue.objects.filter(plant=plant, slot_at=MORNING)
        .order_by("target_date")
        .values_list("target_date", "status")
    ) == [(MORNING.date() + timedelta(days=day), "issued") for day in range(3)]
    for saved_slot in (EARLY, SLOT):
        dispatch_method_issues(point_actor, actor, saved_slot + FIVE_SECONDS)
    assert not MethodSlotJob.objects.filter(plant=plant, slot_at__in=(EARLY, SLOT)).exists()


@pytest.mark.parametrize(
    ("status", "lease_minutes"),
    [
        ("pending", None),
        ("running", 5),
        ("running", -1),
        ("retry", None),
        ("succeeded", None),
        ("failed", None),
        ("stale", None),
        (None, None),
    ],
    ids=["pending", "running", "expired", "retry", "succeeded", "failed", "stale", "absent"],
)
def test_method_publication_is_independent_of_same_slot_collection(
    monkeypatch: pytest.MonkeyPatch, status: str | None, lease_minutes: int | None
) -> None:
    system, plant = neutral_plant(monkeypatch)
    system = with_provider_rows(system)
    enroll(system, plant, monkeypatch)
    monkeypatch.setattr(timezone, "now", lambda: MORNING + FIVE_SECONDS)
    if status is not None:
        CollectionJob.objects.create(
            binding=system.binding,
            endpoint="forecasts",
            scheduled_for=MORNING,
            available_at=MORNING,
            target_date=MORNING.date() + timedelta(days=1),
            status=status,
            lease_token=None if lease_minutes is None else uuid4(),
            lease_expires_at=None
            if lease_minutes is None
            else MORNING + timedelta(minutes=lease_minutes),
        )
    broker = StubBroker()
    actors = register_actors(broker)
    point_actor, actor = actors[MORNING_WEATHER.actor], actors[METHOD_ISSUE.actor]
    assert dispatch_method_issues(point_actor, actor, MORNING + FIVE_SECONDS).published == 2
    job = MethodSlotJob.objects.get(plant=plant, slot_at=MORNING)
    assert (
        Message.decode(broker.queues[actor.queue_name].get_nowait()).actor_name
        == MORNING_WEATHER.actor
    )
    assert Message.decode(broker.queues[actor.queue_name].get_nowait()).args == (job.pk,)
    assert broker.queues[actor.queue_name].empty()


@pytest.mark.parametrize(
    "state", ["eligible", "pending", "suspended", "moved", "trashed", "unqualified", "unenrolled"]
)
def test_only_enrolled_plants_with_current_approval_in_qualified_zones_get_jobs(
    monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    system, plant = neutral_plant(monkeypatch)
    if state != "unenrolled":
        enroll(system, plant, monkeypatch)
    regions = Region.objects.filter(pk=system.region.pk)
    if state in {"pending", "suspended"}:
        regions.update(status=state)
    elif state == "moved":
        regions.update(revision=F("revision") + 1)
    elif state == "trashed":
        trash_region(Member(system.member), system.tenant.pk, system.region.pk)
    elif state == "unqualified":
        regions.update(timezone="Europe/Berlin")
    now = MORNING + FIVE_SECONDS
    monkeypatch.setattr(timezone, "now", lambda: now)
    actors = register_actors(StubBroker())
    point_actor, actor = actors[MORNING_WEATHER.actor], actors[METHOD_ISSUE.actor]
    assert dispatch_method_issues(point_actor, actor, now).published == int(
        state != "unenrolled"
    ) + int(state == "eligible")
    assert list(MethodSlotJob.objects.values_list("plant_id", "slot_at")) == (
        [(plant.pk, MORNING)] if state == "eligible" else []
    )


@pytest.mark.parametrize(
    ("change", "slot"),
    [
        ("moved", MORNING),
        ("unqualified", MORNING),
        ("current", MORNING),
        ("off-clock", EARLY),
        ("off-clock", SLOT),
    ],
    ids=["moved", "unqualified", "current", "05:50", "06:50"],
)
def test_claim_rechecks_approval_and_the_morning_clock(
    monkeypatch: pytest.MonkeyPatch, worker: None, change: str, slot: datetime
) -> None:
    system, plant = neutral_plant(monkeypatch)
    enroll(system, plant, monkeypatch)
    now = slot + FIVE_SECONDS
    monkeypatch.setattr(timezone, "now", lambda: now)
    job = pending_slot(plant, slot)
    if change == "moved":
        Region.objects.filter(pk=system.region.pk).update(revision=F("revision") + 1)
    elif change == "unqualified":
        Region.objects.filter(pk=system.region.pk).update(timezone="Europe/Berlin")

    deliver_method_issue(job.pk)
    job.refresh_from_db()
    if change == "current":
        assert (job.status, job.last_error, job.finished_at, job.attempts) == (
            "succeeded",
            "",
            now,
            0,
        )
        assert (
            MethodIssue.objects.filter(plant=plant, slot_at=MORNING, status="issued").count() == 3
        )
        return
    expected: tuple[str, str, datetime | None, int]
    if change == "moved":
        expected = ("pending", "", None, 0)
    elif change == "unqualified":
        expected = ("stale", "region_changed", now, 0)
    else:
        expected = ("stale", "schedule_changed", now, 0)
    assert (job.status, job.last_error, job.finished_at, job.attempts) == expected
    assert not MethodIssue.objects.exists()


@pytest.mark.parametrize("count", [1, 3])
def test_method_scheduling_and_claim_do_not_read_provider_collection(
    monkeypatch: pytest.MonkeyPatch, count: int
) -> None:
    plain, plant = neutral_plant(monkeypatch)
    system = with_provider_rows(plain)
    enroll(system, plant, monkeypatch)
    for _ in range(count - 1):
        other = provider_sibling_plant(system)
        enroll(system, other, monkeypatch)
        binding = other.region.approved_binding
        assert binding is not None
        CollectionJob.objects.create(
            binding=binding,
            scheduled_for=NOW,
            available_at=NOW,
            target_date=NOW.date() + timedelta(days=1),
        )
    from pyracast.hosted_weather.models import WeatherFeed

    points_due = WeatherFeed.objects.count()
    actors = register_actors(StubBroker())
    point_actor, actor = actors[MORNING_WEATHER.actor], actors[METHOD_ISSUE.actor]
    monkeypatch.setattr(timezone, "now", lambda: MORNING - timedelta(seconds=1))
    with CaptureQueriesContext(connection) as idle:
        assert (
            dispatch_method_issues(point_actor, actor, MORNING - timedelta(seconds=1)).published
            == 0
        )
    monkeypatch.setattr(timezone, "now", lambda: MORNING + FIVE_SECONDS)
    with CaptureQueriesContext(connection) as due:
        assert (
            dispatch_method_issues(point_actor, actor, MORNING + FIVE_SECONDS).published
            == count + points_due
        )
    job = MethodSlotJob.objects.get(plant=plant, slot_at=MORNING)
    with CaptureQueriesContext(connection) as claim:
        assert _claim(Scope(job.pk, plant.pk, system.region.pk, system.tenant.pk)) is not None

    def point_queries(batch: CaptureQueriesContext) -> int:
        return sum(
            "hosted_weather_" in row["sql"] and "plants_plantmethodfacts" not in row["sql"]
            for row in batch.captured_queries
        )

    points = point_queries(idle), point_queries(due)
    assert points[0] <= 6, points
    assert points[1] <= 7, points
    counts = (len(idle) - points[0], len(due) - points[1], len(claim))
    limits = {1: (5, 10, 13), 3: (11, 26, 13)}[count]
    assert all(actual <= limit for actual, limit in zip(counts, limits, strict=True)), counts
    queries = [str(row["sql"]) for batch in (idle, due, claim) for row in batch.captured_queries]
    assert not [sql for sql in queries if "connections_provideraccount" in sql], counts
    assert not [sql for sql in queries if "connections_sitebinding" in sql], counts
    assert not [sql for sql in queries if "forecasts_collectionjob" in sql], counts
