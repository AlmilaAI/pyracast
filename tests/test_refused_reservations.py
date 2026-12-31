"""A claim that is refused frees the computing place its dispatch reserved."""

from datetime import timedelta

import pytest
from django.db import OperationalError, transaction

from pyracast.method_forecasts import past_delivery, past_schedule
from pyracast.method_forecasts.background_admission import (
    BackgroundKind,
    Resource,
    free_places,
)
from pyracast.method_forecasts.background_candidates import (
    Candidate,
    ranked_background_candidates,
    reserve_background_candidate,
)
from pyracast.method_forecasts.forecast_update_runtime import deliver_forecast_update
from pyracast.method_forecasts.models import KeptPast
from pyracast.plants.models import (
    ForecastUpdateCallScope,
    ForecastUpdateLane,
    ForecastUpdateState,
)
from tests.support.morning import REFERENCE, TOMORROW, Morning
from tests.support.morning import morning as morning

pytestmark = pytest.mark.django_db(transaction=True)

# The morning's protection begins at 05:30 UTC and a preparation looks one lease ahead.
BEFORE_LIVE_WORK = REFERENCE.replace(hour=5, minute=24, second=59)
LIVE_WORK_DUE = BEFORE_LIVE_WORK + timedelta(seconds=1)


@pytest.fixture(autouse=True)
def silent_kept_past(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(past_schedule, "_last", None)
    monkeypatch.setattr(
        past_delivery, "prepare_plant", lambda *_, **__: pytest.fail("a refused claim prepared")
    )


def _reserved_past(morning: Morning) -> KeptPast:
    morning.now = BEFORE_LIVE_WORK
    row = KeptPast.objects.create(
        plant=morning.plant, target_date=TOMORROW, members=b"members", due_at=BEFORE_LIVE_WORK
    )
    assert reserve_background_candidate(
        Candidate(BackgroundKind.KEPT_PAST, row.pk, 2), BEFORE_LIVE_WORK
    )
    assert free_places(BEFORE_LIVE_WORK, Resource.COMPUTATION) == 0
    morning.now = LIVE_WORK_DUE
    return row


def test_a_refused_kept_past_leaves_the_place_free_and_is_not_offered_again(
    morning: Morning,
) -> None:
    row = _reserved_past(morning)
    past_delivery.deliver_past(row.pk)
    row.refresh_from_db()
    assert (row.dispatched_at, row.due_at, row.lease_expires_at) == (None, BEFORE_LIVE_WORK, None)
    assert free_places(LIVE_WORK_DUE, Resource.COMPUTATION) == 1
    assert not list(ranked_background_candidates(LIVE_WORK_DUE, Resource.COMPUTATION))


def test_a_claim_that_fails_keeps_its_reservation_as_a_rest(morning: Morning) -> None:
    row = _reserved_past(morning)

    def fail(*_: object, **__: object) -> bool:
        raise OperationalError("canceling statement due to statement timeout")

    morning.monkeypatch.setattr(past_delivery, "may_claim_background", fail)
    past_delivery.deliver_past(row.pk)
    row.refresh_from_db()
    assert row.dispatched_at == BEFORE_LIVE_WORK


def test_a_refused_claim_keeps_a_reservation_made_anew(morning: Morning) -> None:
    row = _reserved_past(morning)
    anew = BEFORE_LIVE_WORK + timedelta(milliseconds=500)

    def dispatched_again(*_: object, **__: object) -> bool:
        KeptPast.objects.update(dispatched_at=anew)
        return False

    morning.monkeypatch.setattr(past_delivery, "may_claim_background", dispatched_again)
    past_delivery.deliver_past(row.pk)
    row.refresh_from_db()
    assert row.dispatched_at == anew


def test_a_refused_claim_keeps_the_reservation_of_a_row_held_by_lease(morning: Morning) -> None:
    row = _reserved_past(morning)
    held_until = LIVE_WORK_DUE + timedelta(minutes=1)
    KeptPast.objects.update(lease_expires_at=held_until)
    past_delivery.deliver_past(row.pk)
    row.refresh_from_db()
    assert (row.dispatched_at, row.lease_expires_at) == (BEFORE_LIVE_WORK, held_until)


def test_a_refused_background_update_leaves_the_place_free(morning: Morning) -> None:
    reserved_at = REFERENCE.replace(hour=5, minute=29, second=59)
    morning.now = reserved_at
    state = ForecastUpdateState.objects.create(
        plant=morning.plant,
        reference_at=REFERENCE,
        slot_at=REFERENCE,
        call_scope=ForecastUpdateCallScope.AHEAD,
        lane=ForecastUpdateLane.BACKGROUND,
        priority_band=2,
        focus_date=TOMORROW,
        target_call_fingerprint="0" * 64,
        due_since=reserved_at - timedelta(hours=1),
        available_at=reserved_at - timedelta(hours=1),
    )
    with transaction.atomic():
        assert reserve_background_candidate(
            Candidate(BackgroundKind.FORECAST_UPDATE, state.pk, 1), reserved_at
        )
    assert free_places(reserved_at, Resource.COMPUTATION) == 0
    morning.now = reserved_at + timedelta(seconds=1)
    deliver_forecast_update(state.pk, lane=ForecastUpdateLane.BACKGROUND)
    state.refresh_from_db()
    assert (state.dispatched_at, state.attempts, state.lease_token) == (None, 0, None)
    assert free_places(morning.now, Resource.COMPUTATION) == 1
