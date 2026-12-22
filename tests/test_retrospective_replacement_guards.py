from datetime import timedelta
from typing import Any

import pytest
from django.conf import LazySettings
from django.db import OperationalError, connection
from django.db.models import QuerySet
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from pyracast.accounts.authorization import Member as WorkspaceMember
from pyracast.background.failures import ItemsFailedError
from pyracast.forecast_method.contract import Member
from pyracast.forecasts.faults import DamagedStoredDataError
from pyracast.forecasts.models import CollectionJob
from pyracast.incidents.candidates import review_candidate, take_back_refusal
from pyracast.incidents.evidence import current_incident_revision_ids, select_incidents
from pyracast.incidents.models import IncidentRevision
from pyracast.method_forecasts import (
    retrospective,
    retrospective_freshness,
    retrospective_reconcile,
)
from pyracast.method_forecasts.models import RetrospectiveRequest, RetrospectiveUnit
from pyracast.method_forecasts.retrospective_freshness import (
    Slot,
    SlotAssessment,
    SlotState,
    classify_slots,
)
from pyracast.method_forecasts.retrospective_reconcile import reconcile_retrospective
from pyracast.method_forecasts.retrospective_runtime import deliver_retrospective_unit
from pyracast.plants.measurements import select_measurements, select_production_measurements
from pyracast.plants.models import (
    MethodIssue,
    MethodIssueOrigin,
    MountingType,
    Plant,
    PlantMethodFacts,
)
from pyracast.regions.models import Region
from tests.support.concurrency import committed_elsewhere, row_locked_elsewhere
from tests.support.incident_calibration import incident
from tests.support.method_issues import capacity_of, count_stations, fake_version, recorded_access
from tests.support.morning import Morning
from tests.support.plant_operations import set_plant_mounting
from tests.support.retrospective import (
    DAY,
    NOW,
    SLOT,
    held_inputs,
    held_issue,
    held_run,
    retrospective_plant,
)
from tests.support.stop_questions import RUNNING, asked_stop

pytestmark = pytest.mark.django_db(transaction=True)
HOUR = timedelta(hours=1)
STEP = timedelta(days=1)


@pytest.fixture
def pending(monkeypatch: pytest.MonkeyPatch) -> Morning:
    system, plant, facts = retrospective_plant(monkeypatch)
    CollectionJob.objects.update(status="succeeded")
    held_issue(facts)
    count_stations(plant, system.admin, NOW)
    site = Morning(system, plant, facts, monkeypatch, now=NOW)
    monkeypatch.setattr(timezone, "now", lambda: site.now)
    monkeypatch.setattr(retrospective_reconcile, "_planner", retrospective_reconcile._Planner())
    return site


def queued() -> RetrospectiveUnit:
    reconcile_retrospective(NOW)
    return RetrospectiveUnit.objects.get()


def test_outage_labels_use_the_readers_own_evidence(pending: Morning) -> None:
    start = pending.meter_day(DAY)
    configuration = pending.plant.current_configuration
    assert configuration is not None
    outage = incident(pending.system, pending.plant, start, None)
    saved = outage.revisions.get()
    IncidentRevision.objects.create(
        incident=outage, actor=pending.system.member, revision=2, snapshot={}
    )
    with pytest.raises(DamagedStoredDataError):
        select_production_measurements(pending.plant, configuration, start, start + STEP, NOW)
    rows, _ = select_measurements(
        configuration,
        start,
        start + STEP,
        NOW,
        configuration_only=True,
        incident_revision_ids=[saved.pk],
    )
    assert len(rows) == 24
    assert all(row.quality == "outage" for row in rows)


def test_shortened_history_refuses_an_older_estimate_once(pending: Morning) -> None:
    old = MethodIssue.objects.get()
    PlantMethodFacts.objects.create(
        plant=pending.plant,
        revision=2,
        latitude=39,
        longitude=35,
        history_from=DAY + STEP,
        altitude_m=1000,
        actor=pending.system.admin,
        recorded_at=NOW,
        reason="Meter history starts later",
    )
    unit = queued()
    deliver_retrospective_unit(unit.pk)
    unit.refresh_from_db()
    assert (unit.outcome, unit.reason) == ("not_computed", "short_meter_history")
    reconcile_retrospective(NOW)
    assert RetrospectiveRequest.objects.count() == 1
    assert MethodIssue.objects.get() == old


def test_an_answer_about_false_zeros_recomputes_the_days_after_them(pending: Morning) -> None:
    plant = pending.plant
    facts, capacity = pending.facts, capacity_of(plant)
    slots = [Slot(DAY, SLOT)]
    MethodIssue.objects.all().delete()
    held_issue(facts)

    def state() -> SlotAssessment:
        [assessment] = classify_slots(plant, facts, capacity, slots, timezone.now())
        return assessment

    assert state().state == SlotState.CURRENT
    later = asked_stop(plant, SLOT + STEP, SLOT + STEP + HOUR)
    card = asked_stop(plant, SLOT - STEP, SLOT - STEP + HOUR)
    scope = (WorkspaceMember(pending.system.member), pending.system.tenant.pk, plant.region_id)
    for asked in (later, card):
        assert state().state == SlotState.CURRENT
        review_candidate(
            *scope, plant.pk, candidate_id=asked.pk, expected_revision=1, decision=RUNNING
        )
    stale = state()
    assert stale.state == SlotState.STALE
    [issue] = MethodIssue.objects.all()
    issue.delete()
    asked_hours = [card.starts_at.isoformat(), card.observed_through.isoformat()]
    held_issue(
        facts, inputs={**held_inputs(), "false_zeros": [{"asked": asked_hours, "left_out": []}]}
    )
    assert state().state == SlotState.CURRENT
    take_back_refusal(*scope, plant.pk, candidate_id=card.pk, expected_revision=2)
    assert state().state == SlotState.STALE


@pytest.mark.parametrize("discovery", ["claim", "sweep"])
def test_damage_after_planning_only_suppresses_the_damaged_evidence(
    pending: Morning, discovery: str
) -> None:
    unit = queued()
    original_key = unit.replacement_key
    pending.now += HOUR
    outage = incident(pending.system, pending.plant, SLOT, None)
    original = outage.revisions.get()
    IncidentRevision.objects.create(
        incident=outage, actor=pending.system.member, revision=2, snapshot={}
    )
    if discovery == "claim":
        deliver_retrospective_unit(unit.pk)
    reconcile_retrospective(pending.now)
    unit.refresh_from_db()
    assert unit.reason == "invalid_evidence"
    assert RetrospectiveRequest.objects.count() == 1
    pending.now += HOUR
    IncidentRevision.objects.create(
        incident=outage,
        actor=pending.system.member,
        revision=3,
        snapshot=original.snapshot | {"cancelled_at": pending.now.isoformat()},
    )
    reconcile_retrospective(pending.now)
    assert RetrospectiveUnit.objects.get(status="pending").replacement_key == original_key


def test_a_live_slot_protects_itself_and_a_day_ahead_issue_protects_its_day(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, plant, facts = retrospective_plant(monkeypatch)
    held_issue(facts, origin=MethodIssueOrigin.LIVE, issued_at=SLOT)
    held_issue(
        facts,
        origin=MethodIssueOrigin.LIVE,
        day=DAY + STEP,
        slot=SLOT + 2 * STEP,
        cutoff_at=SLOT + 2 * STEP,
    )
    slots = (
        Slot(DAY, SLOT + HOUR),
        Slot(DAY + STEP, SLOT + 2 * STEP),
        Slot(DAY + STEP, SLOT + STEP),
    )
    assert [a.state for a in classify_slots(plant, facts, capacity_of(plant), slots, NOW)] == [
        SlotState.HELD_LIVE,
        SlotState.HELD_LIVE,
        SlotState.ABSENT,
    ]


def test_a_live_issue_arriving_during_computation_prevents_replacement(
    pending: Morning,
    settings: LazySettings,
) -> None:
    unit = queued()
    recorded_access(pending.monkeypatch, settings)
    old = MethodIssue.objects.get()

    def insert_live() -> None:
        committed_elsewhere(
            lambda: held_issue(
                pending.facts,
                origin=MethodIssueOrigin.LIVE,
                slot=SLOT + HOUR,
                issued_at=SLOT + HOUR,
            )
        )

    fake_version(pending.monkeypatch, before_return=insert_live)
    deliver_retrospective_unit(unit.pk)
    unit.refresh_from_db()
    assert unit.outcome == "already_there"
    assert MethodIssue.objects.get(origin="retrospective") == old
    assert MethodIssue.objects.get(origin="live").slot_at == SLOT + HOUR


def test_pre_pin_estimates_use_each_meter_cutoff_and_heal_after_a_repair(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant, facts = retrospective_plant(monkeypatch)
    row = incident(system, plant, SLOT, None)
    first = row.revisions.get()
    assert current_incident_revision_ids(plant.pk, SLOT, SLOT + HOUR) == (first.pk,)
    assert select_incidents(plant.pk, SLOT, SLOT + HOUR, NOW)[0].overlaps(SLOT, SLOT + HOUR)
    monkeypatch.setattr(timezone, "now", lambda: NOW + HOUR)
    IncidentRevision.objects.create(incident=row, actor=system.member, revision=2, snapshot={})
    monkeypatch.setattr(timezone, "now", lambda: NOW + 2 * HOUR)
    IncidentRevision.objects.create(
        incident=row, actor=system.member, revision=3, snapshot=first.snapshot
    )
    slots = []
    cutoffs = [stamp.isoformat() for stamp in (NOW + 2 * HOUR, NOW + HOUR, NOW, NOW - STEP)]
    for index, stamp in enumerate([*cutoffs, "bad timestamp"]):
        slot = Slot(DAY, SLOT + index * HOUR)
        slots.append(slot)
        held_issue(
            facts,
            slot=slot.slot_at,
            issued_at=NOW + 2 * HOUR,
            inputs={
                "as_of": (NOW + 2 * HOUR).isoformat(),
                "meter_known_by": stamp,
            },
        )
    results = classify_slots(plant, facts, capacity_of(plant), slots, NOW + 2 * HOUR)
    assert [a.state for a in results] == [SlotState.CURRENT, *[SlotState.STALE] * 4]


@pytest.mark.parametrize(
    "problem", [DamagedStoredDataError("other", 1, "KeyError"), ArithmeticError()]
)
def test_unrelated_faults_are_never_recorded_as_outage_damage(
    pending: Morning, problem: Exception
) -> None:
    def fault(*args: object, **kwargs: object) -> None:
        raise problem

    pending.monkeypatch.setattr(retrospective_freshness, "newest_incident_intervals", fault)
    with pytest.raises(type(problem)):
        classify_slots(
            pending.plant, pending.facts, capacity_of(pending.plant), (Slot(DAY, SLOT),), NOW
        )


@pytest.mark.parametrize("edit", ["capacity", "move", "damage", "removed"])
def test_a_replacement_claim_rechecks_the_source_and_plant(pending: Morning, edit: str) -> None:
    unit = queued()
    pending.now += HOUR
    if edit == "capacity":
        count_stations(pending.plant, pending.system.admin, pending.now, 29)
    elif edit == "move":
        Region.objects.filter(pk=pending.plant.region_id).update(latitude=39.5)
    elif edit == "removed":
        MethodIssue.objects.filter(origin="retrospective").delete()
    else:
        outage = incident(pending.system, pending.plant, SLOT, None)
        IncidentRevision.objects.create(
            incident=outage, actor=pending.system.member, revision=2, snapshot={}
        )
    deliver_retrospective_unit(unit.pk)
    unit.refresh_from_db()
    assert (unit.attempts, unit.outcome) == (0, "not_computed")
    assert unit.reason == ("invalid_evidence" if edit == "damage" else "superseded_inputs")
    assert unit.request.status == "finished"


def test_an_unrelated_outage_is_checked_only_once_and_suspension_closes_work(
    pending: Morning,
) -> None:
    unit = queued()
    pending.now += HOUR
    incident(pending.system, pending.plant, SLOT + 4 * STEP, None)
    reconcile_retrospective(pending.now)
    with CaptureQueriesContext(connection) as sql:
        reconcile_retrospective(pending.now)
    assert not any("FOR UPDATE" in q["sql"] for q in sql)
    unit.refresh_from_db()
    assert unit.status == "pending"
    Region.objects.filter(pk=pending.plant.region_id).update(status="suspended")
    reconcile_retrospective(pending.now)
    unit.refresh_from_db()
    assert unit.reason == "superseded_inputs"
    assert unit.request.status == "finished"


def test_stale_planning_decisions_are_harmless_after_another_scan_or_claim(
    pending: Morning,
) -> None:
    planner = retrospective_reconcile._Planner()
    decision = next(planner.candidates(NOW))
    unit = queued()
    planner.reconcile(decision, NOW)
    assert RetrospectiveRequest.objects.count() == 1
    pending.now += HOUR
    count_stations(pending.plant, pending.system.admin, pending.now, 29)
    sweep = next(planner.candidates(pending.now))
    assert sweep.request_id == unit.request_id
    deliver_retrospective_unit(unit.pk)
    planner.reconcile(sweep, pending.now)
    assert RetrospectiveUnit.objects.get().reason == "superseded_inputs"


def test_planning_rechecks_the_morning_window_and_never_waits_on_a_busy_plant(
    pending: Morning,
) -> None:
    planner = retrospective_reconcile._Planner()
    decision = next(planner.candidates(NOW))
    pending.now = NOW.replace(hour=5, minute=25)
    planner.reconcile(decision, pending.now)
    assert not RetrospectiveRequest.objects.exists()
    pending.now = NOW
    with row_locked_elsewhere(Plant, pending.plant.pk):
        reconcile_retrospective(NOW)
    assert not RetrospectiveRequest.objects.exists()
    assert queued().status == "pending"


def test_automatic_refresh_skips_a_slot_that_no_longer_targets_the_next_local_day(
    pending: Morning,
) -> None:
    other = held_issue(pending.facts, slot=SLOT.replace(hour=21))
    unit = queued()
    assert (unit.slot_at, unit.target_date) == (SLOT, DAY)
    assert unit.replaces_issue_id != other.pk


def test_automatic_refresh_yields_when_live_work_starts_during_classification(
    pending: Morning,
) -> None:
    def enter_window(*args: Any, **kwargs: Any) -> tuple[SlotAssessment, ...]:
        result = classify_slots(*args, **kwargs)
        pending.now = (NOW + STEP).replace(hour=5, minute=25)
        return result

    with pending.monkeypatch.context() as patch:
        patch.setattr(retrospective_reconcile, "classify_slots", enter_window)
        reconcile_retrospective(NOW)
    assert not RetrospectiveRequest.objects.exists()
    pending.now = NOW + STEP
    assert queued().status == "pending"


@pytest.mark.parametrize("missing", ["layout", "configuration"])
def test_automatic_replacement_waits_for_a_usable_plant(pending: Morning, missing: str) -> None:
    if missing == "layout":
        set_plant_mounting(pending.plant, MountingType.FIXED)
    else:
        Plant.objects.filter(pk=pending.plant.pk).update(current_configuration=None)
    reconcile_retrospective(NOW)
    assert not RetrospectiveRequest.objects.exists()


@pytest.mark.parametrize("failure", ["open", "constraint", "operational"])
def test_planning_defers_database_failures_except_open_request_conflicts(
    pending: Morning, failure: str
) -> None:
    original = retrospective.create_locked_request

    def fail(
        request: RetrospectiveRequest, assessments: tuple[SlotAssessment, ...]
    ) -> RetrospectiveRequest:
        if failure == "operational":
            raise OperationalError("interrupted")
        if failure == "constraint":
            request.first_day = request.last_day + STEP
        original(request, assessments)
        request.pk = None
        return original(request, assessments)

    with pending.monkeypatch.context() as patch:
        patch.setattr(retrospective, "create_locked_request", fail)
        if failure == "open":
            reconcile_retrospective(NOW)
        else:
            with pytest.raises(ItemsFailedError):
                reconcile_retrospective(NOW)
    assert not RetrospectiveRequest.objects.exists()
    reconcile_retrospective(NOW)
    assert RetrospectiveRequest.objects.exists() == (failure == "open")


@pytest.mark.parametrize("failure", ["weather", "delete", "outages"])
def test_bad_replacement_provenance_or_unexpected_deletion_never_loses_the_source(
    pending: Morning,
    settings: LazySettings,
    failure: str,
) -> None:
    from pyracast.method_forecasts import retrospective_runtime

    old = MethodIssue.objects.get()
    unit = queued()
    recorded_access(pending.monkeypatch, settings)
    fake_version(pending.monkeypatch)
    for member in (Member.GFS, Member.ICON_GLOBAL):
        held_run(SLOT.replace(hour=0, minute=0), member=member, fetched_at=NOW)
    if failure == "delete":
        pending.monkeypatch.setattr(QuerySet, "delete", lambda self: (0, {}))
        with pytest.raises(RuntimeError, match="exactly one"):
            deliver_retrospective_unit(unit.pk)
    else:
        compute = retrospective_runtime.compute_retrospective

        def damage(*args: Any) -> retrospective_runtime.RetrospectiveResult:
            result = compute(*args)
            if failure == "weather":
                result.rows[0].inputs["target_runs"] = {}
            else:
                result.rows[0].inputs["incident_revision_ids"] = [1]
            return result

        pending.monkeypatch.setattr(retrospective_runtime, "compute_retrospective", damage)
        deliver_retrospective_unit(unit.pk)
        unit.refresh_from_db()
        assert unit.reason == ("method_error" if failure == "weather" else "superseded_inputs")
    assert MethodIssue.objects.get() == old
