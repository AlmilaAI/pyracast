from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta
from threading import Event
from typing import Any

import pytest
from django.contrib import admin
from django.core import mail
from django.core.mail import EmailMessage
from django.db import DatabaseError, OperationalError, connection, connections
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone, translation
from psycopg.errors import DeadlockDetected, QueryCanceled

from pyracast.accounts.authorization import Member, Platform
from pyracast.accounts.models import Membership, Tenant
from pyracast.accounts.operations import remove_workspace_member
from pyracast.background.clock import Clock
from pyracast.background.failures import ItemsFailedError
from pyracast.mail.errors import NotSentError, PermanentlyNotSentError
from pyracast.method_forecasts import issue_basis
from pyracast.method_forecasts.issued_days import pinned_days
from pyracast.notifications import (
    jobs,
    preparation,
    update_assessment,
    update_schedule,
)
from pyracast.notifications.jobs import process_notification
from pyracast.notifications.models import (
    NotificationDelivery as Delivery,
)
from pyracast.notifications.models import (
    NotificationSettings,
    ReminderSchedule,
)
from pyracast.notifications.overview import reminder_overview
from pyracast.notifications.preparation import ProductionDays, precompute_production
from pyracast.notifications.presentation import (
    ReportInterval,
    day_from_payloads,
    figure,
    hourly_decimal_values,
)
from pyracast.notifications.recipients import (
    delivery_addresses,
    delivery_recipient_count,
    recipient_key,
)
from pyracast.notifications.rendering import ForecastMail, render_forecast_bodies
from pyracast.notifications.scheduler import enqueue_due
from pyracast.notifications.update_delivery import regular_slot_coverage, window_for
from pyracast.orchestration import restore_hold
from pyracast.orchestration.delivery_health import delivery_health
from pyracast.plants.approval import ReviewDecision, decide_review
from pyracast.plants.display_units import display_units_for
from pyracast.plants.models import (
    IssueVersionReason,
    MethodIssueVersion,
    PlantConfiguration,
    PlantMethodFacts,
)
from pyracast.plants.plan_source import MarketGate, gate_cutoff, gate_window
from pyracast.platform_admin.records import NotificationDeliveryAdmin
from pyracast.regions import operations as region_operations
from pyracast.regions.models import Region, RegionStatus
from pyracast.regions.review import set_review_status
from tests.support.api import verified_admin
from tests.support.concurrency import row_locked_elsewhere, short_lock_timeout
from tests.support.domain import NOW, System
from tests.support.invariants import stored_again
from tests.support.method_email import HOUR, TOMORROW, enroll_reminder, issue
from tests.support.method_email import local_mail as local_mail
from tests.support.notification_groups import group, member
from tests.support.notification_transmission import OpeningBackend, replying
from tests.support.notifications import SLOT, configured, confirmed_save, save_forecast_schedule
from tests.support.trash_boundaries import _race_before_region_lock

pytestmark = pytest.mark.django_db(transaction=True)

MINUTE = timedelta(minutes=1)
EDIT = SLOT + MINUTE
DUE = EDIT + 15 * MINUTE


@pytest.fixture
def site(monkeypatch: pytest.MonkeyPatch) -> tuple[System, PlantMethodFacts]:
    monkeypatch.setattr(Clock, "elapsed", lambda self: 0.0)
    system, _ = configured()
    facts = enroll_reminder(system, monkeypatch, at=NOW)
    monkeypatch.setattr(timezone, "now", lambda: SLOT)
    issue(facts, TOMORROW, SLOT - HOUR, 50)
    return system, facts


def _pending(facts: PlantMethodFacts) -> Delivery:
    (pk,) = enqueue_due(SLOT)
    assert process_notification(pk, SLOT)
    issue(facts, TOMORROW, EDIT, 40)
    enqueue_due(EDIT)
    return Delivery.objects.get(gate="sale")


def test_rejected_update_can_move_to_a_new_quiet_period(
    site: tuple[System, PlantMethodFacts],
) -> None:
    _, facts = site
    row = _pending(facts)

    def reject(message: EmailMessage) -> None:
        raise NotSentError

    with replying(reject):
        assert not process_notification(row.pk, DUE)
    row.refresh_from_db()
    previous_attempt = row.available_at
    assert row.status == "retry"
    issue(facts, TOMORROW, DUE, 30)
    enqueue_due(DUE)
    row.refresh_from_db()
    assert row.available_at >= previous_attempt
    assert row.attempts == 1
    assert row.scheduled_for == DUE + 15 * MINUTE
    assert process_notification(row.pk, row.available_at)
    assert "60.00 MWh" in str(mail.outbox[-1].body)


def test_reopening_a_reverted_change_preserves_recipient_revocations(
    site: tuple[System, PlantMethodFacts],
) -> None:
    system, facts = site
    remaining = member(system, "remaining@example.com")
    group(system, ["external@example.com"])
    row = _pending(facts)
    issue(facts, TOMORROW, EDIT + MINUTE, 50)
    enqueue_due(EDIT + MINUTE)
    external = member(system, "external@example.com")
    remove_workspace_member(Member(system.member), system.tenant.pk, external.pk)
    Membership.objects.create(tenant=system.tenant, user=external)
    issue(facts, TOMORROW, EDIT + 2 * MINUTE, 30)
    enqueue_due(EDIT + 2 * MINUTE)
    assert process_notification(row.pk, DUE + 2 * MINUTE)
    assert mail.outbox[-1].bcc == [remaining.email]


@pytest.mark.parametrize("error", [DatabaseError, ValueError])
def test_production_history_faults_preserve_database_errors(
    site: tuple[System, PlantMethodFacts],
    monkeypatch: pytest.MonkeyPatch,
    error: type[Exception],
    caplog: pytest.LogCaptureFixture,
) -> None:
    _, facts = site
    row = issue(facts, TOMORROW, EDIT, 40)

    def fail(*args: Any, **kwargs: Any) -> None:
        raise error

    monkeypatch.setattr(issue_basis, "latest_usable_production_day", fail)
    if error is DatabaseError:
        with pytest.raises(DatabaseError):
            issue_basis.safe_latest_usable_production_day(row)
    else:
        assert issue_basis.safe_latest_usable_production_day(row) is None
        assert "notification_production_read_failed" in caplog.text


def test_readiness_fault_does_not_send_a_plain_replacement(
    site: tuple[System, PlantMethodFacts],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, facts = site
    row = _pending(facts)

    def fail(*args: Any, **kwargs: Any) -> None:
        raise ValueError

    monkeypatch.setattr(jobs, "defer_for_morning_forecast", fail)
    assert not process_notification(row.pk, DUE)
    row.refresh_from_db()
    assert row.status == "retry"
    assert row.attempts == 1
    assert row.prepared_message is None
    assert len(mail.outbox) == 1
    assert not process_notification(row.pk, gate_cutoff(MarketGate.SALE, TOMORROW) + MINUTE)
    row.refresh_from_db()
    assert row.last_error == "missed_schedule"


def test_plan_waits_for_the_outcome_of_a_bid_email_in_transit(
    site: tuple[System, PlantMethodFacts],
) -> None:
    _, facts = site
    sale = _pending(facts)
    cutoff = gate_cutoff(MarketGate.SALE, TOMORROW)
    opening = cutoff + 5 * MINUTE
    marked, finish = Event(), Event()

    def pause(message: EmailMessage) -> None:
        marked.set()
        assert finish.wait(10)

    def send_sale() -> bool:
        try:
            return process_notification(sale.pk, cutoff)
        finally:
            connections.close_all()

    with replying(pause) as sent, ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(send_sale)
        try:
            assert marked.wait(10)
            assert not process_notification(sale.pk, cutoff)
            enqueue_due(opening)
            plan = Delivery.objects.get(gate="plan")
            assert plan.available_at > opening
            assert not process_notification(plan.pk, opening)
        finally:
            finish.set()
        assert first.result(10)
        assert len(sent) == 1
    enqueue_due(opening + MINUTE)
    plan.refresh_from_db()
    assert plan.predecessor_id == sale.pk
    assert plan.attempts == 0
    assert plan.available_at > gate_cutoff(MarketGate.PLAN, TOMORROW)


def test_second_change_during_production_read_releases_the_lease_without_sending(
    site: tuple[System, PlantMethodFacts], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, facts = site
    (pk,) = enqueue_due(SLOT)
    remaining = iter((30, 20))

    def changing(delivery: Delivery, now: datetime) -> ProductionDays:
        result = precompute_production(delivery, now)
        power = next(remaining)
        issue(facts, TOMORROW, SLOT - power * MINUTE, power)
        return result

    with monkeypatch.context() as patch:
        patch.setattr(jobs, "precompute_production", changing)
        assert not process_notification(pk, SLOT)
    row = Delivery.objects.get(pk=pk)
    assert (row.status, row.attempts, row.available_at) == ("retry", 1, SLOT)
    assert row.lease_token is None
    assert row.transmit_started_at is None
    assert not mail.outbox
    assert process_notification(pk, SLOT)
    assert "40.00 MWh" in str(mail.outbox[-1].body)


@pytest.mark.parametrize("power", [50, 30])
def test_change_while_connecting_parks_or_delays_the_update_without_transmission(
    site: tuple[System, PlantMethodFacts], power: int
) -> None:
    _, facts = site
    row = _pending(facts)
    with replying(lambda _: None) as sent:
        OpeningBackend.action = lambda: issue(facts, TOMORROW, DUE, power)
        try:
            assert not process_notification(row.pk, DUE)
        finally:
            OpeningBackend.action = None
        assert sent == []
    row.refresh_from_db()
    assert (row.status, row.attempts, row.lease_token) == ("retry", 1, None)
    assert row.prepared_message is None
    assert row.transmit_started_at is None
    if power == 50:
        assert row.update_decision_reason == "no_longer_material"
        assert row.available_at > gate_cutoff(MarketGate.SALE, TOMORROW)
    else:
        assert row.available_at == DUE + 15 * MINUTE
        assert process_notification(row.pk, row.available_at)
        assert "60.00 MWh" in str(mail.outbox[-1].body)


def test_a_new_recipient_cannot_receive_a_replacement_for_someone_else(
    site: tuple[System, PlantMethodFacts],
) -> None:
    system, facts = site
    (pk,) = enqueue_due(SLOT)
    assert process_notification(pk, SLOT)
    save_forecast_schedule(system, ["other@example.com"])
    issue(facts, TOMORROW, EDIT, 40)
    enqueue_due(EDIT)
    row = Delivery.objects.get(gate="sale")
    assert (row.status, row.last_error) == ("skipped", "no_recipients")
    assert not row.recipient_rows.exists()
    assert not process_notification(row.pk, DUE)
    assert len(mail.outbox) == 1


@pytest.mark.parametrize("action", ["disable", "revise", "other_dispatch"])
def test_a_dispatcher_checks_for_intervening_decisions_before_scheduling(
    site: tuple[System, PlantMethodFacts], monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    system, facts = site
    (pk,) = enqueue_due(SLOT)
    assert process_notification(pk, SLOT)
    issue(facts, TOMORROW, EDIT, 40)
    compare = update_assessment.compare_tomorrow_figure

    def compete(evidence: update_assessment.Evidence) -> update_assessment.Assessment:
        decision = compare(evidence)
        monkeypatch.setattr(update_assessment, "compare_tomorrow_figure", compare)
        if action == "disable":
            save_forecast_schedule(system, [], enabled=False)
        elif action == "revise":
            issue(facts, TOMORROW, EDIT + MINUTE, 50)
        else:
            enqueue_due(DUE)
            row = Delivery.objects.get(gate="sale")
            assert process_notification(row.pk, DUE)
        return decision

    monkeypatch.setattr(update_assessment, "compare_tomorrow_figure", compete)
    assert enqueue_due(DUE) == [pk]
    if action == "other_dispatch":
        assert Delivery.objects.get(gate="sale").status == "sent"
        assert len(mail.outbox) == 2
    else:
        assert not Delivery.objects.filter(gate="sale").exists()
        assert len(mail.outbox) == 1


def test_repeated_edits_while_claiming_leave_the_attempt_for_the_next_pass(
    site: tuple[System, PlantMethodFacts], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, facts = site
    row = _pending(facts)
    changes = iter((2, 3, 4))
    compare = update_assessment.compare_tomorrow_figure

    def revise(evidence: update_assessment.Evidence) -> update_assessment.Assessment:
        decision = compare(evidence)
        minute = next(changes)
        issue(facts, TOMORROW, SLOT + minute * MINUTE, 40 - minute)
        return decision

    with monkeypatch.context() as patch:
        patch.setattr(update_assessment, "compare_tomorrow_figure", revise)
        assert not process_notification(row.pk, DUE)
    row.refresh_from_db()
    assert (row.status, row.attempts) == ("pending", 0)
    assert row.lease_token is None
    assert process_notification(row.pk, DUE + 3 * MINUTE)
    assert "72.00 MWh" in str(mail.outbox[-1].body)


def test_a_reversion_during_the_last_attempt_closes_the_gate(
    site: tuple[System, PlantMethodFacts],
) -> None:
    _, facts = site
    row = _pending(facts)

    def reject(message: EmailMessage) -> None:
        raise NotSentError

    with replying(reject) as sent:
        for attempt in range(1, 8):
            assert not process_notification(row.pk, row.available_at)
            row.refresh_from_db()
            assert row.status == "retry"
            assert row.attempts == attempt
        OpeningBackend.action = lambda: issue(facts, TOMORROW, row.available_at, 50)
        try:
            assert not process_notification(row.pk, row.available_at)
        finally:
            OpeningBackend.action = None
        assert sent == []
    row.refresh_from_db()
    assert (row.status, row.attempts) == ("skipped", 8)
    assert row.update_decision_reason == "no_longer_material"
    assert row.last_error == ""


def test_overlapping_dispatchers_close_the_same_missed_update_once(
    site: tuple[System, PlantMethodFacts], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, facts = site
    row = _pending(facts)
    late = gate_cutoff(MarketGate.SALE, TOMORROW) + MINUTE

    def compete() -> None:
        enqueue_due(late)

    _race_before_region_lock(
        monkeypatch,
        "first",
        lambda: enqueue_due(late),
        compete,
        lock_model=Tenant,
    )
    row.refresh_from_db()
    assert (row.status, row.last_error) == ("skipped", "missed_schedule")
    assert row.attempts == 0


def test_a_dispatcher_after_cutoff_skips_unopened_gate_and_closes_later_open_row(
    site: tuple[System, PlantMethodFacts],
) -> None:
    _, facts = site
    (pk,) = enqueue_due(SLOT)
    assert process_notification(pk, SLOT)
    issue(facts, TOMORROW, EDIT, 40)
    late = gate_cutoff(MarketGate.SALE, TOMORROW) + MINUTE
    assert enqueue_due(late) == [pk]
    assert not Delivery.objects.filter(gate="sale").exists()

    enqueue_due(EDIT)
    enqueue_due(late + MINUTE)
    row = Delivery.objects.get(gate="sale")
    assert (row.status, row.last_error) == ("skipped", "missed_schedule")
    assert row.attempts == 0


def test_reverting_during_refusal_backoff_preserves_the_retry_floor(
    site: tuple[System, PlantMethodFacts],
) -> None:
    _, facts = site
    row = _pending(facts)

    def reject(message: EmailMessage) -> None:
        raise NotSentError

    with replying(reject):
        assert not process_notification(row.pk, DUE)
    row.refresh_from_db()
    retry_at = row.available_at
    edit = DUE + timedelta(seconds=1)
    issue(facts, TOMORROW, edit, 50)
    enqueue_due(edit)
    row.refresh_from_db()
    assert (row.status, row.available_at, row.attempts) == ("retry", retry_at, 1)
    assert row.last_error == "mail_not_sent"
    assert not process_notification(row.pk, retry_at)
    row.refresh_from_db()
    assert row.update_decision_reason == "no_longer_material"
    assert row.attempts == 1


def test_an_incomplete_issue_arriving_during_preparation_never_replaces_a_forecast(
    site: tuple[System, PlantMethodFacts],
) -> None:
    _, facts = site
    row = _pending(facts)
    claim = jobs._claim(row.pk, Clock(DUE))
    assert claim
    partial = issue(facts, TOMORROW, DUE, 35)
    assert partial.payloads
    data = partial.payloads["60"]
    data["intervals"][10].update(complete=False, energy_mwh=None)
    data["daylight"].update(complete=False, coverage_fraction=0.5, energy_mwh=None)
    stored_again(partial)
    assert jobs._prepare(claim, Clock(DUE)) is None
    row.refresh_from_db()
    assert (row.status, row.last_error) == ("retry", "mail_preparation_failed")
    assert row.prepared_message is None
    assert len(mail.outbox) == 1


def test_a_notice_with_no_plant_or_no_complete_forecast_has_no_replacement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, schedule = configured()
    monkeypatch.setattr(Clock, "elapsed", lambda self: 0.0)
    (pk,) = enqueue_due(SLOT)
    assert process_notification(pk, SLOT)
    window = gate_window(MarketGate.SALE, TOMORROW)
    assert update_assessment.current_assessment_key(schedule, window, EDIT) is None
    enroll_reminder(system, monkeypatch, at=NOW)
    assert enqueue_due(EDIT) == [pk]
    assert enqueue_due(DUE) == [pk]
    assert Delivery.objects.count() == 1
    assert not Delivery.objects.exclude(gate="").exists()
    schedule.region.approved_revision = None
    assert update_assessment.latest_sent_anchor(schedule, TOMORROW, DUE) is None


def test_a_regular_slot_must_match_the_day_and_deadline_to_cover_an_update(
    site: tuple[System, PlantMethodFacts],
) -> None:
    _, facts = site
    row = _pending(facts)
    prior = row.predecessor
    assert prior
    with pytest.raises(ValueError, match="target date"):
        window_for(prior)
    schedule = row.schedule
    sale = window_for(row)
    different_day = gate_window(MarketGate.SALE, TOMORROW - timedelta(days=1))
    assert regular_slot_coverage(schedule, [prior], different_day, EDIT) is None
    schedule.region.approved_revision = None
    assert regular_slot_coverage(schedule, [prior], sale, EDIT) is None


def test_only_whole_scored_hours_can_establish_a_change() -> None:
    day = day_from_payloads(
        TOMORROW, None, None, outage_status=None, report_interval=15, timezone="Europe/Istanbul"
    )
    units = display_units_for(100, "licensed")
    assert not update_assessment.material_energy_change(day, day, units, (), ())
    incomplete = ReportInterval(SLOT, SLOT + HOUR, None, None, False, False)
    incomplete_day = replace(day, intervals=(incomplete,))
    assert hourly_decimal_values(incomplete_day, figure(incomplete_day)) == {}
    untiled = replace(incomplete, energy=1.5, complete=True)
    partial_hour = replace(day, intervals=(untiled,))
    assert hourly_decimal_values(partial_hour, figure(partial_hour)) == {}


def test_a_new_version_without_record_evidence_waits_from_commit(
    site: tuple[System, PlantMethodFacts],
) -> None:
    _, facts = site
    (pk,) = enqueue_due(SLOT)
    assert process_notification(pk, SLOT)
    prior = Delivery.objects.get(pk=pk).method_issue
    assert prior
    new = issue(facts, TOMORROW, EDIT + HOUR, 30)
    updated = MethodIssueVersion.objects.create(
        issue=prior,
        plant_id=prior.plant_id,
        capacity=prior.capacity,
        version_number=1,
        call_fingerprint="a" * 64,
        day_fingerprint="b" * 64,
        incident_revision_ids=[],
        reason=IssueVersionReason.CAPACITY_RECORD,
        calculated_at=SLOT,
        committed_at=EDIT,
        inputs=prior.inputs,
        diagnostics=prior.diagnostics,
        payloads=new.payloads,
        steps=new.steps,
        stages=new.stages,
    )
    enqueue_due(EDIT)
    row = Delivery.objects.get(gate="sale")
    assert row.source_changed_at == EDIT
    assert row.scheduled_for == DUE
    assert process_notification(row.pk, DUE)
    row.refresh_from_db()
    assert row.method_issue_version_id == updated.pk
    sent = (prior.pk, updated.pk)
    pinned = pinned_days(facts.plant_id, [sent, (new.pk, updated.pk), (999_999, None)])
    assert set(pinned) == {sent}
    basis = issue_basis.safe_forecast_basis(pinned[sent].issue, version=pinned[sent].version)
    assert basis is not None
    assert basis.limit_mw == 100


def test_missing_evidence_of_a_complete_prior_day_blocks_automatic_replacement(
    site: tuple[System, PlantMethodFacts],
) -> None:
    _, facts = site
    issue(facts, TOMORROW, SLOT - MINUTE, 0, polar_night=True)
    (pk,) = enqueue_due(SLOT)
    assert process_notification(pk, SLOT)
    prior = Delivery.objects.get(pk=pk)
    assert prior.forecast_complete is False
    issue(facts, TOMORROW, EDIT, 40)
    evidence = update_assessment.current_assessment_key(
        prior.schedule, gate_window(MarketGate.SALE, TOMORROW), EDIT
    )
    assert evidence
    unknown = replace(evidence, key=replace(evidence.key, complete=None))
    assert update_assessment.compare_tomorrow_figure(unknown).reason == "uncomparable_predecessor"
    assert update_assessment.compare_tomorrow_figure(evidence).changed_at == EDIT


def test_a_day_without_positive_hours_preserves_known_zeroes(
    site: tuple[System, PlantMethodFacts],
) -> None:
    _, facts = site
    issue(facts, TOMORROW, SLOT - MINUTE, 0)
    (pk,) = enqueue_due(SLOT)
    assert process_notification(pk, SLOT)
    assert "09:00  0.000\n10:00  0.000" in str(mail.outbox[-1].body)
    assert "08:00  " not in str(mail.outbox[-1].body)


def test_dispatcher_downtime_does_not_make_a_reverted_change_overdue(
    site: tuple[System, PlantMethodFacts],
) -> None:
    _, facts = site
    row = _pending(facts)
    assert delivery_health(DUE + HOUR).counts["overdue_notifications"] == 1
    issue(facts, TOMORROW, DUE + HOUR, 50)
    enqueue_due(DUE + HOUR)
    row.refresh_from_db()
    assert row.update_decision_reason == "no_longer_material"
    assert delivery_health(row.available_at + HOUR).counts["overdue_notifications"] == 0


def test_no_repeat_after_a_notice_for_a_different_day(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, _ = configured()
    enroll_reminder(system, monkeypatch, at=NOW)
    (pk,) = enqueue_due(SLOT)
    assert process_notification(pk, SLOT)
    enqueue_due(SLOT + timedelta(days=1))
    assert not Delivery.objects.exclude(gate="").exists()


def test_unknown_predecessor_evidence_blocks_even_before_the_deadline(
    site: tuple[System, PlantMethodFacts],
) -> None:
    _, facts = site
    (pk,) = enqueue_due(SLOT)
    assert process_notification(pk, SLOT)
    Delivery.objects.filter(pk=pk).update(tomorrow_served_minutes=None)
    issue(facts, TOMORROW, EDIT, 30)
    assert enqueue_due(DUE) == [pk]
    row = Delivery.objects.get(gate="sale")
    assert (row.status, row.update_decision_reason, row.last_error) == (
        "pending",
        "uncomparable_predecessor",
        "",
    )
    assert row.available_at > gate_cutoff(MarketGate.SALE, TOMORROW)
    assert not process_notification(row.pk, DUE)
    assert len(mail.outbox) == 1


def test_a_stop_across_the_repeated_hour_shows_both_offsets_in_each_body(
    site: tuple[System, PlantMethodFacts],
) -> None:
    (pk,) = enqueue_due(SLOT)
    assert process_notification(pk, SLOT)
    frozen = Delivery.objects.get(pk=pk).prepared_message
    assert frozen
    context = frozen["report_context"]
    context["timezone"] = "Europe/Berlin"
    tomorrow = context["days"][1]
    tomorrow["date"] = "2026-10-25"

    def payload(energy: int) -> dict[str, Any]:
        start = datetime.fromisoformat("2026-10-25T00:00:00Z")
        return {
            "intervals": [
                {
                    "start": (start + hour * HOUR).isoformat(),
                    "end": (start + (hour + 1) * HOUR).isoformat(),
                    "energy_mwh": energy,
                    "complete": True,
                }
                for hour in (0, 1)
            ],
            "daylight": {
                "energy_mwh": 2 * energy,
                "windows": [{"start": start.isoformat(), "end": (start + 2 * HOUR).isoformat()}],
            },
        }

    tomorrow.update(normal=payload(1), outage=payload(0), outage_status="estimated")
    rendered = render_forecast_bodies(
        prepared_at=SLOT,
        report_context=context,
        stale=False,
        mail=ForecastMail(footer="Footer", plant_url="https://example.org"),
    )
    for body in (rendered["body"], rendered["html"]):
        assert body.index("02:00 (UTC+2)") < body.index("02:00 (UTC+1)")
        assert body.count("0.000") == 2


def _configure(
    system: System,
    addresses: list[str],
    *,
    times: tuple[str, ...] = ("10:00",),
    include: bool = False,
    enabled: bool = True,
    now: datetime = NOW,
) -> ReminderSchedule:
    return confirmed_save(
        system.member,
        system.tenant.pk,
        system.region.pk,
        enabled=enabled,
        recipients=addresses,
        include_workspace_members=include,
        hide_recipients=True,
        times=list(times),
        language="en",
        now=now,
    )


def _enroll_moved_facts(
    system: System, facts: PlantMethodFacts, *, at: datetime
) -> PlantMethodFacts:
    assert facts.plant.current_configuration_id is not None
    PlantConfiguration.objects.filter(pk=facts.plant.current_configuration_id).update(
        latitude=system.region.latitude,
        longitude=system.region.longitude,
    )
    return PlantMethodFacts.objects.create(
        latitude=system.region.latitude,
        longitude=system.region.longitude,
        plant=facts.plant,
        revision=facts.revision + 1,
        altitude_m=facts.altitude_m,
        history_from=facts.history_from,
        recorded_at=at,
        actor=system.admin,
        reason="Moved location",
    )


def _move_and_reapprove(
    system: System,
    facts: PlantMethodFacts,
    *,
    at: datetime,
    reapprove: bool,
) -> PlantMethodFacts:
    system.region.refresh_from_db()
    region_operations.correct_location(
        Platform(system.admin),
        system.region.pk,
        expected_revision=system.region.revision,
        latitude=38.5,
        longitude=35.5,
        reason="Moved",
    )
    system.region.refresh_from_db()
    if not reapprove:
        return facts
    set_review_status(system.region, RegionStatus.APPROVED, now=at)
    system.region.refresh_from_db()
    return _enroll_moved_facts(system, facts, at=at)


@pytest.mark.parametrize("reapprove", [False, True])
@pytest.mark.parametrize("phase", ["claim", "transmit"])
def test_location_edit_and_reapproval_before_regular_send_skip_old_update_promptly(
    site: tuple[System, PlantMethodFacts],
    reapprove: bool,
    phase: str,
) -> None:
    system, facts = site
    row = _pending(facts)

    def revoke_authority() -> None:
        _move_and_reapprove(system, facts, at=EDIT + 2 * MINUTE, reapprove=reapprove)

    if phase == "claim":
        revoke_authority()
        assert not process_notification(row.pk, DUE)
    else:
        with replying(lambda _: None) as sent:
            OpeningBackend.action = revoke_authority
            try:
                assert not process_notification(row.pk, DUE)
            finally:
                OpeningBackend.action = None
            assert sent == []
    row.refresh_from_db()
    assert (row.status, row.last_error, row.update_decision_reason) == (
        "skipped",
        "schedule_or_authority_changed",
        "",
    )
    assert delivery_health(DUE + 10 * MINUTE).counts["overdue_notifications"] == 0
    assert (
        delivery_health(gate_cutoff(MarketGate.SALE, TOMORROW) + MINUTE).counts[
            "missed_notifications"
        ]
        == 0
    )


@pytest.mark.parametrize("old_state", ["open", "skipped", "open_unchanged_new"])
def test_reapproval_after_new_regular_send_skips_old_revision_and_allows_new_update(
    site: tuple[System, PlantMethodFacts],
    monkeypatch: pytest.MonkeyPatch,
    old_state: str,
) -> None:
    system, facts = site
    old_row = _pending(facts)
    if old_state == "skipped":
        _move_and_reapprove(system, facts, at=EDIT + 2 * MINUTE, reapprove=False)
        assert not process_notification(old_row.pk, DUE)
        old_row.refresh_from_db()
        assert (old_row.status, old_row.last_error) == ("skipped", "schedule_or_authority_changed")
        reapproved_at = DUE + MINUTE
        set_review_status(system.region, RegionStatus.APPROVED, now=reapproved_at)
        system.region.refresh_from_db()
        new_facts = _enroll_moved_facts(system, facts, at=reapproved_at)
        second_slot = SLOT + HOUR
    else:
        reapproved_at = EDIT + 2 * MINUTE
        new_facts = _move_and_reapprove(system, facts, at=reapproved_at, reapprove=True)
        second_slot = SLOT + 30 * MINUTE

    _configure(
        system,
        ["alerts@example.com"],
        times=("10:00", "11:00" if old_state == "skipped" else "10:30"),
        now=reapproved_at,
    )
    issue(new_facts, TOMORROW, second_slot - 2 * MINUTE, 50)
    monkeypatch.setattr(timezone, "now", lambda: second_slot)
    regular_ids = [
        pk
        for pk in enqueue_due(second_slot)
        if Delivery.objects.filter(pk=pk, gate="", region_revision=2).exists()
    ]
    assert len(regular_ids) == 1
    assert process_notification(regular_ids[0], second_slot)

    change_at = second_slot + 5 * MINUTE
    if old_state != "open_unchanged_new":
        issue(new_facts, TOMORROW, change_at, 35)
    monkeypatch.setattr(timezone, "now", lambda: change_at)
    enqueue_due(change_at)

    old_row.refresh_from_db()
    assert (old_row.status, old_row.last_error, old_row.update_decision_reason) == (
        "skipped",
        "schedule_or_authority_changed",
        "",
    )
    rev2_rows = list(Delivery.objects.filter(gate="sale", region_revision=2))
    if old_state == "open_unchanged_new":
        assert rev2_rows == []
    else:
        assert len(rev2_rows) == 1
        new_row = rev2_rows[0]
        assert new_row.predecessor_id == regular_ids[0]
        assert process_notification(new_row.pk, new_row.scheduled_for)
        assert "70.00 MWh" in str(mail.outbox[-1].body)


@pytest.mark.parametrize(
    "cause",
    [
        "suspended_deferred",
        "suspended_transmit",
        "disabled_settings",
        "disabled_claim",
        "disabled_transmit",
    ],
)
def test_suspension_and_schedule_switch_off_skip_update_promptly(
    site: tuple[System, PlantMethodFacts],
    monkeypatch: pytest.MonkeyPatch,
    cause: str,
) -> None:
    system, facts = site
    if cause == "suspended_deferred":
        _configure(system, ["alerts@example.com"], times=("10:00", "11:00"), now=NOW)
        row = _pending(facts)
        assert row.update_decision_reason == "deferred_for_regular_slot"
        decide_review(system.admin, system.region.pk, ReviewDecision.SUSPEND, reason="Paused")
        assert not process_notification(row.pk, SLOT + HOUR)
        row.refresh_from_db()
        assert (row.status, row.last_error, row.update_decision_reason) == (
            "skipped",
            "schedule_or_authority_changed",
            "",
        )
        return

    row = _pending(facts)
    if cause == "disabled_settings":
        _configure(system, ["alerts@example.com"], enabled=False, now=EDIT + MINUTE)
        row.refresh_from_db()
        assert (row.status, row.last_error) == ("cancelled", "cancelled_by_settings_change")
        return

    if cause == "suspended_transmit":

        def suspend_and_edit() -> None:
            decide_review(system.admin, system.region.pk, ReviewDecision.SUSPEND, reason="Paused")
            issue(facts, TOMORROW, DUE, 30)

        with replying(lambda _: None) as sent:
            OpeningBackend.action = suspend_and_edit
            try:
                assert not process_notification(row.pk, DUE)
            finally:
                OpeningBackend.action = None
            assert sent == []
        row.refresh_from_db()
        assert (row.status, row.last_error, row.update_decision_reason) == (
            "skipped",
            "schedule_or_authority_changed",
            "",
        )
        return

    if cause == "disabled_claim":
        ReminderSchedule.objects.filter(pk=row.schedule_id).update(enabled=False)
        monkeypatch.setattr(jobs, "current_assessment_key", lambda *args, **kwargs: None)
        assert not process_notification(row.pk, DUE)
        row.refresh_from_db()
        assert (row.status, row.last_error, row.update_decision_reason) == (
            "skipped",
            "cancelled_by_settings_change",
            "",
        )
        return

    with replying(lambda _: None) as sent:

        def disable_before_marker() -> None:
            ReminderSchedule.objects.filter(pk=row.schedule_id).update(enabled=False)
            monkeypatch.setattr(jobs, "current_assessment_key", lambda *args, **kwargs: None)

        OpeningBackend.action = disable_before_marker
        try:
            assert not process_notification(row.pk, DUE)
        finally:
            OpeningBackend.action = None
        assert sent == []
    row.refresh_from_db()
    assert (row.status, row.last_error, row.update_decision_reason) == (
        "skipped",
        "cancelled_by_settings_change",
        "",
    )


@pytest.mark.parametrize("phase", ["claim", "transmit"])
def test_missing_assessment_under_lock_keeps_deferral_when_authority_holds(
    site: tuple[System, PlantMethodFacts],
    monkeypatch: pytest.MonkeyPatch,
    phase: str,
) -> None:
    _, facts = site
    row = _pending(facts)
    if phase == "claim":
        monkeypatch.setattr(jobs, "current_assessment_key", lambda *args, **kwargs: None)
        assert not process_notification(row.pk, DUE)
        row.refresh_from_db()
        assert (row.status, row.last_error) == ("pending", "")
    else:
        with replying(lambda _: None) as sent:
            OpeningBackend.action = lambda: monkeypatch.setattr(
                jobs, "current_assessment_key", lambda *args, **kwargs: None
            )
            try:
                assert not process_notification(row.pk, DUE)
            finally:
                OpeningBackend.action = None
            assert sent == []
        row.refresh_from_db()
        assert (row.status, row.last_error) == ("retry", "")


@pytest.mark.parametrize(
    "case",
    [
        "removed_before_park",
        "revoked_then_rejoined_before_park",
        "emptied_before_park",
        "over_limit_before_park",
    ],
)
def test_parking_on_covering_send_intersects_schedule_and_keeps_revocations(
    site: tuple[System, PlantMethodFacts],
    monkeypatch: pytest.MonkeyPatch,
    case: str,
) -> None:
    system, facts = site
    remaining = member(system, "remaining@example.com")
    external = member(system, "external@example.com")
    _configure(
        system,
        [],
        times=("10:00", "11:00"),
        include=True,
        now=NOW,
    )
    row = _pending(facts)
    second_slot = SLOT + HOUR
    monkeypatch.setattr(timezone, "now", lambda: second_slot)
    regular_ids = [
        pk for pk in enqueue_due(second_slot) if Delivery.objects.filter(pk=pk, gate="").exists()
    ]
    assert len(regular_ids) == 2
    second_regular_id = max(regular_ids)
    assert process_notification(second_regular_id, second_slot)

    park_at = second_slot + MINUTE
    if case == "removed_before_park":
        _configure(
            system,
            [remaining.email],
            times=("10:00", "11:00"),
            include=False,
            now=park_at,
        )
    elif case == "revoked_then_rejoined_before_park":
        remove_workspace_member(Member(system.member), system.tenant.pk, external.pk)
        Membership.objects.create(tenant=system.tenant, user=external)
    elif case == "emptied_before_park":
        _configure(
            system,
            ["other@example.com"],
            times=("10:00", "11:00"),
            include=False,
            now=park_at,
        )
    else:
        NotificationSettings.objects.update_or_create(pk=1, defaults={"max_recipients": 1})

    monkeypatch.setattr(timezone, "now", lambda: park_at)
    enqueue_due(park_at)
    row.refresh_from_db()

    if case == "emptied_before_park":
        assert (row.status, row.last_error) == ("skipped", "no_recipients")
        assert delivery_addresses(row) == []
        return
    if case == "over_limit_before_park":
        assert (row.status, row.last_error) == ("skipped", "recipient_limit_exceeded")
        assert delivery_addresses(row) == []
        return

    assert row.predecessor_id == second_regular_id
    assert delivery_addresses(row) == [remaining.email]
    if case == "revoked_then_rejoined_before_park":
        assert row.recipient_rows.filter(key=recipient_key(external.email), revoked=True).exists()

    reopen_at = park_at + 4 * MINUTE
    issue(facts, TOMORROW, reopen_at, 30)
    monkeypatch.setattr(timezone, "now", lambda: reopen_at)
    enqueue_due(reopen_at)
    row.refresh_from_db()
    overview = reminder_overview(row.schedule, reopen_at, administrator=True)
    shown = next(item for item in overview.deliveries if item.id == row.pk)
    assert shown.recipients == [remaining.email]
    assert process_notification(row.pk, row.scheduled_for)
    assert mail.outbox[-1].bcc == [remaining.email]


@pytest.mark.parametrize(
    "case",
    ["removed_while_parked", "emptied_while_parked", "over_limit_while_parked"],
)
def test_unparking_without_predecessor_advance_narrows_and_skips_refused_lists(
    site: tuple[System, PlantMethodFacts],
    monkeypatch: pytest.MonkeyPatch,
    case: str,
) -> None:
    system, facts = site
    remaining = member(system, "remaining@example.com")
    member(system, "external@example.com")
    _configure(
        system,
        [],
        times=("10:00",),
        include=True,
        now=NOW,
    )
    row = _pending(facts)
    issue(facts, TOMORROW, EDIT + MINUTE, 50)
    enqueue_due(EDIT + MINUTE)
    row.refresh_from_db()
    assert row.update_decision_reason == "no_longer_material"

    change_at = EDIT + 2 * MINUTE
    if case == "removed_while_parked":
        _configure(
            system,
            [remaining.email],
            times=("10:00",),
            include=False,
            now=change_at,
        )
    elif case == "emptied_while_parked":
        _configure(
            system,
            ["other@example.com"],
            times=("10:00",),
            include=False,
            now=change_at,
        )
    else:
        NotificationSettings.objects.update_or_create(pk=1, defaults={"max_recipients": 1})

    reopen_at = EDIT + 3 * MINUTE
    issue(facts, TOMORROW, reopen_at, 30)
    monkeypatch.setattr(timezone, "now", lambda: reopen_at)
    enqueue_due(reopen_at)
    row.refresh_from_db()
    if case == "removed_while_parked":
        assert row.status == "pending"
        assert delivery_addresses(row) == [remaining.email]
        overview = reminder_overview(row.schedule, reopen_at, administrator=True)
        shown = next(item for item in overview.deliveries if item.id == row.pk)
        assert shown.recipients == [remaining.email]
    elif case == "emptied_while_parked":
        assert (row.status, row.last_error) == ("skipped", "no_recipients")
        assert delivery_addresses(row) == []
    else:
        assert (row.status, row.last_error) == ("skipped", "recipient_limit_exceeded")


def test_idle_update_sweep_filters_expired_rows_in_sql_and_closes_past_cutoff(
    site: tuple[System, PlantMethodFacts],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, facts = site
    _configure(system, ["alerts@example.com"], times=("16:00",), now=SLOT + timedelta(days=1))
    with CaptureQueriesContext(connection) as idle_queries:
        assert enqueue_due(DUE) == []
    delivery_selects = [
        q["sql"] for q in idle_queries if 'FROM "notifications_notificationdelivery"' in q["sql"]
    ]
    assert len(delivery_selects) == 1
    assert '"cutoff_at" <' in delivery_selects[0]

    _configure(system, ["alerts@example.com"], times=("10:00",), now=NOW)
    row = _pending(facts)
    assert row.method_issue_id is None
    ReminderSchedule.objects.filter(pk=row.schedule_id).update(enabled=False)
    with CaptureQueriesContext(connection) as pre_cutoff:
        enqueue_due(DUE)
    pre_selects = [
        q["sql"] for q in pre_cutoff if 'FROM "notifications_notificationdelivery"' in q["sql"]
    ]
    assert len(pre_selects) == 1
    assert '"cutoff_at" <' in pre_selects[0]

    after_cutoff = gate_cutoff(MarketGate.SALE, TOMORROW) + timedelta(seconds=1)
    monkeypatch.setattr(timezone, "now", lambda: after_cutoff)
    enqueue_due(after_cutoff)
    row.refresh_from_db()
    assert row.status == "skipped"


def test_non_market_zone_update_closes_at_local_midnight_before_cutoff(
    site: tuple[System, PlantMethodFacts],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, facts = site
    (pk,) = enqueue_due(SLOT)
    assert process_notification(pk, SLOT)
    plan_open = gate_window(MarketGate.PLAN, TOMORROW).window_start + MINUTE
    issue(facts, TOMORROW, plan_open, 35)
    monkeypatch.setattr(timezone, "now", lambda: plan_open)
    enqueue_due(plan_open)
    plan_row = Delivery.objects.get(gate="plan")
    assert plan_row.status == "pending"
    Region.objects.filter(pk=system.region.pk).update(timezone="Pacific/Auckland")
    after_local_midnight = gate_cutoff(MarketGate.PLAN, TOMORROW) - timedelta(minutes=80)
    monkeypatch.setattr(timezone, "now", lambda: after_local_midnight)
    enqueue_due(after_local_midnight)
    plan_row.refresh_from_db()
    assert plan_row.status == "skipped"


def test_restored_update_delivery_shows_unknown_recipients_and_overview_loads_reason(
    site: tuple[System, PlantMethodFacts],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, facts = site
    (pk,) = enqueue_due(SLOT)
    assert process_notification(pk, SLOT)
    issue(facts, TOMORROW, EDIT, 40)
    at = EDIT + 5 * MINUTE
    monkeypatch.setattr(timezone, "now", lambda: at)
    hold = restore_hold.hold_after_restore("recovery", at).hold
    restore_hold.lift(system.admin, hold.recovery, at, at)
    enqueue_due(at)
    row = Delivery.objects.get(gate="sale")
    assert (row.status, row.update_decision_reason, row.last_error) == ("skipped", "restored", "")
    assert not row.recipient_rows.exists()
    assert delivery_recipient_count(row) is None
    assert NotificationDeliveryAdmin(Delivery, admin.site).recipients(row) == "Recipients not known"
    client, _ = verified_admin()
    with translation.override("en"):
        page = client.get(
            reverse("admin:workspace_plant", args=(system.region.pk,)),
            HTTP_ACCEPT_LANGUAGE="en",
        )
        assert page.status_code == 200
        assert b"Recipients not known" in page.content
        assert b"No recipients" not in page.content
    _configure(
        system,
        ["one@example.com", "two@example.com"],
        times=("10:00", "11:00"),
        now=at + MINUTE,
    )
    NotificationSettings.objects.update_or_create(pk=1, defaults={"max_recipients": 1})
    enqueue_due(SLOT + HOUR)
    with CaptureQueriesContext(connection) as overview_queries:
        overview = reminder_overview(row.schedule, SLOT + HOUR, administrator=True)
    assert len(overview.deliveries) == 2
    assert any(d.recipient_count == 0 for d in overview.deliveries)
    assert not any(
        '"update_decision_reason"' in q["sql"]
        and 'WHERE "notifications_notificationdelivery"."id"' in q["sql"]
        for q in overview_queries
    )


def test_cutoff_close_records_authority_loss_after_suspension(
    site: tuple[System, PlantMethodFacts],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, facts = site
    (pk,) = enqueue_due(SLOT)
    assert process_notification(pk, SLOT)
    issue(facts, TOMORROW, EDIT, 40)
    monkeypatch.setattr(timezone, "now", lambda: EDIT + MINUTE)
    enqueue_due(EDIT + MINUTE)
    row = Delivery.objects.get(gate="sale")
    assert row.status == "pending"

    decide_review(system.admin, system.region.pk, ReviewDecision.SUSPEND, reason="Paused")
    after_cutoff = gate_cutoff(MarketGate.SALE, TOMORROW) + timedelta(seconds=1)
    monkeypatch.setattr(timezone, "now", lambda: after_cutoff)
    enqueue_due(after_cutoff)
    row.refresh_from_db()
    assert (row.status, row.last_error, row.update_decision_reason) == (
        "skipped",
        "schedule_or_authority_changed",
        "",
    )


def test_non_market_zone_update_stays_open_before_local_midnight(
    site: tuple[System, PlantMethodFacts],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, facts = site
    (pk,) = enqueue_due(SLOT)
    assert process_notification(pk, SLOT)
    issue(facts, TOMORROW, EDIT, 40)
    monkeypatch.setattr(timezone, "now", lambda: EDIT + MINUTE)
    enqueue_due(EDIT + MINUTE)
    row = Delivery.objects.get(gate="sale")
    assert row.status == "pending"

    Region.objects.filter(pk=system.region.pk).update(timezone="Pacific/Auckland")
    before_midnight = EDIT + 5 * MINUTE
    monkeypatch.setattr(timezone, "now", lambda: before_midnight)
    enqueue_due(before_midnight)
    row.refresh_from_db()
    assert row.status == "pending"


@pytest.mark.parametrize("cause", ["lock_wait", "deadlock"])
def test_lock_contention_during_update_sweep_retries_next_cycle_and_sends_before_cutoff(
    site: tuple[System, PlantMethodFacts],
    monkeypatch: pytest.MonkeyPatch,
    cause: str,
) -> None:
    system, facts = site
    (pk,) = enqueue_due(SLOT)
    assert process_notification(pk, SLOT)
    cutoff = gate_cutoff(MarketGate.SALE, TOMORROW)
    at_1212 = cutoff - 13 * MINUTE
    issue(facts, TOMORROW, at_1212, 40)
    monkeypatch.setattr(timezone, "now", lambda: at_1212)

    if cause == "lock_wait":
        with row_locked_elsewhere(Tenant, system.tenant.pk), short_lock_timeout():
            assert enqueue_due(at_1212) == [pk]
    else:

        def deadlock(*args: Any, **kwargs: Any) -> bool:
            error = OperationalError("deadlock detected")
            error.__cause__ = DeadlockDetected("deadlock detected")
            raise error

        with monkeypatch.context() as patch:
            patch.setattr(update_schedule, "reconcile_delivery", deadlock)
            assert enqueue_due(at_1212) == [pk]

    assert not Delivery.objects.filter(gate="sale").exists()

    next_cycle = at_1212 + timedelta(seconds=30)
    monkeypatch.setattr(timezone, "now", lambda: next_cycle)
    enqueue_due(next_cycle)
    row = Delivery.objects.get(gate="sale")
    assert row.status == "pending"
    assert row.scheduled_for == cutoff - MINUTE
    monkeypatch.setattr(timezone, "now", lambda: row.scheduled_for)
    assert process_notification(row.pk, row.scheduled_for)
    row.refresh_from_db()
    assert row.status == "sent"
    assert row.transmit_started_at is not None
    assert row.transmit_started_at < cutoff
    assert "80.00 MWh" in str(mail.outbox[-1].body)


def test_non_contention_update_sweep_failure_backs_off_before_last_safe_dispatch(
    site: tuple[System, PlantMethodFacts],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, facts = site
    (pk,) = enqueue_due(SLOT)
    assert process_notification(pk, SLOT)
    cutoff = gate_cutoff(MarketGate.SALE, TOMORROW)
    at_1212 = cutoff - 13 * MINUTE
    issue(facts, TOMORROW, at_1212, 40)
    monkeypatch.setattr(timezone, "now", lambda: at_1212)

    def fail(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("transient assessment failure")

    with monkeypatch.context() as patch:
        patch.setattr(update_assessment, "compare_tomorrow_figure", fail)
        with pytest.raises(ItemsFailedError):
            enqueue_due(at_1212)

    # Still backed off one minute later so a broken schedule does not spin every cycle.
    monkeypatch.setattr(timezone, "now", lambda: at_1212 + MINUTE)
    assert enqueue_due(at_1212 + MINUTE) == [pk]
    assert not Delivery.objects.filter(gate="sale").exists()

    # Next try falls strictly before the last safe dispatch (12:24) and sends before 12:25.
    before_safe = cutoff - MINUTE - timedelta(seconds=30)
    monkeypatch.setattr(timezone, "now", lambda: before_safe)
    enqueue_due(before_safe)
    row = Delivery.objects.get(gate="sale")
    assert row.status == "pending"
    assert row.scheduled_for == cutoff - MINUTE
    monkeypatch.setattr(timezone, "now", lambda: row.scheduled_for)
    assert process_notification(row.pk, row.scheduled_for)
    row.refresh_from_db()
    assert row.status == "sent"
    assert "80.00 MWh" in str(mail.outbox[-1].body)


def test_lock_contention_closing_expired_update_does_not_abort_sweep(
    site: tuple[System, PlantMethodFacts],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, facts = site
    row = _pending(facts)
    after_cutoff = gate_cutoff(MarketGate.SALE, TOMORROW) + MINUTE
    monkeypatch.setattr(timezone, "now", lambda: after_cutoff)

    with row_locked_elsewhere(Tenant, system.tenant.pk), short_lock_timeout():
        enqueue_due(after_cutoff)
    row.refresh_from_db()
    assert row.status == "pending"

    enqueue_due(after_cutoff + timedelta(seconds=30))
    row.refresh_from_db()
    assert (row.status, row.last_error) == ("skipped", "missed_schedule")


@pytest.mark.parametrize("sweep_during_flight", [False, True])
def test_regular_mail_confirmed_after_cutoff_closes_update_as_covered_without_alarm(
    site: tuple[System, PlantMethodFacts],
    monkeypatch: pytest.MonkeyPatch,
    sweep_during_flight: bool,
) -> None:
    system, facts = site
    _configure(system, ["alerts@example.com"], times=("10:00", "12:20"), now=NOW)
    update = _pending(facts)
    assert update.update_decision_reason == "deferred_for_regular_slot"
    cutoff = gate_cutoff(MarketGate.SALE, TOMORROW)
    second_slot = cutoff - 5 * MINUTE
    monkeypatch.setattr(timezone, "now", lambda: second_slot)
    regular_ids = [
        pk for pk in enqueue_due(second_slot) if Delivery.objects.filter(pk=pk, gate="").exists()
    ]
    regular_id = max(regular_ids)

    marked, finish = Event(), Event()
    send_at = cutoff - timedelta(seconds=10)
    confirm_at = cutoff + timedelta(seconds=5)
    clock_now = [send_at]
    monkeypatch.setattr(timezone, "now", lambda: clock_now[0])

    def pause(message: EmailMessage) -> None:
        marked.set()
        assert finish.wait(10)

    def send_regular() -> bool:
        try:
            return process_notification(regular_id, send_at)
        finally:
            connections.close_all()

    with replying(pause), ThreadPoolExecutor(max_workers=1) as pool:
        worker = pool.submit(send_regular)
        try:
            assert marked.wait(10)
            if sweep_during_flight:
                in_flight = cutoff + timedelta(seconds=2)
                clock_now[0] = in_flight
                enqueue_due(in_flight)
                update.refresh_from_db()
                assert update.status == "pending"
            clock_now[0] = confirm_at
        finally:
            finish.set()
        assert worker.result(10)

    regular = Delivery.objects.get(pk=regular_id)
    assert regular.status == "sent"
    assert regular.prepared_at is not None
    assert update.source_changed_at is not None
    assert regular.prepared_at > update.source_changed_at
    assert regular.transmit_started_at is not None
    assert regular.transmit_started_at <= cutoff
    assert regular.sent_at is not None
    assert regular.sent_at > cutoff

    after = cutoff + timedelta(seconds=30)
    clock_now[0] = after
    enqueue_due(after)
    update.refresh_from_db()
    assert (update.status, update.update_decision_reason, update.last_error) == (
        "skipped",
        "covered_by_regular_slot",
        "",
    )
    assert delivery_health(after).counts["missed_notifications"] == 0


@pytest.mark.parametrize("outcome", ["failed", "unavailable", "late_transmit", "stale_prepare"])
def test_unserved_customer_past_cutoff_still_raises_missed_alarm(
    site: tuple[System, PlantMethodFacts],
    monkeypatch: pytest.MonkeyPatch,
    outcome: str,
) -> None:
    system, facts = site
    cutoff = gate_cutoff(MarketGate.SALE, TOMORROW)
    if outcome == "stale_prepare":
        (first_id,) = enqueue_due(SLOT)
        assert process_notification(first_id, SLOT)
        issue(facts, TOMORROW, EDIT, 40)
        enqueue_due(EDIT)
        update = Delivery.objects.get(gate="sale")
        # Backdate source_changed_at before the predecessor's prepared_at so the predecessor
        # itself would match if predecessor exclusion were missing.
        Delivery.objects.filter(pk=update.pk).update(source_changed_at=SLOT - 5 * MINUTE)
    else:
        _configure(system, ["alerts@example.com"], times=("10:00", "12:20"), now=NOW)
        update = _pending(facts)
        second_slot = cutoff - 5 * MINUTE
        monkeypatch.setattr(timezone, "now", lambda: second_slot)
        regular_ids = [
            pk
            for pk in enqueue_due(second_slot)
            if Delivery.objects.filter(pk=pk, gate="").exists()
        ]
        regular_id = max(regular_ids)
        if outcome == "failed":

            def fail_permanently(message: EmailMessage) -> None:
                raise PermanentlyNotSentError

            with replying(fail_permanently):
                assert not process_notification(regular_id, second_slot)
        elif outcome == "unavailable":
            with monkeypatch.context() as patch:
                patch.setattr(
                    jobs, "prepare_delivery", lambda *a, **kw: (_ for _ in ()).throw(ValueError())
                )
                assert process_notification(regular_id, second_slot)
            assert Delivery.objects.get(pk=regular_id).method_issue_id is None
        else:
            after_cutoff_send = cutoff + timedelta(seconds=5)
            monkeypatch.setattr(timezone, "now", lambda: after_cutoff_send)
            assert process_notification(regular_id, after_cutoff_send)

    after = cutoff + timedelta(seconds=30)
    monkeypatch.setattr(timezone, "now", lambda: after)
    enqueue_due(after)
    update.refresh_from_db()
    assert (update.status, update.update_decision_reason, update.last_error) == (
        "skipped",
        "cutoff_passed",
        "missed_schedule",
    )
    assert delivery_health(after).counts["missed_notifications"] == 1


def test_production_read_database_error_sends_regular_mail_without_lag_line(
    site: tuple[System, PlantMethodFacts],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _, facts = site
    (pk,) = enqueue_due(SLOT)

    def statement_timeout(*args: Any, **kwargs: Any) -> Any:
        error = OperationalError("canceling statement due to statement timeout")
        error.__cause__ = QueryCanceled("canceling statement due to statement timeout")
        raise error

    with monkeypatch.context() as patch:
        patch.setattr(issue_basis, "latest_usable_production_day", statement_timeout)
        assert process_notification(pk, SLOT)

    row = Delivery.objects.get(pk=pk)
    assert (row.status, row.attempts, row.last_error) == ("sent", 1, "")
    assert len(mail.outbox) == 1
    assert "100.00 MWh" in str(mail.outbox[-1].body)
    assert "Latest usable production" not in str(mail.outbox[-1].body)
    assert "notification_production_read_failed" in caplog.text

    # Only the optional latest-production read is guarded; other DB reads still propagate.
    issue(facts, TOMORROW, EDIT, 40)
    enqueue_due(EDIT)
    update = Delivery.objects.get(gate="sale")
    with monkeypatch.context() as patch:
        patch.setattr(preparation, "pinned_days", statement_timeout)
        with pytest.raises(OperationalError):
            precompute_production(update, DUE)


def test_update_sweep_bounds_both_sent_branches_and_skips_closed_gates(
    site: tuple[System, PlantMethodFacts],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _ = site
    (pk,) = enqueue_due(SLOT)
    assert process_notification(pk, SLOT)
    update_schedule._not_material_memo.clear()

    # During an open gate, scheduled_for >= bounds both method_issue__target_date and NULL branches.
    with CaptureQueriesContext(connection) as open_queries:
        enqueue_due(DUE)
    sweep_sql = [
        q["sql"]
        for q in open_queries
        if 'FROM "notifications_notificationdelivery"' in q["sql"] and '"cutoff_at" <' in q["sql"]
    ]
    assert len(sweep_sql) == 1
    assert '"scheduled_for" >=' in sweep_sql[0]
    assert sweep_sql[0].count('"scheduled_for" >=') == 1
    assert '("plants_methodissue"."target_date" =' in sweep_sql[0]
    assert 'OR "notifications_notificationdelivery"."method_issue_id" IS NULL)' in sweep_sql[0]

    # After SALE cutoff (13:00 TRT) with no open sale row, sale is never evaluated.
    at_1300 = gate_window(MarketGate.PLAN, TOMORROW).window_start + 30 * MINUTE
    seen_gates: list[str] = []
    real_reconcile = update_schedule._reconcile_gate

    def spy_reconcile(
        schedule: ReminderSchedule, window: Any, *args: Any, **kwargs: Any
    ) -> int | None:
        seen_gates.append(window.gate)
        return real_reconcile(schedule, window, *args, **kwargs)

    monkeypatch.setattr(timezone, "now", lambda: at_1300)
    with monkeypatch.context() as patch:
        patch.setattr(update_schedule, "_reconcile_gate", spy_reconcile)
        enqueue_due(at_1300)
    assert seen_gates == [MarketGate.PLAN]

    # At 16:00 TRT (after both cutoffs), a sent morning mail triggers no gate evaluation at all.
    at_1600 = gate_cutoff(MarketGate.PLAN, TOMORROW) + 35 * MINUTE
    update_schedule._not_material_memo.clear()
    monkeypatch.setattr(timezone, "now", lambda: at_1600)
    with CaptureQueriesContext(connection) as after_queries:
        assert enqueue_due(at_1600) == [pk]
    after_delivery_sql = [
        q["sql"]
        for q in after_queries
        if 'FROM "notifications_notificationdelivery"' in q["sql"] and '"cutoff_at" <' in q["sql"]
    ]
    assert len(after_delivery_sql) == 1
    assert '"plants_methodissue"' not in after_delivery_sql[0]
    assert not any('FROM "plants_plant"' in q["sql"] for q in after_queries)
    assert not any('FROM "incidents_incidentrevision"' in q["sql"] for q in after_queries)


def test_non_contention_database_error_in_update_sweep_re_raises_and_backs_off(
    site: tuple[System, PlantMethodFacts],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, facts = site
    (pk,) = enqueue_due(SLOT)
    assert process_notification(pk, SLOT)
    cutoff = gate_cutoff(MarketGate.SALE, TOMORROW)
    at_1224 = cutoff - MINUTE
    issue(facts, TOMORROW, at_1224 - 5 * MINUTE, 40)
    monkeypatch.setattr(timezone, "now", lambda: at_1224)

    def db_drop(*args: Any, **kwargs: Any) -> bool:
        raise OperationalError("connection closed")

    with monkeypatch.context() as patch:
        patch.setattr(update_schedule, "reconcile_delivery", db_drop)
        with pytest.raises(ItemsFailedError):
            enqueue_due(at_1224)

    # Past last_safe_dispatch_at - RECHECK, normal 15-minute backoff applies (not retried at +30s).
    monkeypatch.setattr(timezone, "now", lambda: at_1224 + timedelta(seconds=30))
    assert enqueue_due(at_1224 + timedelta(seconds=30)) == [pk]
    assert not Delivery.objects.filter(gate="sale").exists()
