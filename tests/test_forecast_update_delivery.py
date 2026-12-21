from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta
from threading import Event
from typing import Any

import pytest
from django.core import mail
from django.core.mail import EmailMessage
from django.db import DatabaseError, connections
from django.utils import timezone

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import Membership, Tenant
from pyracast.accounts.operations import remove_workspace_member
from pyracast.background.clock import Clock
from pyracast.mail.errors import NotSentError
from pyracast.method_forecasts import issue_basis
from pyracast.notifications import jobs, update_assessment
from pyracast.notifications.jobs import process_notification
from pyracast.notifications.models import NotificationDelivery as Delivery
from pyracast.notifications.preparation import ProductionDays, precompute_production
from pyracast.notifications.presentation import (
    ReportInterval,
    day_from_payloads,
    figure,
    hourly_decimal_values,
)
from pyracast.notifications.rendering import ForecastMail, render_forecast_bodies
from pyracast.notifications.scheduler import enqueue_due
from pyracast.notifications.update_delivery import regular_slot_coverage, window_for
from pyracast.orchestration.delivery_health import delivery_health
from pyracast.plants.display_units import display_units_for
from pyracast.plants.models import IssueVersionReason, MethodIssueVersion, PlantMethodFacts
from pyracast.plants.plan_source import MarketGate, gate_cutoff, gate_window
from tests.support.domain import NOW, System
from tests.support.invariants import stored_again
from tests.support.method_email import HOUR, TOMORROW, enroll_reminder, issue
from tests.support.method_email import local_mail as local_mail
from tests.support.notification_groups import group, member
from tests.support.notification_transmission import OpeningBackend, replying
from tests.support.notifications import SLOT, configured, save_forecast_schedule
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


def test_a_dispatcher_after_cutoff_closes_a_row_created_during_its_read(
    site: tuple[System, PlantMethodFacts], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, facts = site
    (pk,) = enqueue_due(SLOT)
    assert process_notification(pk, SLOT)
    issue(facts, TOMORROW, EDIT, 40)
    late = gate_cutoff(MarketGate.SALE, TOMORROW) + MINUTE

    def compete() -> None:
        enqueue_due(EDIT)

    _race_before_region_lock(
        monkeypatch,
        "get",
        lambda: enqueue_due(late),
        compete,
        lock_model=Tenant,
    )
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
    assert not update_assessment.material_energy_change(day, day, units, ())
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
    bases = issue_basis.forecast_basis_by_key(facts.plant_id, [sent, (new.pk, updated.pk)])
    assert set(bases) == {sent}
    assert bases[sent]["limit_mw"] == 100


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
    assert not Delivery.objects.exclude(gate="").exists()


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
