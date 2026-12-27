from datetime import timedelta

import pytest
from django.conf import settings
from django.db import OperationalError, connection
from django.test.utils import CaptureQueriesContext

from pyracast.method_forecasts import kept_past, past_preparation, past_schedule
from pyracast.method_forecasts.background_admission import (
    Resource,
    free_places,
    may_prepare_past,
)
from pyracast.method_forecasts.models import KeptPast
from pyracast.method_forecasts.past_build import BUILD
from pyracast.method_forecasts.past_inputs import PastInputs
from pyracast.plants.models import (
    ForecastUpdateCallScope,
    ForecastUpdateLane,
    ForecastUpdateState,
)
from tests.support.morning import REFERENCE, TOMORROW, Morning
from tests.support.morning import morning as morning

pytestmark = pytest.mark.django_db(transaction=True)

AFTERNOON = REFERENCE + timedelta(hours=8)


@pytest.fixture(autouse=True)
def shadow(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "PYRACAST_KEPT_PAST", "shadow")


def _due(morning: Morning) -> KeptPast:
    return KeptPast.objects.create(
        plant=morning.plant, target_date=TOMORROW, members=b"members", due_at=AFTERNOON
    )


def test_a_failed_preparation_gives_its_place_to_the_other_plants(morning: Morning) -> None:
    morning.now = AFTERNOON
    row = _due(morning)

    def fail(*_: object) -> bool:
        assert free_places(AFTERNOON, Resource.COMPUTATION) == 0
        raise OperationalError("disk full")

    morning.monkeypatch.setattr(past_preparation, "prepare_plant", fail)
    past_preparation.deliver_past(row.pk)
    assert free_places(AFTERNOON, Resource.COMPUTATION) == 1
    assert not past_schedule.waiting(AFTERNOON + timedelta(minutes=29)).exists()
    assert past_schedule.waiting(AFTERNOON + timedelta(minutes=30)).get() == row


def test_a_change_during_the_preparation_keeps_the_plant_due(morning: Morning) -> None:
    morning.now = AFTERNOON
    row = _due(morning)
    changed = AFTERNOON + timedelta(minutes=1)

    def change(*_: object) -> bool:
        KeptPast.objects.update(due_at=changed)
        return True

    morning.monkeypatch.setattr(past_preparation, "prepare_plant", change)
    past_preparation.deliver_past(row.pk)
    row.refresh_from_db()
    assert (row.due_at, row.lease_expires_at) == (changed, None)
    morning.now = changed
    morning.monkeypatch.setattr(past_preparation, "prepare_plant", lambda *_: True)
    past_preparation.deliver_past(row.pk)
    row.refresh_from_db()
    assert row.due_at is None


def test_preparation_waits_for_outage_updates_and_the_closing_of_the_bids(
    morning: Morning,
) -> None:
    assert may_prepare_past(AFTERNOON)
    assert not past_schedule.available(REFERENCE.replace(hour=9, minute=15))
    ForecastUpdateState.objects.create(
        plant=morning.plant,
        reference_at=REFERENCE,
        slot_at=REFERENCE,
        call_scope=ForecastUpdateCallScope.AHEAD,
        lane=ForecastUpdateLane.FORWARD,
        priority_band=0,
        focus_date=TOMORROW,
        target_call_fingerprint="0" * 64,
        due_since=REFERENCE,
        available_at=REFERENCE,
    )
    assert not may_prepare_past(AFTERNOON)


def test_after_the_morning_the_past_is_made_from_the_records_a_renewal_reads(
    morning: Morning,
) -> None:
    morning.hold_previous()
    renewed = past_preparation._read(morning.plant.pk, AFTERNOON)
    early = past_preparation._read(morning.plant.pk, REFERENCE - timedelta(hours=3))
    assert len(renewed) == len(early) == 3
    for candidate, prepared, _ in renewed:
        assert prepared.manifest["meter_known_by"] == candidate.source.cutoff.isoformat()
        assert candidate.source.cutoff == AFTERNOON
    for candidate, prepared, _ in early:
        assert "meter_known_by" not in prepared.manifest
        assert candidate.source.cutoff == REFERENCE


def test_in_shadow_the_publication_asks_nothing(morning: Morning) -> None:
    morning.hold_previous()
    candidate, _, _ = past_preparation._read(morning.plant.pk, AFTERNOON)[0]
    assert isinstance(candidate.source, PastInputs)
    candidate.used = KeptPast(plant=morning.plant)
    trial = kept_past.Trial({TOMORROW: candidate})
    with CaptureQueriesContext(connection) as queries:
        trial.verify()
    assert not queries.captured_queries
    morning.monkeypatch.setattr(settings, "PYRACAST_KEPT_PAST", "on")
    trial = kept_past.Trial({TOMORROW: candidate})
    with pytest.raises(kept_past.PastChangedError):
        trial.verify()


def test_a_damaged_past_does_not_hide_a_whole_one(morning: Morning) -> None:
    morning.hold_previous()
    candidate, prepared, _ = past_preparation._read(morning.plant.pk, AFTERNOON)[0]
    for minute, body in enumerate((b"damaged", b"whole")):
        KeptPast.objects.create(
            plant=morning.plant,
            target_date=candidate.source.day,
            members=body,
            prepared_at=AFTERNOON + timedelta(minutes=minute),
            build=BUILD,
            inputs=candidate.fingerprint.past,
            selection=candidate.selection,
            body=body,
        )

    applied = []

    def apply(_: object, row: KeptPast, *__: object) -> None:
        if bytes(row.body) == b"damaged":
            kept_past.restore(row, candidate.tenant)
        applied.append(bytes(row.body))

    morning.monkeypatch.setattr(kept_past.Candidate, "_apply", apply)
    candidate.applied(prepared)
    assert applied == [b"whole"]
