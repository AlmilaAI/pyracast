from datetime import date, datetime, timedelta
from typing import Any

import pytest
from django.contrib.auth.models import User
from django.utils import timezone

from pyracast.accounts.authorization import Member
from pyracast.incidents.capacity_in_service import partial_outages
from pyracast.incidents.capacity_timeline import capacity_timeline
from pyracast.incidents.evidence import select_incidents
from pyracast.incidents.models import PlantIncident
from pyracast.incidents.operations import create_incident
from pyracast.local_time import local_day_bounds
from pyracast.notifications.mail import render_message
from pyracast.notifications.models import NotificationDelivery, ReminderSchedule
from pyracast.notifications.preparation import compose
from pyracast.plants.capacity import Row, capacity_rows, latest_capacity
from tests.support.method_issues import HISTORY_FROM, enrol_capacity
from tests.support.series_reads import SeriesReads

ZONE = "Europe/Istanbul"
DAY = timedelta(days=1)
STATIONS = 28
# 11:00 at the plant: the offer still closes at 12:30.
TODAY = date(2026, 12, 25)
ELEVEN = datetime.fromisoformat("2026-12-25T11:00:00+03:00")


def midnight(day: date) -> datetime:
    return local_day_bounds(day, ZONE)[0]


@pytest.fixture(name="plant_day")
def plant_day_fixture(series_reads: SeriesReads, monkeypatch: pytest.MonkeyPatch) -> SeriesReads:
    read = series_reads
    monkeypatch.setattr(timezone, "now", lambda: ELEVEN)
    read.client.force_login(read.system.member)
    enrol_capacity(
        read.plant,
        read.system.admin,
        ELEVEN - 60 * DAY,
        (Row(1, HISTORY_FROM, 100, 130.48, STATIONS),),
    )
    return read


def scope(read: SeriesReads, actor: User | None = None) -> tuple[Member, int, int, int]:
    return (
        Member(actor or read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
    )


def out(read: SeriesReads, day: date, *stations: int, **values: Any) -> PlantIncident:
    return create_incident(
        *scope(read),
        **{
            "kind": "inverter",
            "title": "",
            "notes": "Spare board ordered.",
            "starts_at": midnight(day),
            "ends_at": None,
            "effect": "stations_out",
            "stations_out": list(stations),
            "available_dc_mw": None,
            **values,
        },
    )


def stations_out(read: SeriesReads, day: date) -> set[int]:
    capacity = latest_capacity(read.plant.pk)
    assert capacity is not None
    recorded = select_incidents(
        read.plant.pk, midnight(day - DAY), midnight(day + 2 * DAY), timezone.now()
    )
    timeline = capacity_timeline(capacity_rows(capacity), partial_outages(recorded), ZONE)
    return set(timeline.on(day).stations_out)


def resolve(read: SeriesReads, row: PlantIncident, back_at: date | datetime, **body: Any) -> Any:
    moment = back_at if isinstance(back_at, datetime) else midnight(back_at)
    return read.client.post(
        read.path(f"outages/{row.pk}/resolve"),
        {"expected_revision": row.revision, "ends_at": moment.isoformat(), **body},
        content_type="application/json",
    )


def mail_text(read: SeriesReads, at: datetime) -> str:
    """The Turkish mail sent then."""
    schedule, _ = ReminderSchedule.objects.get_or_create(
        region=read.system.region, defaults={"effective_from": at - DAY}
    )
    delivery = NotificationDelivery(
        schedule=schedule,
        scheduled_for=at,
        preparation_deadline=at + timedelta(minutes=1),
        language="tr",
    )
    context = compose(delivery, at).context
    return str(render_message(delivery, context, prepared_at=at, stale=False).body)


def mail_line(read: SeriesReads, at: datetime) -> str:
    """What that mail says about the stations in service."""
    return next((line for line in mail_text(read, at).splitlines() if "istasyon" in line), "")
