import json
import socket
from datetime import date, datetime, timedelta
from os import PathLike
from pathlib import Path
from typing import TYPE_CHECKING
from zipfile import ZipFile, ZipInfo

import pytest
from django.conf import LazySettings
from django.db import transaction
from openpyxl.writer import excel

from pyracast.accounts.authorization import Member
from pyracast.irradiance import local_day_bounds
from pyracast.notifications.models import NotificationDelivery
from pyracast.plants.capacity import Values
from pyracast.plants.models import (
    ForecastSeries,
    MethodIssue,
    MethodIssueOrigin,
    Plant,
    PlantMethodFacts,
)
from pyracast.plants.operations import create_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.update_clock import morning_of
from tests.support.domain import NOW, System, plant_today
from tests.support.hosted_weather import refuse_socket
from tests.support.method_issues import capacity_of, enroll
from tests.support.notification_report_data import report_delivery
from tests.support.notifications import LOCAL_MAIL, SLOT, candidates, freeze, prepare_without_wait

if TYPE_CHECKING:
    from _typeshed import SizedBuffer

METHOD = ForecastSeries.OPEN_BLEND_V2
TODAY = SLOT.date()
TOMORROW = TODAY + timedelta(days=1)
HOUR = timedelta(hours=1)
SENDS = (SLOT - HOUR, SLOT)
MORNING = morning_of(SLOT)
UPDATE_LEAD = timedelta(minutes=10)


@pytest.fixture(autouse=True)
def local_mail(monkeypatch: pytest.MonkeyPatch, settings: LazySettings) -> None:
    monkeypatch.setattr(socket.socket, "connect", refuse_socket)
    settings.MAILERS = LOCAL_MAIL


@pytest.fixture
def method_email(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[System, Plant, NotificationDelivery, PlantMethodFacts]:
    system, plant, delivery = report_delivery(monkeypatch)
    return system, plant, delivery, enroll(system, plant, monkeypatch, at=NOW)


def enroll_reminder(
    system: System,
    monkeypatch: pytest.MonkeyPatch,
    *,
    name: str = "Site",
    at: datetime | None = None,
) -> PlantMethodFacts:
    monkeypatch.setattr("django.utils.timezone.now", lambda: NOW)
    plant = create_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(production_start=plant_today(), name=name),
        Values(100, 130, mounting_type="fixed"),
    )
    return (
        enroll(system, plant, monkeypatch)
        if at is None
        else enroll(system, plant, monkeypatch, at=at)
    )


def issue(
    facts: PlantMethodFacts,
    day: date,
    slot: datetime,
    power: float,
    *,
    delay: timedelta = timedelta(),
    mode: str = "paid",
    status: str = "issued",
    origin: MethodIssueOrigin = MethodIssueOrigin.LIVE,
    continuous_daylight: bool = False,
    polar_night: bool = False,
    cutoff_at: datetime | None = None,
    reference: datetime | None = None,
    stages: dict[str, object] | None = None,
) -> MethodIssue:
    start, end = local_day_bounds(day, "Europe/Istanbul")
    daylight_start = start if continuous_daylight else start + 9 * HOUR
    daylight_end = end if continuous_daylight else daylight_start + 2 * HOUR
    daylight_status = "polar_day" if continuous_daylight else "normal"
    if polar_night:
        daylight_end = daylight_start
        daylight_status = "polar_night"
    energy = ((daylight_end - daylight_start) / HOUR) * power
    rows = []
    steps = []
    for offset in range(24):
        left = start + offset * HOUR
        right = left + HOUR
        value = power if daylight_start <= left < daylight_end else 0.0
        step = {"start": left.isoformat(), "end": right.isoformat()}
        steps.append({**step, "power_mw": value, "source": "blend"})
        rows.append({**step, "energy_mwh": value, "complete": True})
    window = {"start": daylight_start.isoformat(), "end": daylight_end.isoformat()}
    normal = {
        "intervals": rows,
        "resolution_minutes": 60,
        "complete": True,
        "energy_mwh": energy,
        "daylight": {
            "windows": [] if polar_night else [window],
            "complete": not polar_night,
            "energy_mwh": None if polar_night else energy,
            "coverage_fraction": None if polar_night else 1.0,
            "status": daylight_status,
            "sunrise": None if continuous_daylight or polar_night else window["start"],
            "sunset": None if continuous_daylight or polar_night else window["end"],
        },
        "provenance": {"series": METHOD.value},
        "limit_mw": 100.0,
        "factor": 1.0,
        "configuration": {},
        "model_version": METHOD.value,
        "quality_flags": [],
    }
    return MethodIssue.objects.create(
        plant_id=facts.plant_id,
        capacity=capacity_of(facts.plant),
        facts=facts,
        configuration_id=facts.plant.current_configuration_id,
        target_date=day,
        slot_at=slot,
        reference_at=slot if reference is None else reference,
        issued_at=slot + delay,
        cutoff_at=cutoff_at if cutoff_at is not None else start + 16 * HOUR,
        version=METHOD,
        mode=mode,
        status=status,
        origin=origin,
        payloads={"60": normal} if status == "issued" else None,
        outage_scenarios={} if status == "issued" else None,
        steps=steps if status == "issued" else None,
        inputs={
            "site": {
                "latitude": float(facts.latitude),
                "longitude": float(facts.longitude),
                "timezone": "Europe/Istanbul",
            },
            "as_of": (slot + delay).isoformat(),
            "weather_ids": [],
            "meter_snapshot_ids": [],
        },
        **({"stages": stages} if stages is not None else {}),
    )


class WorkbookZip(ZipFile):
    def writestr(
        self,
        zinfo_or_arcname: ZipInfo | str,
        data: str | SizedBuffer,
        compress_type: int | None = None,
        compresslevel: int | None = None,
    ) -> None:
        member = (
            ZipInfo(zinfo_or_arcname) if isinstance(zinfo_or_arcname, str) else zinfo_or_arcname
        )
        member.date_time = (2026, 11, 10, 7, 0, 0)
        super().writestr(member, data, compress_type, compresslevel)

    def write(
        self,
        filename: str | PathLike[str],
        arcname: str | PathLike[str] | None = None,
        compress_type: int | None = None,
        compresslevel: int | None = None,
    ) -> None:
        self.writestr(
            ZipInfo.from_file(filename, arcname),
            Path(filename).read_bytes(),
            compress_type,
            compresslevel,
        )


@pytest.fixture
def stable_workbook(monkeypatch: pytest.MonkeyPatch) -> None:
    write_data = excel.ExcelWriter.write_data

    def write(writer: excel.ExcelWriter) -> None:
        writer.workbook.properties.created = SLOT.replace(tzinfo=None)
        writer.workbook.properties.modified = SLOT.replace(tzinfo=None)
        write_data(writer)

    monkeypatch.setattr(excel, "ZipFile", WorkbookZip)
    monkeypatch.setattr(excel.ExcelWriter, "write_data", write)


def prepared_message(delivery_id: int, now: datetime = SLOT) -> bytes:
    with transaction.atomic():
        delivery = NotificationDelivery.objects.get(pk=delivery_id)
        assert delivery.prepared_message is None
        prepare_without_wait(delivery, now)
        payload = NotificationDelivery.objects.values_list("prepared_message", flat=True).get(
            pk=delivery_id
        )
        assert payload is not None
        message = json.dumps(payload, sort_keys=True).encode()
        transaction.set_rollback(True)
    return message


def morning_sends(
    system: System, delivery: NotificationDelivery
) -> tuple[NotificationDelivery, NotificationDelivery]:
    schedule = delivery.schedule
    schedule.times = ["09:00", "10:00"]
    schedule.save(update_fields=("times",))
    early = NotificationDelivery.objects.create(
        region_revision=system.binding.region_revision,
        schedule=schedule,
        language=delivery.language,
        scheduled_for=SENDS[0],
        available_at=SENDS[0],
        preparation_deadline=SENDS[0] + timedelta(minutes=15),
    )
    freeze(early, candidates(delivery))
    early.refresh_from_db()
    return early, delivery
