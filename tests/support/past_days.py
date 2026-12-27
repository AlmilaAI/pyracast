"""A plant with three qualifying past days, and what a person corrects in its records."""

from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from django.conf import LazySettings
from django.db.models import QuerySet
from django.utils import timezone

from pyracast.accounts.authorization import Member as Operator
from pyracast.forecast_method.contract import Member
from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts.models import RetrospectiveRequest, RetrospectiveUnit
from pyracast.method_forecasts.retrospective import day_ahead_slot
from pyracast.method_forecasts.retrospective_runtime import deliver_retrospective_unit
from pyracast.notifications.models import NotificationDelivery, ReminderSchedule
from pyracast.orchestration.reconcile import reconcile
from pyracast.plants.capacity import capacity_rows
from pyracast.plants.models import (
    MeasurementBasis,
    MethodIssue,
    MethodIssueOrigin,
    ProductionImportJob,
    ProductionObservation,
)
from pyracast.plants.operations import revise_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.plants.production_changes import ProductionChange, change_production
from pyracast.regions.models import Region
from pyracast.shared_correction.centre_version import OPEN_BLEND_V7
from tests.support.centre_weather import keep_point_history_gaps
from tests.support.method_issues import (
    capacity_of,
    count_stations,
    enrol_capacity,
    fake_version,
    recorded_access,
)
from tests.support.morning import DAY as STEP
from tests.support.morning import HOUR, Morning
from tests.support.retrospective import NOW, held_issue, held_run, retrospective_plant
from tests.support.weather_loads import weather_feed

LAST = date(2026, 12, 1)
QUALIFYING = [LAST, LAST - STEP, LAST - 2 * STEP]
# The sixtieth day with production is the day before the first qualifying day.
PRODUCTION_FROM = QUALIFYING[-1] - 60 * STEP
OLDER_MORNING = timedelta(hours=1, minutes=10)


@pytest.fixture
def site(monkeypatch: pytest.MonkeyPatch, settings: LazySettings) -> Morning:
    system, plant, facts = retrospective_plant(monkeypatch)
    count_stations(plant, system.admin, NOW)
    scenario = Morning(system, plant, facts, monkeypatch, now=NOW + STEP)
    monkeypatch.setattr(timezone, "now", lambda: scenario.now)
    recorded_access(monkeypatch, settings)
    scenario.transport()
    fake_version(monkeypatch)
    for day in (*QUALIFYING, QUALIFYING[-1] - STEP):
        for member in (Member.ICON_GLOBAL, Member.GFS):
            held_run(
                datetime.combine(day - STEP, datetime.min.time(), UTC),
                fetched_at=NOW,
                member=member,
            )
    return scenario


def weather_arrives(site: Morning) -> None:
    weather_feed(site.plant, entry_complete_at=NOW, recent_entry_complete_at=NOW)
    keep_point_history_gaps(site.plant.region.latitude, site.plant.region.longitude, site.now)


def production_arrives(site: Morning, first: date = PRODUCTION_FROM, last: date = LAST) -> None:
    for offset in range((last - first).days):
        site.meter_day(first + offset * STEP)


def planned_days(site: Morning) -> list[date]:
    reconcile(site.now)
    request = RetrospectiveRequest.objects.get(plant=site.plant, status="open")
    assert (request.origin, request.actor_id) == ("automatic", None)
    return list(
        request.units.filter(status="pending")
        .order_by("-target_date")
        .values_list("target_date", flat=True)
    )


def plans_nothing(site: Morning) -> None:
    before = RetrospectiveRequest.objects.count()
    for _ in range(2):
        reconcile(site.now)
    assert RetrospectiveRequest.objects.count() == before


def deliver(site: Morning) -> list[tuple[date, str, str]]:
    units = RetrospectiveUnit.objects.filter(request__plant=site.plant, status="pending")
    ids = list(units.order_by("-target_date").values_list("pk", flat=True))
    for unit in ids:
        deliver_retrospective_unit(unit)
    return list(
        RetrospectiveUnit.objects.filter(pk__in=ids)
        .order_by("-target_date")
        .values_list("target_date", "outcome", "reason")
    )


def estimated_days(site: Morning) -> list[date]:
    return list(
        MethodIssue.objects.filter(plant=site.plant, origin=MethodIssueOrigin.RETROSPECTIVE)
        .order_by("-target_date")
        .values_list("target_date", flat=True)
    )


def estimated_at_an_older_morning_time(site: Morning, day: date) -> MethodIssue:
    return held_issue(
        site.facts,
        day=day,
        slot=day_ahead_slot(day).slot_at + OLDER_MORNING,
        issued_at=site.now,
        version=OPEN_BLEND_V7,
    )


def confirmed_upload(site: Morning, status: str) -> ProductionImportJob:
    configuration = site.plant.current_configuration
    assert configuration is not None
    lease = (
        {"lease_token": uuid4(), "lease_expires_at": site.now + HOUR} if status == "writing" else {}
    )
    return ProductionImportJob.objects.create(
        plant=site.plant,
        configuration=configuration,
        actor=site.system.member,
        measurement_basis=configuration.measurement_basis,
        code_run=configuration.code_run,
        capacity_revision=capacity_of(site.plant).revision,
        file_name="meter.csv",
        file_sha256="f" * 64,
        file_size=10,
        file_format="csv",
        status=status,
        cutoff_at=site.now,
        available_at=site.now + HOUR,
        expires_at=site.now + STEP,
        **lease,
    )


def upload_saved(site: Morning, upload: ProductionImportJob) -> None:
    ProductionImportJob.objects.filter(pk=upload.pk).update(
        status="succeeded", finished_at=site.now, lease_token=None, lease_expires_at=None
    )


def readings(site: Morning, day: date) -> QuerySet[ProductionObservation]:
    start, end = local_day_bounds(day, site.system.region.timezone)
    return ProductionObservation.objects.filter(
        plant=site.plant, is_current=True, starts_at__gte=start, starts_at__lt=end
    )


def correct(site: Morning, day: date, energy: int) -> None:
    configuration = site.plant.current_configuration
    assert configuration is not None
    change_production(
        Operator(site.system.member),
        site.system.tenant.pk,
        site.system.region.pk,
        site.plant.pk,
        configuration_id=configuration.pk,
        unit="MWh",
        changes=[
            ProductionChange(
                row.starts_at, row.ends_at, row.pk, "set", Decimal(energy), source=row.source
            )
            for row in readings(site, day)
        ],
    )


def correct_meter_point(site: Morning) -> None:
    configuration = site.plant.current_configuration
    assert configuration is not None
    revise_plant(
        Operator(site.system.member),
        site.system.tenant.pk,
        site.system.region.pk,
        site.plant.pk,
        PlantParameters(
            name=site.plant.name,
            production_start=configuration.production_start,
            measurement_basis=MeasurementBasis.AC_GENERATION,
        ),
    )
    site.plant.refresh_from_db()


def inverters_at_the_export_limit(site: Morning) -> None:
    rows = capacity_rows(capacity_of(site.plant))
    enrol_capacity(
        site.plant,
        site.system.admin,
        site.now,
        tuple(replace(row, inverter_capacity_mw=row.export_limit_mw) for row in rows),
    )


def sent_mail(
    region: Region,
    since: datetime,
    day: date,
    *,
    today: MethodIssue | None = None,
    tomorrow: MethodIssue | None = None,
    status: str = "sent",
) -> NotificationDelivery:
    schedule, _ = ReminderSchedule.objects.get_or_create(
        region=region, defaults={"effective_from": since}
    )
    at = datetime.combine(day, time(6), UTC)
    return NotificationDelivery.objects.create(
        schedule=schedule,
        scheduled_for=at,
        available_at=at,
        region_revision=region.revision,
        preparation_deadline=at + HOUR,
        status=status,
        sent_at=at if status == "sent" else None,
        transmit_started_at=at,
        prepared_at=at,
        forecast_kind="current",
        forecast_complete=True,
        today_issue=today,
        today_overlay_revision_ids=None if today is None else [],
        today_served_minutes=None if today is None else 60,
        today_update_status="" if today is None else "failed",
        method_issue=tomorrow,
        tomorrow_overlay_revision_ids=None if tomorrow is None else [],
        tomorrow_served_minutes=None if tomorrow is None else 60,
        tomorrow_update_status="" if tomorrow is None else "failed",
    )
