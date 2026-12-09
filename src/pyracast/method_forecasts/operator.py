from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from math import isfinite
from zoneinfo import ZoneInfo

from django.contrib.auth.models import User
from django.core.management.base import CommandError
from django.db import OperationalError, transaction
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _
from psycopg.errors import LockNotAvailable

from pyracast.accounts.authorization import is_platform_admin, require_platform_admin
from pyracast.accounts.models import Tenant
from pyracast.epias import TIMEZONE as MARKET_ZONE
from pyracast.errors import ConflictError, DomainError, ErrorCode
from pyracast.hosted_weather.models import HostedRun
from pyracast.hosted_weather.points import coordinate_decimal
from pyracast.plants.models import MountingType, Plant, PlantMethodFacts
from pyracast.plants.parameters import declaration
from pyracast.plants.production import plant_today, production_timezone
from pyracast.regions.models import Region, RegionStatus
from pyracast.update_clock import qualified_zone

from .inputs import recorded_in_cell

ALTITUDE_REQUIRED = _("Enter the altitude in metres.")
FORECAST_DETAILS_CHANGED = _(
    "This plant changed after you opened this page. Reload it to see the current details."
)


def operator(username: str) -> User:
    user = User.objects.filter(username=username).first()
    if user is None or not is_platform_admin(user):
        raise CommandError("An active platform administrator is required.", returncode=2)
    return user


def active_plant(plant_id: int) -> Plant:
    plant = Plant.objects.active().select_related("region").filter(pk=plant_id).first()
    if plant is None:
        raise CommandError(f"Active plant {plant_id} not found.", returncode=2)
    return plant


def _refuse(message: str) -> CommandError:
    return CommandError(message, returncode=2)


def require_market_zone(plant: Plant) -> None:
    if {plant.region.timezone, production_timezone(plant)} != {MARKET_ZONE.key}:
        raise _refuse(
            f"The day-ahead decision time is defined only for plants in {MARKET_ZONE.key}."
        )


def require_span(first: date, last: date, *, max_days: int) -> None:
    if first > last:
        raise _refuse("--from must not be after --to.")
    if (last - first).days + 1 > max_days:
        raise _refuse(f"The span must be between 1 and {max_days} days.")


def require_past_days(last: date, plant: Plant, now: datetime) -> None:
    if last >= plant_today(plant, now):
        raise _refuse("Choose days before today.")


@dataclass(frozen=True)
class ProposedFacts:
    revision: int
    altitude_m: float | None
    history_from: date
    altitude_recorded_here: bool


def tracking_at_approved_location(plant: Plant, region: Region) -> bool:
    configuration = plant.current_configuration
    return bool(
        configuration
        and region.status == RegionStatus.APPROVED
        and region.approved_revision == region.revision
        and configuration.region_revision == region.revision
        and configuration.mounting_type == MountingType.TRACKING
    )


def _cell(latitude: float, longitude: float) -> tuple[Decimal, Decimal]:
    return coordinate_decimal(latitude), coordinate_decimal(longitude)


def latest_recorded_facts(plant: Plant) -> PlantMethodFacts | None:
    return PlantMethodFacts.objects.filter(plant=plant).order_by("-revision").first()


def proposed_facts(plant: Plant, today: date) -> ProposedFacts:
    last = latest_recorded_facts(plant)
    region = plant.region
    altitude: float | None
    if last is not None and recorded_in_cell(last, region.latitude, region.longitude):
        return ProposedFacts(last.revision, last.altitude_m, last.history_from, True)
    latitude, longitude = _cell(region.latitude, region.longitude)
    altitude = (
        HostedRun.objects.filter(latitude=latitude, longitude=longitude)
        .order_by("fetched_at", "pk")
        .values_list("elevation_m", flat=True)
        .first()
    )
    if last is not None:
        return ProposedFacts(last.revision, altitude, last.history_from, False)
    record = declaration(plant)
    if record is None:
        raise DomainError(ErrorCode.CONFIGURATION_UNAVAILABLE)
    return ProposedFacts(
        0, altitude, max(record.production_start, today - timedelta(days=365)), False
    )


def store_facts(
    actor: User,
    plant: Plant,
    altitude_m: float,
    history_from: date,
    reason: str,
    *,
    expected_revision: int,
    region_revision: int,
) -> PlantMethodFacts:
    require_platform_admin(actor)
    if not isfinite(altitude_m) or not -12_000 <= altitude_m < 44_331:
        raise DomainError(ErrorCode.INVALID_REQUEST, ALTITUDE_REQUIRED, field="altitude_m")
    reason = reason.strip()
    if not reason:
        raise DomainError(
            ErrorCode.INVALID_REQUEST, _("Enter a reason for this revision."), field="reason"
        )
    try:
        with transaction.atomic():
            require_platform_admin(User.objects.select_for_update(no_key=True).get(pk=actor.pk))
            Tenant.objects.select_for_update(nowait=True).get(pk=plant.region.tenant_id)
            region = Region.objects.active().select_for_update(nowait=True).get(pk=plant.region_id)
            plant = (
                Plant.objects.select_for_update(nowait=True, of=("self",))
                .select_related("current_configuration")
                .get(pk=plant.pk, region=region)
            )
            if not qualified_zone(region.timezone):
                raise DomainError(
                    ErrorCode.INVALID_REQUEST,
                    _("Forecasts are not yet available for plants at this location."),
                )
            last = latest_recorded_facts(plant)
            revision = 0 if last is None else last.revision
            if revision != expected_revision or region.revision != region_revision:
                raise ConflictError(ErrorCode.CONFLICT, FORECAST_DETAILS_CHANGED)
            record = plant.current_configuration
            if record is None or not tracking_at_approved_location(plant, region):
                raise ConflictError(ErrorCode.CONFLICT, FORECAST_DETAILS_CHANGED)
            recorded_at = timezone.now()
            today = recorded_at.astimezone(ZoneInfo(region.timezone)).date()
            if not record.production_start <= history_from <= today:
                raise DomainError(
                    ErrorCode.INVALID_REQUEST,
                    gettext("Choose %(date)s or a later day, no later than today.")
                    % {"date": date_format(record.production_start, "j F Y")},
                    field="history_from",
                )
            return PlantMethodFacts.objects.create(
                plant=plant,
                revision=revision + 1,
                altitude_m=altitude_m,
                latitude=region.latitude,
                longitude=region.longitude,
                history_from=history_from,
                recorded_at=recorded_at,
                actor=actor,
                reason=reason,
            )
    except (Tenant.DoesNotExist, Region.DoesNotExist, Plant.DoesNotExist) as missing:
        raise DomainError(ErrorCode.NOT_FOUND, _("The plant is no longer active.")) from missing
    except OperationalError as error:
        if not isinstance(error.__cause__, LockNotAvailable):
            raise
        raise DomainError(ErrorCode.BUSY) from None
