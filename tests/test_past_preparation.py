from datetime import timedelta

import pytest
from django.db import OperationalError, connection
from django.test.utils import CaptureQueriesContext

from pyracast.forecast_method.contract import Member
from pyracast.method_forecasts import kept_past, past_delivery, past_preparation, past_schedule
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
    PlantMethodFacts,
)
from pyracast.shared_correction.centre_base import ENSEMBLE
from pyracast.shared_correction.centre_version import DayMembers
from tests.support.morning import REFERENCE, TOMORROW, Morning
from tests.support.morning import morning as morning
from tests.support.refused_tables import locked

pytestmark = pytest.mark.django_db(transaction=True)

AFTERNOON = REFERENCE + timedelta(hours=8)


@pytest.fixture(autouse=True)
def silent_kept_past(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(past_schedule, "_last", None)


def _due(morning: Morning) -> KeptPast:
    return KeptPast.objects.create(
        plant=morning.plant, target_date=TOMORROW, members=b"members", due_at=AFTERNOON
    )


def test_a_failed_preparation_gives_its_place_to_the_other_plants(morning: Morning) -> None:
    morning.now = AFTERNOON
    row = _due(morning)

    def fail(*_: object, **__: object) -> bool:
        assert free_places(AFTERNOON, Resource.COMPUTATION) == 0
        raise OperationalError("disk full")

    morning.monkeypatch.setattr(past_delivery, "prepare_plant", fail)
    past_delivery.deliver_past(row.pk)
    assert free_places(AFTERNOON, Resource.COMPUTATION) == 1
    assert not past_schedule.waiting(AFTERNOON + timedelta(minutes=29)).exists()
    assert past_schedule.waiting(AFTERNOON + timedelta(minutes=30)).get() == row


def test_claim_selects_only_id_lease_and_scheduling_fields_without_body(morning: Morning) -> None:
    morning.now = AFTERNOON
    row = KeptPast.objects.create(
        plant=morning.plant,
        target_date=TOMORROW,
        members=b"members",
        body=b"compressed-body",
        due_at=AFTERNOON,
    )
    prepared_plants: list[int] = []

    def prepare(plant_id: int, *_: object, **__: object) -> bool:
        prepared_plants.append(plant_id)
        return True

    morning.monkeypatch.setattr(past_delivery, "prepare_plant", prepare)
    with CaptureQueriesContext(connection) as queries:
        past_delivery.deliver_past(row.pk)

    claim_queries = [
        item["sql"]
        for item in queries
        if 'FROM "method_forecasts_keptpast"' in item["sql"]
        and "FOR UPDATE SKIP LOCKED" in item["sql"]
    ]
    assert len(claim_queries) == 1
    projection = claim_queries[0].removeprefix("SELECT ").split(" FROM ", 1)[0]
    assert [column.strip() for column in projection.split(",")] == [
        '"method_forecasts_keptpast"."id"',
        '"method_forecasts_keptpast"."plant_id"',
        '"method_forecasts_keptpast"."due_at"',
        '"method_forecasts_keptpast"."lease_expires_at"',
    ]
    assert all('"body"' not in item["sql"] for item in queries)
    assert prepared_plants == [morning.plant.pk]
    row.refresh_from_db()
    assert (row.due_at, row.lease_expires_at, row.finished_at, bytes(row.body)) == (
        None,
        None,
        AFTERNOON,
        b"compressed-body",
    )


def test_a_change_during_the_preparation_keeps_the_plant_due(morning: Morning) -> None:
    morning.now = AFTERNOON
    row = _due(morning)
    changed = AFTERNOON + timedelta(seconds=1)
    ended = AFTERNOON + timedelta(seconds=2)

    def change(*_: object, **__: object) -> bool:
        KeptPast.objects.update(due_at=changed)
        morning.now = ended
        return True

    morning.monkeypatch.setattr(past_delivery, "prepare_plant", change)
    past_delivery.deliver_past(row.pk)
    row.refresh_from_db()
    throttled = ended + past_schedule.BETWEEN
    assert (row.due_at, row.lease_expires_at, row.finished_at) == (throttled, None, ended)
    assert not past_schedule.waiting(throttled - timedelta(seconds=1)).exists()
    assert past_schedule.waiting(throttled).get() == row
    morning.now = throttled
    morning.monkeypatch.setattr(past_delivery, "prepare_plant", lambda *_, **__: True)
    past_delivery.deliver_past(row.pk)
    row.refresh_from_db()
    assert (row.due_at, row.lease_expires_at, row.finished_at) == (None, None, throttled)


def test_a_full_look_during_preparation_keeps_the_plant_immediately_due(morning: Morning) -> None:
    full_look = REFERENCE.replace(hour=5, minute=0)
    started = full_look - timedelta(seconds=10)
    ended = full_look + timedelta(seconds=5)
    morning.now = started
    row = KeptPast.objects.create(
        plant=morning.plant, target_date=TOMORROW, members=b"members", due_at=started
    )

    def wake_at_full_look(*_: object, **__: object) -> bool:
        KeptPast.objects.update(due_at=full_look)
        morning.now = ended
        return True

    morning.monkeypatch.setattr(past_delivery, "prepare_plant", wake_at_full_look)
    past_delivery.deliver_past(row.pk)
    row.refresh_from_db()
    assert (row.due_at, row.lease_expires_at, row.finished_at) == (full_look, None, ended)
    assert past_schedule.waiting(ended).get() == row


def test_an_interrupted_preparation_does_not_mark_a_turn_finished(morning: Morning) -> None:
    morning.now = AFTERNOON
    row = _due(morning)
    morning.monkeypatch.setattr(past_delivery, "prepare_plant", lambda *_, **__: False)
    past_delivery.deliver_past(row.pk)
    row.refresh_from_db()
    assert (row.due_at, row.lease_expires_at, row.finished_at) == (AFTERNOON, None, None)


def test_a_plant_in_other_hands_or_in_the_morning_is_left(morning: Morning) -> None:
    morning.monkeypatch.setattr(
        past_delivery, "prepare_plant", lambda *_, **__: pytest.fail("prepared")
    )
    morning.now = REFERENCE
    row = _due(morning)
    KeptPast.objects.update(due_at=REFERENCE)
    past_delivery.deliver_past(row.pk)
    morning.now = AFTERNOON
    KeptPast.objects.update(lease_expires_at=AFTERNOON + timedelta(minutes=1))
    past_delivery.deliver_past(row.pk)
    row.refresh_from_db()
    assert row.due_at == REFERENCE


def test_a_plant_that_cannot_be_forecast_has_nothing_to_prepare(morning: Morning) -> None:
    morning.hold_previous()
    morning.now = AFTERNOON
    row = _due(morning)
    past_delivery.deliver_past(row.pk)
    row.refresh_from_db()
    assert row.due_at is None
    assert row.finished_at == AFTERNOON
    PlantMethodFacts.objects.all().delete()
    assert past_preparation.prepare_plant(morning.plant.pk, AFTERNOON)
    assert not KeptPast.objects.filter(prepared_at__isnull=False).exists()


def test_direct_preparation_refuses_an_unknown_build(morning: Morning) -> None:
    morning.hold_previous()
    morning.now = AFTERNOON
    morning.monkeypatch.setattr(kept_past, "BUILD", b"")
    assert not past_preparation.prepare_plant(morning.plant.pk, AFTERNOON)
    assert not KeptPast.objects.filter(prepared_at__isnull=False).exists()
    assert not kept_past.approved(morning.plant.pk)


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


def test_a_stale_turn_skips_preparation_for_dual_only_groups(
    morning: Morning, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyracast.plants.capacity import Row, assumed_array_for_mounting
    from tests.support.method_issues import HISTORY_FROM, enrol_capacity

    dual = (assumed_array_for_mounting("dual_axis"),)
    enrol_capacity(
        morning.plant,
        morning.system.admin,
        REFERENCE,
        (Row(1, HISTORY_FROM, 76, 100, arrays=dual),),
    )
    monkeypatch.setattr(
        past_preparation, "prepare", lambda *_a, **_kw: pytest.fail("unused weather preparation")
    )
    assert past_preparation._read(morning.plant.pk, AFTERNOON) == []


def test_verification_asks_nothing_when_no_past_was_used(morning: Morning) -> None:
    morning.hold_previous()
    candidate, _, _ = past_preparation._read(morning.plant.pk, AFTERNOON)[0]
    assert isinstance(candidate.source, PastInputs)
    trial = kept_past.Trial({TOMORROW: candidate})
    with CaptureQueriesContext(connection) as queries:
        trial.verify()
    assert not queries.captured_queries
    candidate.used = KeptPast(plant=morning.plant)
    trial = kept_past.Trial({TOMORROW: candidate})
    with pytest.raises(kept_past.PastChangedError):
        trial.verify()
    kept_past.approve(kept_past.begin_judge(morning.plant.pk))
    trial = kept_past.Trial({TOMORROW: candidate})
    with locked(KeptPast._meta.db_table), pytest.raises(kept_past.PastChangedError):
        trial.verify()


def test_a_damaged_past_does_not_hide_a_whole_one(morning: Morning) -> None:
    morning.hold_previous()
    candidate, prepared, _ = past_preparation._read(morning.plant.pk, AFTERNOON)[0]
    present = {run.member for run in prepared.runs if run.day == candidate.source.day}
    ordinary = tuple(member for member in Member if member in present)
    assert ordinary
    member_keys = (
        kept_past.members_key(DayMembers(ordinary, ordinary)),
        kept_past.members_key(DayMembers(ordinary, (*ordinary, ENSEMBLE))),
    )
    for minute, (members, body) in enumerate(zip(member_keys, (b"damaged", b"whole"), strict=True)):
        KeptPast.objects.create(
            plant=morning.plant,
            target_date=candidate.source.day,
            members=members,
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


def test_preparation_read_batches_all_three_days_into_one_fingerprint_query(
    morning: Morning,
) -> None:
    morning.hold_previous()
    with CaptureQueriesContext(connection) as queries:
        entries = past_preparation._read(morning.plant.pk, AFTERNOON)
    assert len(entries) == 3
    fingerprint_queries = [item["sql"] for item in queries if "sha256(record_send(" in item["sql"]]
    assert len(fingerprint_queries) == 1
    for candidate, _, _ in entries:
        assert candidate.fingerprint == candidate.source.fingerprint()
