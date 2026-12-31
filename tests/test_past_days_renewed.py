from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from functools import partial
from runpy import run_path
from typing import Any, Literal
from zoneinfo import ZoneInfo

import pytest
from django.conf import LazySettings
from django.core.exceptions import ImproperlyConfigured
from django.db.models import ProtectedError, QuerySet
from django.urls import reverse

from pyracast.background.deadlines import LEASE
from pyracast.method_forecasts import retrospective_runtime
from pyracast.method_forecasts.calculation import Calculation
from pyracast.method_forecasts.issue import SERVED, calculations_in_turn
from pyracast.method_forecasts.models import RetrospectiveRequest, RetrospectiveUnit
from pyracast.method_forecasts.other_versions import other_version_days
from pyracast.method_forecasts.retrospective import (
    computable_period,
    day_ahead_slot,
    first_live_issue_day,
    read_selection,
    start_retrospective,
)
from pyracast.method_forecasts.retrospective_runtime import deliver_retrospective_unit
from pyracast.method_forecasts.scheduler import regions_with_stopped_forecasts
from pyracast.notifications.models import NotificationDelivery
from pyracast.orchestration.kinds import RETROSPECTIVE_UNIT
from pyracast.orchestration.reconcile import reconcile
from pyracast.plants.issued_forecasts import recalculated_issues
from pyracast.plants.method_outlook import has_settled_forecast
from pyracast.plants.models import (
    ForecastUpdateState,
    IssueVersionReason,
    MethodIssue,
    MethodIssueOrigin,
    MethodIssueRefusal,
    MethodIssueVersion,
    PlantMethodFacts,
)
from pyracast.plants.present_version import PRESENT_VERSION
from pyracast.platform_admin.forecast_renewal import all_plants, one_plant
from pyracast.shared_correction import centre_version
from pyracast.shared_correction.centre_version import OPEN_BLEND_V6, OPEN_BLEND_V7
from tests.support.api import verified_admin
from tests.support.concurrency import committed_elsewhere
from tests.support.meter_periods import legacy_staging
from tests.support.method_issues import (
    VERSION,
    capacity_of,
    count_stations,
    fake_version,
    issue_only_by,
    present_version,
)
from tests.support.morning import DAY as STEP
from tests.support.morning import HOUR, Morning
from tests.support.past_days import (
    LAST,
    PRODUCTION_FROM,
    QUALIFYING,
    correct,
    correct_meter_point,
    deliver,
    inverters_at_the_export_limit,
    planned_days,
    plans_nothing,
    production_arrives,
    sent_mail,
    weather_arrives,
)
from tests.support.past_days import site as site
from tests.support.retrospective import TIMES, held_inputs, held_issue
from tests.support.series_reads import SeriesReads, local_day
from tests.support.series_reads import series_reads_fixture as series_reads_fixture

pytestmark = pytest.mark.django_db(transaction=True)
RESERVE = {"reserve_for": VERSION}
MORNING = time(8, 40)


def live(
    site: Morning,
    day: date,
    *,
    version: str = OPEN_BLEND_V6,
    days_before: int = 1,
    later: timedelta = timedelta(0),
    origin: MethodIssueOrigin = MethodIssueOrigin.LIVE,
    **changes: Any,
) -> MethodIssue:
    slot = day_ahead_slot(day).slot_at - (days_before - 1) * STEP + later
    return held_issue(
        site.facts,
        day=day,
        slot=slot,
        origin=origin,
        issued_at=slot + timedelta(minutes=5),
        cutoff_at=day_ahead_slot(day).slot_at + 22 * HOUR,
        version=version,
        **changes,
    )


def calculated(
    site: Morning, day: date, version: str = OPEN_BLEND_V6, *, later: timedelta = timedelta(0)
) -> MethodIssue:
    return held_issue(
        site.facts,
        day=day,
        slot=day_ahead_slot(day).slot_at + later,
        issued_at=site.now,
        version=version,
    )


def mail(site: Morning, day: date, **sides: Any) -> NotificationDelivery:
    return sent_mail(site.system.region, site.facts.recorded_at, day, **sides)


def updated(site: Morning, issue: MethodIssue) -> MethodIssueVersion:
    MethodIssueRefusal.objects.create(
        issue=issue,
        plant=site.plant,
        call_fingerprint="c" * 64,
        day_fingerprint="d" * 64,
        reason="weather_withdrawn",
        recorded_at=issue.issued_at + HOUR,
    )
    return MethodIssueVersion.objects.create(
        issue=issue,
        plant=site.plant,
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


def update_state(site: Morning, *issues: MethodIssue) -> ForecastUpdateState:
    return ForecastUpdateState.objects.create(
        plant=site.plant,
        reference_at=issues[0].slot_at,
        slot_at=issues[0].slot_at,
        call_scope="ahead",
        lane="background",
        priority_band=1,
        focus_date=issues[-1].target_date,
        target_call_fingerprint="a" * 64,
        target_issues=[[issue.pk, "b" * 64] for issue in issues],
        due_since=site.now,
        available_at=site.now,
    )


def press(site: Morning, first: date = QUALIFYING[-1], last: date = LAST) -> RetrospectiveRequest:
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


def finish(request: RetrospectiveRequest) -> list[tuple[str, str]]:
    for unit in request.units.filter(status="pending").order_by("-target_date"):
        RETROSPECTIVE_UNIT.deliver(unit.pk)
    return list(request.units.order_by("-target_date").values_list("outcome", "reason"))


def kept(rows: QuerySet[Any]) -> list[dict[str, Any]]:
    return [dict(row) for row in rows.order_by("pk").values()]


def forecasts(site: Morning, day: date) -> list[tuple[str, str]]:
    rows = MethodIssue.objects.filter(plant=site.plant, target_date=day)
    return list(rows.order_by("slot_at").values_list("version", "origin"))


@pytest.fixture
def ready(site: Morning) -> Morning:
    weather_arrives(site)
    production_arrives(site)
    return site


def test_the_version_that_holds_a_day_is_the_first_that_makes_one() -> None:
    assert SERVED[0] == Calculation(PRESENT_VERSION)
    turned_back = calculations_in_turn(OPEN_BLEND_V6)
    assert turned_back == (
        Calculation(OPEN_BLEND_V6),
        Calculation(OPEN_BLEND_V6, corrected=False),
    )


def test_a_press_renews_what_was_calculated_and_keeps_what_was_issued_live(ready: Morning) -> None:
    last, middle, first = QUALIFYING
    calculated(ready, first)
    calculated(ready, middle)
    early = live(ready, middle, days_before=2)
    old = live(ready, last)
    coming = live(ready, last + STEP, version=VERSION)
    mail(ready, first, today=None, tomorrow=early)
    mail(ready, middle, today=early, tomorrow=old)
    mail(ready, last, today=old, tomorrow=coming)
    before = kept(NotificationDelivery.objects.all())
    assert finish(press(ready)) == [("already_there", ""), ("replaced", ""), ("replaced", "")]
    assert forecasts(ready, first) == [(VERSION, "retrospective")]
    assert forecasts(ready, middle) == [(OPEN_BLEND_V6, "live"), (VERSION, "retrospective")]
    assert forecasts(ready, last) == [(OPEN_BLEND_V6, "live")]
    assert forecasts(ready, last + STEP) == [(VERSION, "live")]
    assert kept(NotificationDelivery.objects.all()) == before
    plans_nothing(ready)


# What a past day can hold of live rounds, and how a day without a calculation ends then.
LATER_LOOK = timedelta(minutes=45)
STANDS, COMPUTED = ("already_there", ""), ("computed", "")
ISSUED_LIVE: dict[str, tuple[dict[str, Any], tuple[str, str]]] = {
    "older method, first look": ({}, STANDS),
    "older method, later look": ({"later": LATER_LOOK}, STANDS),
    "older method, two mornings before": ({"days_before": 2}, COMPUTED),
    "reserve, first look": ({"version": VERSION, "diagnostics": RESERVE}, STANDS),
    "reserve, later look": (
        {"version": VERSION, "diagnostics": RESERVE, "later": LATER_LOOK},
        STANDS,
    ),
    "failed, first look": (
        {"version": VERSION, "status": "too_few_members"},
        ("not_computed", "too_few_members"),
    ),
    "failed by an older method, later look": (
        {"later": LATER_LOOK, "status": "too_few_members"},
        COMPUTED,
    ),
}


def shown_calculation(site: Morning, day: date) -> int | None:
    today = site.now.astimezone(ZoneInfo(site.system.region.timezone)).date()
    issue = recalculated_issues(site.plant.pk, day, day, today, known_by=site.now).get(day)
    return None if issue is None else issue.pk


@pytest.mark.parametrize("refused", [False, True])
@pytest.mark.parametrize("round_", [row for row, _ in ISSUED_LIVE.values()], ids=ISSUED_LIVE)
def test_a_calculation_never_touches_what_was_issued_live(
    ready: Morning, round_: dict[str, Any], refused: bool
) -> None:
    issued = live(ready, LAST, **round_)
    earlier = calculated(ready, LAST, later=2 * HOUR)
    if issued.status == "issued":
        updated(ready, issued)
        mail(ready, LAST - STEP, tomorrow=issued)
        mail(ready, LAST, today=issued)
        update_state(ready, issued)
    tables: tuple[QuerySet[Any], ...] = (
        MethodIssue.objects.filter(origin=MethodIssueOrigin.LIVE),
        MethodIssueVersion.objects.all(),
        MethodIssueRefusal.objects.all(),
        NotificationDelivery.objects.all(),
        ForecastUpdateState.objects.all(),
    )
    before = [kept(rows) for rows in tables]
    if refused:
        fake_version(ready.monkeypatch, status="missing_hours")

    ended = finish(press(ready, LAST))

    assert ended == [("not_computed", "missing_hours") if refused else ("replaced", "")]
    assert [kept(rows) for rows in tables] == before
    assert not MethodIssue.objects.filter(pk=earlier.pk).exists()
    calculated_now = [] if refused else [(VERSION, "retrospective")]
    assert [row for row in forecasts(ready, LAST) if row[1] != "live"] == calculated_now
    assert other_version_days([ready.plant.pk]) == {ready.plant.pk: frozenset()}
    assert LAST not in planned_days(ready)


@pytest.mark.parametrize(("round_", "ended"), ISSUED_LIVE.values(), ids=ISSUED_LIVE)
def test_a_day_without_a_calculation_is_saved_only_where_its_live_forecast_is_shown(
    ready: Morning, round_: dict[str, Any], ended: tuple[str, str]
) -> None:
    issued = live(ready, LAST, **round_)
    before = kept(MethodIssue.objects.filter(pk=issued.pk))
    assert finish(press(ready, LAST)) == [ended]
    assert kept(MethodIssue.objects.filter(pk=issued.pk)) == before
    assert (shown_calculation(ready, LAST) is not None) == (ended == COMPUTED)
    assert LAST not in planned_days(ready)


@pytest.mark.parametrize(
    ("later", "changes", "ended"),
    [
        (6 * HOUR, {}, STANDS),
        (7 * HOUR, {}, COMPUTED),
        (6 * HOUR, {"diagnostics": RESERVE}, COMPUTED),
    ],
    ids=["before the plan deadline", "after it", "reserve"],
)
def test_a_live_forecast_that_stood_at_the_plan_deadline_leaves_nothing_to_calculate(
    ready: Morning, later: timedelta, changes: dict[str, Any], ended: tuple[str, str]
) -> None:
    ready.monkeypatch.setattr(
        "pyracast.plants.present_version.ONE_REFERENCE_FROM", ready.now - 60 * STEP
    )
    live(ready, LAST, version=VERSION, later=later, **changes)
    assert finish(press(ready, LAST)) == [ended]


@pytest.mark.parametrize(
    ("later", "ended"),
    [(LATER_LOOK, COMPUTED), (timedelta(0), ("not_computed", "superseded_inputs"))],
    ids=["later look", "first look"],
)
def test_a_live_forecast_of_an_earlier_meter_point_does_not_count_as_saved(
    ready: Morning, later: timedelta, ended: tuple[str, str]
) -> None:
    inverters_at_the_export_limit(ready)
    issued = live(ready, LAST, version=VERSION, later=later)
    ready.now += HOUR
    correct_meter_point(ready)
    production_arrives(ready)
    ready.now += HOUR
    before = kept(MethodIssue.objects.filter(pk=issued.pk))
    assert finish(press(ready, LAST)) == [ended]
    assert kept(MethodIssue.objects.filter(pk=issued.pk)) == before


@pytest.mark.parametrize("round_", [row for row, _ in ISSUED_LIVE.values()], ids=ISSUED_LIVE)
def test_a_calculation_that_readers_show_follows_a_correction_beside_a_live_round(
    ready: Morning, round_: dict[str, Any]
) -> None:
    issued = live(ready, LAST, **round_)
    # Estimates of an older morning time are not at the slot of the first look.
    estimate = calculated(ready, LAST, VERSION, later=2 * HOUR)
    for day in QUALIFYING[1:]:
        calculated(ready, day, VERSION)
    before = kept(MethodIssue.objects.filter(pk=issued.pk))
    assert shown_calculation(ready, LAST) == estimate.pk
    ready.now += HOUR
    correct(ready, PRODUCTION_FROM, 11)
    ready.now += HOUR
    assert planned_days(ready) == QUALIFYING
    assert (LAST, "replaced", "") in deliver(ready)
    shown_now = shown_calculation(ready, LAST)
    assert shown_now not in (None, estimate.pk)
    assert not MethodIssue.objects.filter(pk=estimate.pk).exists()
    assert kept(MethodIssue.objects.filter(pk=issued.pk)) == before


def protected(site: Morning, issue: MethodIssue) -> None:
    """Named by a version and a refusal, as only live forecasts can be."""
    with legacy_staging(
        ("plants_methodissueversion", "methodissueversion_guard"),
        ("plants_methodissuerefusal", "methodissuerefusal_guard"),
    ):
        updated(site, issue)


def assert_given_up(site: Morning, unit: RetrospectiveUnit, before: list[dict[str, Any]]) -> None:
    assert (unit.status, unit.attempts) == ("done", 3)
    assert (unit.outcome, unit.reason) == ("not_computed", "attempts_exhausted")
    assert RetrospectiveRequest.objects.get().status == "finished"
    assert kept(MethodIssue.objects.all()) == before
    assert LAST not in planned_days(site)
    [named] = all_plants(site.now)
    assert named.kept == {LAST: "attempts_exhausted"}


def linked_before_the_guard(site: Morning, day: date, **sides: Any) -> NotificationDelivery:
    table = "notifications_notificationdelivery"
    with legacy_staging(
        (table, "notificationdelivery_figure_identity_guard"),
        (table, "notificationdelivery_update_mail_guard"),
    ):
        return mail(site, day, **sides)


SIDES = {"tomorrow": "method_issue_id", "today": "today_issue_id"}


@pytest.mark.parametrize("held", [False, True], ids=["replaced", "beside the live one"])
@pytest.mark.parametrize("side", SIDES)
def test_an_old_email_lets_a_calculation_go_and_keeps_its_live_one(
    ready: Morning, side: str, held: bool
) -> None:
    [other_side] = SIDES.keys() - {side}
    gone = calculated(ready, LAST, later=HOUR)
    if held:
        live(ready, LAST, version=VERSION)
    day = LAST if side == "today" else LAST - STEP
    neighbour = live(ready, day + (side == "today") * STEP, version=VERSION)
    sent = linked_before_the_guard(ready, day, **{side: gone, other_side: neighbour})
    before = kept(NotificationDelivery.objects.all())[0]

    assert finish(press(ready, LAST)) == [STANDS if held else ("replaced", "")]

    assert not MethodIssue.objects.filter(pk=gone.pk).exists()
    after = kept(NotificationDelivery.objects.filter(pk=sent.pk))[0]
    changed = {name for name, value in after.items() if value != before[name]}
    assert changed == {
        SIDES[side],
        f"{side}_overlay_revision_ids",
        f"{side}_served_minutes",
        f"{side}_update_status",
    }
    assert after[SIDES[side]] is None
    assert after[SIDES[other_side]] == neighbour.pk


def test_a_calculation_that_cannot_be_cleared_is_given_up_after_its_tries(ready: Morning) -> None:
    live(ready, QUALIFYING[-1], version=VERSION)
    live(ready, LAST, version=VERSION)
    protected(ready, calculated(ready, LAST, later=HOUR))
    before = kept(MethodIssue.objects.all())
    unit = press(ready, LAST).units.get()
    tried = []
    while unit.status != "done":
        RETROSPECTIVE_UNIT.deliver(unit.pk)
        unit.refresh_from_db()
        tried.append((unit.status, unit.attempts))
        assert len(tried) < 9
        ready.now = max(ready.now, unit.available_at)
    assert tried == [("retry", 1), ("retry", 2), ("retry", 3), ("done", 3)]
    assert_given_up(ready, unit, before)


def test_a_calculation_that_cannot_be_replaced_is_given_up_after_its_tries(ready: Morning) -> None:
    live(ready, QUALIFYING[-1], version=VERSION)
    protected(ready, calculated(ready, LAST))
    before = kept(MethodIssue.objects.all())
    unit = press(ready, LAST).units.get()
    for _ in range(3):
        with pytest.raises(ProtectedError):
            RETROSPECTIVE_UNIT.deliver(unit.pk)
        ready.now += LEASE
    RETROSPECTIVE_UNIT.deliver(unit.pk)
    unit.refresh_from_db()
    assert_given_up(ready, unit, before)


def only_the_last_day_is_left(site: Morning) -> None:
    """The last day is of the present version's time and the only one with anything to do."""
    live(site, QUALIFYING[-1], version=VERSION)
    calculated(site, QUALIFYING[1], VERSION)


@pytest.mark.parametrize("refused", [False, True], ids=["calculated", "refused"])
@pytest.mark.parametrize("during", [False, True], ids=["before the claim", "during the work"])
def test_a_live_round_that_takes_the_slot_sends_the_day_back_to_planning(
    ready: Morning, during: bool, refused: bool
) -> None:
    only_the_last_day_is_left(ready)
    earlier = calculated(ready, LAST, later=HOUR)
    request = press(ready, LAST)
    status: Literal["issued", "missing_hours"] = "missing_hours" if refused else "issued"

    def arrives() -> None:
        if not MethodIssue.objects.filter(target_date=LAST, origin="live").exists():
            committed_elsewhere(
                lambda: live(ready, LAST, version=VERSION, status="too_few_members")
            )

    if during:
        fake_version(ready.monkeypatch, status=status, before_return=arrives)
    else:
        arrives()

    assert finish(request) == [("not_computed", "superseded_inputs")]

    assert MethodIssue.objects.filter(pk=earlier.pk).exists()
    fake_version(ready.monkeypatch, status=status)
    assert planned_days(ready) == [LAST]
    ended = ("not_computed", "missing_hours") if refused else ("replaced", "")
    assert deliver(ready) == [(LAST, *ended)]
    assert other_version_days([ready.plant.pk]) == {ready.plant.pk: frozenset()}
    plans_nothing(ready)


# A live round at the estimate's own slot, and how its day ends once the leftovers are gone.
KEEPS_THE_SLOT: dict[str, tuple[dict[str, Any], tuple[str, str]]] = {
    name: ISSUED_LIVE[name] for name in ("older method, first look", "failed, first look")
}


@pytest.mark.parametrize(("round_", "ended"), KEEPS_THE_SLOT.values(), ids=KEEPS_THE_SLOT)
def test_leftovers_go_although_the_records_change_while_their_day_waits(
    ready: Morning, round_: dict[str, Any], ended: tuple[str, str]
) -> None:
    only_the_last_day_is_left(ready)
    issued = live(ready, LAST, **round_)
    unseen = live(ready, LAST, origin=MethodIssueOrigin.SHADOW)
    assert planned_days(ready) == [LAST]
    ready.now += HOUR
    correct(ready, PRODUCTION_FROM, 11)
    reconcile(ready.now)

    request = RetrospectiveRequest.objects.get()
    assert finish(request) == [ended]

    assert not MethodIssue.objects.filter(pk=unseen.pk).exists()
    assert MethodIssue.objects.filter(pk=issued.pk).exists()
    assert other_version_days([ready.plant.pk]) == {ready.plant.pk: frozenset()}


@pytest.mark.parametrize(("round_", "ended"), KEEPS_THE_SLOT.values(), ids=KEEPS_THE_SLOT)
def test_a_leftover_from_two_mornings_before_goes_beside_a_live_round(
    ready: Morning, round_: dict[str, Any], ended: tuple[str, str]
) -> None:
    only_the_last_day_is_left(ready)
    issued = live(ready, LAST, **round_)
    leftover = calculated(ready, LAST, later=-STEP)

    assert finish(press(ready, LAST)) == [ended]

    assert not MethodIssue.objects.filter(pk=leftover.pk).exists()
    assert MethodIssue.objects.filter(pk=issued.pk).exists()
    assert other_version_days([ready.plant.pk]) == {ready.plant.pk: frozenset()}
    plans_nothing(ready)


def test_a_day_that_lost_its_live_forecast_while_it_waited_is_not_called_saved(
    ready: Morning,
) -> None:
    inverters_at_the_export_limit(ready)
    live(ready, LAST, version=VERSION)
    leftover = calculated(ready, LAST, later=HOUR)
    request = press(ready, LAST)
    ready.now += HOUR
    correct_meter_point(ready)
    production_arrives(ready)
    assert finish(request) == [("not_computed", "superseded_inputs")]
    assert MethodIssue.objects.filter(pk=leftover.pk).exists()
    assert finish(press(ready, LAST)) == [("replaced", "")]
    assert other_version_days([ready.plant.pk]) == {ready.plant.pk: frozenset()}


def test_a_day_refused_before_still_loses_its_leftovers(ready: Morning) -> None:
    only_the_last_day_is_left(ready)
    round_, ended = KEEPS_THE_SLOT["failed, first look"]
    live(ready, LAST, **round_)
    assert finish(press(ready, LAST)) == [ended]
    plans_nothing(ready)
    live(ready, LAST, origin=MethodIssueOrigin.SHADOW)
    assert planned_days(ready) == [LAST]
    assert deliver(ready) == [(LAST, *ended)]
    assert other_version_days([ready.plant.pk]) == {ready.plant.pk: frozenset()}
    plans_nothing(ready)


def test_days_issued_live_are_never_planned(ready: Morning) -> None:
    last, middle, first = QUALIFYING
    live(ready, first, version=VERSION)
    live(ready, middle)
    live(ready, last, version=VERSION, diagnostics=RESERVE)
    assert first_live_issue_day(ready.plant) == first
    plans_nothing(ready)
    assert all_plants(ready.now) == []


def test_a_press_asks_for_the_days_that_are_left_and_leaves_none(ready: Morning) -> None:
    plant = ready.plant.pk
    short_record, before_the_weather, gap = date(2025, 11, 5), date(2026, 3, 20), date(2026, 11, 20)
    last, middle, issued_live = QUALIFYING
    unseen = issued_live - STEP
    for day in (short_record, before_the_weather, last):
        calculated(ready, day)
    live(ready, middle, version=VERSION)
    calculated(ready, middle, later=HOUR)
    live(ready, issued_live)
    live(ready, unseen, origin=MethodIssueOrigin.SHADOW)
    live(ready, last + STEP)
    left = other_version_days([plant])[plant]
    assert left == {short_record, before_the_weather, unseen, middle, last}
    [named] = all_plants(ready.now)
    assert named.left == left

    verified_admin()[0].post(reverse("admin:workspace_renew_all"))

    request = RetrospectiveRequest.objects.get()
    assert set(request.units.filter(status="pending").values_list("target_date", flat=True)) == left
    assert request.units.count() == len(left)
    finish(request)
    assert other_version_days([plant]) == {plant: frozenset()}
    refused = request.units.filter(outcome="not_computed").values_list("target_date", "reason")
    assert dict(refused) == named.out_of_reach
    assert dict(refused) == {
        short_record: "short_meter_history",
        before_the_weather: "too_few_members",
    }
    for day in left:
        assert bool(forecasts(ready, day)) == (day not in named.out_of_reach)
    assert forecasts(ready, gap) == []
    for day in (issued_live, last + STEP):
        assert forecasts(ready, day) == [(OPEN_BLEND_V6, "live")]


def test_an_interrupted_renewal_leaves_every_forecast(ready: Morning) -> None:
    calculated(ready, LAST)
    live(ready, LAST, days_before=2)
    unit = press(ready, LAST).units.get()
    before = kept(MethodIssue.objects.all())

    def interrupt(*_args: object, **_kwargs: object) -> None:
        assert forecasts(ready, LAST) == [(OPEN_BLEND_V6, "live")]
        raise RuntimeError("interrupted insert")

    with ready.monkeypatch.context() as failure:
        failure.setattr(MethodIssue.objects, "bulk_create", interrupt)
        with pytest.raises(RuntimeError, match="interrupted insert"):
            deliver_retrospective_unit(unit.pk)
    assert kept(MethodIssue.objects.all()) == before


@pytest.mark.parametrize(
    ("status", "reason", "left"),
    [
        ("missing_hours", "missing_hours", []),
        ("method_error", "method_error", [(OPEN_BLEND_V6, "retrospective")]),
    ],
)
def test_a_day_keeps_its_old_forecast_after_a_fault_and_not_without_data(
    ready: Morning, status: Any, reason: str, left: list[tuple[str, str]]
) -> None:
    calculated(ready, LAST)
    fake_version(ready.monkeypatch, status=status)
    request = press(ready, LAST)
    finish(request)
    unit = request.units.get()
    while unit.status == "retry":
        assert forecasts(ready, LAST) == left
        ready.now = unit.available_at
        RETROSPECTIVE_UNIT.deliver(unit.pk)
        unit.refresh_from_db()
    assert (unit.outcome, unit.reason) == ("not_computed", reason)
    assert forecasts(ready, LAST) == left
    assert LAST not in planned_days(ready)
    fake_version(ready.monkeypatch)
    RetrospectiveRequest.objects.filter(status="open").update(
        status="finished", finished_at=ready.now
    )
    assert finish(press(ready, LAST)) == [("replaced" if left else "computed", "")]


def test_only_a_press_takes_an_outdated_estimate_whose_day_lacks_data(ready: Morning) -> None:
    calculated(ready, LAST)
    ready.now += HOUR
    count_stations(ready.plant, ready.system.admin, ready.now, 30)
    fake_version(ready.monkeypatch, status="missing_hours")
    assert planned_days(ready) == [LAST]
    assert deliver(ready) == [(LAST, "not_computed", "missing_hours")]
    assert forecasts(ready, LAST) == [(OPEN_BLEND_V6, "retrospective")]
    assert finish(press(ready, LAST)) == [("not_computed", "missing_hours")]
    assert forecasts(ready, LAST) == []


def test_older_days_wait_for_the_press_and_later_ones_renew_themselves(ready: Morning) -> None:
    for day in QUALIFYING:
        calculated(ready, day, later=HOUR)
    assert first_live_issue_day(ready.plant) is None
    plans_nothing(ready)
    live(ready, QUALIFYING[1], version=VERSION)
    assert first_live_issue_day(ready.plant) == QUALIFYING[1]
    assert planned_days(ready) == QUALIFYING[:2]
    assert deliver(ready) == [(LAST, "replaced", ""), (QUALIFYING[1], "already_there", "")]
    assert forecasts(ready, LAST) == [(VERSION, "retrospective")]
    assert forecasts(ready, QUALIFYING[1]) == [(VERSION, "live")]
    assert forecasts(ready, QUALIFYING[2]) == [(OPEN_BLEND_V6, "retrospective")]
    plans_nothing(ready)


def recorded(site: Morning, day: date, calculation: dict[str, object]) -> MethodIssue:
    return held_issue(
        site.facts,
        day=day,
        slot=day_ahead_slot(day).slot_at,
        issued_at=site.now,
        inputs=held_inputs(site.now) | {"calculation": calculation},
    )


def test_only_the_switch_renews_the_days_that_another_fit_corrected(
    ready: Morning, settings: LazySettings
) -> None:
    known = centre_version.CENTRE_VERSIONS[VERSION]
    last, middle, first = QUALIFYING
    present = known.fit_on(last)
    before = replace(present, second=None, second_sha256=None)
    recorded(ready, last, {"corrected": True, "fit": before.digests})
    recorded(ready, middle, {"corrected": True, "fit": present.digests})
    recorded(ready, first, {"corrected": False})
    plans_nothing(ready)

    settings.PYRACAST_FITS_PAST = "renew"

    assert planned_days(ready) == [last]
    assert deliver(ready) == [(last, "replaced", "")]
    plans_nothing(ready)


def test_a_day_that_its_present_fit_cannot_make_keeps_what_it_had(
    ready: Morning, settings: LazySettings
) -> None:
    settings.PYRACAST_FITS_PAST = "renew"
    present = centre_version.CENTRE_VERSIONS[VERSION].fit_on(LAST)
    before = replace(present, second=None, second_sha256=None)
    row = recorded(ready, LAST, {"corrected": True, "fit": before.digests})
    for day in QUALIFYING[1:]:
        recorded(ready, day, {"corrected": False})
    fake_version(ready.monkeypatch, status="missing_hours")

    assert planned_days(ready) == [LAST]
    assert deliver(ready) == [(LAST, "not_computed", "missing_hours")]
    plans_nothing(ready)
    assert list(MethodIssue.objects.filter(target_date=LAST)) == [row]


def test_an_unknown_answer_for_the_past_days_of_a_fit_stops_the_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PYRACAST_FITS_PAST", "some")
    with pytest.raises(ImproperlyConfigured, match="PYRACAST_FITS_PAST"):
        run_path("src/pyracast/settings.py")


def test_a_new_present_version_renews_the_one_it_follows(ready: Morning) -> None:
    versions = centre_version.CENTRE_VERSIONS
    newest = "next-release"
    ready.monkeypatch.setattr(
        centre_version, "CENTRE_VERSIONS", {**versions, newest: versions[OPEN_BLEND_V7]}
    )
    issue_only_by(ready.monkeypatch, newest)
    last, middle, first = QUALIFYING
    live(ready, first, version=newest)
    calculated(ready, middle, OPEN_BLEND_V7)
    calculated(ready, last, "unknown-release")
    assert planned_days(ready) == [middle]


@pytest.mark.parametrize("later", [OPEN_BLEND_V7, "of-a-later-release"])
def test_days_of_a_version_turned_back_from_wait_for_the_press(ready: Morning, later: str) -> None:
    issue_only_by(ready.monkeypatch, OPEN_BLEND_V6)
    last, middle, first = QUALIFYING
    live(ready, first, version=OPEN_BLEND_V6)
    calculated(ready, middle, later)
    live(ready, last, version=OPEN_BLEND_V6)
    calculated(ready, last, later, later=HOUR)
    plans_nothing(ready)
    assert forecasts(ready, middle) == [(later, "retrospective")]
    assert finish(press(ready)) == [
        ("already_there", ""),
        ("replaced", ""),
        ("already_there", ""),
    ]
    assert forecasts(ready, middle) == [(OPEN_BLEND_V6, "retrospective")]
    assert forecasts(ready, last) == [(OPEN_BLEND_V6, "live")]


@pytest.mark.parametrize("shown_before", [True, False])
def test_a_forecast_that_comes_during_a_calculation_stands_alone(
    ready: Morning, shown_before: bool
) -> None:
    if shown_before:
        calculated(ready, LAST, later=HOUR)
    else:
        live(ready, LAST, later=HOUR, origin=MethodIssueOrigin.SHADOW)

    def another_comes() -> None:
        committed_elsewhere(lambda: live(ready, LAST, version=VERSION))

    fake_version(ready.monkeypatch, before_return=another_comes)
    assert finish(press(ready, LAST)) == [("already_there", "")]
    assert forecasts(ready, LAST) == [(VERSION, "live")]


def test_a_forecast_from_two_mornings_before_leaves_its_day_to_the_calculation(
    ready: Morning,
) -> None:
    live(ready, LAST, version=VERSION, days_before=2)
    live(ready, QUALIFYING[1], version=VERSION, status="too_few_members", later=LATER_LOOK)
    assert planned_days(ready) == QUALIFYING
    assert deliver(ready) == [(day, "computed", "") for day in QUALIFYING]
    assert forecasts(ready, LAST) == [(VERSION, "live"), (VERSION, "retrospective")]
    assert forecasts(ready, QUALIFYING[1]) == [(VERSION, "retrospective"), (VERSION, "live")]


def test_a_day_too_early_to_calculate_loses_its_old_calculation_at_the_press(site: Morning) -> None:
    early = date(2025, 12, 5)
    calculated(site, early)
    period = computable_period(site.plant, site.now)
    assert period is not None
    assert (period.first, period.last) == (early, LAST)
    assert finish(press(site, early, early)) == [("not_computed", "too_few_members")]
    assert forecasts(site, early) == []
    later = computable_period(site.plant, site.now)
    assert later is not None
    assert later.first > early


def test_older_production_reopens_a_day_refused_for_its_short_record(site: Morning) -> None:
    weather_arrives(site)
    production_arrives(site, PRODUCTION_FROM + 30 * STEP)
    calculated(site, LAST)
    fake_version(site.monkeypatch, status="short_meter_history")
    assert finish(press(site, LAST)) == [("not_computed", "short_meter_history")]
    fake_version(site.monkeypatch)
    plans_nothing(site)
    site.now += HOUR
    production_arrives(site, PRODUCTION_FROM, PRODUCTION_FROM + 30 * STEP)
    assert planned_days(site) == QUALIFYING


def test_older_production_that_came_during_a_calculation_reopens_its_day(site: Morning) -> None:
    weather_arrives(site)
    production_arrives(site, PRODUCTION_FROM + 30 * STEP)

    def upload() -> None:
        site.now += timedelta(minutes=1)
        production_arrives(site, PRODUCTION_FROM, PRODUCTION_FROM + 30 * STEP)
        site.now += timedelta(minutes=1)

    fake_version(site.monkeypatch, status="short_meter_history", before_return=upload)
    assert finish(press(site, LAST)) == [("not_computed", "short_meter_history")]
    fake_version(site.monkeypatch)
    assert planned_days(site) == QUALIFYING


@pytest.mark.parametrize(
    ("record_days", "outcome", "reason"),
    [(8, "replaced", ""), (7, "not_computed", "short_meter_history")],
)
def test_a_calculation_of_a_short_record_is_renewed_with_that_record(
    site: Morning, record_days: int, outcome: str, reason: str
) -> None:
    weather_arrives(site)
    site.facts = PlantMethodFacts.objects.create(
        plant=site.plant,
        revision=2,
        latitude=site.facts.latitude,
        longitude=site.facts.longitude,
        history_from=LAST - record_days * STEP,
        altitude_m=site.facts.altitude_m,
        actor=site.system.admin,
        recorded_at=site.facts.recorded_at,
        reason="Metering started later",
    )
    production_arrives(site, LAST - record_days * STEP)
    live(site, LAST - STEP, version=VERSION)
    calculated(site, LAST)
    assert planned_days(site) == [LAST]
    assert deliver(site) == [(LAST, outcome, reason)]
    assert forecasts(site, LAST) == ([] if reason else [(VERSION, "retrospective")])
    plans_nothing(site)


def test_a_leftover_beside_the_present_estimate_goes_once(ready: Morning) -> None:
    for day in QUALIFYING[1:]:
        live(ready, day, version=VERSION)
    calculated(ready, LAST, VERSION)
    calculated(ready, LAST, later=HOUR)
    assert planned_days(ready) == [LAST]
    assert deliver(ready) == [(LAST, "already_there", "")]
    assert forecasts(ready, LAST) == [(VERSION, "retrospective")]
    plans_nothing(ready)


def test_a_past_day_is_not_claimed_beside_the_daily_mail(ready: Morning) -> None:
    unit = press(ready, LAST).units.get()
    for clock in (time(5, 30), time(6, 59)):
        ready.now = datetime.combine(LAST + 2 * STEP, clock, UTC)
        deliver_retrospective_unit(unit.pk)
        unit.refresh_from_db()
        assert (unit.status, unit.attempts) == ("pending", 0)
    ready.now = datetime.combine(LAST + 2 * STEP, time(7), UTC)
    deliver_retrospective_unit(unit.pk)
    unit.refresh_from_db()
    assert (unit.status, unit.outcome) == ("done", "computed")


@pytest.mark.parametrize("held_before", [True, False])
def test_a_calculation_of_another_version_is_never_stored(
    ready: Morning, held_before: bool
) -> None:
    if held_before:
        calculated(ready, LAST)
    unit = press(ready, LAST).units.get()
    compute = retrospective_runtime.compute_retrospective

    def by_another(*args: Any) -> retrospective_runtime.RetrospectiveResult:
        result = compute(*args)
        result.rows[0].version = OPEN_BLEND_V6
        return result

    ready.monkeypatch.setattr(retrospective_runtime, "compute_retrospective", by_another)
    deliver_retrospective_unit(unit.pk)
    unit.refresh_from_db()
    assert unit.reason == "method_error"
    assert forecasts(ready, LAST) == ([(OPEN_BLEND_V6, "retrospective")] if held_before else [])


@pytest.mark.parametrize("status", ["sent", "uncertain"])
def test_a_firm_that_got_a_forecast_by_mail_had_one_though_no_row_is_left(
    ready: Morning, status: str
) -> None:
    settled = partial(has_settled_forecast, ready.plant.pk, ready.now)
    stopped = partial(regions_with_stopped_forecasts, ready.now)
    assert not settled()
    assert list(stopped()) == []
    mail(ready, LAST, today=None, status=status)
    assert settled()
    assert list(stopped()) == [ready.plant.region_id]


def shown(read: SeriesReads, offset: int) -> tuple[bool, float | None, bool]:
    """The day as Comparison, the Forecast screen and the saved days show it."""
    [compared] = read.compare(offset, offset)
    calculated_afterwards = compared["forecast_calculated_afterwards"]
    forecast = read.forecast(offset)
    result = forecast["retrospective"] if calculated_afterwards else forecast["result"]
    [saved] = [
        day for day in read.read("days")["forecast"] if day["date"] == str(local_day(offset))
    ]
    assert (forecast["issue"] is None) is calculated_afterwards
    assert saved["calculated_afterwards"] is calculated_afterwards
    assert saved["issue"] is not None
    total = result["daylight"]["energy_mwh"]
    assert saved["total_mwh"] == pytest.approx(total)
    return calculated_afterwards, total, compared["compared_intervals"] > 0


def test_a_day_with_a_live_forecast_and_an_estimate_shows_one_of_them(
    series_reads: SeriesReads, monkeypatch: pytest.MonkeyPatch
) -> None:
    read = series_reads
    read.meter(-3)
    held = local_day(-3)
    slot = datetime.combine(held - STEP, time(7, 40), ZoneInfo("Europe/Istanbul"))
    with monkeypatch.context() as earlier:
        earlier.setattr("tests.support.series_reads.METHOD", OPEN_BLEND_V6)
        present_version(earlier, OPEN_BLEND_V6)
        old = read.issue(-3, slot_at=slot, issued_at=slot, power_mw=10)
        holding = shown(read, -3)
    assert shown(read, -3) == holding == (False, holding[1], True)
    read.retrospective(-3, MORNING, power_mw=20)
    assert shown(read, -3) == holding
    old.delete()
    renewed = shown(read, -3)
    assert renewed[0]
    assert renewed[1] != holding[1]
    assert renewed[2]
    read.issue(-3, slot_at=slot, issued_at=slot, power_mw=10)
    assert shown(read, -3) == holding


@pytest.mark.parametrize("changes", [{"version": OPEN_BLEND_V6}, {"diagnostics": RESERVE}])
def test_a_held_day_offers_only_what_may_hold_it_however_close_another_came(
    series_reads: SeriesReads, changes: dict[str, Any]
) -> None:
    read = series_reads
    read.meter(-3)
    morning = datetime.combine(local_day(-4), time(8, 40), ZoneInfo("Europe/Istanbul"))
    read.issue(-3, slot_at=morning + HOUR, issued_at=morning + HOUR, power_mw=10)
    only = shown(read, -3)
    closer = read.issue(-3, slot_at=morning, issued_at=morning, power_mw=20)
    row = {
        field.attname: getattr(closer, field.attname)
        for field in MethodIssue._meta.concrete_fields
        if field.attname != "id"
    }
    closer.delete()
    MethodIssue.objects.create(**row | changes)
    assert shown(read, -3) == only


DEC_DAY = date(2026, 12, 10)
DEC_NOW = datetime(2026, 12, 12, 10, tzinfo=UTC)
LATER_ROUND = time(10, 45)


def _december_ready(site: Morning) -> Morning:
    from pyracast.forecast_method.contract import Member
    from tests.support.retrospective import held_run

    site.now = DEC_NOW
    for offset in range(1, 3):
        day = DEC_DAY - offset * STEP
        for member in (Member.ICON_GLOBAL, Member.GFS):
            held_run(
                datetime.combine(day, datetime.min.time(), UTC),
                fetched_at=site.facts.recorded_at,
                member=member,
            )
    day = LAST
    while day <= DEC_DAY:
        site.meter_day(day)
        day += STEP
    return site


def _make_readable_live(
    site: Morning,
    day: date,
    clock: time,
    *,
    version: str = VERSION,
    power_mw: float = 10.0,
) -> MethodIssue:
    from pyracast.local_time import local_day_bounds
    from pyracast.plants.capacity import capacity_rows, covering
    from pyracast.plants.forecasting import configuration_payload
    from pyracast.plants.numerics import PowerInterval, forecast
    from pyracast.solar import daylight_window

    configuration = site.plant.current_configuration
    assert configuration is not None
    capacity = capacity_of(site.plant)
    zone = ZoneInfo(configuration.timezone)
    day_start, day_end = local_day_bounds(day, configuration.timezone)
    slot = datetime.combine(day - STEP, clock, zone).astimezone(UTC)
    issued_at = slot + timedelta(minutes=5)
    daylight = daylight_window(
        day, configuration.timezone, configuration.latitude, configuration.longitude
    )
    intervals = tuple(
        PowerInterval(day_start + h * HOUR, day_start + (h + 1) * HOUR, power_mw)
        for h in range((day_end - day_start) // HOUR)
    )
    row = covering(capacity_rows(capacity), day)
    hourly = forecast(
        intervals,
        start=day_start,
        end=day_end,
        resolution_minutes=60,
        limit_mw=row.export_limit_mw or 76.0,
        daylight=daylight,
    ) | {
        "configuration": configuration_payload(configuration, row),
        "model_version": version,
        "provenance": {
            "series": version,
            "slot_at": slot.isoformat(),
            "issued_at": issued_at.isoformat(),
            "members": ["icon_global", "gfs_global"],
        },
    }
    steps = [
        {
            "start": row.start.astimezone(UTC).isoformat(),
            "end": row.end.astimezone(UTC).isoformat(),
            "power_mw": row.power_mw,
        }
        for row in intervals
    ]
    return MethodIssue.objects.create(
        plant=site.plant,
        capacity=capacity_of(site.plant),
        configuration=configuration,
        facts=site.facts,
        version=version,
        slot_at=slot,
        reference_at=slot,
        target_date=day,
        cutoff_at=day_start + 6 * HOUR,
        issued_at=issued_at,
        mode="paid",
        origin=MethodIssueOrigin.LIVE,
        status="issued",
        inputs={
            "site": {
                "latitude": float(configuration.latitude),
                "longitude": float(configuration.longitude),
                "timezone": configuration.timezone,
            },
            "as_of": issued_at.isoformat(),
            "meter_known_by": issued_at.isoformat(),
            "incident_revision_ids": [],
            "facts_sha256": "0" * 64,
        },
        diagnostics={"members": ["icon_global", "gfs_global"], "method": {"record_days": 60}},
        payloads={"60": hourly},
        outage_scenarios={"60": None},
        steps=steps,
    )


def _surfaces(site: Morning, day: date) -> dict[str, Any]:
    """Read Page, Comparison, saved days, Comparison workbook, console old-day count and alarms."""
    import io

    from django.test import Client
    from openpyxl import load_workbook

    from pyracast.orchestration.delivery_health import delivery_health

    client = Client()
    client.force_login(site.system.member)
    base = (
        f"/api/tenants/{site.system.tenant.pk}"
        f"/regions/{site.system.region.pk}/plants/{site.plant.pk}/"
    )
    iso = day.isoformat()
    page = client.get(f"{base}forecast/?date={iso}").json()
    perf = client.get(f"{base}performance/?start_date={iso}&end_date={iso}").json()
    days = client.get(f"{base}days/").json()
    [saved] = [row for row in days["forecast"] if row["date"] == iso]
    export = client.get(f"{base}performance/export/?start_date={iso}&end_date={iso}")
    assert export.status_code == 200
    wb = load_workbook(io.BytesIO(export.content), data_only=True)
    hour_rows = [
        [cell.value for cell in row]
        for row in wb.worksheets[1].iter_rows(min_row=2)
        if row[0].value is not None
    ]
    health = delivery_health(site.now)
    [compared] = perf["days"]
    return {
        "page": page,
        "perf": perf,
        "compared": compared,
        "saved": saved,
        "workbook_forecast_sum": sum(
            (float(row[4]) for row in hour_rows if isinstance(row[4], int | float)),
            0.0,
        ),
        "workbook_times": sorted({str(row[-1]) for row in hour_rows if row[-1] is not None}),
        "old_days": other_version_days([site.plant.pk])[site.plant.pk],
        "alarms": health.alarms,
    }


def test_morning_and_later_round_of_present_version_hold_the_day(ready: Morning) -> None:
    site = _december_ready(ready)
    morning = _make_readable_live(site, DEC_DAY, MORNING, version=VERSION, power_mw=10.0)
    later = _make_readable_live(site, DEC_DAY, LATER_ROUND, version=VERSION, power_mw=20.0)
    # Today's tomorrow (13 Dec) has its morning forecast so no missing-tomorrow alarm fires.
    _make_readable_live(site, DEC_NOW.date() + STEP, MORNING, version=VERSION, power_mw=10.0)

    seen = _surfaces(site, DEC_DAY)
    assert seen["page"]["selection"]["forecast_id"] == later.pk
    assert seen["page"]["retrospective"] is None
    assert not seen["compared"]["forecast_calculated_afterwards"]
    assert seen["compared"]["compared_intervals"] > 0
    assert datetime.fromisoformat(seen["compared"]["forecast_slot_at"]) == later.slot_at
    assert not seen["saved"]["calculated_afterwards"]
    assert seen["saved"]["total_mwh"] == pytest.approx(
        seen["page"]["result"]["daylight"]["energy_mwh"]
    )
    assert seen["workbook_forecast_sum"] == pytest.approx(seen["saved"]["total_mwh"])
    assert seen["workbook_times"] == ["2026-12-09 10:45:00"]
    assert seen["perf"]["first_daily_forecast_date"] == DEC_DAY.isoformat()
    assert first_live_issue_day(site.plant) == DEC_DAY
    assert seen["old_days"] == frozenset()
    assert DEC_DAY not in planned_days(site)
    assert not any(alarm in seen["alarms"] for alarm in ("tomorrow_missing", "forecasts_stopped"))
    assert morning.pk in {opt["forecast_id"] for opt in seen["page"]["selection"]["options"]}

    verified_admin()[0].post(reverse("admin:workspace_renew_all"))
    assert not RetrospectiveRequest.objects.exclude(origin="automatic").exists()
    assert not any(row.left for row in all_plants(site.now))
    after = _surfaces(site, DEC_DAY)
    assert after["page"]["selection"]["forecast_id"] == later.pk
    assert after["page"]["retrospective"] is None
    assert not after["compared"]["forecast_calculated_afterwards"]
    assert after["saved"]["total_mwh"] == pytest.approx(seen["saved"]["total_mwh"])
    assert after["workbook_times"] == ["2026-12-09 10:45:00"]


def test_a_later_round_alone_is_shown_and_no_morning_is_calculated(ready: Morning) -> None:
    site = _december_ready(ready)
    later = _make_readable_live(site, DEC_DAY, LATER_ROUND, version=VERSION, power_mw=20.0)
    _make_readable_live(site, DEC_NOW.date() + STEP, LATER_ROUND, version=VERSION, power_mw=20.0)

    before = _surfaces(site, DEC_DAY)
    assert before["page"]["selection"]["forecast_id"] == later.pk
    assert before["page"]["retrospective"] is None
    assert before["compared"]["reason"] is None
    assert before["compared"]["compared_intervals"] > 0
    total = before["page"]["result"]["daylight"]["energy_mwh"]
    assert before["saved"]["total_mwh"] == pytest.approx(total)
    assert before["workbook_times"] == ["2026-12-09 10:45:00"]
    assert before["perf"]["first_forecast_date"] == DEC_DAY.isoformat()
    assert before["perf"]["first_daily_forecast_date"] is None
    assert first_live_issue_day(site.plant) is None
    assert before["old_days"] == frozenset()
    assert "tomorrow_missing" in before["alarms"]
    assert DEC_DAY not in planned_days(site)
    assert all_plants(site.now) == []
    listed = one_plant(site.plant, read_selection(site.plant, now=site.now))
    assert listed.left == frozenset()
    assert DEC_DAY not in listed.missing


def test_old_morning_beside_a_present_later_round_stays_and_leaves_it_its_day(
    ready: Morning,
) -> None:
    site = _december_ready(ready)
    _make_readable_live(site, DEC_DAY, MORNING, version=OPEN_BLEND_V6, power_mw=10.0)
    later = _make_readable_live(site, DEC_DAY, LATER_ROUND, version=VERSION, power_mw=20.0)
    _make_readable_live(site, DEC_NOW.date() + STEP, MORNING, version=VERSION, power_mw=10.0)

    seen = _surfaces(site, DEC_DAY)
    assert seen["page"]["selection"]["forecast_id"] == later.pk
    assert seen["page"]["retrospective"] is None
    assert not seen["compared"]["forecast_calculated_afterwards"]
    assert seen["compared"]["compared_intervals"] > 0
    assert datetime.fromisoformat(seen["compared"]["forecast_slot_at"]) == later.slot_at
    assert not seen["saved"]["calculated_afterwards"]
    total = seen["page"]["result"]["daylight"]["energy_mwh"]
    assert seen["saved"]["total_mwh"] == pytest.approx(total)
    assert seen["workbook_forecast_sum"] == pytest.approx(total)
    assert seen["workbook_times"] == ["2026-12-09 10:45:00"]
    assert seen["perf"]["first_daily_forecast_date"] is None
    assert first_live_issue_day(site.plant) == DEC_NOW.date() + STEP
    assert not any(alarm in seen["alarms"] for alarm in ("tomorrow_missing", "forecasts_stopped"))
    assert seen["old_days"] == frozenset()
    assert all_plants(site.now) == []

    before = kept(MethodIssue.objects.all())
    verified_admin()[0].post(reverse("admin:workspace_renew_all"))
    assert not RetrospectiveRequest.objects.exclude(origin="automatic").exists()
    assert finish(press(site, DEC_DAY, DEC_DAY)) == [("already_there", "")]
    assert kept(MethodIssue.objects.all()) == before
    after = _surfaces(site, DEC_DAY)
    assert (after["compared"], after["saved"]) == (seen["compared"], seen["saved"])
