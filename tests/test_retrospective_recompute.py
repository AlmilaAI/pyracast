from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from io import BytesIO
from threading import Barrier
from typing import Any

import pytest
from django.conf import LazySettings
from django.core import mail
from django.db import IntegrityError, OperationalError, connection, connections, transaction
from django.db.models import QuerySet
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from openpyxl import load_workbook
from psycopg.errors import CheckViolation, LockNotAvailable

from pyracast.accounts.authorization import Member as Operator
from pyracast.background.deadlines import LEASE
from pyracast.db import violated_constraint
from pyracast.errors import ConflictError, DomainError, ErrorCode
from pyracast.forecast_method.contract import Member
from pyracast.incidents.models import IncidentRevision, PlantIncident
from pyracast.incidents.operations import finish_incident
from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts import retrospective, retrospective_runtime
from pyracast.method_forecasts.models import MethodSlotJob, RetrospectiveRequest, RetrospectiveUnit
from pyracast.method_forecasts.plan_replay import verified_plan_replays
from pyracast.method_forecasts.retrospective import (
    day_ahead_slot,
    read_selection,
    selection_preview,
    start_retrospective,
)
from pyracast.method_forecasts.retrospective_freshness import SlotState, classify_slots
from pyracast.method_forecasts.retrospective_runtime import (
    compute_retrospective,
    deliver_retrospective_unit,
)
from pyracast.notifications.models import NotificationDelivery, ReminderSchedule
from pyracast.orchestration.reconcile import reconcile
from pyracast.plants.api import OFFICIAL_PLAN_READ
from pyracast.plants.capacity import StorageSpec, capacity_rows
from pyracast.plants.comparison_workbook import comparison_workbook
from pyracast.plants.issued_forecasts import issue_at_current_basis
from pyracast.plants.models import (
    MeasurementBasis,
    MethodIssue,
    MethodIssueOrigin,
    PlantConfiguration,
    PlantMethodFacts,
)
from pyracast.plants.performance import ComparedDay, ComparisonResult, plant_production_comparison
from pyracast.regions.models import Region
from pyracast.trash import trash_region
from tests.support.concurrency import committed_elsewhere, paused_in
from tests.support.incidents import incident
from tests.support.invariants import stored_again
from tests.support.method_issues import (
    VERSION,
    capacity_of,
    count_stations,
    enrol_capacity,
    enroll,
    fake_version,
    issue_only_by,
    neutral_plant,
    recorded_access,
)
from tests.support.morning import DAY as STEP
from tests.support.morning import HOUR, Morning
from tests.support.past_days import (
    correct,
    correct_meter_point,
    inverters_at_the_export_limit,
)
from tests.support.production_changes import edit, write
from tests.support.retrospective import (
    DAY,
    NOW,
    SLOT,
    TIMES,
    held_issue,
    held_run,
    retrospective_plant,
)
from tests.support.series_reads import (
    SeriesReads,
    company_plan,
    local_day,
    official_day,
    official_mapping,
)

pytestmark = pytest.mark.django_db(transaction=True)
JULY = date(2026, 7, 18)
OCTOBER = date(2026, 10, 25)
FIRST_MORNING = datetime(2026, 12, 1, 5, 40, tzinfo=UTC)
EDIT = datetime(2026, 12, 14, 12, tzinfo=UTC)


@pytest.fixture
def site(monkeypatch: pytest.MonkeyPatch, settings: LazySettings) -> Morning:
    system, plant, facts = retrospective_plant(monkeypatch)
    count_stations(plant, system.admin, NOW)
    scenario = Morning(system, plant, facts, monkeypatch, now=NOW + STEP)
    monkeypatch.setattr(timezone, "now", lambda: scenario.now)
    recorded_access(monkeypatch, settings)
    issue_only_by(monkeypatch, VERSION)
    scenario.transport()
    return scenario


def midnight(day: date) -> datetime:
    return local_day_bounds(day, "Europe/Istanbul")[0]


def outage(
    site: Morning,
    first: date,
    stations: list[int],
    *,
    end: date | None = None,
    prior: PlantIncident | None = None,
) -> PlantIncident:
    return incident(
        site.system,
        site.plant,
        midnight(first),
        midnight(end) if end else None,
        effect="stations_out",
        stations_out=stations,
        incident_id=prior.pk if prior else None,
        expected_revision=prior.revision if prior else None,
    )


def cancel(site: Morning, row: PlantIncident) -> None:
    finish_incident(
        Operator(site.system.member),
        site.system.tenant.pk,
        site.system.region.pk,
        site.plant.pk,
        incident_id=row.pk,
        expected_revision=row.revision,
        cancel=True,
    )


def estimate(
    site: Morning, day: date = DAY, *, offset: int = 0, pins: dict[str, object] | None = None
) -> MethodIssue:
    stamp = site.now.isoformat()
    return held_issue(
        site.facts,
        day=day,
        slot=day_ahead_slot(day).slot_at + offset * HOUR,
        issued_at=site.now,
        inputs=pins
        if pins is not None
        else {
            "as_of": stamp,
            "meter_known_by": stamp,
            "incident_revision_ids": [],
            "facts_sha256": "a" * 64,
        },
    )


def weather(day: date, fetched: datetime) -> None:
    for member in (Member.ICON_GLOBAL, Member.GFS):
        held_run(datetime.combine(day, datetime.min.time(), UTC), fetched_at=fetched, member=member)


def save_estimate(site: Morning, day: date, *, offset: int = 0) -> MethodIssue:
    slot = day_ahead_slot(day).slot_at + offset * HOUR
    result = compute_retrospective(
        site.plant, site.facts, capacity_of(site.plant), slot, site.now, lambda: 0
    )
    assert result.reason is None
    (row,) = result.rows
    row.save()
    return row


def queue(site: Morning, count: int = 1) -> RetrospectiveRequest:
    before = RetrospectiveRequest.objects.count()
    reconcile(site.now)
    assert RetrospectiveRequest.objects.count() == before + 1
    request = RetrospectiveRequest.objects.latest("pk")
    assert request.plant_id == site.plant.pk
    assert request.units.count() == count
    assert request.actor_id is None
    return request


def replace_all(request: RetrospectiveRequest) -> None:
    for unit in request.units.order_by("-target_date", "-slot_at"):
        deliver_retrospective_unit(unit.pk)
        unit.refresh_from_db()
        assert (unit.outcome, unit.reason) == ("replaced", "")
    request.refresh_from_db()
    assert request.status == "finished"


def manual(site: Morning, day: date = DAY) -> RetrospectiveRequest:
    return start_retrospective(
        site.system.admin,
        site.system.region.pk,
        day,
        day,
        TIMES,
        expected_facts=site.facts.pk,
        expected_capacity=capacity_of(site.plant).pk,
        now=site.now,
    )


def morning_rows(site: Morning, *, refused: bool = False) -> None:
    MethodSlotJob.objects.create(
        plant=site.plant,
        slot_at=FIRST_MORNING,
        available_at=FIRST_MORNING,
        status="succeeded",
        finished_at=FIRST_MORNING,
    )
    held_issue(
        site.facts,
        day=FIRST_MORNING.date(),
        slot=FIRST_MORNING,
        origin=MethodIssueOrigin.LIVE,
        issued_at=FIRST_MORNING,
        cutoff_at=FIRST_MORNING - HOUR,
    )
    MethodIssue.objects.create(
        plant=site.plant,
        capacity=capacity_of(site.plant),
        facts=site.facts,
        configuration=site.plant.current_configuration,
        slot_at=FIRST_MORNING,
        reference_at=FIRST_MORNING,
        issued_at=FIRST_MORNING,
        target_date=FIRST_MORNING.date() + STEP,
        cutoff_at=FIRST_MORNING + 23 * HOUR,
        version=VERSION,
        mode="paid",
        status="too_few_members" if refused else "issued",
        payloads=None if refused else {"60": {}},
        outage_scenarios=None if refused else {"60": {}},
        steps=None if refused else [{}],
    )


def stored(rows: QuerySet[MethodIssue]) -> list[dict[str, Any]]:
    return [dict(row) for row in rows.order_by("pk").values()]


def training(site: Morning, first: date, last: date) -> None:
    site.facts = PlantMethodFacts.objects.create(
        plant=site.plant,
        revision=2,
        latitude=39,
        longitude=35,
        history_from=first,
        altitude_m=1000,
        recorded_at=NOW,
        actor=site.system.admin,
        reason="Start of meter history",
    )
    for offset in range((last - first).days + 1):
        day = first + offset * STEP
        weather(day, NOW)
        site.meter_day(day, energy_mwh=12)


def test_only_estimates_that_could_learn_the_return_are_renewed_once(site: Morning) -> None:
    training(site, DAY - 12 * STEP, DAY - 6 * STEP)
    for offset in range(-5, 1):
        weather(DAY + offset * STEP, NOW)
    for offset in (-5, -4, -3):
        start = midnight(DAY + offset * STEP)
        write(
            site.system,
            site.plant,
            [edit(start + h * HOUR, 0 if 10 <= h < 15 else 12) for h in range(9, 16)],
        )
    site.meter_day(DAY - 2 * STEP, energy_mwh=50)
    start = midnight(DAY - 12 * STEP)
    outage_record = incident(site.system, site.plant, start, start + HOUR)
    stamp = site.now.isoformat()
    pins: dict[str, object] = {
        "as_of": stamp,
        "meter_known_by": stamp,
        "incident_revision_ids": [outage_record.revisions.get().pk],
        "meter_sha256": "a" * 64,
        "stood_hours": [],
    }
    earlier = estimate(site, DAY - STEP, pins=pins)
    old = estimate(site, DAY, pins=pins)
    site.now = EDIT
    request = queue(site)
    assert request.units.get().replaces_issue_id == old.pk
    replace_all(request)
    earlier.refresh_from_db()
    row = MethodIssue.objects.get(plant=site.plant, target_date=DAY)
    assert len(row.inputs["stood_hours"]) == 3
    reconcile(site.now)
    assert RetrospectiveRequest.objects.count() == 1


def test_late_outages_replace_only_days_that_read_them(site: Morning) -> None:
    training(site, JULY - 75 * STEP, OCTOBER + STEP)
    for day in (JULY - STEP, JULY, JULY + STEP, OCTOBER, OCTOBER + STEP):
        save_estimate(site, day)
    save_estimate(site, OCTOBER, offset=1)
    morning_rows(site)
    untouched = MethodIssue.objects.exclude(origin="retrospective", target_date__gte=JULY)
    before = stored(untouched)
    site.now = EDIT
    incident(
        site.system,
        site.plant,
        midnight(site.facts.history_from - STEP),
        midnight(site.facts.history_from),
    )
    first = outage(site, JULY, [1])
    second = outage(site, OCTOBER, [1, 2, 3])
    request = queue(site, 5)
    assert request.units.filter(target_date=OCTOBER).count() == 2
    assert not request.units.filter(target_date__lt=JULY).exists()
    replace_all(request)
    assert stored(untouched) == before
    for row in MethodIssue.objects.filter(origin="retrospective", target_date__gte=JULY):
        revisions = [first.revisions.get().pk]
        if row.target_date >= OCTOBER:
            revisions.append(second.revisions.get().pk)
        assert row.inputs["incident_revision_ids"] == revisions
        result = compute_retrospective(
            site.plant, site.facts, capacity_of(site.plant), row.slot_at, site.now, lambda: 0
        )
        assert result.inputs is not None
        fact = [f for f in result.inputs.plant.facts_by_date if f.first_day <= row.target_date][-1]
        assert fact.dc_mw == pytest.approx(92 * (25 if row.target_date >= OCTOBER else 27) / 28)
        assert fact.export_limit_mw == 70
        assert result.rows[0].payloads == row.payloads
    reconcile(site.now)
    assert RetrospectiveRequest.objects.count() == 1
    site.now += HOUR
    moved = outage(site, JULY + STEP, [1], end=JULY + 2 * STEP, prior=first)
    replace_all(queue(site, 5))
    site.now += HOUR
    cancel(site, moved)
    replace_all(queue(site, 4))
    assert stored(untouched) == before
    assert site.received == []
    assert mail.outbox == []
    assert not NotificationDelivery.objects.exists()


def test_an_estimate_that_keeps_no_whole_plant_is_calculated_again_once(site: Morning) -> None:
    """Only a forecast from before a loss was laid on it can lack the plant without the loss."""
    training(site, OCTOBER - 75 * STEP, OCTOBER + STEP)
    outage(site, OCTOBER, [1, 2, 3])
    site.now += HOUR
    before, on_the_day = (save_estimate(site, day) for day in (OCTOBER - STEP, OCTOBER))
    morning_rows(site)
    reconcile(site.now)
    assert not RetrospectiveRequest.objects.exists()

    for row in (before, on_the_day):
        stored_again(row, stages=None)
    request = queue(site)
    assert request.units.get().target_date == OCTOBER
    replace_all(request)

    assert "whole_plant" in (MethodIssue.objects.get(target_date=OCTOBER).stages or {})
    reconcile(site.now)
    assert RetrospectiveRequest.objects.count() == 1


def test_whole_plant_stages_check_is_omitted_for_unaffected_days_and_scoped_to_partial_losses(
    site: Morning,
) -> None:
    stopped = OCTOBER - 2 * STEP
    unaffected = OCTOBER - STEP
    affected = OCTOBER
    whole_stop = incident(site.system, site.plant, midnight(stopped), midnight(stopped + STEP))
    partial = outage(site, affected, [1], end=affected + STEP)
    whole_rev = whole_stop.revisions.get().pk
    partial_rev = partial.revisions.get().pk
    site.now += HOUR
    stamp = site.now.isoformat()

    stopped_issue = estimate(
        site,
        stopped,
        pins={
            "as_of": stamp,
            "meter_known_by": stamp,
            "incident_revision_ids": [whole_rev],
            "facts_sha256": "a" * 64,
        },
    )
    unaffected_issue = estimate(
        site,
        unaffected,
        pins={
            "as_of": stamp,
            "meter_known_by": stamp,
            "incident_revision_ids": [whole_rev],
            "facts_sha256": "a" * 64,
        },
    )
    affected_issue = estimate(
        site,
        affected,
        pins={
            "as_of": stamp,
            "meter_known_by": stamp,
            "incident_revision_ids": sorted([whole_rev, partial_rev]),
            "facts_sha256": "a" * 64,
        },
    )
    stored_again(stopped_issue, stages=None)
    stored_again(unaffected_issue, stages={"analog": [1.0]})

    capacity = capacity_of(site.plant)
    with CaptureQueriesContext(connection) as unaffected_queries:
        unaffected_results = classify_slots(
            site.plant,
            site.facts,
            capacity,
            (day_ahead_slot(stopped), day_ahead_slot(unaffected)),
            site.now,
        )
    assert [a.state for a in unaffected_results] == [SlotState.CURRENT, SlotState.CURRENT]
    assert not any('"stages"' in query["sql"] for query in unaffected_queries)

    for stages_value, expected in (
        (None, SlotState.STALE),
        ({"analog": [1.0]}, SlotState.STALE),
        ({"whole_plant": None}, SlotState.CURRENT),
        ({"whole_plant": {}}, SlotState.CURRENT),
    ):
        stored_again(affected_issue, stages=stages_value)
        with CaptureQueriesContext(connection) as mixed_queries:
            results = classify_slots(
                site.plant,
                site.facts,
                capacity,
                (day_ahead_slot(unaffected), day_ahead_slot(affected)),
                site.now,
            )
        assert [a.state for a in results] == [SlotState.CURRENT, expected]
        stages_queries = [q["sql"] for q in mixed_queries if '"stages"' in q["sql"]]
        assert len(stages_queries) == 1
        assert '"diagnostics"' not in stages_queries[0]
        assert f'"plants_methodissue"."id" IN ({affected_issue.pk})' in stages_queries[0]
        assert '"stages" ?' in stages_queries[0]


def test_whole_plant_scoping_preserves_version_reserve_held_and_json_null_distinctions(
    site: Morning,
) -> None:
    days = tuple(OCTOBER + offset * STEP for offset in range(5))
    partial = outage(site, days[0], [1], end=days[-1] + STEP)
    partial_rev = partial.revisions.get().pk
    site.now += HOUR
    stamp = site.now.isoformat()
    capacity = capacity_of(site.plant)

    old_version = held_issue(
        site.facts,
        day=days[0],
        slot=day_ahead_slot(days[0]).slot_at,
        issued_at=site.now,
        version="open-blend-v6",
        inputs={
            "as_of": stamp,
            "meter_known_by": stamp,
            "incident_revision_ids": [partial_rev],
            "facts_sha256": "a" * 64,
        },
    )
    stored_again(old_version, stages={"analog": [1.0]})
    [old_stale] = classify_slots(
        site.plant, site.facts, capacity, (day_ahead_slot(days[0]),), site.now
    )
    assert old_stale.state == SlotState.STALE
    assert old_stale.by_an_earlier_method
    assert old_stale.source_version == "open-blend-v6"

    stored_again(old_version, stages={"whole_plant": None})
    [old_other] = classify_slots(
        site.plant, site.facts, capacity, (day_ahead_slot(days[0]),), site.now
    )
    assert old_other.state == SlotState.OTHER_VERSION
    assert old_other.by_an_earlier_method
    assert old_other.source_version == "open-blend-v6"

    for day, reserve_value in ((days[1], VERSION), (days[2], None)):
        slot = day_ahead_slot(day)
        held_issue(
            site.facts,
            day=day,
            slot=slot.slot_at,
            origin=MethodIssueOrigin.LIVE,
            issued_at=slot.slot_at,
            diagnostics={"reserve_for": reserve_value},
        )
        [assessment] = classify_slots(site.plant, site.facts, capacity, (slot,), site.now)
        assert assessment.state == SlotState.HELD_LIVE

    held_slot = day_ahead_slot(days[3])
    held_issue(
        site.facts,
        day=days[3],
        slot=held_slot.slot_at,
        origin=MethodIssueOrigin.LIVE,
        issued_at=held_slot.slot_at,
        diagnostics={},
    )
    with CaptureQueriesContext(connection) as held_queries:
        [held_assessment] = classify_slots(site.plant, site.facts, capacity, (held_slot,), site.now)
    assert held_assessment.state == SlotState.HELD_LIVE
    assert not any('"stages"' in query["sql"] for query in held_queries)

    meter_slot = day_ahead_slot(days[4])
    meter_issue = held_issue(
        site.facts,
        day=days[4],
        slot=meter_slot.slot_at,
        issued_at=site.now,
        inputs={
            "as_of": stamp,
            "incident_revision_ids": [partial_rev],
            "facts_sha256": "a" * 64,
        },
    )
    stored_again(meter_issue, stages={"whole_plant": {}})
    [missing_cutoff] = classify_slots(site.plant, site.facts, capacity, (meter_slot,), site.now)
    assert missing_cutoff.state == SlotState.CURRENT

    stored_again(
        meter_issue,
        inputs={
            "as_of": stamp,
            "meter_known_by": None,
            "incident_revision_ids": [partial_rev],
            "facts_sha256": "a" * 64,
        },
    )
    [json_null_cutoff] = classify_slots(site.plant, site.facts, capacity, (meter_slot,), site.now)
    assert json_null_cutoff.state == SlotState.STALE


@pytest.mark.parametrize("change", ["capacity", "facts", "prepin", "damaged"])
def test_new_records_refresh_pins_even_when_figures_match(site: Morning, change: str) -> None:
    fake_version(site.monkeypatch)
    weather(DAY - STEP, NOW)
    if change in ("prepin", "damaged"):
        old = estimate(
            site,
            pins={"as_of": site.now.isoformat()}
            if change == "prepin"
            else {"incident_revision_ids": [True]},
        )
    else:
        old = save_estimate(site, DAY)
    site.now = EDIT
    if change == "capacity":
        count_stations(site.plant, site.system.admin, site.now, 30)
    elif change == "facts":
        site.facts = PlantMethodFacts.objects.create(
            plant=site.plant,
            revision=2,
            latitude=39,
            longitude=35,
            history_from=site.facts.history_from,
            altitude_m=1001,
            actor=site.system.admin,
            recorded_at=site.now,
            reason="New altitude",
        )
    elif change == "prepin":
        cancel(site, outage(site, JULY, [5]))
        reconcile(site.now)
        assert not RetrospectiveRequest.objects.exists()
        outage(site, JULY, [5], end=JULY + STEP)
    request = queue(site)
    replace_all(request)
    current = MethodIssue.objects.get()
    assert current.pk != old.pk
    assert current.capacity_id == capacity_of(site.plant).pk
    assert current.facts_id == site.facts.pk
    assert current.inputs["as_of"] == site.now.isoformat()
    if change in ("capacity", "facts"):
        assert current.steps == old.steps
    reconcile(site.now)
    assert RetrospectiveRequest.objects.count() == 1


def stale(site: Morning) -> MethodIssue:
    fake_version(site.monkeypatch)
    weather(DAY - STEP, NOW)
    old = save_estimate(site, DAY)
    site.now = EDIT
    count_stations(site.plant, site.system.admin, site.now, 30)
    return old


def comparison(site: Morning, day: date = DAY) -> ComparisonResult:
    return plant_production_comparison(
        Operator(site.system.member),
        site.system.tenant.pk,
        site.system.region.pk,
        site.plant.pk,
        start_date=day,
        end_date=day,
        official_plan_read=OFFICIAL_PLAN_READ,
    )


def test_readers_see_one_committed_estimate_throughout_replacement(site: Morning) -> None:
    old = stale(site)
    unit = queue(site).units.get()
    before = comparison(site).days
    assert before[0].forecast_slot_at is not None
    assert any(h.forecast_energy_mwh is not None for h in before[0].hours)

    def read() -> tuple[int, tuple[ComparedDay, ...]]:
        return MethodIssue.objects.get().pk, comparison(site).days

    _, during = paused_in(
        site.monkeypatch,
        MethodIssue.objects,
        "bulk_create",
        lambda: deliver_retrospective_unit(unit.pk),
        read,
    )
    assert during == (old.pk, before)
    assert MethodIssue.objects.get().pk != old.pk
    assert comparison(site).days[0].hours == before[0].hours


def test_interrupted_insert_rolls_back_and_redelivery_replaces_only_once(site: Morning) -> None:
    stale(site)
    old = stored(MethodIssue.objects.all())
    unit = queue(site).units.get()

    def interrupt(*args: object, **kwargs: object) -> None:
        assert not MethodIssue.objects.exists()
        raise RuntimeError("interrupted insert")

    with site.monkeypatch.context() as failure:
        failure.setattr(MethodIssue.objects, "bulk_create", interrupt)
        with pytest.raises(RuntimeError, match="interrupted insert"):
            deliver_retrospective_unit(unit.pk)
    assert stored(MethodIssue.objects.all()) == old
    site.now += LEASE
    deliver_retrospective_unit(unit.pk)
    new = MethodIssue.objects.get()
    assert new.pk != old[0]["id"]
    deliver_retrospective_unit(unit.pk)
    assert MethodIssue.objects.get() == new
    unit.refresh_from_db()
    assert (unit.attempts, unit.outcome, unit.request.status) == (2, "replaced", "finished")


def delivery(site: Morning, old: MethodIssue, field: str) -> None:
    schedule, _ = ReminderSchedule.objects.get_or_create(
        region=site.system.region, defaults={"effective_from": NOW}
    )
    kwargs: dict[str, object] = {
        "schedule": schedule,
        "scheduled_for": site.now,
        "available_at": site.now,
        "region_revision": site.system.region.revision,
        "preparation_deadline": site.now + HOUR,
        field: old,
    }
    NotificationDelivery.objects.create(**kwargs)


def test_late_delivery_waits_for_the_locked_estimate_and_cannot_commit(site: Morning) -> None:
    old = stale(site)
    unit = queue(site).units.get()
    ReminderSchedule.objects.get_or_create(
        region=site.system.region, defaults={"effective_from": NOW}
    )

    def insert() -> None:
        with pytest.raises(IntegrityError) as error, transaction.atomic():
            delivery(site, old, "method_issue")
        assert isinstance(error.value.__cause__, CheckViolation)
        assert error.value.__cause__.sqlstate == "23514"

    paused_in(
        site.monkeypatch,
        QuerySet,
        "delete",
        lambda: deliver_retrospective_unit(unit.pk),
        insert,
        require_blocking=True,
    )
    assert MethodIssue.objects.get().pk != old.pk
    assert not NotificationDelivery.objects.exists()


@pytest.mark.parametrize(
    "reason", ["too_few_members", "invalid_evidence", "attempts_exhausted", "method_error"]
)
def test_refusals_retain_the_estimate_until_inputs_change(
    site: Morning, settings: LazySettings, reason: str, caplog: pytest.LogCaptureFixture
) -> None:
    stale(site)
    damaged_revision: IncidentRevision | None = None
    if reason == "invalid_evidence":
        row = outage(site, JULY, [1])
        damaged_revision = IncidentRevision.objects.create(
            incident=row, revision=2, actor=site.system.member, snapshot={}
        )
    elif reason == "too_few_members":
        fake_version(site.monkeypatch, status="too_few_members")
    elif reason == "method_error":
        settings.PYRACAST_OPENMETEO_API_KEY = ""
    else:

        def unavailable(*args: object, **kwargs: object) -> None:
            raise OperationalError("unavailable")

        site.monkeypatch.setattr(retrospective_runtime, "compute_retrospective", unavailable)
    before = stored(MethodIssue.objects.all())
    unit = queue(site).units.get()
    for _ in range(3):
        if unit.status == "done":
            break
        site.now = unit.available_at
        deliver_retrospective_unit(unit.pk)
        unit.refresh_from_db()
    assert (unit.status, unit.outcome, unit.reason) == ("done", "not_computed", reason)
    assert stored(MethodIssue.objects.all()) == before
    if reason == "invalid_evidence":
        assert damaged_revision is not None
        caplog.clear()
        with (
            caplog.at_level("WARNING", logger="pyracast.stored_data"),
            pytest.raises(DomainError) as exc_info,
        ):
            comparison(site)
        assert exc_info.value.code == ErrorCode.CALCULATION_OUT_OF_RANGE
        assert any(
            "forecast_read_fault" in record.getMessage()
            and "step=comparison" in record.getMessage()
            and f"record=incident_revision:{damaged_revision.pk}" in record.getMessage()
            for record in caplog.records
        )
        assert stored(MethodIssue.objects.all()) == before
    else:
        compared = comparison(site).days[0]
        assert compared.forecast_slot_at is not None
        assert any(h.forecast_energy_mwh is not None for h in compared.hours)
    reconcile(site.now)
    assert RetrospectiveRequest.objects.count() == 1
    selection = read_selection(site.plant, site.now)
    assert selection is not None
    assert selection_preview(selection, DAY, DAY).refused_before == 1
    retry = manual(site)
    assert retry.units.get().status == ("done" if reason == "invalid_evidence" else "pending")


def test_corrupt_outage_during_preparation_has_a_distinct_reason(site: Morning) -> None:
    row = outage(site, JULY, [2])
    IncidentRevision.objects.create(incident=row, revision=2, snapshot={}, actor=site.system.member)
    result = compute_retrospective(
        site.plant, site.facts, capacity_of(site.plant), SLOT, site.now, lambda: 0
    )
    assert result.reason == "invalid_evidence"


@pytest.mark.parametrize(("days_later", "computed"), [(1, True), (0, False)])
def test_a_past_day_is_judged_by_the_capacity_rows_begun_by_then(
    site: Morning, days_later: int, computed: bool
) -> None:
    rows = capacity_rows(capacity_of(site.plant))
    first_day = DAY + timedelta(days=days_later)
    battery = replace(rows[-1], entry=99, first_day=first_day, storage=StorageSpec(present=True))
    held = [row for row in rows if row.first_day < first_day]
    enrol_capacity(site.plant, site.system.admin, site.now, (*held, battery))
    fake_version(site.monkeypatch)
    result = compute_retrospective(
        site.plant, site.facts, capacity_of(site.plant), SLOT, site.now, lambda: 0
    )
    assert result.reason == (None if computed else "unsupported_site_equipment")


def test_terminal_refusals_do_not_starve_older_slots(site: Morning) -> None:
    site.monkeypatch.setattr(retrospective, "MAX_UNITS", 1)
    estimate(site)
    estimate(site, DAY - STEP)
    site.now = EDIT
    outage(site, JULY, [1])
    unit = queue(site).units.get()
    assert unit.target_date == DAY
    deliver_retrospective_unit(unit.pk)
    unit.refresh_from_db()
    assert unit.outcome == "not_computed"
    assert queue(site).units.get().target_date == DAY - STEP


def test_an_edit_during_computation_supersedes_the_running_and_waiting_slots(site: Morning) -> None:
    stale(site)
    for index in range(1, 11):
        estimate(site, DAY - index * STEP, pins={})
    original = queue(site, 11)
    active = original.units.get(target_date=DAY)
    edits: list[PlantIncident] = []

    def edit() -> None:
        site.now += timedelta(seconds=1)
        edits.append(committed_elsewhere(lambda: outage(site, JULY, [3])))

    fake_version(site.monkeypatch, before_return=edit)
    old = stored(MethodIssue.objects.all())
    deliver_retrospective_unit(active.pk)
    active.refresh_from_db()
    assert active.reason == "superseded_inputs"
    assert original.units.filter(status="pending").count() == 10
    fresh = queue(site, 11)
    assert original.units.filter(reason="superseded_inputs", status="done").count() == 11
    original.refresh_from_db()
    assert original.status == "finished"
    site.now += HOUR
    cancel(site, edits[0])
    again = queue(site, 11)
    assert again.units.get(target_date=DAY).replacement_key == active.replacement_key
    assert fresh.units.filter(reason="superseded_inputs").count() == 11
    assert stored(MethodIssue.objects.all()) == old


def test_two_scans_and_a_manual_start_share_one_open_request(site: Morning) -> None:
    stale(site)
    barrier = Barrier(3)

    def start(auto: bool) -> None:
        try:
            barrier.wait(timeout=10)
            if auto:
                reconcile(site.now)
            else:
                try:
                    manual(site)
                except OperationalError as error:
                    if not isinstance(error.__cause__, LockNotAvailable):
                        raise
                except ConflictError:
                    assert RetrospectiveRequest.objects.filter(status="open").exists()
        finally:
            connections.close_all()

    with ThreadPoolExecutor(3) as pool:
        list(pool.map(start, [True, True, False]))
    assert RetrospectiveRequest.objects.filter(status="open").count() == 1
    assert RetrospectiveUnit.objects.filter(status="pending").count() == 1


def test_a_failed_live_morning_stays_and_its_day_is_not_calculated(site: Morning) -> None:
    morning_rows(site, refused=True)
    live = stored(MethodIssue.objects.filter(origin="live"))
    site.now = EDIT
    selection = read_selection(site.plant, site.now)
    assert selection is not None
    assert selection.period is not None
    assert selection.period.last == (EDIT - STEP).date()
    unit = manual(site, FIRST_MORNING.date() + STEP).units.get()
    assert (unit.status, unit.outcome) == ("done", "not_computed")
    refused = MethodIssue.objects.get(origin="live", target_date=unit.target_date)
    assert unit.reason == refused.status != "issued"
    assert stored(MethodIssue.objects.filter(origin="live")) == live


def test_first_morning_keeps_its_live_issue_and_refreshes_the_estimate(site: Morning) -> None:
    morning_rows(site, refused=True)
    estimate(site, FIRST_MORNING.date())
    weather(FIRST_MORNING.date() - STEP, NOW)
    fake_version(site.monkeypatch)
    live = stored(MethodIssue.objects.filter(origin="live"))
    site.now = EDIT
    outage(site, JULY, [2])
    replace_all(queue(site))
    assert stored(MethodIssue.objects.filter(origin="live")) == live


def test_comparison_workbook_and_plan_follow_in_service_capacity(site: Morning) -> None:
    from decimal import Decimal

    day = local_day(-1)
    training(site, day - 71 * STEP, day - STEP)
    read = SeriesReads(site.system, site.plant, site.facts, Client())
    read.meter(-1, 0)
    company_plan(read, -1, dict.fromkeys(range(24), 1))
    official_day(read, official_mapping(read, MeasurementBasis.NET_EXPORT), -1)
    old = save_estimate(site, day)
    morning_rows(site)
    live = stored(MethodIssue.objects.filter(origin="live"))
    site.now = EDIT

    def figures(data: ComparisonResult) -> tuple[Decimal, Decimal]:
        assert data.compared_days == 1
        assert data.plan_state == "paired"
        assert data.compared_intervals > 0
        assert data.forecast_error_average_mwh is not None
        prediction = sum(
            (
                h.forecast_energy_mwh
                for h in data.days[0].hours
                if h.forecast_energy_mwh is not None
            ),
            Decimal(0),
        )
        workbook = load_workbook(BytesIO(comparison_workbook(data)))
        try:
            hours_sheet = workbook["Hours"]
            headers = [str(cell.value or "") for cell in hours_sheet[1]]
            fc_col = headers.index("Model forecast (MWh)")
            wb_sum = sum(
                (
                    Decimal(str(row[fc_col]))
                    for row in hours_sheet.iter_rows(min_row=2, values_only=True)
                    if row[fc_col] is not None
                ),
                Decimal(0),
            )
            assert wb_sum == pytest.approx(prediction)
        finally:
            workbook.close()
        for name in (VERSION, "icon_global", "open-meteo"):
            assert name not in str(data).lower()
        return prediction, data.forecast_error_average_mwh

    before = figures(comparison(site, day))
    outage(site, day, list(range(1, 15)))
    replace_all(queue(site))
    new = MethodIssue.objects.get(origin="retrospective")
    assert new.pk != old.pk
    assert new.pk in verified_plan_replays(site.plant.pk, {new.pk})
    updated = figures(comparison(site, day))
    assert 0 < updated[0] < before[0]
    assert 0 < updated[1] < before[1]
    assert stored(MethodIssue.objects.filter(origin="live")) == live


def test_only_the_active_tenant_with_the_outage_is_recalculated(site: Morning) -> None:
    estimate(site)
    weather(DAY - STEP, NOW)
    fake_version(site.monkeypatch)
    for state in ("other", "suspended", "trashed"):
        system, plant = neutral_plant(site.monkeypatch, label=state)
        facts = enroll(system, plant, site.monkeypatch)
        held_issue(facts, inputs={"as_of": NOW.isoformat()})
        if state != "other":
            count_stations(plant, system.admin, NOW)
        if state == "suspended":
            Region.objects.filter(pk=plant.region_id).update(status="suspended")
        if state == "trashed":
            trash_region(Operator(system.member), system.tenant.pk, plant.region_id)
    site.now = EDIT
    site.monkeypatch.setattr(timezone, "now", lambda: site.now)
    others = MethodIssue.objects.exclude(plant=site.plant)
    before = stored(others)
    outage(site, JULY, [5])
    for _ in range(4):
        reconcile(site.now)
    assert list(RetrospectiveRequest.objects.values_list("plant_id", flat=True)) == [site.plant.pk]
    replace_all(RetrospectiveRequest.objects.get())
    assert stored(others) == before


def test_capacity_revision_queues_every_stored_slot_before_the_first_live_day(
    site: Morning,
) -> None:
    first = date(2026, 4, 4)
    for index in range(242):
        estimate(site, first + index * STEP)
    for index in range(9):
        estimate(site, OCTOBER + index * STEP, offset=1)
    morning_rows(site)
    site.now = EDIT
    outage(site, JULY, [1])
    second = outage(site, OCTOBER, [2])
    outage(site, OCTOBER, [1, 2], prior=second)
    outage(site, OCTOBER, [3])
    assert IncidentRevision.objects.count() == 4
    count_stations(site.plant, site.system.admin, site.now)
    reconcile(site.now)
    units = RetrospectiveUnit.objects.all()
    assert units.count() == 251
    assert units.values("target_date").distinct().count() == 242
    assert units.filter(target_date__gte=JULY).count() == 146
    assert units.filter(target_date__gte=JULY).values("target_date").distinct().count() == 137
    assert units.filter(status="pending").count() == 251
    assert RetrospectiveRequest.objects.get().times == ["08:40", "09:40"]


def test_retrospective_request_and_unit_constraints_reject_invalid_shapes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant, facts = retrospective_plant(monkeypatch)
    request = RetrospectiveRequest.objects.create(
        actor=system.admin,
        plant=plant,
        capacity=capacity_of(plant),
        facts=facts,
        first_day=DAY,
        last_day=DAY,
        times=list(TIMES),
        created_at=NOW,
    )
    unit = RetrospectiveUnit.objects.create(
        request=request, target_date=DAY, slot_at=SLOT, available_at=NOW
    )
    requests = RetrospectiveRequest.objects.filter(pk=request.pk)
    units = RetrospectiveUnit.objects.filter(pk=unit.pk)
    assert requests.values_list("origin", "actor_id").get() == ("manual", system.admin.pk)
    assert units.values_list("replaces_issue_id", "replacement_key").get() == (None, "")
    for constraint, changes in (
        ("retrospectiverequest_origin_chk", {"origin": "other"}),
        ("retrospectiverequest_origin_actor_chk", {"actor_id": None}),
        ("retrospectiveunit_replacement_chk", {"replaces_issue_id": 1}),
        (
            "retrospectiveunit_replacement_chk",
            {"replaces_issue_id": 0, "replacement_key": "a" * 64},
        ),
        (
            "retrospectiveunit_replacement_chk",
            {"replaces_issue_id": 1, "replacement_key": "g" * 64},
        ),
        (
            "retrospectiveunit_outcome_kind_chk",
            {"status": "done", "outcome": "replaced", "finished_at": NOW},
        ),
        (
            "retrospectiveunit_reason_chk",
            {
                "status": "done",
                "outcome": "not_computed",
                "reason": "other",
                "finished_at": NOW,
            },
        ),
    ):
        rows = requests if constraint.startswith("retrospectiverequest") else units
        with pytest.raises(IntegrityError) as error, transaction.atomic():
            rows.update(**changes)
        assert violated_constraint(error.value) == constraint


def test_corrected_production_changes_the_estimate_as_if_calculated_now(site: Morning) -> None:
    training(site, DAY - 75 * STEP, DAY)
    old = save_estimate(site, DAY)
    site.now += STEP
    for offset in range(1, 76):
        correct(site, DAY - offset * STEP, 6)
    [right] = compute_retrospective(
        site.plant, site.facts, capacity_of(site.plant), old.slot_at, site.now, lambda: 0
    ).rows
    energies = [row.payloads["60"]["energy_mwh"] for row in (old, right) if row.payloads]
    assert energies[1] < 0.8 * energies[0]
    site.now += HOUR
    replace_all(queue(site))
    renewed = MethodIssue.objects.get(origin="retrospective").payloads
    assert renewed is not None
    assert renewed["60"]["energy_mwh"] == pytest.approx(energies[1])
    reconcile(site.now)
    assert RetrospectiveRequest.objects.count() == 1
    assert mail.outbox == []


@pytest.mark.parametrize("registered_later", [False, True])
def test_a_missing_day_is_estimated_at_the_corrected_meter_point(
    site: Morning, registered_later: bool
) -> None:
    inverters_at_the_export_limit(site)
    if registered_later:
        PlantConfiguration.objects.filter(plant=site.plant).update(created_at=NOW)
    training(site, DAY - 75 * STEP, DAY)
    correct_meter_point(site)
    for offset in range(76):
        site.meter_day(DAY - offset * STEP)
    site.now += HOUR
    unit = manual(site).units.get()
    deliver_retrospective_unit(unit.pk)
    unit.refresh_from_db()
    assert (unit.outcome, unit.reason) == ("computed", "")
    assert MethodIssue.objects.filter(issue_at_current_basis(), origin="retrospective").exists()


@pytest.mark.parametrize("reserve", [True, False], ids=["morning-reserve", "older-version"])
def test_a_filed_plan_keeps_the_forecast_it_copied(site: Morning, reserve: bool) -> None:
    from tests.support.filed_plans import declaration, filed_url, signed_in
    from tests.support.method_email import issue
    from tests.support.updated_forecast_mail import lowered_version

    fake_version(site.monkeypatch)
    weather(DAY - STEP, NOW)
    site.now = SLOT - HOUR
    stop = outage(site, DAY, [1], end=DAY + STEP)
    old = issue(
        site.facts,
        DAY,
        SLOT,
        12,
        version=VERSION if reserve else "open-blend-v6",
        diagnostics={"reserve_for": VERSION, "method": {"record_days": 30}} if reserve else None,
    )
    site.now = SLOT + HOUR
    version = lowered_version(old, site.now, outages=(stop,))
    site.now += HOUR
    client, path = signed_in(site.system.member), filed_url(site.plant)
    forecast = client.get(
        path.replace("filed-plan/", "forecast/"), {"date": DAY.isoformat()}
    ).json()
    body = declaration(day=DAY) | {
        "action": "copied_forecast",
        "copied_figure": {
            "forecast_id": old.pk,
            "figure_stamp": forecast["figure_stamp"],
            "copied_at": forecast["as_of"],
            "copied_from_trial": True,
        },
    }
    response = client.post(path, body, content_type="application/json")
    assert response.status_code == 200, response.content
    confirmations = site.plant.filed_plan_confirmations
    row = confirmations.get()
    assert (row.method_issue_id, row.method_issue_version_id) == (old.pk, version.pk)
    assert row.incident_revision_ids == [stop.revisions.get().pk]
    assert row.hours.count() == 24
    plans: tuple[QuerySet[Any], ...] = (
        confirmations.all(),
        row.hours.all(),
        MethodIssue.objects.filter(pk=old.pk),
        old.versions.all(),
    )
    before = [stored(rows) for rows in plans]
    with pytest.raises(IntegrityError, match="immutable"):
        confirmations.update(method_issue_version=None)

    site.now = EDIT
    unit = manual(site).units.get()
    deliver_retrospective_unit(unit.pk)
    unit.refresh_from_db()
    assert (unit.outcome, unit.reason) == ("already_there", "")
    assert [stored(rows) for rows in plans] == before
