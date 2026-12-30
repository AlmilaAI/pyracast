from copy import deepcopy
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

import pytest
from django.db.models import F
from django.utils import timezone

from pyracast.accounts.authorization import Member
from pyracast.background.clock import Clock
from pyracast.incidents.models import IncidentRevision, PlantIncident
from pyracast.incidents.operations import finish_incident, save_incident
from pyracast.local_time import local_day_bounds
from pyracast.notifications.jobs import process_notification
from pyracast.notifications.models import NotificationDelivery as Delivery
from pyracast.notifications.models import RecipientRole, ReminderSchedule
from pyracast.notifications.operations import AddressChoice
from pyracast.notifications.scheduler import enqueue_due
from pyracast.plants.capacity import Row, Values
from pyracast.plants.models import (
    ForecastUpdateState,
    IssueVersionReason,
    LicenceKind,
    MethodIssue,
    MethodIssueVersion,
    Plant,
    PlantMethodFacts,
    SellerKind,
)
from pyracast.plants.operations import create_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.plants.regime import InitialRegime
from pyracast.update_clock import morning_of
from tests.support.domain import NOW, System, make_system
from tests.support.forecast_replay import HOUR
from tests.support.invariants import stored_again
from tests.support.method_email import TODAY, TOMORROW, finished_morning, issue
from tests.support.method_email import local_mail as local_mail
from tests.support.method_issues import HISTORY_FROM, enroll
from tests.support.notifications import SLOT, confirmed_save
from tests.support.prepared_rows import prepared

YESTERDAY = TODAY - timedelta(days=1)
MINUTE = timedelta(minutes=1)
SECOND = timedelta(seconds=1)
CHANGE = SLOT + HOUR
DUE = CHANGE + 15 * MINUTE
SALE = CHANGE + 145 * MINUTE
PLAN = SALE + 3 * HOUR
NOON = CHANGE + 2 * HOUR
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
        addresses: tuple[str, ...] = (ALICE,),
        enabled: bool = True,
        language: str = "en",
        visible: bool = False,
        **choices: Any,
    ) -> None:
        self.at(at)
        self.schedule = mail_schedule(
            self.system,
            at,
            addresses=addresses,
            enabled=enabled,
            language=language,
            visible=visible,
            **choices,
        )

    def publish(
        self,
        at: datetime,
        power: float = 50,
        *,
        hours: tuple[float, float] | None = None,
        partial: bool = False,
        quarters: bool = False,
        first_hour: int = 9,
    ) -> MethodIssue:
        row = issue(
            self.facts,
            TOMORROW,
            at,
            power,
            reference=morning_of(at),
            daylight_hours=(first_hour, first_hour + 2),
            zone=self.system.region.timezone,
        )
        if hours is None and not partial and not quarters:
            return row
        assert row.payloads
        assert row.steps
        payload = row.payloads["60"]
        first, second = hours or (power, power)
        for index, value in enumerate((first, second), first_hour):
            payload["intervals"][index]["energy_mwh"] = value
            row.steps[index]["power_mw"] = value
        total = round(first + second, 8)
        payload.update(energy_mwh=total)
        payload["daylight"].update(energy_mwh=total)
        if partial:
            payload["intervals"][first_hour + 1].update(energy_mwh=None, complete=False)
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

    def regular(self, at: datetime = SLOT) -> Delivery:
        self.at(at)
        ids = enqueue_due(at)
        return Delivery.objects.get(pk__in=ids, schedule=self.schedule, scheduled_for=at)

    def sent(self, at: datetime = SLOT) -> Delivery:
        row = self.regular(at)
        assert process_notification(row.pk, at)
        row.refresh_from_db()
        assert row.status == "sent"
        return row

    def change(self, *, at: datetime = CHANGE) -> Delivery:
        self.publish(SLOT - HOUR)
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
        since: date | datetime = TODAY,
        until: datetime | None = None,
        kind: str = "grid",
    ) -> PlantIncident:
        self.at(at)
        return save_incident(
            Member(self.system.member),
            self.system.tenant.pk,
            self.system.region.pk,
            self.facts.plant_id,
            kind=kind,
            title=title,
            notes="Private notes",
            starts_at=since
            if isinstance(since, datetime)
            else local_day_bounds(since, "Europe/Istanbul")[0],
            ends_at=until,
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


def mail_schedule(
    system: System,
    at: datetime,
    *,
    addresses: tuple[str, ...] = (ALICE,),
    enabled: bool = True,
    language: str = "en",
    visible: bool = False,
    **choices: Any,
) -> ReminderSchedule:
    return confirmed_save(
        system.member,
        system.tenant.pk,
        system.region.pk,
        enabled=enabled,
        language=language,
        now=at,
        recipients=list(addresses),
        hide_recipients=not visible,
        address_roles=tuple(
            AddressChoice(
                address, RecipientRole.TO if address == ALICE else RecipientRole.BCC, frozenset()
            )
            for address in addresses
        )
        if visible
        else (),
        **choices,
    )


def mail_plant(monkeypatch: pytest.MonkeyPatch, *, small: bool = False, label: str = "") -> Morning:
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
    finished_morning(plant)
    return Morning(system, facts, mail_schedule(system, NOW), monkeypatch)


@pytest.fixture
def morning(monkeypatch: pytest.MonkeyPatch) -> Morning:
    def build() -> tuple[System, PlantMethodFacts, ReminderSchedule]:
        scenario = mail_plant(monkeypatch)
        return scenario.system, scenario.facts, scenario.schedule

    stored = prepared("a plant with a mail schedule", build)
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    monkeypatch.setattr(Clock, "elapsed", lambda self: 0.0)
    return Morning(*stored, monkeypatch)


def lowered_version(
    row: MethodIssue,
    at: datetime,
    number: int = 1,
    *,
    outages: tuple[PlantIncident, ...] = (),
    reason: str = IssueVersionReason.CAPACITY_RECORD,
) -> MethodIssueVersion:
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
        incident_revision_ids=list(
            IncidentRevision.objects.filter(incident__in=outages, revision=F("incident__revision"))
            .order_by("pk")
            .values_list("pk", flat=True)
        ),
        reason=reason,
        calculated_at=at - SECOND,
        committed_at=at,
        inputs=row.inputs,
        diagnostics=row.diagnostics,
        payloads=payloads,
        steps=row.steps,
        stages=row.stages,
    )


def worked_into(row: MethodIssue, outage: PlantIncident) -> MethodIssue:
    """The forecast as calculated with the outage's latest record, with nothing left to do."""
    pinned = [outage.revisions.latest("revision").pk]
    Plant.objects.filter(pk=row.plant_id).update(forecast_updates_dirty_since=None)
    ForecastUpdateState.objects.filter(plant_id=row.plant_id).delete()
    return stored_again(row, inputs={**row.inputs, "incident_revision_ids": pinned})


def on_record_days(row: MethodIssue, days: int) -> MethodIssue:
    return stored_again(row, version="open-blend-v6", diagnostics={"method": {"record_days": days}})
