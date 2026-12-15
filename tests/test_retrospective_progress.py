from datetime import UTC, date, datetime, timedelta
from uuid import uuid4

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from pyracast.db import read_snapshot
from pyracast.forecasts.models import CollectionJob
from pyracast.method_forecasts.models import RetrospectiveRequest
from pyracast.method_forecasts.retrospective import start_retrospective
from pyracast.method_forecasts.retrospective_progress import (
    failure_groups,
    rounded_minutes,
    run_snapshot,
    time_left,
)
from pyracast.method_forecasts.retrospective_throttle import live_priority
from pyracast.plants.models import MountingType
from pyracast.regions.models import Region, RegionStatus
from tests.support.method_issues import capacity_of, enroll
from tests.support.plant_operations import set_plant_mounting
from tests.support.retrospective import DAY, ENROLLED, NOW, SLOT, TIMES, retrospective_plant
from tests.support.trash_operations import sibling_plant

DAY_STEP = timedelta(days=1)
MINUTE = timedelta(minutes=1)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("scenario", "state", "activity"),
    [
        ("finished", "finished", None),
        ("leased", "calculating", (DAY, "08:40")),
        ("leased_in_window", "calculating", (DAY, "08:40")),
        ("unapproved", "waiting_approval", None),
        ("in_window", "paused", None),
        ("collection_due", "paused", None),
        ("other_lease", "queued", None),
        ("other_due", "queued", None),
        ("retry_later", "waiting_retry", None),
        ("retry_due", "waiting", (DAY, "08:40")),
        ("expired_lease", "waiting", (DAY, "08:40")),
        ("pending", "waiting", (DAY, "08:40")),
    ],
)
def test_the_run_state_follows_the_dispatch_order(
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
    state: str,
    activity: tuple[date, str] | None,
) -> None:
    system, _, facts = retrospective_plant(monkeypatch)
    CollectionJob.objects.filter(binding=system.binding).update(status="succeeded")
    request = start_retrospective(
        system.admin,
        system.region.pk,
        DAY,
        DAY,
        TIMES,
        expected_facts=facts.pk,
        expected_capacity=capacity_of(facts.plant).pk,
        now=NOW,
    )
    assert not live_priority(NOW)
    sample = NOW
    if scenario in {"in_window", "leased_in_window"}:
        sample = datetime(2026, 12, 2, 5, 50, tzinfo=UTC)
        assert live_priority(sample)
    if scenario == "collection_due":
        CollectionJob.objects.create(
            binding=system.binding,
            scheduled_for=sample,
            available_at=sample,
            target_date=sample.date() + DAY_STEP,
        )
        assert live_priority(sample)
    if scenario == "finished":
        request.units.update(status="done", outcome="computed", finished_at=sample)
        RetrospectiveRequest.objects.filter(pk=request.pk).update(
            status="finished", finished_at=sample
        )
    if scenario == "unapproved":
        Region.objects.filter(pk=system.region.pk).update(status=RegionStatus.PENDING)
    if scenario in {"leased", "leased_in_window", "expired_lease"}:
        expires = sample if scenario == "expired_lease" else sample + MINUTE
        request.units.update(status="running", lease_token=uuid4(), lease_expires_at=expires)
    if scenario in {"retry_later", "retry_due"}:
        available = sample + MINUTE if scenario == "retry_later" else sample
        request.units.update(status="retry", available_at=available)
    if scenario in {"other_lease", "other_due"}:
        other = sibling_plant(system)
        binding_id = other.region.approved_binding_id
        configuration_id = other.current_configuration_id
        assert binding_id is not None
        assert configuration_id is not None
        CollectionJob.objects.create(
            binding_id=binding_id,
            target_date=NOW.date(),
            scheduled_for=NOW - DAY_STEP,
            available_at=NOW - DAY_STEP,
            status="succeeded",
        )
        set_plant_mounting(other, MountingType.TRACKING)
        other.refresh_from_db()
        other_facts = enroll(system, other, monkeypatch, at=ENROLLED)
        other_request = start_retrospective(
            system.admin,
            other.region_id,
            DAY,
            DAY,
            TIMES,
            expected_facts=other_facts.pk,
            expected_capacity=capacity_of(other_facts.plant).pk,
            now=NOW - MINUTE,
        )
        facts.plant.last_background_served_at = NOW
        facts.plant.save(update_fields=("last_background_served_at",))
        if scenario == "other_lease":
            other_request.units.update(
                status="running", lease_token=uuid4(), lease_expires_at=sample + MINUTE
            )

    with read_snapshot():
        snapshot = run_snapshot(
            system.region.pk, request.pk, now=sample, all_results=False, reason=None, page=1
        )
    assert snapshot is not None
    assert snapshot.state == state
    assert snapshot.now == sample
    item = snapshot.activity
    assert (None if item is None else (item.target_date, item.time)) == activity
    assert snapshot.minutes_left is None


@pytest.mark.parametrize(
    ("gaps", "remaining", "windows", "expected"),
    [
        ([30] * 9, 92, (), None),
        ([30] * 5 + [360] + [30] * 5, 92, (), 45),
        ([30] * 10, 12, ((2, 5), (20, 25)), 9),
        ([30] * 10, 12, ((-5, 2),), 8),
        ([30] * 10, 12, ((7, 12),), 6),
        ([30] * 10, 12, ((-5, 0),), 6),
        ([30] * 10, 0, (), None),
        ([180] * 10, 481, (), None),
    ],
)
def test_time_left_uses_recent_finishes_and_reachable_windows(
    gaps: list[int],
    remaining: int,
    windows: tuple[tuple[int, int], ...],
    expected: int | None,
) -> None:
    finishes = [NOW - timedelta(seconds=sum(gaps))]
    for gap in gaps:
        finishes.append(finishes[-1] + timedelta(seconds=gap))
    intervals = tuple((NOW + start * MINUTE, NOW + end * MINUTE) for start, end in windows)
    assert time_left(NOW, remaining, tuple(finishes), intervals) == expected


@pytest.mark.parametrize(("retry_seconds", "expected"), [(59, 1), (60, None), (600, None)])
def test_time_left_requires_the_latest_retry_to_precede_the_predicted_finish(
    retry_seconds: int, expected: int | None
) -> None:
    finishes = tuple(NOW - timedelta(seconds=30 * index) for index in range(10, -1, -1))
    retry_at = NOW + timedelta(seconds=retry_seconds)
    assert time_left(NOW, 2, finishes, (), latest_retry=retry_at) == expected


@pytest.mark.django_db(transaction=True)
def test_calculating_hides_time_left_when_a_retry_cannot_run_before_the_estimate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, _, facts = retrospective_plant(monkeypatch)
    request = start_retrospective(
        system.admin,
        system.region.pk,
        DAY - 12 * DAY_STEP,
        DAY,
        TIMES,
        expected_facts=facts.pk,
        expected_capacity=capacity_of(facts.plant).pk,
        now=NOW - 10 * MINUTE,
    )
    units = list(request.units.order_by("target_date"))
    for index, unit in enumerate(units[:11]):
        unit.status = "done"
        unit.outcome = "computed"
        unit.finished_at = NOW - timedelta(seconds=(10 - index) * 30)
    request.units.bulk_update(units[:11], ["status", "outcome", "finished_at"])
    request.units.filter(pk=units[11].pk).update(
        status="running", lease_token=uuid4(), lease_expires_at=NOW + MINUTE
    )
    request.units.filter(pk=units[12].pk).update(status="retry", available_at=NOW + 10 * MINUTE)
    with read_snapshot():
        snapshot = run_snapshot(
            system.region.pk, request.pk, now=NOW, all_results=False, reason=None, page=1
        )
    assert snapshot is not None
    assert snapshot.state == "calculating"
    assert snapshot.minutes_left is None


@pytest.mark.django_db(transaction=True)
def test_keys_saved_at_claim_do_not_trigger_the_estimator_finish_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, _, facts = retrospective_plant(monkeypatch)
    request = start_retrospective(
        system.admin,
        system.region.pk,
        DAY - 11 * DAY_STEP,
        DAY,
        TIMES,
        expected_facts=facts.pk,
        expected_capacity=capacity_of(facts.plant).pk,
        now=NOW - MINUTE,
    )
    request.units.exclude(target_date=DAY).update(
        status="done", outcome="already_there", finished_at=NOW
    )
    request.units.filter(target_date=DAY).update(
        status="running", lease_token=uuid4(), lease_expires_at=NOW + MINUTE
    )
    with read_snapshot(), CaptureQueriesContext(connection) as queries:
        snapshot = run_snapshot(
            system.region.pk, request.pk, now=NOW, all_results=False, reason=None, page=1
        )
    assert snapshot is not None
    assert snapshot.state == "calculating"
    assert snapshot.progress.work_done == 11
    assert snapshot.minutes_left is None
    assert not any(
        query["sql"].startswith('SELECT "method_forecasts_retrospectiveunit"."finished_at"')
        for query in queries.captured_queries
    )


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [(569, 9), (2850, 50), (3840, 60), (7500, 130)],
)
def test_estimated_minutes_round_half_up(seconds: int, expected: int) -> None:
    assert rounded_minutes(timedelta(seconds=seconds)) == expected


def test_failure_ranges_keep_reference_times_separate_and_break_ties_by_reason() -> None:
    prior = DAY - DAY_STEP
    groups = failure_groups(
        (
            ("missing_hours", DAY, "09:50"),
            ("missing_hours", prior, "09:50"),
            ("too_few_members", DAY, "08:50"),
            ("too_few_members", DAY, "09:50"),
        ),
        None,
    )
    assert [group.reason for group in groups] == ["too_few_members", "missing_hours"]
    weather, hours = groups
    assert [(span.first, span.last, span.time) for span in weather.ranges] == [
        (DAY, DAY, "09:50"),
        (DAY, DAY, "08:50"),
    ]
    assert [(span.first, span.last, span.time) for span in hours.ranges] == [
        (prior, DAY, "09:50"),
    ]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("case", "state", "minutes"),
    [
        ("protected_window", "paused", 20),
        ("live_job", "paused", None),
        ("window_and_live_job", "paused", None),
        ("waiting", "waiting", None),
    ],
)
def test_time_left_during_a_pause_requires_a_known_window_without_live_work(
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    state: str,
    minutes: int | None,
) -> None:
    system, _, facts = retrospective_plant(monkeypatch)
    CollectionJob.objects.filter(binding=system.binding).update(status="succeeded")
    request = start_retrospective(
        system.admin,
        system.region.pk,
        DAY - 15 * DAY_STEP,
        DAY,
        TIMES,
        expected_facts=facts.pk,
        expected_capacity=capacity_of(facts.plant).pk,
        now=NOW,
    )
    sample = (
        datetime(2026, 12, 2, 5, 50, tzinfo=UTC)
        if case in {"protected_window", "window_and_live_job"}
        else NOW + DAY_STEP
    )
    if case in {"live_job", "window_and_live_job"}:
        CollectionJob.objects.create(
            binding=system.binding,
            scheduled_for=sample,
            available_at=sample,
            target_date=sample.date() + DAY_STEP,
        )
    finished = list(request.units.order_by("-target_date", "-slot_at")[:12])
    for index, unit in enumerate(finished):
        unit.status = "done"
        unit.outcome = "computed"
        unit.finished_at = sample - timedelta(seconds=(11 - index) * 30)
    request.units.bulk_update(finished, ["status", "outcome", "finished_at"])
    assert live_priority(sample) == (case != "waiting")
    with read_snapshot():
        snapshot = run_snapshot(
            system.region.pk, request.pk, now=sample, all_results=False, reason=None, page=1
        )
    assert snapshot is not None
    assert snapshot.state == state
    assert snapshot.minutes_left == minutes


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("expires_in", "row_state"), [(timedelta(0), "queued"), (MINUTE, "calculating")]
)
def test_a_table_of_results_uses_the_saved_slot_in_the_plants_current_zone(
    monkeypatch: pytest.MonkeyPatch,
    expires_in: timedelta,
    row_state: str,
) -> None:
    system, _, facts = retrospective_plant(monkeypatch)
    request = start_retrospective(
        system.admin,
        system.region.pk,
        DAY,
        DAY,
        TIMES,
        expected_facts=facts.pk,
        expected_capacity=capacity_of(facts.plant).pk,
        now=NOW,
    )
    request.units.update(
        status="running",
        lease_token=uuid4(),
        lease_expires_at=NOW + expires_in,
    )
    assert request.units.get().slot_at == SLOT
    Region.objects.filter(pk=system.region.pk).update(timezone="UTC")
    with read_snapshot():
        snapshot = run_snapshot(
            system.region.pk, request.pk, now=NOW, all_results=True, reason=None, page=1
        )
    assert snapshot is not None
    assert snapshot.clocks == ("05:40",)
    assert [(row.time, row.state) for row in snapshot.results] == [("05:40", row_state)]


@pytest.mark.django_db(transaction=True)
def test_replaced_estimates_contribute_to_the_remaining_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.orchestration.reconcile import reconcile
    from tests.support.method_issues import count_stations
    from tests.support.retrospective import held_issue

    system, plant, facts = retrospective_plant(monkeypatch)
    CollectionJob.objects.update(status="succeeded")
    for index in range(13):
        held_issue(facts, day=DAY - index * DAY_STEP, slot=SLOT - index * DAY_STEP)
    count_stations(plant, system.admin, NOW)
    reconcile(NOW)
    assert RetrospectiveRequest.objects.count() == 1
    request = RetrospectiveRequest.objects.get()
    units = list(request.units.order_by("-target_date"))
    for index, unit in enumerate(units[:11]):
        request.units.filter(pk=unit.pk).update(
            status="done", outcome="replaced", finished_at=NOW + index * MINUTE
        )
    request.units.filter(pk=units[11].pk).update(
        status="running", lease_token=uuid4(), lease_expires_at=NOW + 15 * MINUTE
    )
    with read_snapshot():
        snapshot = run_snapshot(
            plant.region_id,
            request.pk,
            now=NOW + 10 * MINUTE,
            all_results=False,
            reason=None,
            page=1,
        )
    assert snapshot is not None
    assert snapshot.progress.completed == 11
    assert snapshot.minutes_left == 2
