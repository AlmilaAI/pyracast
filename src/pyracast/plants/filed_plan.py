import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from functools import partial
from typing import Literal

from django.contrib.auth.models import User
from django.db import transaction
from django.db.models import Max, QuerySet
from django.utils import timezone
from django.utils.translation import gettext

from pyracast.accounts.authorization import Member, authorize_change, own_membership
from pyracast.errors import ConflictError, DomainError, ErrorCode
from pyracast.local_time import local_day_bounds
from pyracast.plants.capacity import EARLIEST_PRODUCTION_START, in_force, plant_capacity
from pyracast.plants.forecasting import power_ceiling_mw
from pyracast.plants.history import CopiedProvenance, resolve_copied_figure_provenance
from pyracast.plants.method_outlook import OutageReplay
from pyracast.plants.models import (
    FiledPlanAction,
    FiledPlanConfirmation,
    FiledPlanConfirmationHour,
    FiledPlanKind,
    Plant,
    PlantConfiguration,
)
from pyracast.plants.plan_source import OfficialPlanRead, files_plan
from pyracast.plants.plant_export import MAX_AHEAD_DAYS
from pyracast.plants.production import plant_today
from pyracast.regions.delivery import last_shown_day
from pyracast.regions.models import Region

HOUR = timedelta(hours=1)
type Clock = Callable[[], datetime]
type Outcome = Literal["recorded", "revised", "retracted", "unchanged"]


@dataclass(frozen=True, slots=True)
class FiledHour:
    starts_at: datetime
    energy_mwh: Decimal

    @property
    def ends_at(self) -> datetime:
        return self.starts_at + HOUR


@dataclass(frozen=True, slots=True)
class CopiedFigure:
    forecast_id: int
    figure_stamp: str
    copied_at: datetime
    copied_from_trial: bool


@dataclass(frozen=True, slots=True)
class Declaration:
    hours: tuple[FiledHour, ...]
    declared_filed_at: datetime | None
    copied: CopiedFigure | None


@dataclass(frozen=True, slots=True)
class FiledPlanStatus:
    target_date: date
    latest: FiledPlanConfirmation | None
    hours: tuple[FiledHour, ...]
    outcome: Outcome | None = None

    @property
    def status(self) -> str:
        if self.latest is None:
            return "none"
        return "retracted" if self.latest.action == FiledPlanAction.RETRACTED else "confirmed"

    @property
    def revision(self) -> int:
        return self.latest.revision if self.latest else 0

    @property
    def copied_from_trial(self) -> bool:
        return self.latest is not None and self.latest.copied_from_trial

    @property
    def total_mwh(self) -> Decimal | None:
        return sum((hour.energy_mwh for hour in self.hours), Decimal(0)) if self.hours else None


class FiledPlanConflictError(ConflictError):
    def __init__(self, current: FiledPlanStatus) -> None:
        super().__init__(ErrorCode.FILED_PLAN_CONFLICT)
        self.current = current


def publish_filed_plan_availability(plant_id: int, *, clock: Clock | None = None) -> int:
    if not transaction.get_autocommit():
        return 0
    with transaction.atomic():
        if not Plant.objects.select_for_update().filter(pk=plant_id).exists():
            return 0
        history = FiledPlanConfirmation.objects.filter(plant_id=plant_id)
        pending = list(history.filter(available_at=None).order_by("id"))
        if not pending:
            return 0
        prior = history.aggregate(last=Max("available_at"))["last"]
        stamp = (clock or timezone.now)()
        if prior is not None:
            stamp = max(stamp, prior)
        for row in pending:
            stamp = max(stamp, row.recorded_at)
            row.available_at = stamp
        return FiledPlanConfirmation.objects.bulk_update(pending, ["available_at"])


def unpublished_filed_plans() -> QuerySet[FiledPlanConfirmation]:
    return FiledPlanConfirmation.objects.filter(available_at=None)


def reconcile_filed_plan_availability(*, clock: Clock | None = None, limit: int = 200) -> int:
    if not transaction.get_autocommit():
        return 0
    plants = (
        unpublished_filed_plans()
        .order_by("plant_id")
        .values_list("plant_id", flat=True)
        .distinct()[:limit]
    )
    return sum(publish_filed_plan_availability(pk, clock=clock) for pk in plants)


def active_filed_plan_confirmations(
    plant: Plant, first: date, last: date, *, known_by: datetime
) -> QuerySet[FiledPlanConfirmation]:
    # A withdrawal wins its day before filtering, so no earlier revision can reappear.
    winners = (
        FiledPlanConfirmation.objects.filter(
            plant=plant,
            filing_kind=FiledPlanKind.FIRST_KGUP,
            target_date__range=(first, last),
            available_at__lte=known_by,
        )
        .order_by("target_date", "-revision")
        .distinct("target_date")
    )
    return FiledPlanConfirmation.objects.filter(pk__in=winners.values("pk")).exclude(
        action=FiledPlanAction.RETRACTED
    )


def _check_eligibility(
    plant: Plant, configuration: PlantConfiguration, day: date, now: datetime
) -> None:
    last = plant_today(plant, now) + timedelta(days=MAX_AHEAD_DAYS)
    shown = last_shown_day(plant.region, now)
    if not EARLIEST_PRODUCTION_START <= day <= min(last, shown or last):
        raise DomainError(ErrorCode.DATE_OUT_OF_RANGE)
    latest = plant.regime_revisions.order_by("-revision").first()
    regime = latest.rows.filter(first_day__lte=day).last() if latest else None
    if (latest and regime is None) or not files_plan(configuration.timezone, regime):
        raise DomainError(
            ErrorCode.INVALID_REQUEST,
            gettext("This plant does not file a production plan for this day."),
            field="target_date",
        )


def filed_plan_status(plant: Plant, day: date) -> FiledPlanStatus:
    latest = (
        FiledPlanConfirmation.objects.filter(
            plant=plant, target_date=day, filing_kind=FiledPlanKind.FIRST_KGUP
        )
        .select_related("recorded_by")
        .order_by("-revision")
        .first()
    )
    hours = (
        tuple(
            FiledHour(row.starts_at, row.energy_mwh) for row in latest.hours.order_by("starts_at")
        )
        if latest and latest.hour_count
        else ()
    )
    return FiledPlanStatus(day, latest, hours)


def _validated_hours(
    plant: Plant, configuration: PlantConfiguration, day: date, data: Declaration, now: datetime
) -> tuple[FiledHour, ...]:
    start, end = local_day_bounds(day, configuration.timezone)
    if data.declared_filed_at is not None and data.declared_filed_at > min(start, now):
        raise DomainError(
            ErrorCode.INVALID_REQUEST,
            gettext("Enter a past filing time at or before the start of the delivery day."),
            field="declared_filed_at",
        )
    hours = tuple(sorted(data.hours, key=lambda hour: hour.starts_at))
    if [h.starts_at for h in hours] != [start + i * HOUR for i in range((end - start) // HOUR)]:
        raise DomainError(
            ErrorCode.INVALID_REQUEST,
            gettext("Enter one MWh value for every hour of the delivery day."),
            field="hours",
        )
    capacity = in_force(plant_capacity(plant)[1], day)
    maximum = (
        2 * Decimal(str(power_ceiling_mw(configuration, capacity))) if capacity else Decimal("1e6")
    )
    if any(h.energy_mwh > maximum for h in hours):
        raise DomainError(
            ErrorCode.INVALID_REQUEST,
            gettext(
                "An hourly value exceeds the plant's capacity. Check that you entered MWh, not kWh."
            ),
            field="hours",
        )
    return tuple(FiledHour(h.starts_at, h.energy_mwh + Decimal(0)) for h in hours)


def _digest(configuration: PlantConfiguration, hours: tuple[FiledHour, ...]) -> str:
    values = [
        (h.starts_at.astimezone(UTC).isoformat(), format(h.energy_mwh, "z.6f")) for h in hours
    ]
    content = json.dumps(
        [configuration.measurement_basis, configuration.eic, values], separators=(",", ":")
    )
    return hashlib.sha256(content.encode()).hexdigest()


def _outcome(
    current: FiledPlanStatus, expected: int | None, digest: str, declared_filed_at: datetime | None
) -> Outcome:
    revision = current.revision
    if current.latest is None:
        if digest and expected in (None, 0):
            return "recorded"
    elif current.latest.content_sha256 == digest:
        if (
            expected == revision
            and declared_filed_at is not None
            and declared_filed_at != current.latest.declared_filed_at
        ):
            return "revised"
        if expected in (revision - 1, revision) or (digest and expected is None):
            return "unchanged"
    elif current.status == "retracted" and expected in (None, revision):
        return "recorded"
    elif expected == revision:
        return "revised" if digest else "retracted"
    raise FiledPlanConflictError(current)


@transaction.atomic
def record_filed_plan(
    member: Member,
    tenant_id: int,
    region_id: int,
    plant_id: int,
    *,
    target_date: date,
    expected_revision: int | None,
    declaration: Declaration | None,
    official_plan_read: OfficialPlanRead | None = None,
    replay: OutageReplay | None = None,
    availability_clock: Clock | None = None,
) -> FiledPlanStatus:
    User.objects.select_for_update(no_key=True).get(pk=member.user.pk)
    actor = own_membership(authorize_change(member, tenant_id)).user
    region = Region.objects.active().select_for_update().get(pk=region_id, tenant_id=tenant_id)
    plant = Plant.objects.select_for_update().get(pk=plant_id, region=region)
    plant.region = region
    now = timezone.now()
    configuration = plant.current_configuration
    if configuration is None:
        raise DomainError(ErrorCode.CONFIGURATION_UNAVAILABLE)
    if declaration:
        _check_eligibility(plant, configuration, target_date, now)
    hours = (
        _validated_hours(plant, configuration, target_date, declaration, now) if declaration else ()
    )
    digest = _digest(configuration, hours) if hours else ""
    current = filed_plan_status(plant, target_date)
    declared_filed_at = declaration.declared_filed_at if declaration else None
    outcome = _outcome(current, expected_revision, digest, declared_filed_at)
    copied = declaration.copied if declaration else None
    provenance = CopiedProvenance()
    action = FiledPlanAction.ENTERED_VALUES if declaration else FiledPlanAction.RETRACTED
    if copied:
        action = FiledPlanAction.COPIED_FORECAST
        provenance = resolve_copied_figure_provenance(
            plant,
            target_date,
            forecast_id=copied.forecast_id,
            figure_stamp=copied.figure_stamp,
            copied_at=min(now, copied.copied_at),
            official_plan_read=official_plan_read,
            replay=replay,
        )
    if outcome == "unchanged":
        return FiledPlanStatus(target_date, current.latest, current.hours, outcome)
    row = FiledPlanConfirmation.objects.create(
        plant=plant,
        configuration=configuration,
        target_date=target_date,
        revision=current.revision + 1,
        supersedes=current.latest,
        action=action,
        measurement_basis=configuration.measurement_basis,
        plant_eic=configuration.eic,
        declared_filed_at=declared_filed_at,
        recorded_at=now,
        recorded_by=actor,
        hour_count=len(hours),
        content_sha256=digest,
        method_issue_id=provenance.issue_id,
        method_issue_version_id=provenance.version_id,
        incident_revision_ids=list(provenance.incident_revision_ids),
        figure_stamp=copied.figure_stamp if copied else "",
        copied_from_trial=copied.copied_from_trial if copied else False,
    )
    FiledPlanConfirmationHour.objects.bulk_create(
        [
            FiledPlanConfirmationHour(
                confirmation=row, starts_at=h.starts_at, energy_mwh=h.energy_mwh
            )
            for h in hours
        ]
    )
    transaction.on_commit(
        partial(publish_filed_plan_availability, plant.pk, clock=availability_clock), robust=True
    )
    return FiledPlanStatus(target_date, row, hours, outcome)
