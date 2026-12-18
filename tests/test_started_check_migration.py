from collections.abc import Iterator
from datetime import datetime
from uuid import uuid4

import httpx
import pytest

from pyracast.background.deadlines import LEASE
from pyracast.forecast_method.contract import Member
from pyracast.method_forecasts.models import MethodSlotJob
from pyracast.plants.models import MethodIssue
from tests.support.late_morning import (
    FINAL,
    LAST_LABEL_DEADLINE,
    LATE,
    SECOND,
    Provider,
    assert_labelled_by_their_weather,
    assert_labels_never_decrease,
)
from tests.support.migrations import forward, historical_rows, historical_state, migrate
from tests.support.morning import (
    AFTER,
    CATCH_UP,
    ICON,
    MINUTE,
    REFERENCE,
    TICK,
    TODAY,
    TOMORROW,
    WINDOW,
    Morning,
    collect_point,
    is_gate,
    is_previous,
    morning_version,
    weather,
)
from tests.support.morning import morning as morning

pytestmark = pytest.mark.django_db(transaction=True)
PREVIOUS = ("method_forecasts", "0006_retrospective_capacity")
PROVIDER_FAILED = "provider_request_failed"


def late_icon(request: httpx.Request) -> httpx.Response:
    return httpx.Response(400) if is_gate(request, ICON) else weather(request)


@pytest.fixture
def release(morning: Morning) -> Iterator[Morning]:
    morning_version(morning)
    morning.hold_previous()
    yield morning
    forward()


def window_until(morning: Morning, last: datetime) -> Provider:
    provider = Provider(morning, late_icon)
    for check in WINDOW:
        if check <= last:
            morning.cycle(check + TICK)
    provider.answer = weather
    return provider


def written_by_the_previous_release(morning: Morning, **state: object) -> None:
    migrate(PREVIOUS)
    jobs = historical_rows(historical_state(PREVIOUS), MethodSlotJob)
    if not jobs.filter(plant_id=morning.plant.pk, slot_at=REFERENCE).update(**state):
        jobs.create(plant_id=morning.plant.pk, slot_at=REFERENCE, **state)


def migrated_at(morning: Morning, at: datetime) -> None:
    morning.now = at
    forward()


def interrupted(started: datetime) -> dict[str, object]:
    return {
        "status": "running",
        "attempts": 1,
        "lease_token": uuid4(),
        "lease_expires_at": started + LEASE,
    }


def test_a_failure_retry_waiting_past_the_final_check_pays_it_once(release: Morning) -> None:
    provider = window_until(release, WINDOW[-1])
    written_by_the_previous_release(
        release,
        phase="catch_up",
        status="retry",
        attempts=1,
        last_error=PROVIDER_FAILED,
        available_at=FINAL + 30 * SECOND,
    )
    migrated_at(release, FINAL - 5 * MINUTE)
    before = len(provider.requests)

    release.cycle(FINAL + MINUTE)
    release.cycle(FINAL + MINUTE + 30 * SECOND)

    assert 0 < len(provider.requests) - before <= len(Member)
    assert release.checks().get(check_at=FINAL).started_at == FINAL + MINUTE


def collect_missing_gate(
    release: Morning, provider: Provider, at: datetime, check: datetime
) -> None:
    release.now = at
    before = len(provider.requests)
    collect_point(at, check)
    (request,) = provider.requests[before:]
    assert is_gate(request, ICON)


def test_a_failure_retry_of_a_started_check_is_not_paid_again(release: Morning) -> None:
    provider = window_until(release, WINDOW[-1])
    written_by_the_previous_release(
        release,
        phase="catch_up",
        status="retry",
        attempts=1,
        last_error=PROVIDER_FAILED,
        available_at=CATCH_UP[0] + 2 * MINUTE,
    )
    migrated_at(release, CATCH_UP[0] + MINUTE)
    collect_missing_gate(release, provider, CATCH_UP[0] + 2 * MINUTE, CATCH_UP[0])
    before = len(provider.requests)

    release.cycle(CATCH_UP[0] + 2 * MINUTE)

    assert len(provider.requests) == before
    assert release.checks().filter(check_at=CATCH_UP[0]).count() == 1


@pytest.mark.parametrize("claimed", [FINAL + 15 * MINUTE, LATE], ids=["before-deadline", "late"])
def test_an_interrupted_final_check_is_not_paid_again_after_the_release(
    release: Morning, claimed: datetime
) -> None:
    provider = window_until(release, WINDOW[-1])
    window_row = release.rows().get(target_date=TODAY)
    if claimed < LAST_LABEL_DEADLINE:
        window_row.pk = None
        window_row.slot_at = FINAL
        window_row.issued_at = FINAL + TICK
        window_row.save()
    else:
        assert window_row.cutoff_at < claimed
        window_row.delete()
    today = list(release.rows().filter(target_date=TODAY).values_list("pk", flat=True))
    written_by_the_previous_release(
        release, phase="catch_up", available_at=FINAL, **interrupted(FINAL + TICK)
    )
    migrated_at(release, claimed)
    collect_missing_gate(release, provider, claimed, FINAL)
    before = len(provider.requests)

    for at in (claimed, claimed + 30 * SECOND, LATE + 30 * MINUTE):
        release.cycle(at)

    assert len(provider.requests) == before
    assert release.checks().filter(check_at=FINAL).count() <= 1
    assert list(release.rows().filter(target_date=TODAY).values_list("pk", flat=True)) == today


def test_a_retry_waiting_for_a_later_check_pays_that_check_once(release: Morning) -> None:
    provider = window_until(release, WINDOW[-1])
    written_by_the_previous_release(
        release, phase="catch_up", status="retry", attempts=0, available_at=CATCH_UP[2]
    )
    migrated_at(release, CATCH_UP[1] + 5 * MINUTE)
    before = len(provider.requests)

    for at in (CATCH_UP[2] + TICK, CATCH_UP[2] + 30 * SECOND):
        release.cycle(at)

    assert len(provider.requests) == before + 1
    assert release.checks().get(check_at=CATCH_UP[2]).started_at == CATCH_UP[2] + TICK


def test_an_old_window_job_pays_its_final_check_as_the_window_end(release: Morning) -> None:
    provider = window_until(release, WINDOW[2])
    assert not release.rows().exists()
    written_by_the_previous_release(
        release, phase="window", available_at=WINDOW[-1], **interrupted(WINDOW[-1] + TICK)
    )
    migrated_at(release, LATE)
    provider.answer_takes = SECOND
    before = len(provider.requests)

    for at in (LATE, LATE + 30 * SECOND, LATE + 30 * MINUTE):
        release.cycle(at)

    added = provider.requests[before:]
    assert 0 < len(added) <= len(Member)
    assert not any(is_previous(request) for request in added)
    check = release.checks().get(check_at=FINAL)
    assert (check.started_at, check.finished_at) == (LATE, LATE + 30 * SECOND)
    rows = release.rows()
    assert sorted(rows.values_list("target_date", flat=True)) == [TOMORROW, AFTER]
    assert set(rows.values_list("slot_at", flat=True)) == {LATE + SECOND}
    assert_labelled_by_their_weather(rows.filter(status="issued"), LATE + SECOND)
    assert_labels_never_decrease(release)


def test_saved_observations_of_the_previous_release_are_recomputed_late(
    release: Morning,
) -> None:
    provider = Provider(release, weather)
    first = FINAL + 29 * MINUTE
    written_by_the_previous_release(
        release,
        phase="catch_up",
        status="retry",
        attempts=1,
        last_error="compute_budget",
        available_at=LAST_LABEL_DEADLINE,
        check_retry={
            "check_at": FINAL.isoformat(),
            "started_at": first.isoformat(),
            "runs": [],
            "outcomes": {},
        },
    )
    migrated_at(release, LATE)
    assert MethodSlotJob.objects.get(plant=release.plant).check_retry is None

    collect_point(LATE, FINAL)
    assert len(provider.requests) == len(Member)
    assert all(any(is_gate(request, model) for request in provider.requests) for model in Member)
    before = len(provider.requests)
    release.cycle(LATE)

    assert len(provider.requests) == before
    rows = MethodIssue.objects.filter(plant=release.plant)
    assert sorted(rows.values_list("target_date", flat=True)) == [TOMORROW, AFTER]
    assert_labelled_by_their_weather(rows.filter(status="issued"), LATE)
    assert release.checks().get().check_at == FINAL
