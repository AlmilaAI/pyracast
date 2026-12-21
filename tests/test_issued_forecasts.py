from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest
from pytest_django.fixtures import DjangoAssertNumQueries

from pyracast.plants.models import (
    ForecastSeries,
    MethodIssue,
    MethodIssueOrigin,
    PlantConfiguration,
)
from pyracast.regions.operations import configure_binding
from tests.support.domain import NOW, plant_today
from tests.support.invariants import stored_again
from tests.support.method_issues import SLOT, VERSION, capacity_of, enroll, neutral_plant
from tests.support.series_reads import SeriesReads, local_day
from tests.support.series_reads import series_reads_fixture as series_reads_fixture
from tests.support.trash_operations import sibling_plant

pytestmark = pytest.mark.django_db(transaction=True)

METHOD = ForecastSeries.OPEN_BLEND_V2


def test_email_can_read_an_issue_from_a_replaced_binding_at_the_same_location(
    series_reads: SeriesReads,
) -> None:
    from pyracast.plants.issued_forecasts import issued_days

    read = series_reads
    day = local_day(0)
    earlier = read.issue(0, issued_at=NOW)
    system = read.system
    replacement = configure_binding(
        system.admin,
        system.region.pk,
        provider_account_id=system.account.pk,
        site_id="replacement",
        capacity_kw=1,
        capacity_semantics_verified=True,
    )

    assert replacement.pk != system.binding.pk
    assert issued_days(read.plant.pk, day, day, known_by=NOW)[day].issue == earlier


def test_issue_options_and_pick_loading_use_a_statement_each(
    series_reads: SeriesReads,
    monkeypatch: pytest.MonkeyPatch,
    django_assert_num_queries: DjangoAssertNumQueries,
) -> None:
    from pyracast.plants.issued_forecasts import issue_options, issues_by_id

    read = series_reads
    target_dates = [local_day(offset) for offset in range(-7, 15)]
    day = local_day(-1)
    zone = ZoneInfo("Europe/Istanbul")
    oldest_slot = datetime.combine(day - timedelta(days=2), time(9, 50), zone)
    delayed_d2_slot = datetime.combine(day - timedelta(days=2), time(23, 50), zone)
    older_slot = datetime.combine(day - timedelta(days=1), time(8, 50), zone)
    newer_slot = older_slot + timedelta(hours=1)
    cutoff = datetime.combine(day, time(6), zone)
    earliest = read.issue(-1, issued_at=oldest_slot, power_mw=20)
    delayed_d2 = read.issue(
        -1,
        slot_at=delayed_d2_slot,
        issued_at=datetime.combine(day - timedelta(days=1), time(8, 20), zone),
        power_mw=25,
    )
    older = read.issue(
        -1, slot_at=older_slot, issued_at=newer_slot + timedelta(minutes=10), power_mw=30
    )
    newest = read.issue(-1, issued_at=newer_slot, partial=True)
    read.issue(-1, issued_at=cutoff, cutoff_at=cutoff)
    read.issue(-1, issued_at=cutoff + timedelta(minutes=1))
    read.issue(-1, issued_at=cutoff + timedelta(minutes=2), mode="free")
    read.issue(-1, issued_at=NOW + timedelta(seconds=1))
    read.retrospective(-1, time(11, 50))
    live = read.issue(0, issued_at=NOW)
    future = read.issue(1, issued_at=NOW, cutoff_at=NOW)
    assert future.payloads is not None
    del future.payloads["60"]["daylight"]
    stored_again(future)
    sibling = sibling_plant(read.system)
    facts = enroll(read.system, sibling, monkeypatch)
    foreign = MethodIssue.objects.create(
        plant=sibling,
        capacity=capacity_of(sibling),
        facts=facts,
        configuration_id=sibling.current_configuration_id,
        version=METHOD,
        slot_at=live.slot_at,
        reference_at=live.slot_at,
        target_date=live.target_date,
        issued_at=live.issued_at,
        cutoff_at=live.cutoff_at,
        mode="paid",
        status="issued",
        payloads=live.payloads,
        outage_scenarios=live.outage_scenarios,
        steps=live.steps,
    )
    current = read.plant.current_configuration
    assert current is not None
    read.plant.current_configuration = PlantConfiguration.objects.create(
        production_start=plant_today(),
        plant=read.plant,
        region_id=current.region_id,
        revision=current.revision + 1,
        region_revision=current.region_revision,
        latitude=78,
        longitude=current.longitude,
        timezone=current.timezone,
        created_by=read.system.admin,
    )
    polar_night = read.issue(-2)
    read.plant.current_configuration = current

    with django_assert_num_queries(1):
        options = issue_options(read.plant.pk, target_dates, known_by=NOW, today=local_day(0))
    expected = {
        local_day(-2): [polar_night],
        day: [newest, older, delayed_d2, earliest],
        local_day(0): [live],
        local_day(1): [future],
    }
    assert options.keys() == expected.keys()
    for target, rows in expected.items():
        assert [option.forecast_id for option in options[target]] == [row.pk for row in rows]
        assert [option.fetched_at for option in options[target]] == [row.issued_at for row in rows]
        assert [option.slot_at for option in options[target]] == [row.slot_at for row in rows]
        for row in rows:
            assert row.payloads is not None
        if target < local_day(0):
            assert all(option.intervals is not None for option in options[target])
        else:
            assert all(option.intervals is None for option in options[target])
    assert [option.day_ahead for option in options[day]] == [True, True, False, False]
    assert polar_night.payloads is not None
    assert polar_night.payloads["60"]["daylight"]["status"] == "polar_night"
    with django_assert_num_queries(0):
        assert issue_options(read.plant.pk, [], known_by=NOW, today=local_day(0)) == {}
    with django_assert_num_queries(1):
        issues = issues_by_id(read.plant.pk, {newest.pk, live.pk, foreign.pk})
        assert issues == {
            newest.pk: newest,
            live.pk: live,
        }
    with django_assert_num_queries(0):
        issues = issues_by_id(read.plant.pk, [])
        assert issues == {}


def test_only_applicable_paid_issues_visible_before_cutoff_are_selected(
    monkeypatch: pytest.MonkeyPatch,
    django_assert_num_queries: DjangoAssertNumQueries,
) -> None:
    from pyracast.plants.issue_choice import Chosen, chosen_days

    system, plant = neutral_plant(monkeypatch)
    facts = enroll(system, plant, monkeypatch)
    today = SLOT.astimezone(ZoneInfo(system.region.timezone)).date()
    tomorrow, other_day, missing_day = (today + timedelta(days=offset) for offset in (1, 2, 3))
    now = SLOT + timedelta(hours=5)
    cutoff = datetime.combine(tomorrow, time(6), ZoneInfo(system.region.timezone))
    early, good, free, failed, cutoff_slot = (SLOT + timedelta(hours=offset) for offset in range(5))
    with django_assert_num_queries(1):
        empty = chosen_days(plant, today, missing_day, now=now)
        assert empty == dict.fromkeys((today, tomorrow, other_day, missing_day), Chosen(None, None))
    with django_assert_num_queries(1):
        today_only = chosen_days(plant, today, today, now=now)
        assert today_only == {today: Chosen(None, None)}
    data = {
        "plant": plant,
        "facts": facts,
        "capacity": capacity_of(plant),
        "configuration_id": plant.current_configuration_id,
        "version": VERSION,
        "target_date": tomorrow,
        "cutoff_at": cutoff,
    }
    summary = {"complete": True, "energy_mwh": 20}
    payload: dict[str, object] = {
        "payloads": {"60": {**summary, "daylight": {**summary, "status": "normal"}}},
        "outage_scenarios": {},
        "steps": [],
    }
    oldest = MethodIssue.objects.create(
        **data,
        **payload,
        slot_at=early,
        reference_at=early,
        issued_at=early,
        mode="paid",
        status="issued",
    )
    latest = MethodIssue.objects.create(
        **data,
        **payload,
        slot_at=good,
        reference_at=good,
        issued_at=good,
        mode="paid",
        status="issued",
    )
    MethodIssue.objects.create(
        **data,
        **payload,
        slot_at=free,
        reference_at=free,
        issued_at=free,
        mode="free",
        status="issued",
    )
    MethodIssue.objects.create(
        **data,
        slot_at=failed,
        reference_at=failed,
        issued_at=failed,
        mode="paid",
        status="too_few_members",
    )
    MethodIssue.objects.create(
        **data,
        **payload,
        slot_at=cutoff_slot,
        reference_at=cutoff_slot,
        issued_at=cutoff,
        mode="paid",
        status="issued",
    )
    sibling = sibling_plant(system)
    sibling_facts = enroll(system, sibling, monkeypatch)
    sibling_slot = good + timedelta(minutes=30)
    MethodIssue.objects.create(
        **(
            data
            | {
                "plant": sibling,
                "capacity": capacity_of(sibling),
                "facts": sibling_facts,
                "configuration_id": sibling.current_configuration_id,
            }
        ),
        **payload,
        slot_at=sibling_slot,
        reference_at=sibling_slot,
        issued_at=sibling_slot,
        mode="paid",
        status="issued",
    )
    MethodIssue.objects.create(
        **(data | {"target_date": other_day}),
        **payload,
        slot_at=early,
        reference_at=early,
        issued_at=failed,
        mode="paid",
        status="issued",
    )
    other_latest = MethodIssue.objects.create(
        **(data | {"target_date": other_day}),
        **payload,
        slot_at=good,
        reference_at=good,
        issued_at=good,
        mode="paid",
        status="issued",
    )
    with django_assert_num_queries(6):
        days = chosen_days(plant, today, missing_day, now=cutoff + timedelta(days=1))
        assert set(days) == {today, tomorrow, other_day, missing_day}
        assert days[today] == Chosen(None, None)
        selected = days[tomorrow].issue
        assert selected == latest
        assert selected is not None
        configuration = selected.configuration
        assert configuration is not None
        assert configuration.binding_id == system.binding.pk
        assert days[other_day].issue == other_latest
        assert days[missing_day].issue is None
    for day in (today, tomorrow, other_day, missing_day):
        assert chosen_days(plant, day, day, now=now).get(day) == days.get(day)
    with django_assert_num_queries(2):
        earlier_days = chosen_days(plant, today, other_day, now=good - timedelta(seconds=1))
    assert earlier_days[tomorrow].issue == oldest


def test_issued_days_selects_newest_visible_live_issue_per_day_in_one_query(
    monkeypatch: pytest.MonkeyPatch, django_assert_num_queries: DjangoAssertNumQueries
) -> None:
    from pyracast.plants.issue_choice import chosen_days
    from pyracast.plants.issued_forecasts import issued_days
    from pyracast.plants.models import PublishedSeries
    from tests.support.method_email import issue

    system, plant = neutral_plant(monkeypatch)
    facts = enroll(system, plant, monkeypatch)
    first = SLOT.astimezone(ZoneInfo(system.region.timezone)).date() + timedelta(days=1)
    second, missing = (first + timedelta(days=offset) for offset in (1, 2))
    older_slot = SLOT
    new_slot = SLOT + timedelta(hours=2)
    newer_slot = SLOT + timedelta(hours=3)
    late_slot = SLOT + timedelta(days=2)
    older = issue(facts, first, older_slot, 20)
    latest = issue(facts, first, new_slot, 40, delay=timedelta(minutes=7))
    issue(facts, first, newer_slot, 80, mode="free")
    issue(facts, first, newer_slot + timedelta(hours=1), 80, status="too_few_members")
    after_cutoff = issue(facts, first, late_slot, 70)
    original_second = issue(facts, second, older_slot, 30, delay=timedelta(hours=5))
    newer_second = issue(facts, second, new_slot, 50)
    assert original_second.issued_at > newer_second.issued_at
    from django.test import Client

    from tests.support.series_reads import SeriesReads

    read = SeriesReads(system, plant, facts, Client())

    retrospective = read.retrospective(
        (second - local_day(0)).days, time(9, 50), calculated_at=late_slot + timedelta(days=1)
    )
    assert retrospective.origin == MethodIssueOrigin.RETROSPECTIVE

    def selected(known_by: datetime, slot_until: datetime | None = None) -> dict[date, MethodIssue]:
        with django_assert_num_queries(1):
            return {
                day: row.issue
                for day, row in issued_days(
                    plant.pk,
                    first,
                    missing,
                    known_by=known_by,
                    slot_until=slot_until,
                ).items()
            }

    assert after_cutoff.issued_at >= after_cutoff.cutoff_at
    before_latest = selected(latest.issued_at - timedelta(seconds=1))
    assert before_latest == {first: older, second: newer_second}
    at_latest = selected(latest.issued_at)
    assert at_latest == {first: latest, second: newer_second}
    through_older_slot = selected(late_slot, older_slot)
    assert through_older_slot == {first: older, second: original_second}
    expected = {first: after_cutoff, second: newer_second}
    with_retrospective = selected(retrospective.issued_at)
    assert with_retrospective == expected
    PublishedSeries.objects.create(
        plant=plant,
        series=METHOD,
        first_day=first,
        recorded_at=SLOT,
        actor=system.admin,
        reason="Use the method forecast",
    )
    assert chosen_days(plant, first, second, now=late_slot)[first].issue == latest
    PublishedSeries.objects.create(
        plant=plant,
        series=ForecastSeries.SOLCAST,
        first_day=first,
        recorded_at=late_slot,
        actor=system.admin,
        reason="Use the regional forecast",
    )
    after_switch = selected(retrospective.issued_at)
    assert after_switch == expected


@pytest.mark.parametrize("cutoff_offset", [timedelta(hours=-2), timedelta(days=2)])
def test_an_issue_becomes_stale_after_one_day_and_fifteen_minutes(
    monkeypatch: pytest.MonkeyPatch, cutoff_offset: timedelta
) -> None:
    from pyracast.plants.issued_forecasts import issue_is_stale

    _, plant = neutral_plant(monkeypatch)
    boundary = SLOT + timedelta(days=1, minutes=15)
    after = boundary + timedelta(seconds=1)
    row = MethodIssue(plant=plant, issued_at=SLOT, cutoff_at=SLOT + cutoff_offset)
    assert not issue_is_stale(row, boundary)
    assert issue_is_stale(row, after)


def test_yesterdays_forecast_stays_fresh_while_todays_only_update_is_running(
    series_reads: SeriesReads, monkeypatch: pytest.MonkeyPatch
) -> None:
    from uuid import uuid4

    from django.utils import timezone

    from pyracast.background.deadlines import LEASE
    from pyracast.method_forecasts.models import MethodSlotJob
    from tests.support.series_reads import local_day

    read = series_reads
    zone = ZoneInfo(read.system.region.timezone)
    slot = datetime.combine(local_day(0), time(9, 50), zone)
    yesterday = slot - timedelta(days=1)
    previous = read.issue(0, issued_at=yesterday)
    now = slot + timedelta(minutes=5)
    MethodSlotJob.objects.create(
        plant=read.plant,
        slot_at=slot,
        available_at=slot,
        status="running",
        attempts=1,
        lease_token=uuid4(),
        lease_expires_at=now + LEASE,
    )
    monkeypatch.setattr(timezone, "now", lambda: now)
    shown = read.forecast(0)
    assert shown["selection"]["forecast_id"] == previous.pk
    assert shown["freshness"] == "fresh"


def test_basis_switch_hides_earlier_basis_issues_on_customer_surfaces_while_keeping_replays(
    series_reads: SeriesReads,
) -> None:
    from pyracast.accounts.authorization import Member
    from pyracast.method_forecasts.as_issued_reads import (
        as_issued_report,
        day_ahead_decision_cutoff,
    )
    from pyracast.notifications.models import NotificationDelivery, ReminderSchedule
    from pyracast.notifications.reminder_slot import published_days
    from pyracast.plants.issued_forecasts import (
        day_ahead_issues,
        issue_options,
        issued_days,
    )
    from pyracast.plants.models import MeasurementBasis
    from pyracast.plants.operations import revise_plant
    from pyracast.plants.parameters import PlantParameters
    from tests.support.domain import declared_start

    read = series_reads
    today = local_day(0)
    past_retro = local_day(-3)
    past_live = local_day(-1)
    tomorrow = local_day(1)
    retro_net = read.retrospective(-3, time(11, 50))
    live_past_net = read.issue(-1, issued_at=day_ahead_decision_cutoff(past_live))
    live_today_net = read.issue(0, issued_at=NOW)
    live_tomorrow_net = read.issue(1, issued_at=NOW)

    schedule = ReminderSchedule.objects.create(
        region=read.system.region,
        enabled=True,
        times=["10:00"],
        language="en",
        effective_from=NOW - timedelta(days=2),
        configured_by=read.system.member,
    )
    delivery = NotificationDelivery.objects.create(
        schedule=schedule,
        scheduled_for=NOW,
        available_at=NOW,
        preparation_deadline=NOW + timedelta(minutes=30),
        language="en",
        region_revision=read.system.region.revision,
    )

    # Before switching basis, all surfaces see the net_export issues.
    assert issued_days(read.plant.pk, today, tomorrow, known_by=NOW)[today].issue == live_today_net
    assert past_retro in issue_options(
        read.plant.pk,
        [past_retro, past_live],
        known_by=NOW,
        today=today,
        include_retrospective=True,
        retrospective_only=True,
    )
    assert past_live in day_ahead_issues(
        read.plant.pk, {past_live: day_ahead_decision_cutoff(past_live)}
    )
    assert today in published_days(delivery, read.plant.pk, NOW)

    # Switch basis to ac_generation.
    revise_plant(
        Member(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        PlantParameters(
            name=read.plant.name,
            production_start=declared_start(read.plant),
            measurement_basis=MeasurementBasis.AC_GENERATION,
        ),
    )
    read.plant.refresh_from_db()

    # Customer surfaces, as-issued accuracy and reminder slot hide old-basis issues.
    assert issued_days(read.plant.pk, past_live, tomorrow, known_by=NOW) == {}
    assert (
        issue_options(read.plant.pk, [past_live, today, tomorrow], known_by=NOW, today=today) == {}
    )
    assert day_ahead_issues(read.plant.pk, {past_live: day_ahead_decision_cutoff(past_live)}) == {}
    assert (
        issue_options(
            read.plant.pk,
            [past_retro, past_live],
            today=today,
            known_by=NOW,
            include_retrospective=True,
        )
        == {}
    )
    assert published_days(delivery, read.plant.pk, NOW) == {}
    report = as_issued_report(read.plant, past_live, past_live, NOW)
    assert report.days[0].issue is None

    # Replay path (current_basis_only=False) keeps old-basis issues.
    unfiltered = day_ahead_issues(
        read.plant.pk,
        {past_live: day_ahead_decision_cutoff(past_live)},
        current_basis_only=False,
    )
    assert unfiltered[past_live].pk == live_past_net.pk
    assert retro_net.pk != live_tomorrow_net.pk

    # New ac_generation issues are selected cleanly while old net_export issues remain hidden.
    retro_ac = read.retrospective(-3, time(11, 55))
    live_past_ac = read.issue(
        -1,
        issued_at=day_ahead_decision_cutoff(past_live),
        slot_at=day_ahead_decision_cutoff(past_live) - timedelta(minutes=5),
    )
    live_today_ac = read.issue(0, issued_at=NOW, slot_at=NOW - timedelta(minutes=5))
    assert issued_days(read.plant.pk, today, tomorrow, known_by=NOW)[today].issue == live_today_ac
    assert issue_options(read.plant.pk, [today], known_by=NOW, today=today)[today][
        0
    ].forecast_id == (live_today_ac.pk)
    assert (
        day_ahead_issues(read.plant.pk, {past_live: day_ahead_decision_cutoff(past_live)})[
            past_live
        ].pk
        == live_past_ac.pk
    )
    assert (
        issue_options(
            read.plant.pk,
            [past_retro, past_live],
            today=today,
            known_by=NOW,
            include_retrospective=True,
        )[past_retro][0].forecast_id
        == retro_ac.pk
    )
    assert published_days(delivery, read.plant.pk, NOW)[today].issue == live_today_ac


def test_issue_options_reads_quarter_versions_and_skips_off_day_plan_candidates(
    series_reads: SeriesReads,
) -> None:
    from collections.abc import Mapping
    from copy import deepcopy
    from decimal import Decimal
    from typing import Any

    from pyracast.epias import TIMEZONE as MARKET_ZONE
    from pyracast.plants.issued_forecasts import issue_options
    from pyracast.plants.models import MethodIssueVersion
    from pyracast.plants.plan_source import plan_submission_deadline
    from tests.support.series_reads import local_day, plan_day_start

    read = series_reads
    today = local_day(0)
    target = local_day(-1)
    deadline = plan_submission_deadline(target)
    slot_d1 = deadline - timedelta(hours=4)
    issue_d1 = read.issue(-1, slot_at=slot_d1, issued_at=slot_d1, power_mw=4.0)
    # Same-day (target date) issue has slot_at not on D-1 so _resolve_plan_day_candidates skips it.
    same_day_slot = datetime.combine(target, time(6, 0), MARKET_ZONE)
    read.issue(-1, slot_at=same_day_slot, issued_at=same_day_slot, power_mw=4.0)

    assert issue_d1.payloads is not None
    day_start = plan_day_start(read, -1)
    q_payload = deepcopy(issue_d1.payloads["60"])
    q_payload["resolution_minutes"] = 15
    q_payload["intervals"] = [
        {
            "start": (day_start + idx * timedelta(minutes=15)).isoformat(),
            "end": (day_start + (idx + 1) * timedelta(minutes=15)).isoformat(),
            "mean_power_mw": 4.0,
            "energy_mwh": 1.0,
            "partial_energy_mwh": 1.0,
            "coverage_fraction": 1.0,
            "complete": True,
            "quality_flags": [],
        }
        for idx in range(96)
    ]
    ver = MethodIssueVersion.objects.create(
        issue=issue_d1,
        plant=read.plant,
        capacity=issue_d1.capacity,
        version_number=1,
        call_fingerprint="1" * 64,
        day_fingerprint="2" * 64,
        incident_revision_ids=[],
        reason="outage_record",
        calculated_at=deadline - timedelta(hours=2),
        committed_at=deadline - timedelta(hours=1),
        inputs=issue_d1.inputs,
        diagnostics=issue_d1.diagnostics,
        payloads={"15": q_payload, "60": issue_d1.payloads["60"]},
        steps=issue_d1.steps,
        stages=issue_d1.stages,
    )

    pre_deadline: dict[date, Any] = {}
    quarter_intervals: dict[
        tuple[int, int | None], Mapping[tuple[datetime, datetime], Decimal]
    ] = {}
    issue_options(
        read.plant.pk,
        [target],
        known_by=NOW,
        today=today,
        include_quarter_intervals=True,
        plan_day_limits={target: deadline},
        pre_deadline_out=pre_deadline,
        quarter_intervals_out=quarter_intervals,
    )
    assert [opt.forecast_id for opt in pre_deadline[target]] == [issue_d1.pk]
    assert (issue_d1.pk, ver.pk) in quarter_intervals
    assert len(quarter_intervals[(issue_d1.pk, ver.pk)]) == 96
