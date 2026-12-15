from dataclasses import dataclass, replace
from datetime import datetime

from django.contrib.admin.models import CHANGE, LogEntry
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.translation import gettext as _

from pyracast.accounts.authorization import (
    Platform,
    WorkspaceAccess,
    lock_platform_operator,
)
from pyracast.errors import ConflictError, ErrorCode, ForbiddenError
from pyracast.hosted_weather.models import (
    HISTORY_MAX_MONTHLY_CALLS as HISTORY_MAX_MONTHLY_CALLS,
)
from pyracast.hosted_weather.models import (
    WeatherFeed,
    WeatherFeedStatus,
    WeatherHistoryHold,
    WeatherHistorySettings,
    WeatherPointRepairAllowance,
    WeatherPointSpend,
)

from .weather_feeds import active_feeds, current_point_feeds, point_fields
from .weather_history_spending import month_start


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


type WeatherHistoryLimits = tuple[int, int, int]


@dataclass(frozen=True)
class WeatherHistoryLimitChange:
    previous: WeatherHistoryLimits
    current: WeatherHistoryLimits

    @property
    def changed(self) -> bool:
        return self.current != self.previous


def _unlock_capped_work(now: datetime, entry: int, repair: int) -> None:
    month = month_start(now)
    capped = list(
        active_feeds()
        .select_for_update()
        .filter(Q(entry_limit_reached=True) | Q(repair_limit_month=month))
        .order_by("pk")
    )
    changed = []
    for feed in sorted(capped, key=lambda f: (f.latitude, f.longitude)):
        point = point_fields(feed)
        resume_entry = (
            feed.entry_limit_reached
            and WeatherPointSpend.objects.select_for_update().get(**point).entry_calls < entry
        )
        resume_repair = (
            feed.repair_limit_month == month
            and not WeatherPointRepairAllowance.objects.select_for_update()
            .filter(**point, month=month, calls__gte=repair)
            .exists()
        )
        if not (resume_entry or resume_repair):
            continue
        if resume_entry:
            feed.entry_limit_reached = False
        if resume_repair:
            feed.repair_limit_month = None
        if feed.status != WeatherFeedStatus.STOPPED:
            urgent = (
                feed.next_work_at and feed.next_work_at <= now and feed.next_work_tier == 0
            ) or (resume_entry and not feed.recent_entry_complete_at)
            feed.next_work_at = min(feed.next_work_at or now, now)
            feed.next_work_tier = 0 if urgent else 1
        changed.append(feed)
    if changed:
        WeatherFeed.objects.bulk_update(
            changed, ["entry_limit_reached", "repair_limit_month", "next_work_at", "next_work_tier"]
        )


def set_weather_history_limits(
    access: WorkspaceAccess,
    calls_per_point_entry: int,
    calls_per_point_repair_month: int,
    calls_per_month: int,
    *,
    expected: WeatherHistoryLimits,
) -> WeatherHistoryLimitChange:
    with transaction.atomic():
        actor = _locked_platform(access).user
        _validate_limit("calls_per_month", calls_per_month, HISTORY_MAX_MONTHLY_CALLS)
        _validate_limit("calls_per_point_entry", calls_per_point_entry, calls_per_month)
        _validate_limit(
            "calls_per_point_repair_month", calls_per_point_repair_month, calls_per_month
        )
        current = (calls_per_point_entry, calls_per_point_repair_month, calls_per_month)
        if calls_per_point_entry > expected[0] or calls_per_point_repair_month > expected[1]:
            _unlock_capped_work(timezone.now(), calls_per_point_entry, calls_per_point_repair_month)
        settings, _created = WeatherHistorySettings.objects.select_for_update().get_or_create(pk=1)
        previous = (
            settings.calls_per_point_entry,
            settings.calls_per_point_repair_month,
            settings.calls_per_month,
        )
        if current == previous:
            return WeatherHistoryLimitChange(previous, current)
        if previous != expected:
            raise ConflictError(
                ErrorCode.CONFLICT, _("The settings changed. Reload this page before saving.")
            )
        (
            settings.calls_per_point_entry,
            settings.calls_per_point_repair_month,
            settings.calls_per_month,
        ) = current
        settings.save(
            update_fields=(
                "calls_per_point_entry",
                "calls_per_point_repair_month",
                "calls_per_month",
            )
        )
        LogEntry.objects.create(
            user=actor,
            content_type=ContentType.objects.get_for_model(WeatherHistorySettings),
            object_id=str(settings.pk),
            object_repr="Weather history settings",
            action_flag=CHANGE,
            change_message=(
                f"Weather call limits (initial, repairs, monthly) changed "
                f"from {previous} to {current}."
            ),
        )
    return WeatherHistoryLimitChange(previous, current)


@transaction.atomic
def retry_weather_access(
    access: WorkspaceAccess, *, expected_generation: int, now: datetime
) -> bool:
    actor = _locked_platform(access).user
    hold = (
        WeatherHistoryHold.objects.select_for_update()
        .filter(pk=1, access_refused=True, refusal_generation=expected_generation)
        .first()
    )
    if not hold:
        return False
    hold.access_refused = False
    hold.access_refused_at = None
    hold.save(update_fields=("access_refused", "access_refused_at"))
    LogEntry.objects.create(
        user=actor,
        content_type=ContentType.objects.get_for_model(hold),
        object_id=str(hold.pk),
        object_repr="Weather service access",
        action_flag=CHANGE,
        change_message=f"Cleared refusal {expected_generation} at {now.isoformat()}.",
    )
    return True


@transaction.atomic
def retry_weather_feed(
    access: WorkspaceAccess, feed_id: int, *, expected_generation: int, now: datetime
) -> bool:
    actor = _locked_platform(access).user
    feed = (
        WeatherFeed.objects.select_for_update()
        .filter(pk=feed_id, status=WeatherFeedStatus.STOPPED, stop_generation=expected_generation)
        .first()
    )
    # Rollover may have inserted a successor while we waited for the old row.
    if not feed or not current_point_feeds().filter(pk=feed.pk).exists():
        return False
    hold = WeatherHistoryHold.objects.select_for_update().get(pk=1)
    if hold.access_refused:
        return False
    reason = feed.stop_reason
    feed.status = WeatherFeedStatus.ACTIVE
    feed.stop_reason = ""
    feed.stopped_at = None
    feed.failures = 0
    feed.next_attempt_at = feed.next_work_at = now
    feed.next_work_tier = 0
    feed.save()
    LogEntry.objects.create(
        user=actor,
        content_type=ContentType.objects.get_for_model(feed),
        object_id=str(feed.pk),
        object_repr=f"Weather at {feed.latitude}, {feed.longitude}",
        action_flag=CHANGE,
        change_message=(
            f"Cleared {reason} (stop {expected_generation}) at {feed.latitude}, {feed.longitude}."
        ),
    )
    return True
