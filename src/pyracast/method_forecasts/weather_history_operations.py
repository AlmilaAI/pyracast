from dataclasses import dataclass, replace
from datetime import datetime

from django.contrib.admin.models import CHANGE, LogEntry
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import transaction
from django.utils.translation import gettext as _

from pyracast.accounts.authorization import (
    Platform,
    WorkspaceAccess,
    authorize_change,
    lock_platform_operator,
)
from pyracast.errors import ConflictError, ErrorCode, ForbiddenError
from pyracast.hosted_weather.models import (
    HISTORY_MAX_MONTHLY_CALLS as HISTORY_MAX_MONTHLY_CALLS,
)
from pyracast.hosted_weather.models import (
    OPEN_WEATHER_HISTORY_STATUSES,
    WeatherHistoryHold,
    WeatherHistoryLoad,
    WeatherHistorySettings,
    WeatherHistoryStatus,
)
from pyracast.plants.models import Plant
from pyracast.regions.models import Region, approved_at_current_revision


def _locked_platform(access: WorkspaceAccess) -> Platform:
    if not isinstance(access, Platform):
        raise ForbiddenError(ErrorCode.PERMISSION_DENIED)
    operator = lock_platform_operator(access.user.pk)
    if operator is None:
        raise ForbiddenError(ErrorCode.PLATFORM_ADMIN_REQUIRED)
    return replace(access, user=operator)


def _validate_limit(field: str, value: object, maximum: int) -> None:
    if not isinstance(value, int) or isinstance(value, bool):
        raise ValidationError({field: ValidationError(_("Enter a whole number."), code="invalid")})
    try:
        MinValueValidator(1)(value)
        MaxValueValidator(maximum)(value)
    except ValidationError as error:
        raise ValidationError({field: error}) from error


type WeatherHistoryLimits = tuple[int, int]


@dataclass(frozen=True)
class WeatherHistoryLimitChange:
    previous: WeatherHistoryLimits
    current: WeatherHistoryLimits

    @property
    def changed(self) -> bool:
        return self.current != self.previous


def set_weather_history_limits(
    access: WorkspaceAccess,
    calls_per_load: int,
    calls_per_month: int,
    *,
    expected: WeatherHistoryLimits,
) -> WeatherHistoryLimitChange:
    with transaction.atomic():
        actor = _locked_platform(access).user
        _validate_limit("calls_per_month", calls_per_month, HISTORY_MAX_MONTHLY_CALLS)
        _validate_limit("calls_per_load", calls_per_load, calls_per_month)
        current = (calls_per_load, calls_per_month)
        settings, _created = WeatherHistorySettings.objects.select_for_update().get_or_create(pk=1)
        previous = (settings.calls_per_load, settings.calls_per_month)
        if current == previous:
            return WeatherHistoryLimitChange(previous, current)
        if previous != expected:
            raise ConflictError(
                ErrorCode.CONFLICT, _("The settings changed. Reload this page before saving.")
            )
        settings.calls_per_load, settings.calls_per_month = current
        settings.save(update_fields=("calls_per_load", "calls_per_month"))
        LogEntry.objects.create(
            user=actor,
            content_type=ContentType.objects.get_for_model(WeatherHistorySettings),
            object_id=str(settings.pk),
            object_repr="Weather history settings",
            action_flag=CHANGE,
            change_message=(
                f"Weather history call limits changed from {previous[0]} per load and "
                f"{previous[1]} per month to {current[0]} per load and {current[1]} per month."
            ),
        )
    return WeatherHistoryLimitChange(previous, current)


def retry_weather_history(
    access: WorkspaceAccess,
    tenant_id: int,
    plant_id: int,
    now: datetime,
    *,
    expected_access_refused: bool | None = None,
    load_id: int | None = None,
) -> bool:
    with transaction.atomic():
        platform = _locked_platform(access)
        authorize_change(platform, tenant_id)
        plant = Plant.objects.filter(region__tenant_id=tenant_id).only("region_id").get(pk=plant_id)
        region = (
            Region.objects.active()
            .filter(approved_at_current_revision(), pk=plant.region_id, tenant_id=tenant_id)
            .select_for_update()
            .first()
        )
        if region is None:
            return False
        plant = Plant.objects.select_for_update().get(pk=plant_id, region=region)
        load = (
            WeatherHistoryLoad.objects.select_for_update()
            .filter(
                plant=plant,
                region_revision=region.revision,
                status__in=OPEN_WEATHER_HISTORY_STATUSES,
            )
            .first()
        )
        if load is None or (load_id is not None and load.pk != load_id):
            return False
        hold, _created = WeatherHistoryHold.objects.select_for_update().get_or_create(pk=1)
        if expected_access_refused is not None and hold.access_refused != expected_access_refused:
            return False
        if hold.access_refused:
            reason = "service access refusal"
            hold.access_refused = False
            hold.save(update_fields=("access_refused",))
        elif load.status == WeatherHistoryStatus.STOPPED:
            reason = load.stop_reason
            load.status = WeatherHistoryStatus.QUEUED
            load.failures = 0
            load.stop_reason = ""
            load.next_attempt_at = now
            load.save(update_fields=("status", "failures", "stop_reason", "next_attempt_at"))
        else:
            return False
        LogEntry.objects.create(
            user=platform.user,
            content_type=ContentType.objects.get_for_model(Region),
            object_id=str(region.pk),
            object_repr=region.name,
            action_flag=CHANGE,
            change_message=f"Weather history load {load.pk}: cleared {reason}.",
        )
        return True
