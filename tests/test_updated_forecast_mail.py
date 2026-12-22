from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from html import unescape
from threading import Event
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from allauth.account.models import EmailAddress
from django.conf import LazySettings
from django.core import mail
from django.core.mail import EmailMessage, EmailMultiAlternatives
from django.core.management import call_command
from django.db import IntegrityError, connection, connections, transaction
from django.test import Client, override_settings
from django.urls import reverse
from django.utils import timezone, translation

from pyracast import trash
from pyracast.accounts.authorization import Member
from pyracast.background.clock import Clock
from pyracast.incidents.evidence import pinned_incidents
from pyracast.incidents.models import PlantIncident
from pyracast.incidents.open_losses import OpenLossQuestionKind
from pyracast.incidents.operations import finish_incident, record_open_loss_answer, save_incident
from pyracast.irradiance import local_day_bounds
from pyracast.mail.errors import (
    DeliveryUncertainError,
    MailFailure,
    NotSentError,
    PermanentlyNotSentError,
)
from pyracast.method_forecasts import issue_basis
from pyracast.method_forecasts.forecast_update_reconcile import reconcile_forecast_updates
from pyracast.method_forecasts.forecast_update_runtime import deliver_forecast_update
from pyracast.notifications import jobs
from pyracast.notifications.formats import assumed_day, subject_day
from pyracast.notifications.issue_mail_status import live_issue_mail_statuses
from pyracast.notifications.jobs import process_notification
from pyracast.notifications.models import NotificationDelivery as Delivery
from pyracast.notifications.models import RecipientRole, ReminderSchedule
from pyracast.notifications.operations import AddressChoice
from pyracast.notifications.overview import reminder_overview, reminder_summaries
from pyracast.notifications.reminder_slot import edition, slot_days
from pyracast.notifications.retention import trim_rendered_mail
from pyracast.notifications.scheduler import enqueue_due
from pyracast.orchestration import restore_hold
from pyracast.orchestration.delivery_health import delivery_health
from pyracast.plants.capacity import Row, Values
from pyracast.plants.models import (
    ForecastUpdateState,
    ImpactMailStatus,
    IssueVersionReason,
    LicenceKind,
    MethodIssue,
    MethodIssueVersion,
    PlantConfiguration,
    PlantMethodFacts,
    SellerKind,
    WithdrawalIssueImpact,
)
from pyracast.plants.operations import create_plant, set_plant_forecast_interval
from pyracast.plants.parameters import PlantParameters
from pyracast.plants.regime import InitialRegime
from pyracast.regions.models import Region
from pyracast.update_clock import morning_of
from tests.support.admin_setup import setup_url
from tests.support.api import verified_admin
from tests.support.domain import NOW, System, make_system
from tests.support.forecast_replay import (
    DAY,
    FIRST,
    HOUR,
    fixed_history,
    replay_plant,
    without_reconcile_time_budget,
)
from tests.support.invariants import stored_again
from tests.support.lock_order import lock_order
from tests.support.method_email import TODAY, TOMORROW, issue
from tests.support.method_email import local_mail as local_mail
from tests.support.method_issues import HISTORY_FROM, LIVE_SLOT, enroll
from tests.support.notification_transmission import BACKEND, OpeningBackend
from tests.support.notifications import SLOT, attached_sheet, confirmed_save

pytestmark = pytest.mark.django_db(transaction=True)
MINUTE = timedelta(minutes=1)
SECOND = timedelta(seconds=1)
NINE = SLOT - HOUR
DUE = SLOT + 15 * MINUTE
SECOND_SLOT = SLOT + 90 * MINUTE
SALE = SLOT + 145 * MINUTE
PLAN = SALE + 3 * HOUR
NOON = SLOT + 2 * HOUR
ALICE = "alice@example.com"
BOB = "bob@example.com"
CAROL = "carol@example.com"


@dataclass
class Morning:
    system: System
    facts: PlantMethodFacts
    schedule: ReminderSchedule
    patch: pytest.MonkeyPatch

    def at(self, moment: datetime) -> None:
        self.patch.setattr(timezone, "now", lambda: moment)

    def configure(
        self,
        at: datetime,
        *,
        times: tuple[str, ...] = ("09:00",),
        addresses: tuple[str, ...] = (ALICE,),
        enabled: bool = True,
        language: str = "en",
        visible: bool = False,
    ) -> None:
        self.at(at)
        self.schedule = _schedule(
            self.system,
            at,
            times=times,
            addresses=addresses,
            enabled=enabled,
            language=language,
            visible=visible,
        )

    def publish(
        self,
        at: datetime,
        power: float = 50,
        *,
        hours: tuple[float, float] | None = None,
        partial: bool = False,
        quarters: bool = False,
    ) -> MethodIssue:
        row = issue(self.facts, TOMORROW, at, power, reference=morning_of(at))
        if hours is None and not partial and not quarters:
            return row
        assert row.payloads
        assert row.steps
        payload = row.payloads["60"]
        first, second = hours or (power, power)
        for index, value in enumerate((first, second), 9):
            payload["intervals"][index]["energy_mwh"] = value
            row.steps[index]["power_mw"] = value
        total = round(first + second, 8)
        payload.update(energy_mwh=total)
        payload["daylight"].update(energy_mwh=total)
        if partial:
            payload["intervals"][10].update(energy_mwh=None, complete=False)
            payload["daylight"].update(energy_mwh=None, coverage_fraction=0.5, complete=False)
        if quarters:
            quarter = deepcopy(payload)
            quarter["resolution_minutes"] = 15
            quarter["intervals"] = []
            for interval in payload["intervals"]:
                for index in range(4):
                    start = datetime.fromisoformat(interval["start"]) + 15 * MINUTE * index
                    quarter["intervals"].append(
                        dict(
                            start=start.isoformat(),
                            end=(start + 15 * MINUTE).isoformat(),
                            energy_mwh=interval["energy_mwh"] / 4,
                            complete=True,
                        )
                    )
            quarter["start"] = quarter["intervals"][0]["start"]
            quarter["end"] = quarter["intervals"][-1]["end"]
            row.payloads["15"] = quarter
        return stored_again(row)

    def regular(self, at: datetime = NINE) -> Delivery:
        self.at(at)
        ids = enqueue_due(at)
        return Delivery.objects.get(pk__in=ids, schedule=self.schedule, scheduled_for=at)

    def sent(self, at: datetime = NINE) -> Delivery:
        row = self.regular(at)
        assert process_notification(row.pk, at)
        row.refresh_from_db()
        assert row.status == "sent"
        return row

    def change(self, *, at: datetime = SLOT, second: bool = False) -> Delivery:
        if second:
            self.configure(NOW, times=("09:00", "11:30"))
        self.publish(NINE - HOUR)
        first = self.sent()
        self.publish(at, 45)
        row = self.update(at)
        assert row.predecessor_id == first.pk
        return row

    def update(self, at: datetime, gate: str = "sale") -> Delivery:
        self.at(at)
        enqueue_due(at)
        return Delivery.objects.get(schedule=self.schedule, gate=gate, target_date=TOMORROW)

    def outage(
        self,
        at: datetime,
        *,
        previous: PlantIncident | None = None,
        effect: str = "plant_stopped",
        title: str = "Private breaker",
    ) -> PlantIncident:
        self.at(at)
        return save_incident(
            Member(self.system.member),
            self.system.tenant.pk,
            self.system.region.pk,
            self.facts.plant_id,
            kind="grid",
            title=title,
            notes="Private notes",
            starts_at=local_day_bounds(TODAY, "Europe/Istanbul")[0],
            ends_at=None,
            effect=effect,
            stations_out=[],
            available_dc_mw=60 if effect == "reduced_capacity" else None,
            incident_id=previous.pk if previous else None,
            expected_revision=previous.revision if previous else None,
        )

    def cancel(self, row: PlantIncident, at: datetime) -> None:
        self.at(at)
        finish_incident(
            Member(self.system.member),
            self.system.tenant.pk,
            self.system.region.pk,
            self.facts.plant_id,
            incident_id=row.pk,
            expected_revision=row.revision,
            cancel=True,
        )


def _schedule(
    system: System,
    at: datetime,
    *,
    times: tuple[str, ...] = ("09:00",),
    addresses: tuple[str, ...] = (ALICE,),
    enabled: bool = True,
    language: str = "en",
    visible: bool = False,
) -> ReminderSchedule:
    return confirmed_save(
        system.member,
        system.tenant.pk,
        system.region.pk,
        enabled=enabled,
        language=language,
        now=at,
        recipients=list(addresses),
        times=list(times),
        hide_recipients=not visible,
        address_roles=tuple(
            AddressChoice(
                address, RecipientRole.TO if address == ALICE else RecipientRole.BCC, frozenset()
            )
            for address in addresses
        )
        if visible
        else (),
    )


def _plant(monkeypatch: pytest.MonkeyPatch, *, small: bool = False, label: str = "") -> Morning:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    monkeypatch.setattr(Clock, "elapsed", lambda self: 0.0)
    system = make_system(approved=True, label=label)
    capacity = 0.05 if small else 100.0
    regime = (
        InitialRegime(
            licence_kind=LicenceKind.UNLICENSED,
            seller=SellerKind.INCUMBENT_SUPPLIER,
            feeds_consumer_at_connection_point=False,
        )
        if small
        else InitialRegime(licence_kind=LicenceKind.LICENSED, seller=SellerKind.SELF)
    )
    plant = create_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(production_start=HISTORY_FROM, name="Site"),
        Values(capacity, capacity, mounting_type="fixed"),
        regime=regime,
    )
    facts = enroll(
        system, plant, monkeypatch, at=NOW, rows=(Row(1, HISTORY_FROM, capacity, capacity, 28),)
    )
    return Morning(system, facts, _schedule(system, NOW), monkeypatch)


@pytest.fixture(autouse=True)
def _hold_reconcile_time_budget() -> Iterator[None]:
    with without_reconcile_time_budget():
        yield


@pytest.fixture
def morning(monkeypatch: pytest.MonkeyPatch) -> Morning:
    return _plant(monkeypatch)


@pytest.fixture
def transport(morning: Morning) -> Iterator[Morning]:
    OpeningBackend.action, OpeningBackend.reply, OpeningBackend.sent = None, None, []
    try:
        with override_settings(MAILERS={"default": {"BACKEND": BACKEND}}):
            yield morning
    finally:
        OpeningBackend.action, OpeningBackend.reply, OpeningBackend.sent = None, None, []


def _version(row: MethodIssue, at: datetime, number: int = 1) -> MethodIssueVersion:
    assert row.payloads
    payloads = deepcopy(row.payloads)
    for payload in payloads.values():
        payload["daylight"]["energy_mwh"] *= 0.9**number
        payload["energy_mwh"] *= 0.9**number
        for item in payload["intervals"]:
            item["energy_mwh"] *= 0.9**number
    return MethodIssueVersion.objects.create(
        issue=row,
        plant_id=row.plant_id,
        capacity=row.capacity,
        version_number=number,
        call_fingerprint=f"{number:064x}",
        day_fingerprint=f"{number + 100:064x}",
        incident_revision_ids=[],
        reason=IssueVersionReason.CAPACITY_RECORD,
        calculated_at=at - SECOND,
        committed_at=at,
        inputs=row.inputs,
        diagnostics=row.diagnostics,
        payloads=payloads,
        steps=row.steps,
        stages=row.stages,
    )


def _no_change(morning: Morning, at: datetime) -> None:
    enqueue_due(at)
    assert Delivery.objects.filter(schedule=morning.schedule).count() == 1


def test_only_visible_changes_outside_the_hourly_band_or_at_the_daily_threshold_send(
    morning: Morning,
) -> None:
    morning.publish(NINE - HOUR, hours=(10, 90))
    first = morning.sent()
    for index, hours in enumerate(((9.7001, 87.3009), (10.8, 90), (10, 90))):
        at = NINE + (index + 1) * MINUTE
        morning.publish(at, hours=hours)
        _no_change(morning, at)
    morning.publish(SLOT, hours=(9.7, 87.3))
    sale = morning.update(SLOT)
    assert sale.predecessor_id == first.pk
    assert process_notification(sale.pk, DUE)
    morning.publish(NOON, hours=(10.476097, 87.3))
    plan = morning.update(SALE + 5 * MINUTE, "plan")
    assert process_notification(plan.pk, plan.scheduled_for)


def test_quarter_hours_offset_and_invisible_shoulder_changes(morning: Morning) -> None:
    morning.publish(NINE - HOUR, hours=(0.004, 50))
    morning.sent()
    morning.publish(NINE + MINUTE, hours=(0.0044, 50))
    _no_change(morning, NINE + MINUTE)
    morning.publish(SLOT, hours=(0, 50))
    row = morning.update(SLOT)
    assert process_notification(row.pk, DUE)
    p = morning.system
    set_plant_forecast_interval(
        Member(p.member), p.tenant.pk, p.region.pk, morning.facts.plant_id, 15
    )
    morning.publish(NOON, hours=(0.01, 50), quarters=True)
    plan = morning.update(SALE + 5 * MINUTE, "plan")
    assert process_notification(plan.pk, plan.scheduled_for)
    plan.refresh_from_db()
    assert plan.tomorrow_served_minutes == 15


def test_offsetting_hours_and_unchanged_unknown_outage(morning: Morning) -> None:
    stop = morning.outage(NINE - MINUTE, effect="unknown")
    morning.publish(NINE - HOUR)
    morning.sent()
    morning.publish(SLOT, hours=(55, 45))
    _no_change(morning, SLOT)
    morning.cancel(stop, SLOT + MINUTE)
    update = morning.update(SLOT + MINUTE)
    assert update.source_changed_at == SLOT + MINUTE
    assert process_notification(update.pk, DUE + MINUTE)
    morning.publish(NOON, hours=(50, 50))
    assert process_notification(morning.update(SALE + 5 * MINUTE, "plan").pk, SALE + 5 * MINUTE)


def test_small_unlicensed_plant_gets_an_update_after_retention(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    m = _plant(monkeypatch, small=True)
    m.publish(NINE - HOUR, 0.005)
    m.sent()
    assert trim_rendered_mail(SLOT, 1) == 1
    m.publish(SLOT, 0.0052)
    update = m.update(SLOT)
    assert process_notification(update.pk, DUE)
    assert "10.4 kWh" in str(mail.outbox[-1].body)


def test_market_cutoffs_are_independent_of_local_midnight_and_dst() -> None:
    from pyracast.notifications.send_window import can_open_gate_send, update_due_at
    from pyracast.plants.plan_source import MarketGate, gate_window

    for day, hours in ((date(2027, 1, 8), 24), (date(2027, 3, 28), 23), (date(2027, 10, 31), 25)):
        start, end = local_day_bounds(day, "Europe/Berlin")
        assert end - start == hours * HOUR
        cutoff = datetime.combine(day - DAY, time(9, 25), UTC)
        sale = gate_window(MarketGate.SALE, day)
        plan = gate_window(MarketGate.PLAN, day)
        assert (sale.cutoff_at, plan.cutoff_at) == (cutoff, cutoff + 3 * HOUR)
        assert plan.window_start == cutoff + 5 * MINUTE
        for zone in (ZoneInfo("Europe/Berlin"), ZoneInfo("Europe/Istanbul")):
            edit = (cutoff - 10 * MINUTE).astimezone(zone)
            assert update_due_at(sale, edit) == cutoff - MINUTE
            assert not can_open_gate_send(sale, cutoff - 30 * SECOND, cutoff)
            assert can_open_gate_send(plan, cutoff - 30 * SECOND, plan.window_start)


def test_cosmetic_edits_and_record_replacements_have_distinct_effects(morning: Morning) -> None:
    from pyracast.notifications import update_assessment
    from pyracast.notifications.preparation import overlay_record_signature

    m = morning
    stop = m.outage(NINE - 2 * HOUR)
    reconcile_forecast_updates(NINE - HOUR)
    m.publish(NINE - HOUR)
    m.sent()
    calls = []
    compare = update_assessment.compare_tomorrow_figure

    def traced(*args: Any, **kwargs: Any) -> Any:
        calls.append(connection.in_atomic_block)
        return compare(*args, **kwargs)

    m.patch.setattr(update_assessment, "compare_tomorrow_figure", traced)
    edited = m.outage(SLOT, previous=stop, title="Different title")
    _no_change(m, SLOT)
    _no_change(m, SLOT + 30 * SECOND)
    assert calls == [False]
    m.cancel(edited, SLOT + MINUTE)
    new = m.outage(SLOT + 2 * MINUTE)
    m.outage(SLOT + 3 * MINUTE, previous=new, title="Correction")
    row = m.update(SLOT + 4 * MINUTE)
    assert row.source_changed_at == SLOT + 2 * MINUTE
    assert process_notification(row.pk, DUE + 2 * MINUTE)
    assert all(not held for held in calls)
    start, end = local_day_bounds(TOMORROW, "Europe/Istanbul")
    old, other = pinned_incidents(
        m.facts.plant_id, [stop.revisions.get(revision=1).pk, new.revisions.get(revision=1).pk]
    )
    night = replace(old, starts_at=start, ends_at=start + HOUR)
    split = replace(other, starts_at=start + HOUR, ends_at=end)
    assert overlay_record_signature((night,), start, end)
    assert overlay_record_signature((night, split), start, end) != overlay_record_signature(
        (old,), start, end
    )
    assert not overlay_record_signature((replace(old, ends_at=start),), start, end)


def test_quiet_time_reversion_and_reopening(morning: Morning) -> None:
    m = morning
    m.publish(NINE - HOUR)
    m.sent()
    stop = m.outage(SLOT)
    row = m.update(SLOT)
    assert row.scheduled_for == DUE
    m.cancel(stop, SLOT + MINUTE)
    parked = m.update(SLOT + MINUTE)
    assert parked.pk == row.pk
    assert parked.available_at > SALE
    assert parked.update_decision_reason == "no_longer_material"
    assert not process_notification(row.pk, DUE)
    m.outage(SLOT + 5 * MINUTE, effect="unknown")
    reopened = m.update(SLOT + 5 * MINUTE)
    assert reopened.pk == row.pk
    assert reopened.scheduled_for == DUE + 5 * MINUTE
    assert not process_notification(row.pk, DUE + 5 * MINUTE - SECOND)
    assert process_notification(row.pk, DUE + 5 * MINUTE)


def test_only_one_update_per_gate_replaces_the_last_confirmed_mail(morning: Morning) -> None:
    m = morning
    row = m.change()
    assert row.scheduled_for == DUE
    assert row.source_changed_at == SLOT
    assert not process_notification(row.pk, DUE - SECOND)
    m.at(DUE)
    assert process_notification(row.pk, DUE)
    m.publish(SLOT + HOUR, 40)
    enqueue_due(SALE + MINUTE)
    assert Delivery.objects.count() == 2
    plan = m.update(SALE + 5 * MINUTE, "plan")
    assert plan.scheduled_for == SALE + 5 * MINUTE
    assert plan.predecessor_id == row.pk
    assert process_notification(plan.pk, plan.scheduled_for)
    assert "replaces the 10:15 email." in str(mail.outbox[-1].body)
    m.publish(PLAN - HOUR, 35)
    enqueue_due(PLAN)
    assert Delivery.objects.count() == 3
    assert len(mail.outbox) == 3


@pytest.mark.parametrize("gate", ["sale", "plan"])
def test_transmit_start_is_inclusive_but_connection_time_counts(
    transport: Morning, gate: str
) -> None:
    m = transport
    cutoff = SALE if gate == "sale" else PLAN
    m.publish(NINE - HOUR)
    m.sent()
    m.publish(cutoff - 10 * MINUTE, 45)
    row = m.update(cutoff - 10 * MINUTE, gate)
    assert row.preparation_deadline == row.scheduled_for == cutoff - MINUTE
    assert row.pk in enqueue_due(cutoff - MINUTE)
    assert process_notification(row.pk, cutoff)
    row.refresh_from_db()
    assert row.transmit_started_at == cutoff


def test_crossing_cutoff_during_connect_skips_without_transmitting(transport: Morning) -> None:
    m = transport
    row = m.change(at=SALE - 10 * MINUTE)
    OpeningBackend.action = lambda: m.patch.setattr(Clock, "elapsed", lambda self: 1.0)
    assert not process_notification(row.pk, SALE)
    row.refresh_from_db()
    assert row.status == "skipped"
    assert row.last_error == "delivery_deadline_exceeded"
    assert row.update_decision_reason == "cutoff_passed"
    assert len(OpeningBackend.sent) == 1


@pytest.mark.parametrize("state", ["new", "covered", "reverted", "advanced"])
def test_late_edit_skips_sale_and_reaches_plan(morning: Morning, state: str) -> None:
    m = morning
    if state == "new":
        m.publish(NINE - HOUR)
        m.sent()
    else:
        m.change(second=state != "reverted")
        if state == "reverted":
            m.publish(SLOT + 5 * MINUTE, 50)
            assert m.update(DUE).update_decision_reason == "no_longer_material"
        else:
            m.sent(SECOND_SLOT)
            if state == "covered":
                assert m.update(SECOND_SLOT).update_decision_reason == "covered_by_regular_slot"
    late = SALE - 30 * SECOND
    m.publish(late, 40)
    row = m.update(late)
    assert (row.status, row.update_decision_reason, row.last_error) == (
        "skipped",
        "after_last_safe_dispatch",
        "",
    )
    assert not process_notification(row.pk, late)
    assert delivery_health(SALE).counts["missed_notifications"] == 0
    plan = m.update(SALE + 5 * MINUTE, "plan")
    assert plan.scheduled_for == late + 15 * MINUTE
    assert process_notification(plan.pk, plan.scheduled_for)


@pytest.mark.parametrize("anchor", ["unavailable", "plain", "partial", "complete"])
def test_first_complete_day_after_notice_and_no_replacement_with_gaps(
    morning: Morning, anchor: str
) -> None:
    m = morning
    if anchor in {"partial", "complete"}:
        m.publish(NINE - HOUR, hours=(50, 0), partial=anchor == "partial")
    with m.patch.context() as patch:
        if anchor == "plain":
            patch.setattr(jobs, "prepare_delivery", _fail)
        first = m.sent()
    if anchor == "complete":
        assert first.forecast_kind == "saved_complete"
        assert first.forecast_complete
    elif anchor == "partial":
        assert first.forecast_complete is False
    else:
        assert first.forecast_kind == "unavailable"
        assert first.prepared_message
        assert first.prepared_message["format"] == ("plain" if anchor == "plain" else "xlsx")
    m.publish(NINE + MINUTE, hours=(60, 0), partial=True)
    _no_change(m, NINE + MINUTE)
    candidate = m.publish(SLOT, hours=(60 if anchor == "complete" else 50, 0))
    row = m.update(SLOT)
    assert row.predecessor_id == first.pk
    assert process_notification(row.pk, DUE)
    row.refresh_from_db()
    assert row.method_issue_id == candidate.pk
    assert mail.outbox[-1].attachments
    assert "replaces the 09:00 email." in str(mail.outbox[-1].body)


def _fail(*args: Any, **kwargs: Any) -> None:
    raise ValueError("Unable to prepare")


def test_scheduled_coverage_can_release_before_cutoff(morning: Morning) -> None:
    m = morning
    row = m.change(second=True)
    assert row.update_decision_reason == "deferred_for_regular_slot"
    assert not process_notification(row.pk, DUE)
    later = m.sent(SECOND_SLOT)
    parked = m.update(SECOND_SLOT)
    assert parked.update_decision_reason == "covered_by_regular_slot"
    assert parked.available_at > SALE
    assert parked.attempts == 0
    m.publish(SECOND_SLOT + 15 * MINUTE, 40)
    active = m.update(NOON)
    assert active.pk == row.pk
    assert active.predecessor_id == later.pk
    assert process_notification(row.pk, NOON)
    assert "replaces the 11:30 email." in str(mail.outbox[-1].body)


@pytest.mark.parametrize("result", ["cancel", "failed", "plain", "uncertain", "unstarted"])
def test_a_competing_slot_must_be_able_to_carry_the_change(transport: Morning, result: str) -> None:
    m = transport
    update = m.change(second=True)
    regular = m.regular(SECOND_SLOT)
    if result == "cancel":
        m.configure(SECOND_SLOT)
    elif result == "plain":
        with m.patch.context() as patch:
            patch.setattr(jobs, "prepare_delivery", _fail)
            assert process_notification(regular.pk, SECOND_SLOT)
    elif result != "unstarted":

        def refuse(message: EmailMessage) -> None:
            if result == "failed":
                raise PermanentlyNotSentError
            raise DeliveryUncertainError

        OpeningBackend.reply = refuse
        assert not process_notification(regular.pk, SECOND_SLOT)
        OpeningBackend.reply = None
    now = SALE - MINUTE if result == "unstarted" else SECOND_SLOT + MINUTE
    row = m.update(now)
    assert row.pk == update.pk
    if result == "uncertain":
        assert not process_notification(row.pk, now)
        assert row.update_decision_reason == "ambiguous_predecessor"
        assert len(OpeningBackend.sent) == 1
    else:
        assert process_notification(row.pk, now)
        assert OpeningBackend.sent[-1].attachments


def _send_worker(pk: int, at: datetime) -> bool:
    try:
        return process_notification(pk, at)
    finally:
        connections.close_all()


@pytest.mark.parametrize("regular_first", [True, False])
def test_while_a_regular_handoff_is_unresolved_only_the_regular_mail_can_start(
    transport: Morning, regular_first: bool
) -> None:
    m = transport
    update = m.change(second=True)
    regular = m.regular(SECOND_SLOT)
    at = SALE - MINUTE
    m.update(at)
    opened, marked, release, proceed = Event(), Event(), Event(), Event()

    def pause_open() -> None:
        OpeningBackend.action = None
        opened.set()
        assert proceed.wait(10)

    def pause_marked(message: EmailMessage) -> None:
        OpeningBackend.reply = None
        marked.set()
        assert release.wait(10)

    OpeningBackend.action = pause_open
    OpeningBackend.reply = pause_marked
    with ThreadPoolExecutor(max_workers=2) as pool:
        try:
            worker = pool.submit(_send_worker, update.pk, at)
            assert opened.wait(10)
            assert not process_notification(update.pk, at)
            if regular_first:
                other = pool.submit(_send_worker, regular.pk, at)
                assert marked.wait(10)
                proceed.set()
                assert not worker.result(10)
                update.refresh_from_db()
                assert update.status == "retry"
                assert update.lease_token is None
                assert update.attempts == 1
                assert update.transmit_started_at is None
                assert update.update_decision_reason == "deferred_for_regular_handoff"
                release.set()
                assert other.result(10)
                assert m.update(at + SECOND).update_decision_reason == "covered_by_regular_slot"
                assert len(OpeningBackend.sent) == 2
            else:
                proceed.set()
                assert marked.wait(10)
                assert process_notification(regular.pk, at)
                release.set()
                assert worker.result(10)
                assert len(OpeningBackend.sent) == 3
        finally:
            release.set()
            proceed.set()


def test_preparation_and_definite_refusal_consume_attempts_without_plain_fallback(
    transport: Morning,
) -> None:
    m = transport
    row = m.change()
    with m.patch.context() as patch:
        patch.setattr(jobs, "prepare_delivery", _fail)
        assert not process_notification(row.pk, DUE)
    row.refresh_from_db()
    assert row.status == "retry"
    assert row.last_error == MailFailure.PREPARATION_FAILED
    assert row.attempts == 1
    assert row.prepared_message is None

    def refuse(message: EmailMessage) -> None:
        raise NotSentError

    OpeningBackend.reply = refuse
    assert not process_notification(row.pk, row.available_at)
    row.refresh_from_db()
    assert row.status == "retry"
    assert row.last_error == MailFailure.NOT_SENT
    assert row.attempts == 2
    for delay in (SECOND, 2 * SECOND):
        checked = m.update(row.available_at - delay)
        assert (checked.available_at, checked.attempts, checked.last_error) == (
            row.available_at,
            2,
            MailFailure.NOT_SENT,
        )
    OpeningBackend.reply = None
    assert process_notification(row.pk, row.available_at)
    assert len(OpeningBackend.sent) == 2
    assert OpeningBackend.sent[-1].attachments
    m.publish(PLAN - 10 * MINUTE, 40)
    plan = m.update(PLAN - MINUTE, "plan")
    OpeningBackend.reply = refuse
    assert not process_notification(plan.pk, PLAN)
    plan.refresh_from_db()
    assert plan.status == "failed"


def test_restart_records_missed_gates_but_never_transfers_the_sale_row(morning: Morning) -> None:
    m = morning
    row = m.change()
    plan = m.update(SALE + 5 * MINUTE, "plan")
    row.refresh_from_db()
    assert row.pk != plan.pk
    assert (row.status, row.update_decision_reason, row.last_error) == (
        "skipped",
        "cutoff_passed",
        "missed_schedule",
    )
    assert not process_notification(row.pk, SALE + 5 * MINUTE)
    assert delivery_health(SALE + 5 * MINUTE).counts["missed_notifications"] == 1
    assert process_notification(plan.pk, plan.scheduled_for)


def test_downtime_classifies_a_missed_edit_and_ignores_changes_in_the_gap(morning: Morning) -> None:
    m = morning
    m.publish(NINE - HOUR)
    m.sent()
    m.publish(SLOT, 45)
    opened = m.update(SLOT)
    assert opened.source_changed_at == SLOT
    m.publish(SALE + MINUTE, 40)
    row = m.update(SALE + 5 * MINUTE)
    assert row.last_error == "missed_schedule"
    assert row.source_changed_at == SLOT
    plan = m.update(SALE + 5 * MINUTE, "plan")
    assert plan.scheduled_for == SALE + 16 * MINUTE
    assert process_notification(plan.pk, plan.scheduled_for)

    unopened = _plant(m.patch, label="unopened")
    unopened.publish(NINE - HOUR)
    unopened.sent()
    unopened.publish(SLOT, 45)
    unopened.publish(SALE + MINUTE, 40)
    plan_only = unopened.update(SALE + 5 * MINUTE, "plan")
    assert not Delivery.objects.filter(schedule=unopened.schedule, gate="sale").exists()
    assert plan_only.scheduled_for == SALE + 16 * MINUTE
    assert process_notification(plan_only.pk, plan_only.scheduled_for)


def test_recovery_on_either_side_of_the_marker_and_a_late_confirmation(transport: Morning) -> None:
    m = transport
    row = m.change()
    claim = jobs._claim(row.pk, Clock(DUE))
    assert claim
    assert jobs._prepare(claim, Clock(DUE))
    expired_at = DUE + jobs.LEASE_DURATION + SECOND
    assert expired_at < SALE
    assert not process_notification(row.pk, expired_at)
    row.refresh_from_db()
    assert row.status == "retry"
    assert row.attempts == 1
    latest = m.publish(DUE, 40)
    at = max(expired_at, DUE + 15 * MINUTE)
    m.update(at)
    marked, release = Event(), Event()

    def pause(message: EmailMessage) -> None:
        marked.set()
        assert release.wait(10)

    OpeningBackend.reply = pause
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(_send_worker, row.pk, at)
        try:
            assert marked.wait(10)
            row.refresh_from_db()
            assert row.method_issue_id == latest.pk
            assert row.transmit_started_at == at
            _version(latest, at + SECOND)
            assert not process_notification(row.pk, at + jobs.LEASE_DURATION + SECOND)
            row.refresh_from_db()
            assert row.status == "uncertain"
            assert row.method_issue_version_id is None
            assert not process_notification(row.pk, at + jobs.LEASE_DURATION + 2 * SECOND)
        finally:
            release.set()
        assert future.result(10)
    row.refresh_from_db()
    assert row.status == "sent"
    assert row.attempts == 2
    assert row.method_issue_version_id is None
    assert len(OpeningBackend.sent) == 2


def test_assessment_repeeks_at_claim_and_defers_at_transmit_without_a_lock_or_refund(
    morning: Morning,
) -> None:
    from pyracast.notifications import update_assessment

    m = morning
    compare = update_assessment.compare_tomorrow_figure
    observations: list[bool] = []

    def traced(*args: Any, **kwargs: Any) -> Any:
        result = compare(*args, **kwargs)
        observations.append(connection.in_atomic_block)
        if len(observations) == 2:
            m.publish(SLOT + SECOND, 40)
        if len(observations) == 4:
            m.publish(SLOT + 2 * SECOND, 35)
        return result

    m.patch.setattr(update_assessment, "compare_tomorrow_figure", traced)
    at = DUE + MINUTE
    with lock_order() as order:
        row = m.change()
        assert not process_notification(row.pk, at)
    assert order.late == []
    row.refresh_from_db()
    assert row.status == "retry"
    assert row.attempts == 1
    assert row.available_at == at
    assert observations == [False] * 4
    assert len(mail.outbox) == 1
    assert process_notification(row.pk, at)
    assert "70.00 MWh" in str(mail.outbox[-1].body)


def test_unknown_legacy_evidence_blocks_and_empty_lists_never_receive_updates(
    morning: Morning,
) -> None:
    from pyracast.accounts.operations import remove_workspace_member
    from tests.support.notification_groups import member

    m = morning
    m.publish(NINE - HOUR)
    first = m.sent()
    Delivery.objects.filter(pk=first.pk).update(
        tomorrow_overlay_revision_ids=None, tomorrow_served_minutes=None
    )
    m.publish(SLOT, 45)
    parked = m.update(SLOT)
    assert (parked.status, parked.update_decision_reason) == (
        "pending",
        "uncomparable_predecessor",
    )
    assert parked.available_at > SALE
    skipped = m.update(SALE + SECOND)
    assert (skipped.status, skipped.update_decision_reason) == (
        "skipped",
        "uncomparable_predecessor",
    )
    other = _plant(m.patch, label="empty")
    user = member(other.system, BOB)
    other.configure(NOW, addresses=(BOB,))
    other.publish(NINE - HOUR)
    regular = other.regular()
    remove_workspace_member(Member(other.system.member), other.system.tenant.pk, user.pk)
    assert not process_notification(regular.pk, NINE)
    other.publish(SLOT, 40)
    _no_change(other, SLOT)
    assert len(mail.outbox) == 1


def test_recipient_intersection_cannot_expose_a_blind_copy_or_expand(morning: Morning) -> None:
    m = morning
    m.configure(NOW, addresses=(ALICE, BOB), visible=True)
    m.publish(NINE - HOUR)
    m.sent()
    assert mail.outbox[-1].to == [ALICE]
    assert mail.outbox[-1].bcc == [BOB]
    m.configure(NINE + MINUTE, addresses=(ALICE, CAROL))
    m.publish(SLOT, 45)
    row = m.update(SLOT)
    m.configure(SLOT + MINUTE, times=("09:00", "16:00"), addresses=(ALICE, CAROL))
    assert process_notification(row.pk, DUE)
    assert (mail.outbox[-1].to, mail.outbox[-1].cc, mail.outbox[-1].bcc) == ([], [], [ALICE])
    m.publish(NOON, 40)
    plan = m.update(SALE + 5 * MINUTE, "plan")
    m.configure(SALE + 6 * MINUTE, enabled=False)
    plan.refresh_from_db()
    assert plan.status == "cancelled"


def test_revocation_during_connection_open_removes_the_last_recipient(transport: Morning) -> None:
    row = transport.change()
    OpeningBackend.action = lambda: transport.configure(DUE, addresses=(CAROL,))
    assert not process_notification(row.pk, DUE)
    row.refresh_from_db()
    assert row.last_error == "no_recipients"
    assert not row.recipient_rows.exists()
    assert len(OpeningBackend.sent) == 1


@pytest.mark.parametrize("archive", [True, False])
def test_recovery_suppression_is_visible_only_to_operators_and_plan_can_still_send(
    morning: Morning, archive: bool
) -> None:
    m = morning
    m.publish(NINE - HOUR)
    m.sent()
    m.publish(SLOT, 45)
    if archive:
        m.update(SLOT)
    at = SLOT + HOUR
    hold = restore_hold.hold_after_restore("recovery", at).hold
    restore_hold.lift(m.system.admin, hold.recovery, at, at)
    row = m.update(at)
    assert (row.status, row.update_decision_reason, row.last_error) == ("skipped", "restored", "")
    assert len(reminder_overview(m.schedule, at, administrator=True).deliveries) == 1
    assert delivery_health(at).counts["missed_notifications"] == 0
    client, _ = verified_admin()
    with translation.override("en"):
        page = client.get(reverse("admin:workspace_operations"), HTTP_ACCEPT_LANGUAGE="en")
        assert page.status_code == 200
        assert b"Not confirmed" in page.content
    plan = m.update(SALE + 5 * MINUTE, "plan")
    assert process_notification(plan.pk, plan.scheduled_for)


def test_database_guards_the_delivery_chain_and_purge_deletes_children_first(
    morning: Morning,
) -> None:
    m = morning
    sale = m.change()
    duplicate = Delivery.objects.get(pk=sale.pk)
    duplicate.pk = None
    duplicate.message_token = uuid4()
    assert sale.predecessor
    with pytest.raises(IntegrityError), transaction.atomic():
        duplicate.save(force_insert=True)
    other = _plant(m.patch, label="other")
    other.publish(NINE - HOUR)
    foreign = other.sent()
    wrong = issue(m.facts, TODAY, NINE - HOUR, 20)
    for change in (
        dict(gate="plan"),
        dict(target_date=TODAY),
        dict(cutoff_at=PLAN),
        dict(schedule_id=other.schedule.pk),
        dict(predecessor_id=foreign.pk),
        dict(region_revision=sale.region_revision + 1),
        dict(predecessor_id=sale.pk),
        dict(method_issue_id=wrong.pk),
        dict(today_issue_id=sale.predecessor.method_issue_id),
    ):
        with pytest.raises(IntegrityError), transaction.atomic():
            Delivery.objects.filter(pk=sale.pk).update(**change)
    assert process_notification(sale.pk, DUE)
    m.publish(NOON, 40)
    plan = m.update(SALE + 5 * MINUTE, "plan")
    assert process_notification(plan.pk, plan.scheduled_for)
    for change in (
        dict(scheduled_for=plan.scheduled_for + MINUTE),
        dict(predecessor_id=sale.predecessor_id),
    ):
        with pytest.raises(IntegrityError), transaction.atomic():
            Delivery.objects.filter(pk=plan.pk).update(**change)
    with connection.cursor() as cursor:
        cursor.execute(
            """INSERT INTO notifications_notificationdelivery
        (schedule_id,region_revision,scheduled_for,available_at,preparation_deadline,
        status,attempts,message_token,forecast_kind,today_update_status,
        tomorrow_update_status,language,last_error)
        SELECT schedule_id, region_revision,scheduled_for + interval '1 day',
        available_at,preparation_deadline,
        'pending',0,%s,'','','',language,''
        FROM notifications_notificationdelivery WHERE id=%s
        RETURNING gate, update_decision_reason""",
            [uuid4(), sale.pk],
        )
        assert cursor.fetchone() == ("", "")
    m.patch.setattr(trash, "PURGE_CHUNK_SIZE", 1)
    trash.trash_region(Member(m.system.member), m.system.tenant.pk, m.system.region.pk)
    expired = SALE + trash.RETENTION + DAY
    m.at(expired)
    trash.purge_expired(expired)
    assert not Delivery.objects.filter(schedule=m.schedule).exists()
    assert Delivery.objects.filter(pk=foreign.pk).exists()


def test_a_market_midnight_dispatch_keeps_the_target_day_across_a_local_date_boundary(
    morning: Morning,
) -> None:
    m = morning
    zone = "Europe/Berlin"
    Region.objects.filter(pk=m.system.region.pk).update(timezone=zone)
    assert m.facts.plant.current_configuration_id is not None
    PlantConfiguration.objects.filter(pk=m.facts.plant.current_configuration_id).update(
        timezone=zone
    )
    m.system.region.refresh_from_db()
    m.configure(NOW, times=("07:00",))
    first = m.sent()
    assert first.forecast_kind == "unavailable"
    today = issue(m.facts, TODAY, NINE - HOUR, 20)
    candidate = m.publish(SLOT, 45)
    update = m.update(SLOT)
    midnight = datetime.combine(TODAY, time.min, ZoneInfo("Europe/Istanbul")).astimezone(UTC)
    Delivery.objects.filter(pk=update.pk).update(
        scheduled_for=midnight, method_issue=candidate, today_issue=today
    )
    update.refresh_from_db()
    assert slot_days(update) == (TODAY, TOMORROW)
    Region.objects.filter(pk=m.system.region.pk).update(timezone="Pacific/Honolulu")
    jobs.settle_archive_deliveries()
    update.refresh_from_db()
    assert update.update_decision_reason == "restored"


def _forecast(system: System, plant_id: int, day: date) -> dict[str, Any]:
    client = Client()
    client.force_login(system.member)
    response = client.get(
        f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant_id}/forecast/",
        {"date": day.isoformat()},
    )
    assert response.status_code == 200
    return dict(response.json())


@pytest.mark.parametrize("language", ["en", "tr"])
def test_replacement_identifies_the_prior_mail_and_preserves_the_lead_when_a_prompt_closes(
    transport: Morning, language: str
) -> None:
    m = transport
    m.configure(NOW, language=language)
    loss = m.outage(NINE - 2 * HOUR, effect="reduced_capacity")
    reconcile_forecast_updates(NINE - HOUR)
    row = m.change()

    def fail_once(message: EmailMessage) -> None:
        raise NotSentError

    OpeningBackend.reply = fail_once
    m.at(DUE)
    assert not process_notification(row.pk, DUE)
    row.refresh_from_db()
    assert row.prepared_message
    assert row.prepared_message["report_context"]["open_losses"]
    with translation.override(language):
        short, day = subject_day(TOMORROW), assumed_day(TOMORROW)
    if language == "en":
        subject = f"Site: updated forecast for {short} · Tenant"
        lead = f"The forecast for {day} was updated at 10:15 and replaces the 09:00 email."
    else:
        subject = f"Site: {short} için güncellenmiş tahmin · Tenant"
        lead = (
            f"{day} tahmini 10:15 itibar\u0131yla güncellendi; "
            "09:00 e-postas\u0131n\u0131n yerine geçer."
        )
    assert row.prepared_message["body"].startswith(lead)
    s = m.system
    m.at(row.available_at)
    record_open_loss_answer(
        Member(s.member),
        s.tenant.pk,
        s.region.pk,
        m.facts.plant_id,
        incident_id=loss.pk,
        expected_revision=1,
        question=OpenLossQuestionKind.STILL_SO,
    )
    OpeningBackend.reply = None
    assert process_notification(row.pk, row.available_at)
    row.refresh_from_db()
    assert row.prepared_message
    assert not row.prepared_message["report_context"]["open_losses"]
    msg = OpeningBackend.sent[-1]
    assert isinstance(msg, EmailMultiAlternatives)
    assert msg.subject == subject
    assert str(msg.body).startswith(lead)
    html = unescape(str(msg.alternatives[0][0]))
    assert lead in html
    assert str(msg.attachments[0][0]).endswith("2026-11-11-1015.xlsx")
    api = _forecast(s, m.facts.plant_id, TOMORROW)
    sheet = attached_sheet(msg)
    assert sheet["C7"].value == api["result"]["energy_mwh"] == 90
    content = f"{msg.subject} {msg.body} {html} {list(sheet.values)}".casefold()
    for word in (
        "private breaker",
        "private notes",
        "open-blend",
        "solcast",
        "gfs",
        "ecmwf",
        "3 %",
        "8 %",
    ):
        assert word not in content


@pytest.mark.parametrize("language", ["en", "tr"])
def test_stale_production_warning_matches_forecast_in_regular_preview_and_replacement(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings, language: str
) -> None:
    rp = replay_plant(monkeypatch, settings)
    rp.register()
    fixed_history(FIRST - 9 * DAY, 8)
    rp.meters(FIRST - 6 * DAY, kind="realtime_generation", value="20")
    rp.morning()
    at = LIVE_SLOT.replace(hour=7, minute=0)
    Region.objects.filter(pk=rp.system.region.pk).update(approved_at=LIVE_SLOT - DAY)
    rp.at(at)
    _schedule(rp.system, LIVE_SLOT, times=("10:00",), language=language)
    forecast = _forecast(rp.system, rp.plant.pk, FIRST)
    assert forecast["forecast_basis"]["latest_usable_production_day"] == "2026-11-23"
    with translation.override(language):
        day = assumed_day(FIRST - 6 * DAY)
    lines = (
        (
            f"Latest usable production: {day}",
            "Until new production data arrives, the forecast cannot be corrected "
            "by the plant's own data.",
        )
        if language == "en"
        else (
            f"Son kullan\u0131labilir üretim: {day}",
            "Yeni üretim verisi gelene kadar tahmin santralin kendi verisiyle düzeltilemiyor.",
        )
    )

    def check() -> None:
        msg = mail.outbox[-1]
        assert isinstance(msg, EmailMultiAlternatives)
        for text in (str(msg.body), unescape(str(msg.alternatives[0][0]))):
            for line in lines:
                assert line in text
            assert "/production/" not in text

    (pk,) = enqueue_due(at)
    assert process_notification(pk, at)
    check()
    admin = rp.system.admin
    EmailAddress.objects.create(user=admin, email=BOB, primary=True, verified=True)
    call_command(
        "preview_forecast_email",
        "--username",
        admin.username,
        "--plant-id",
        str(rp.plant.pk),
        "--to",
        BOB,
    )
    check()
    rp.outage(at, None, recorded_at=at + MINUTE, effect="unknown")
    enqueue_due(at + MINUTE)
    update = Delivery.objects.get(gate="sale")
    rp.at(at + 16 * MINUTE)
    assert process_notification(update.pk, at + 16 * MINUTE)
    check()


def test_production_is_read_outside_locks_and_a_second_change_defers_the_marker(
    transport: Morning,
) -> None:
    m = transport
    old = m.publish(NINE - HOUR)
    row = m.regular()
    calls: list[bool] = []

    def latest(*args: Any, **kwargs: Any) -> date:
        calls.append(connection.in_atomic_block)
        if len(calls) == 2:
            _version(old, NINE, 2)
        return TOMORROW - 5 * DAY

    m.patch.setattr(issue_basis, "latest_usable_production_day", latest)
    OpeningBackend.action = lambda: _version(old, NINE)
    assert not process_notification(row.pk, NINE)
    row.refresh_from_db()
    assert calls == [False, False]
    assert not OpeningBackend.sent
    assert row.status == "retry"
    assert row.available_at == NINE
    assert row.lease_token is None
    OpeningBackend.action = None
    assert process_notification(row.pk, NINE)
    assert calls == [False] * 3
    assert "Latest usable production" not in str(OpeningBackend.sent[-1].body)
    row.refresh_from_db()
    assert row.method_issue_version_id == MethodIssueVersion.objects.get(version_number=2).pk


def test_a_production_read_fault_does_not_replace_figures_with_an_error_notice(
    morning: Morning, caplog: pytest.LogCaptureFixture
) -> None:
    from pyracast.forecasts.faults import DamagedStoredDataError

    m = morning
    row = m.publish(NINE - HOUR)

    def damaged(*args: Any, **kwargs: Any) -> None:
        raise DamagedStoredDataError("method_issue", row.pk, "missing history")

    m.patch.setattr(issue_basis, "latest_usable_production_day", damaged)
    m.sent()
    assert "step=latest_usable_production" in caplog.text
    assert "100.00 MWh" in str(mail.outbox[0].body)
    assert "Latest usable production" not in str(mail.outbox[0].body)


def test_slow_replay_keeps_the_record_clock_and_waits_spend_no_attempt(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    from tests.support.method_issues import TRACKING_ARRAYS, enrol_capacity

    rp = replay_plant(monkeypatch, settings)
    rp.register()
    fixed_history(FIRST - 9 * DAY, 8)
    rp.morning()
    at = LIVE_SLOT.replace(hour=7, minute=0)
    Region.objects.filter(pk=rp.system.region.pk).update(approved_at=LIVE_SLOT - DAY)
    _schedule(rp.system, LIVE_SLOT, times=("10:00",))
    rp.at(at)
    (pk,) = enqueue_due(at)
    assert process_notification(pk, at)
    edit = at + MINUTE
    rp.at(edit)
    enrol_capacity(
        rp.plant, rp.system.admin, edit, (Row(1, HISTORY_FROM, 50, 92, arrays=TRACKING_ARRAYS),)
    )
    from pyracast.plants.models import Plant

    Plant.objects.filter(pk=rp.plant.pk).update(forecast_updates_dirty_since=edit)
    commit = edit + 9 * MINUTE
    rp.at(commit)
    reconcile_forecast_updates(commit)
    for job in ForecastUpdateState.objects.filter(plant=rp.plant):
        deliver_forecast_update(job.pk, bypass_admission=True)
    enqueue_due(commit)
    row = Delivery.objects.get(gate="sale")
    assert row.source_changed_at == edit
    assert row.scheduled_for == edit + 15 * MINUTE
    rp.outage(
        local_day_bounds(FIRST - DAY, "Europe/Istanbul")[0],
        None,
        recorded_at=commit + MINUTE,
        effect="reduced_capacity",
        panels_mw=40,
    )
    reconcile_forecast_updates(commit + MINUTE)
    enqueue_due(commit + MINUTE)
    row.refresh_from_db()
    assert row.scheduled_for == commit + 16 * MINUTE
    rp.at(row.scheduled_for)
    assert not process_notification(row.pk, row.scheduled_for)
    row.refresh_from_db()
    assert row.attempts == 0
    assert row.forecast_update_waited_at is not None
    deadline = row.preparation_deadline
    rp.at(deadline + 2 * MINUTE)
    assert process_notification(row.pk, deadline + 2 * MINUTE)
    row.refresh_from_db()
    assert row.preparation_deadline == deadline
    assert row.attempts == 1
    assert "Sent late" not in str(mail.outbox[-1].body)


def test_console_history_and_health_distinguish_reversions_from_missed_mail(
    morning: Morning,
) -> None:
    m = morning
    row = m.change()
    m.publish(SLOT + MINUTE, 50)
    parked = m.update(DUE)
    assert parked.available_at > SALE
    assert delivery_health(NOON).counts["overdue_notifications"] == 0
    assert [
        d.scheduled_for for d in reminder_overview(m.schedule, DUE, administrator=False).deliveries
    ] == [NINE]
    m.update(SALE + SECOND)
    row.refresh_from_db()
    assert (row.status, row.update_decision_reason, row.last_error) == (
        "skipped",
        "no_longer_material",
        "",
    )
    assert delivery_health(SALE + SECOND).counts["missed_notifications"] == 0
    region = m.system.region
    summary = reminder_summaries(region.tenant_id, [region.pk])[region.pk]
    assert summary.last_delivery
    assert summary.last_delivery.scheduled_for == NINE
    client, _ = verified_admin()
    for url in (
        reverse("admin:notifications_notificationdelivery_changelist") + "?gate=sale",
        reverse("admin:notifications_notificationdelivery_change", args=(row.pk,)),
        reverse("admin:workspace_operations"),
        setup_url(m.system),
    ):
        page = client.get(url, HTTP_ACCEPT_LANGUAGE="en")
        assert page.status_code == 200
        assert b"Before 12:30 bids" in page.content
        assert b"Change no longer material" in page.content
        if "notificationdelivery" in url:
            assert b'name="_save"' not in page.content
        assert b'name="resend"' not in page.content
    m.publish(SALE + MINUTE, 45)
    plan = m.update(SALE + 5 * MINUTE, "plan")
    m.at(plan.scheduled_for + 2 * MINUTE)
    assert process_notification(plan.pk, plan.scheduled_for + 2 * MINUTE)
    latest, first = reminder_overview(m.schedule, PLAN, administrator=False).deliveries
    assert latest.late is None
    assert latest.recipients is None
    assert latest.recipient_count == 1
    assert first.id == row.predecessor_id


def test_an_update_at_a_regular_clock_never_fills_that_slot(morning: Morning) -> None:
    m = morning
    m.configure(NOW, times=("09:00", "11:30"))
    m.publish(NINE - HOUR)
    m.sent()
    changed = m.publish(SECOND_SLOT - 15 * MINUTE, 45)
    row = m.update(SECOND_SLOT - 15 * MINUTE)
    assert row.scheduled_for == SECOND_SLOT
    hold = restore_hold.hold_after_restore("recovery", SECOND_SLOT).hold
    assert any(
        line.strip() == f"{m.system.region.pk} {SECOND_SLOT.isoformat()}"
        for line in restore_hold.preview(hold, SECOND_SLOT, SECOND_SLOT)
    )
    impact = WithdrawalIssueImpact(
        plant=m.facts.plant, recorded_issue_id=changed.pk, target_date=TOMORROW
    )
    assert (
        live_issue_mail_statuses([impact], SECOND_SLOT - MINUTE)[changed.pk]
        == ImpactMailStatus.PENDING
    )
    restore_hold.lift(m.system.admin, hold.recovery, SECOND_SLOT - MINUTE, SECOND_SLOT)
    enqueue_due(SECOND_SLOT)
    regular = Delivery.objects.get(scheduled_for=SECOND_SLOT, gate="")
    assert regular.pk != row.pk
    assert process_notification(regular.pk, SECOND_SLOT)
    assert edition(regular) == "11:30"


def test_a_parked_update_never_changes_the_only_regular_edition(morning: Morning) -> None:
    m = morning
    row = m.change()
    m.publish(SLOT + MINUTE, 50)
    m.update(DUE)
    assert row.predecessor
    assert edition(row.predecessor) is None
