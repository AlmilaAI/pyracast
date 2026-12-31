from collections.abc import Callable
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from django.contrib.auth.models import User
from django.db import transaction
from django.db.models import QuerySet
from django.utils import timezone

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import Tenant
from pyracast.deletion_record import Counted, Deleted, deletion_of, deletion_records
from pyracast.errors import ConflictError, DomainError, ErrorCode, ForbiddenError
from pyracast.incidents.models import OutageEffect
from pyracast.incidents.operations import save_incident
from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts import forecast_deletion
from pyracast.method_forecasts.as_issued_reads import as_issued_report, live_score
from pyracast.method_forecasts.deleted_days import days_without_their_forecast, deleted_days
from pyracast.method_forecasts.forecast_deletion import (
    Kept,
    estimate_deletion,
    live_deletion,
    plant_name,
)
from pyracast.method_forecasts.models import RetrospectiveRequest, RetrospectiveUnit
from pyracast.method_forecasts.other_versions import other_version_days
from pyracast.method_forecasts.retrospective import (
    day_ahead_slot,
    missing_days,
    read_selection,
    selection_preview,
    start_retrospective,
)
from pyracast.notifications.issue_mail_status import named_in_open_mail
from pyracast.notifications.models import NotificationDelivery
from pyracast.orchestration.reconcile import reconcile
from pyracast.outreach.comparisons import compare_plant, reason_text
from pyracast.outreach.figures import Origin
from pyracast.plants.models import (
    FiledPlanConfirmation,
    FiledPlanConfirmationHour,
    ForecastUpdateState,
    IssueVersionReason,
    MethodIssue,
    MethodIssueOrigin,
    MethodIssueRefusal,
    MethodIssueVersion,
    Plant,
)
from pyracast.regions.models import Region
from pyracast.shared_correction.centre_version import OPEN_BLEND_V6
from tests.support.compared_month import DAYS, OCTOBER, energies, planned_plant
from tests.support.concurrency import behind_open_transaction
from tests.support.domain import NOW as READS_NOW
from tests.support.forecast_deletion import ASKED, estimates_seen, remove_estimates, remove_live
from tests.support.meter_periods import meter_source
from tests.support.method_issues import VERSION, capacity_of, enroll, neutral_plant
from tests.support.morning import DAY as STEP
from tests.support.morning import HOUR, Morning
from tests.support.past_days import (
    PRODUCTION_FROM,
    QUALIFYING,
    correct,
    deliver,
    estimated_days,
    planned_days,
    plans_nothing,
    production_arrives,
    sent_mail,
    weather_arrives,
)
from tests.support.past_days import site as site
from tests.support.provisional_measurements import acquisition
from tests.support.retrospective import TIMES, held_issue
from tests.support.series_reads import SeriesReads, local_day
from tests.support.series_reads import series_reads_fixture as series_reads_fixture

pytestmark = pytest.mark.django_db(transaction=True)

ISTANBUL = ZoneInfo("Europe/Istanbul")


@pytest.fixture
def ready(site: Morning) -> Morning:
    weather_arrives(site)
    production_arrives(site)
    return site


def estimate(site: Morning, day: date, **changes: Any) -> MethodIssue:
    options: dict[str, Any] = {
        "slot": day_ahead_slot(day).slot_at,
        "issued_at": site.now,
        "version": VERSION,
    }
    return held_issue(site.facts, day=day, **options | changes)


def live(site: Morning, day: date, **changes: Any) -> MethodIssue:
    slot = changes.get("slot", day_ahead_slot(day).slot_at)
    options: dict[str, Any] = {
        "slot": slot,
        "issued_at": slot + timedelta(minutes=5),
        "cutoff_at": day_ahead_slot(day).slot_at + 22 * HOUR,
        "version": VERSION,
    }
    return held_issue(site.facts, day=day, origin=MethodIssueOrigin.LIVE, **options | changes)


def updated(issue: MethodIssue) -> MethodIssueVersion:
    MethodIssueRefusal.objects.create(
        issue=issue,
        plant=issue.plant,
        call_fingerprint="c" * 64,
        day_fingerprint="d" * 64,
        reason="weather_withdrawn",
        recorded_at=issue.issued_at + HOUR,
    )
    return MethodIssueVersion.objects.create(
        issue=issue,
        plant=issue.plant,
        capacity=issue.capacity,
        version_number=1,
        call_fingerprint="a" * 64,
        day_fingerprint="b" * 64,
        reason=IssueVersionReason.OUTAGE_RECORD,
        calculated_at=issue.issued_at + HOUR,
        committed_at=issue.issued_at + HOUR,
        payloads=issue.payloads,
        steps=issue.steps,
    )


def update_state(*issues: MethodIssue) -> ForecastUpdateState:
    first = issues[0]
    return ForecastUpdateState.objects.create(
        plant=first.plant,
        reference_at=first.reference_at,
        slot_at=first.slot_at,
        call_scope="ahead",
        lane="background",
        priority_band=1,
        focus_date=issues[-1].target_date,
        target_call_fingerprint="a" * 64,
        target_issues=[[issue.pk, "b" * 64] for issue in issues],
        due_since=first.issued_at,
        available_at=first.issued_at,
    )


def filed(issue: MethodIssue, member: User, now: datetime) -> None:
    """The firm copied this forecast into its plan and confirmed that it was filed."""
    configuration = issue.configuration
    assert configuration is not None
    start, _ = local_day_bounds(issue.target_date, configuration.timezone)
    with transaction.atomic():
        confirmation = FiledPlanConfirmation.objects.create(
            plant=issue.plant,
            configuration=configuration,
            target_date=issue.target_date,
            revision=1,
            action="copied_forecast",
            measurement_basis=configuration.measurement_basis,
            recorded_at=now,
            recorded_by=member,
            hour_count=24,
            content_sha256="a" * 64,
            method_issue=issue,
        )
        FiledPlanConfirmationHour.objects.bulk_create(
            FiledPlanConfirmationHour(
                confirmation=confirmation, starts_at=start + hour * HOUR, energy_mwh=1
            )
            for hour in range(24)
        )


def rows(*models: Any) -> list[list[dict[str, Any]]]:
    return [
        [
            dict(row)
            for row in (model if isinstance(model, QuerySet) else model.objects.all())
            .order_by("pk")
            .values()
        ]
        for model in models
    ]


def only_these_days(site: Morning, first: date, last: date) -> RetrospectiveRequest:
    return start_retrospective(
        site.system.admin,
        site.system.region.pk,
        first,
        last,
        TIMES,
        expected_facts=site.facts.pk,
        expected_capacity=capacity_of(site.plant).pk,
        now=site.now,
    )


def test_deleted_days_stay_empty_until_somebody_asks_for_them_again(ready: Morning) -> None:
    last, middle, first = QUALIFYING
    assert planned_days(ready) == QUALIFYING
    deliver(ready)
    assert estimated_days(ready) == QUALIFYING

    deleted = remove_estimates(ready.plant, middle, last, by=ready.system.admin, now=ready.now)

    assert deleted is not None
    assert (deleted.status, deleted.actor) == ("finished", ready.system.admin)
    units = deleted.units.order_by("target_date")
    assert [(unit.target_date, unit.outcome, unit.reason) for unit in units] == [
        (middle, "not_computed", "deleted"),
        (last, "not_computed", "deleted"),
    ]
    assert estimated_days(ready) == [first]
    plans_nothing(ready)
    ready.now += HOUR
    correct(ready, PRODUCTION_FROM, 11)
    ready.now += HOUR
    # The day that is left follows the correction, the deleted ones do not come back with it.
    assert planned_days(ready) == [first]
    deliver(ready)
    assert estimated_days(ready) == [first]

    selection = read_selection(ready.plant, ready.now)
    assert selection is not None
    assert missing_days(selection).isdisjoint({last, middle})
    with pytest.raises(ConflictError) as pressed:
        start_retrospective(
            ready.system.admin,
            ready.system.region.pk,
            middle,
            last,
            TIMES,
            expected_facts=ready.facts.pk,
            expected_capacity=capacity_of(ready.plant).pk,
            now=ready.now,
            only={middle, last},
        )
    assert pressed.value.code == ErrorCode.CONFLICT
    size = selection_preview(selection, middle, last)
    assert (size.to_calculate, size.refused_before, size.deleted_before) == (2, 0, 2)

    only_these_days(ready, last, last)
    assert deliver(ready) == [(last, "computed", "")]
    assert estimated_days(ready) == [last, first]
    assert deleted_days([ready.plant.pk]) == {ready.plant.pk: {middle}}
    ready.now += HOUR
    correct(ready, PRODUCTION_FROM, 12)
    ready.now += HOUR
    assert planned_days(ready) == [last, first]


def test_only_the_calculated_estimates_of_the_days_go(ready: Morning) -> None:
    last, middle, first = QUALIFYING
    system, plant = neutral_plant(ready.monkeypatch, label="Neighbour")
    facts = enroll(system, plant, ready.monkeypatch, at=ready.facts.recorded_at, with_feed=False)
    same_day = held_issue(facts, day=last, slot=day_ahead_slot(last).slot_at, issued_at=ready.now)
    gone = [estimate(ready, last, version=OPEN_BLEND_V6), estimate(ready, middle)]
    kept = estimate(ready, first)
    round_ = live(ready, last, version=OPEN_BLEND_V6, slot=day_ahead_slot(last).slot_at + HOUR)
    updated(round_)
    update_state(round_)
    shadow = held_issue(
        ready.facts,
        day=middle,
        slot=day_ahead_slot(middle).slot_at,
        origin=MethodIssueOrigin.SHADOW,
        version=OPEN_BLEND_V6,
    )
    sent_mail(ready.system.region, ready.facts.recorded_at, last, today=round_)
    untouched = (
        MethodIssue.objects.exclude(pk__in=[row.pk for row in gone]),
        MethodIssueVersion,
        MethodIssueRefusal,
        NotificationDelivery,
        ForecastUpdateState,
    )
    before = rows(*untouched)

    remove_estimates(ready.plant, middle, last, by=ready.system.admin, now=ready.now)

    assert rows(*untouched) == before
    assert set(MethodIssue.objects.all()) == {kept, round_, shadow, same_day}
    assert deleted_days([ready.plant.pk, plant.pk]) == {
        ready.plant.pk: {last, middle},
        plant.pk: frozenset(),
    }
    # What is left of another version on a deleted day waits for no renewal.
    assert other_version_days([ready.plant.pk]) == {ready.plant.pk: frozenset()}
    [entry] = deletion_records()
    record = deletion_of(entry)
    assert (record.kind, record.object_id, record.counts) == (
        Deleted.ESTIMATES,
        ready.plant.pk,
        {Counted.ESTIMATE_DAYS: 2},
    )
    assert (record.first_day, record.last_day, record.live_score) == (middle, last, None)
    assert entry.user == ready.system.admin


def test_a_press_deletes_only_what_its_page_showed(ready: Morning) -> None:
    last, middle, _first = QUALIFYING
    estimate(ready, middle)
    seen = estimates_seen(ready.plant, middle, last, ready.now)
    estimate(ready, last)
    before = rows(MethodIssue)

    pressed = remove_estimates(
        ready.plant, middle, last, by=ready.system.admin, now=ready.now, seen=seen
    )
    assert pressed is None
    assert rows(MethodIssue) == before
    assert not RetrospectiveRequest.objects.exists()

    seen = estimates_seen(ready.plant, middle, last, ready.now)
    for expected in (True, False):
        pressed = remove_estimates(
            ready.plant, middle, last, by=ready.system.admin, now=ready.now, seen=seen
        )
        assert (pressed is not None) is expected
    assert RetrospectiveRequest.objects.count() == deletion_records().count() == 1


@pytest.mark.parametrize("remove", [remove_estimates, remove_live])
def test_two_presses_at_once_delete_once(ready: Morning, remove: Callable[..., Any]) -> None:
    day = QUALIFYING[0]
    estimates = remove is remove_estimates
    estimate(ready, day) if estimates else live(ready, day)
    seen = (
        estimates_seen(ready.plant, day, day, ready.now)
        if estimates
        else live_deletion(
            ready.plant, day, day, now=ready.now, named_in_open_mail=named_in_open_mail
        ).seen
    )

    def press() -> RetrospectiveRequest | None:
        return remove(  # type: ignore[no-any-return]
            ready.plant, day, day, by=ready.system.admin, now=ready.now, seen=seen
        )

    first, second = behind_open_transaction(press, press, expect_waiter="blocks")
    assert first is not None
    assert second is None
    assert RetrospectiveRequest.objects.count() == deletion_records().count() == 1


def test_nothing_is_deleted_beside_an_open_calculation(ready: Morning) -> None:
    last, middle, first = QUALIFYING
    estimate(ready, first)
    round_ = live(ready, middle)
    planned_days(ready)
    before = rows(MethodIssue)

    for remove, day in ((remove_estimates, first), (remove_live, middle)):
        with pytest.raises(ConflictError) as refusal:
            remove(ready.plant, day, day, by=ready.system.admin, now=ready.now)
        assert refusal.value.code == ErrorCode.PENDING_REQUEST_LIMIT
    assert rows(MethodIssue) == before
    assert not deletion_records().exists()
    # So what a calculation stores when it ends is always asked for after the last deletion.
    assert (last, "computed", "") in deliver(ready)
    assert remove_live(ready.plant, middle, middle, by=ready.system.admin, now=ready.now)
    assert not MethodIssue.objects.filter(pk=round_.pk).exists()


def test_the_typed_name_is_the_plants_when_its_live_forecasts_go(ready: Morning) -> None:
    day = QUALIFYING[0]
    round_ = live(ready, day)
    typed = plant_name(ready.plant)
    Plant.objects.filter(pk=ready.plant.pk).update(name="Renamed meanwhile")

    def press(name: str) -> RetrospectiveRequest | None:
        return remove_live(
            ready.plant, day, day, by=ready.system.admin, now=ready.now, typed_name=name
        )

    assert press(typed) is None
    assert MethodIssue.objects.get() == round_
    assert not deletion_records().exists()
    assert press("Renamed meanwhile") is not None


def test_a_fault_in_the_middle_leaves_every_forecast(
    ready: Morning, monkeypatch: pytest.MonkeyPatch
) -> None:
    last, middle, _first = QUALIFYING
    estimate(ready, last)
    updated(live(ready, middle))
    kept = (MethodIssue, MethodIssueVersion, MethodIssueRefusal, RetrospectiveRequest)
    before = rows(*kept)

    def fails(*_: object, **__: object) -> None:
        raise RuntimeError

    monkeypatch.setattr(forecast_deletion, "record_deletion", fails)
    for remove, day in ((remove_estimates, last), (remove_live, middle)):
        with pytest.raises(RuntimeError):
            remove(ready.plant, day, day, by=ready.system.admin, now=ready.now)
    assert rows(*kept) == before
    assert not RetrospectiveUnit.objects.exists()


def _plant_in_the_bin(site: Morning) -> None:
    Region.objects.filter(pk=site.plant.region_id).update(deleted_at=site.now)


def _workspace_in_the_bin(site: Morning) -> None:
    Tenant.objects.filter(pk=site.system.tenant.pk).update(deleted_at=site.now)


@pytest.mark.parametrize("in_the_bin", [_plant_in_the_bin, _workspace_in_the_bin])
def test_only_a_platform_administrator_deletes_and_only_a_present_plant(
    ready: Morning, in_the_bin: Callable[[Morning], None]
) -> None:
    last, middle, _first = QUALIFYING
    estimate(ready, last)
    live(ready, middle)
    before = rows(MethodIssue)
    for remove, day in ((remove_estimates, last), (remove_live, middle)):
        with pytest.raises(ForbiddenError):
            remove(ready.plant, day, day, by=ready.system.member, now=ready.now)
    in_the_bin(ready)
    for remove, day in ((remove_estimates, last), (remove_live, middle)):
        with pytest.raises(DomainError) as refusal:
            remove(ready.plant, day, day, by=ready.system.admin, now=ready.now)
        assert refusal.value.code == ErrorCode.NOT_FOUND
    assert rows(MethodIssue) == before


@pytest.mark.parametrize(
    ("clock", "shown"),
    [(None, False), (time(8, 40), True), (time(10, 45), True), (time(20), False)],
    ids=["no live round", "the morning's round", "a later round", "a round after the plan closed"],
)
def test_the_page_counts_what_readers_see_afterwards(
    series_reads: SeriesReads, monkeypatch: pytest.MonkeyPatch, clock: time | None, shown: bool
) -> None:
    read = series_reads
    offset = (date(2026, 12, 10) - local_day(0)).days
    day = local_day(offset)
    now = datetime(2026, 12, 12, 10, tzinfo=UTC)
    monkeypatch.setattr(timezone, "now", lambda: now)
    read.meter(offset)
    if clock is not None:
        at = datetime.combine(day - STEP, clock, ISTANBUL)
        read.issue(offset, slot_at=at, issued_at=at + timedelta(minutes=5), power_mw=10)
    read.retrospective(offset, time(8, 45), calculated_at=now - HOUR, power_mw=15)

    found = estimate_deletion(read.plant, day, day, now=now)
    assert found.days == (day,)
    remove_estimates(read.plant, day, day, by=read.system.admin, now=now)

    [compared] = read.compare(offset, offset)
    assert (compared["compared_intervals"] > 0) is shown
    assert (read.forecast(offset)["result"] is not None) is shown
    assert found.shown_live == ({day} if shown else frozenset())


def test_live_forecasts_go_with_all_that_only_they_had(ready: Morning) -> None:
    last, middle, first = QUALIFYING
    day_after = live(ready, last + STEP, slot=day_ahead_slot(last + STEP).slot_at)
    gone = live(ready, last)
    live(ready, last, slot=day_ahead_slot(last).slot_at + HOUR, status="too_few_members")
    neighbour = live(ready, middle)
    updated(gone)
    settled, waiting = update_state(gone), update_state(neighbour)
    sent = sent_mail(
        ready.system.region, ready.facts.recorded_at, last - STEP, today=neighbour, tomorrow=gone
    )

    deleted = remove_live(ready.plant, last, last, by=ready.system.admin, now=ready.now)

    assert deleted is not None
    assert [(unit.target_date, unit.reason) for unit in deleted.units.all()] == [
        (last, "live_deleted")
    ]
    assert set(MethodIssue.objects.all()) == {day_after, neighbour}
    assert not MethodIssueVersion.objects.exists()
    assert not MethodIssueRefusal.objects.exists()
    assert not ForecastUpdateState.objects.filter(pk=settled.pk).exists()
    assert ForecastUpdateState.objects.filter(pk=waiting.pk).exists()
    sent.refresh_from_db()
    assert (sent.status, sent.method_issue, sent.today_issue) == ("sent", None, neighbour)
    # No estimate slips in by itself.
    assert planned_days(ready) == [first]
    deliver(ready)
    plans_nothing(ready)
    assert estimated_days(ready) == [first]
    only_these_days(ready, last, last)
    assert deliver(ready) == [(last, "computed", "")]


def test_an_update_of_other_days_too_is_planned_again(ready: Morning) -> None:
    last, middle, _first = QUALIFYING
    slot = day_ahead_slot(middle).slot_at
    gone, stays = live(ready, middle), live(ready, last, slot=slot)
    state = update_state(gone, stays)
    remove_live(ready.plant, middle, middle, by=ready.system.admin, now=ready.now)
    waiting = Plant.objects.filter(forecast_updates_dirty_since=ready.now)
    assert waiting.get() == ready.plant
    reconcile(ready.now)
    assert not waiting.exists()
    left = ForecastUpdateState.objects.filter(pk=state.pk).first()
    assert left is None or [pk for pk, _ in left.target_issues] == [stays.pk]


def test_a_day_keeps_its_live_forecast_where_something_else_rests_on_it(ready: Morning) -> None:
    last, middle, first = QUALIFYING
    free = first - STEP
    issues = {day: live(ready, day) for day in (last, middle, first, free)}
    beside = estimate(ready, last, slot=day_ahead_slot(last).slot_at + HOUR)
    filed(issues[middle], ready.system.member, ready.now)
    sent_mail(
        ready.system.region, ready.facts.recorded_at, first, today=issues[first], status="retry"
    )
    found = live_deletion(
        ready.plant, free, last, now=ready.now, named_in_open_mail=named_in_open_mail
    )
    assert found.days == (free,)
    assert found.kept == {
        Kept.ESTIMATE: (last,),
        Kept.FILED_PLAN: (middle,),
        Kept.OPEN_MAIL: (first,),
    }
    remove_live(ready.plant, free, last, by=ready.system.admin, now=ready.now)
    assert set(MethodIssue.objects.all()) == {
        issues[last],
        issues[middle],
        issues[first],
        beside,
    }


def _at(offset: int, clock: time) -> datetime:
    return datetime.combine(local_day(offset), clock, ISTANBUL)


def test_deleted_live_days_are_missing_and_the_record_keeps_their_score(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    source = meter_source(read.plant, read.system.member)
    assert read.plant.current_configuration is not None
    for offset in (-3, -2):
        acquisition(
            (read.plant.current_configuration, source),
            "settlement_injection",
            day=local_day(offset),
            values=["19"] * 24,
        )
        at = _at(offset - 1, time(8, 50))
        read.issue(offset, issued_at=at, slot_at=at)
    plant = Plant.objects.select_related("region").get(pk=read.plant.pk)
    score = live_score(plant, {local_day(-3)}, READS_NOW)

    remove_live(plant, local_day(-3), local_day(-3), by=read.system.admin, now=READS_NOW)

    [entry] = deletion_records()
    record = deletion_of(entry)
    assert score is not None
    assert (record.kind, record.counts) == (Deleted.LIVE_FORECASTS, {Counted.LIVE_DAYS: 1})
    assert (record.live_score, record.asked_by) == (score, ASKED)
    assert (score.days, score.output_mwh) == (1, 19 * score.hours)
    report = as_issued_report(plant, local_day(-3), local_day(-2), READS_NOW).decisions["15:30"]
    assert report.missing_days == {local_day(-3).isoformat(): "no_live_forecast"}
    assert read.forecast(-3)["result"] is None
    [missing, kept] = read.compare(-3, -2)
    assert missing["reason"] == "forecast_not_available"
    assert kept["compared_intervals"] > 0


def test_the_record_keeps_the_score_after_an_outage_that_was_just_entered(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    plant, day = planned_plant(read), DAYS[2]
    plant.issue(day, energies(3))
    plant.measure(day, energies())
    start, end = local_day_bounds(day, "Europe/Istanbul")
    before = live_score(read.plant, {day}, READS_NOW)

    def enter_an_outage() -> None:
        save_incident(
            Member(read.system.member),
            read.system.tenant.pk,
            read.system.region.pk,
            read.plant.pk,
            kind="grid",
            title="Grid work",
            notes="",
            starts_at=start,
            ends_at=end,
            effect=OutageEffect.PLANT_STOPPED,
            stations_out=[],
            available_dc_mw=None,
        )

    _entered, deleted = behind_open_transaction(
        enter_an_outage,
        lambda: remove_live(read.plant, day, day, by=read.system.admin, now=READS_NOW),
        expect_waiter="blocks",
    )
    assert deleted is not None
    kept = deletion_of(deletion_records().get()).live_score
    assert before is not None
    assert before.hours > 0
    assert kept is not None
    assert (kept.days, kept.hours) == (0, 0)


@pytest.mark.parametrize("kind", ["live", "model"])
def test_a_deletion_never_makes_a_comparison_better(series_reads: SeriesReads, kind: str) -> None:
    """One bad day hides the lead; without it the month would read "closer"."""
    read = series_reads
    plant, (bad, later) = planned_plant(read), (DAYS[0], DAYS[1])
    for day in DAYS:
        store = plant.issue if kind == "live" else plant.recalculate
        store(day, energies(46 if day == bad else 3))
        plant.measure(day, energies())

    def sendable() -> list[tuple[str | None, bool, bool]]:
        return [
            (
                period.reason,
                period.may_be_sent(to_a_user=True),
                period.may_be_sent(to_a_user=False),
            )
            for period in compare_plant(read.plant, READS_NOW).figures.offered
        ]

    assert sendable()[0] == ("small", True, False)
    remove = remove_live if kind == "live" else remove_estimates
    remove(read.plant, bad, bad, by=read.system.admin, now=READS_NOW)
    assert sendable() == [("deleted", False, False)] * 3
    month = compare_plant(read.plant, READS_NOW).figures.month
    assert reason_text(month) == (
        "Forecasts of 1 day were deleted, the last one of 1 October 2026. "
        "The days that are left do not show our real error."
    )
    remove(read.plant, later, later, by=read.system.admin, now=READS_NOW)
    month = compare_plant(read.plant, READS_NOW).figures.month
    assert reason_text(month).startswith("Forecasts of 2 days were deleted, the last one of 2 Oct")


def test_a_day_deleted_this_month_closes_the_closed_months_too(series_reads: SeriesReads) -> None:
    read = series_reads
    plant, day = planned_plant(read), local_day(-2)
    plant.issue(day, energies(3))
    remove_live(read.plant, day, day, by=read.system.admin, now=READS_NOW)
    figures = compare_plant(read.plant, READS_NOW).figures
    assert day > figures.month.last
    assert [period.reason for period in figures.offered] == ["deleted"] * 3


def test_a_model_forecast_calculated_again_can_be_compared_again(ready: Morning) -> None:
    day = QUALIFYING[0]
    estimate(ready, day)
    since = ready.plant.pk, day - STEP
    assert not days_without_their_forecast(*since)
    remove_estimates(ready.plant, day, day, by=ready.system.admin, now=ready.now)
    assert days_without_their_forecast(*since) == {day}
    assert not days_without_their_forecast(ready.plant.pk, day + STEP)
    only_these_days(ready, day, day)
    assert not days_without_their_forecast(*since)
    deliver(ready)
    live(ready, day - STEP)
    remove_live(ready.plant, day - STEP, day - STEP, by=ready.system.admin, now=ready.now)
    only_these_days(ready, day - STEP, day - STEP)
    # A live month never takes a model forecast, so a live day stays missing for good.
    assert days_without_their_forecast(*since) == {day - STEP}


def test_deleting_the_first_live_days_turns_no_live_month_into_an_estimate(
    series_reads: SeriesReads,
) -> None:
    plant = planned_plant(series_reads)
    plant.issue(OCTOBER, energies(3))
    system = series_reads.system
    remove_live(series_reads.plant, OCTOBER, OCTOBER, by=system.admin, now=READS_NOW)
    for day in DAYS[1:]:
        plant.recalculate(day, energies())
        plant.measure(day, energies())
    month = compare_plant(series_reads.plant, READS_NOW).figures.month
    assert month.origin == Origin.ISSUED
    assert not month.counted
