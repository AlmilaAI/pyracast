import json
import logging
from collections import defaultdict
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from functools import cached_property, reduce
from operator import or_
from typing import Any, Literal

from django.db import connection
from django.db.backends.base.base import BaseDatabaseWrapper
from django.db.models import (
    BooleanField,
    Count,
    DateTimeField,
    DurationField,
    Exists,
    Expression,
    ExpressionWrapper,
    F,
    OuterRef,
    Q,
    QuerySet,
    Subquery,
    Value,
)
from django.db.models import Window as SqlWindow
from django.db.models.functions import Coalesce, Greatest, Least
from django.db.models.lookups import IsNull, LessThan
from django.db.models.sql.compiler import SQLCompiler
from psycopg import sql

from pyracast.accounts.models import OutboundMailStatus
from pyracast.background.broker import QueueState, queue_states
from pyracast.background.deadlines import DISPATCH_POLL_SECONDS, HEARTBEAT_LAG, LEASE
from pyracast.background.failures import log_failure
from pyracast.background.lease import claimable, holding
from pyracast.background.retry_policy import MAIL
from pyracast.epias import TIMEZONE
from pyracast.forecasts.jobs import ready as collection_jobs
from pyracast.forecasts.models import (
    CollectionEndpoint,
    CollectionJob,
    CollectionJobStatus,
    DispatcherPhase,
    DispatcherStatus,
    ForecastSnapshot,
    RequestAttempt,
    RestoreHold,
    SnapshotSourceKind,
)
from pyracast.incidents.detection_state import OutageReferenceUnresolvedReason
from pyracast.mail.errors import SENDER_FAILURES
from pyracast.metering import jobs as metering_jobs
from pyracast.metering.collection_models import ANSWERED
from pyracast.metering.market_prices import missing_price_condition
from pyracast.metering.market_priority import due_requirements, watched_price_feeds
from pyracast.metering.meter_periods import unresolved_contradictions
from pyracast.metering.models import (
    EpiasCollectionJob,
    EpiasJobStatus,
    MeterRequest,
    MeterRequirement,
    OfficialAttempt,
    OfficialIncident,
)
from pyracast.metering.requirements import open_meter_incidents
from pyracast.metering.status import (
    regions_with_capacity_refused_official_schedules,
    regions_with_changed_market_responses,
    regions_with_silent_meters,
)
from pyracast.method_forecasts.background_admission import (
    PRODUCTION_IMPORT_WAITING,
    actionable_production_import,
)
from pyracast.method_forecasts.forecast_update_reconcile import (
    failed_forecast_update_regions,
    overdue_forecast_update_region_ids,
)
from pyracast.method_forecasts.grid_cells import grid_change_queryset, open_grid_change_condition
from pyracast.method_forecasts.models import MethodSlotJob, SlotStatus
from pyracast.method_forecasts.outage_reference_runtime import current_unresolved_references
from pyracast.method_forecasts.readiness import not_forecast_yet_region_ids
from pyracast.method_forecasts.scheduler import (
    late_morning_counts,
    regions_missing_shadow_issue,
    regions_missing_tomorrow,
    regions_with_stopped_forecasts,
    unreadable_weather,
)
from pyracast.method_forecasts.slots import WAITING as METHOD_WAITING
from pyracast.method_forecasts.slots import due_slot_jobs, issuable
from pyracast.method_forecasts.status import regions_with_weather_key_refusal
from pyracast.method_forecasts.stop_judgement_runtime import regions_with_stops_unjudged
from pyracast.method_forecasts.version_comparison import regions_with_worse_version
from pyracast.method_forecasts.weather_feeds import current_point_feeds
from pyracast.method_forecasts.weather_history_progress import (
    attention_conditions,
    weather_counts,
)
from pyracast.notifications import outbox
from pyracast.notifications.delivery_ends import outages_unchecked
from pyracast.notifications.mail_queue import scoped_mail
from pyracast.notifications.models import (
    PAUSED_DELIVERY_ERRORS,
    NotificationDelivery,
    NotificationDeliveryError,
    NotificationDeliveryStatus,
    PreparedMessageKind,
)
from pyracast.notifications.operations import invalid_recipient_region_ids
from pyracast.notifications.scheduler import regions_missing_regular_mail
from pyracast.notifications.send_window import PREPARATION_GRACE
from pyracast.notifications.update_delivery import PARKED
from pyracast.notifications.update_delivery import WAITING as REMINDER_WAITING
from pyracast.orchestration import waiting_steps as waiting
from pyracast.orchestration.kinds import QUEUES
from pyracast.orchestration.restore_hold import standing_hold
from pyracast.plants import production_import_jobs as import_jobs
from pyracast.plants import training
from pyracast.plants.layout import LAYOUT_REFUSALS
from pyracast.plants.models import (
    CalibrationRun,
    CalibrationStatus,
    ProductionImportJobStatus,
    ProductionImportStopReason,
    active_plant,
)
from pyracast.plants.morning_work import morning_phase
from pyracast.regions.models import Region, RegionStatus, active_region
from pyracast.update_clock import (
    QUIET_AFTER,
    QUIET_BEFORE,
)

logger = logging.getLogger(__name__)

# The console uses the dispatcher's heartbeat lag; the command takes it as its default.
DISPATCH_LAG = HEARTBEAT_LAG
RECENT_WINDOW = timedelta(days=1)
STALE_FORECAST_AFTER = timedelta(hours=26)
REQUEST_DAYS = 7
PRODUCTION_IMPORT_WAIT = QUIET_BEFORE + QUIET_AFTER + LEASE

type Scope = Literal[
    "grid",
    "weather",
    "plants",
    "sites",
    "collections",
    "deliveries",
    "mail",
    "metering",
    "calibrations",
    "production_imports",
    "market_incidents",
    "market_acquisitions",
    "market_prices",
    "official_schedules",
]


@dataclass(frozen=True)
class Window:
    now: datetime
    lag: timedelta

    @property
    def cutoff(self) -> datetime:
        return self.now - self.lag

    @property
    def recent(self) -> datetime:
        return self.now - RECENT_WINDOW

    @cached_property
    def unresolved_references(self) -> Mapping[int, OutageReferenceUnresolvedReason]:
        return current_unresolved_references()

    @cached_property
    def restore_hold(self) -> RestoreHold | None:
        return standing_hold()


@dataclass(frozen=True)
class Check:
    key: str
    scope: Scope
    condition: Callable[[Window], Q]
    alarm: bool = True
    # Counted once per provider account, listed for every plant on the account.
    per_account: bool = False


def _plants() -> QuerySet[Region]:
    forecasts = (
        ForecastSnapshot.objects.filter(
            binding_id=OuterRef("approved_binding_id"),
            source_kind=SnapshotSourceKind.FORECAST,
            job__status=CollectionJobStatus.SUCCEEDED,
            forecastresult__isnull=False,
        )
        .order_by("-collected_at")
        .values("collected_at")[:1]
    )
    open_forecast = CollectionJob.objects.filter(
        binding_id=OuterRef("approved_binding_id"),
        endpoint=CollectionEndpoint.FORECASTS,
        status__in=(*collection_jobs.WAITING, CollectionJobStatus.RUNNING),
    )
    return (
        Region.objects.active()
        .filter(status=RegionStatus.APPROVED)
        .annotate(latest_forecast=Subquery(forecasts), forecast_open=Exists(open_forecast))
    )


TABLES: Mapping[Scope, Callable[[], QuerySet[Any]]] = {
    "grid": grid_change_queryset,
    "weather": current_point_feeds,
    "plants": _plants,
    # Steps also wait at plants not approved yet; the other plant checks read approved ones.
    "sites": Region.objects.active,
    "market_incidents": open_meter_incidents,
    "market_acquisitions": lambda: MeterRequirement.objects.filter(
        period__collection__status="active"
    ),
    "market_prices": watched_price_feeds,
    "collections": lambda: CollectionJob.objects.filter(active_region("binding__region__")),
    "deliveries": lambda: NotificationDelivery.objects.defer("prepared_message").filter(
        active_region("schedule__region__")
    ),
    "mail": scoped_mail,
    "official_schedules": lambda: OfficialIncident.objects.select_related(
        "resource", "resource__stopped_by"
    ),
    "metering": lambda: EpiasCollectionJob.objects.filter(active_plant("plant__")),
    "calibrations": lambda: CalibrationRun.objects.filter(active_plant("plant__")),
    "production_imports": lambda: import_jobs.summaries().filter(active_plant("plant__")),
}
ACCOUNT = "approved_binding__provider_account__"
ACCOUNT_ENABLED = Q(**{f"{ACCOUNT}enabled": True})


def _stale(window: Window) -> Q:
    # A plant whose first forecast is still being collected is watched by the job checks.
    return ACCOUNT_ENABLED & (
        Q(latest_forecast__lt=window.now - STALE_FORECAST_AFTER)
        | Q(latest_forecast__isnull=True, forecast_open=False)
    )


class _InBigIntArray(Expression):
    output_field = BooleanField()
    conditional = True

    def __init__(self, expression: Any, ids: Collection[int]) -> None:
        super().__init__()
        self.expression = expression
        self.ids = tuple(ids)

    def get_source_expressions(self) -> list[Any]:
        return [self.expression]

    def set_source_expressions(self, exprs: Sequence[Any]) -> None:
        (self.expression,) = exprs

    def as_sql(
        self,
        compiler: SQLCompiler,
        connection: BaseDatabaseWrapper,
    ) -> tuple[str, tuple[Any, ...]]:
        lhs, lhs_params = compiler.compile(self.expression)
        return f"{lhs} = ANY(%s::bigint[])", (*lhs_params, list(self.ids))


def _regions(ids: Collection[int]) -> Q:
    return Q(_InBigIntArray(F("pk"), ids))


def _regular_mail_not_planned(window: Window) -> Q:
    # Nothing is planned during a hold, which has its own alarm.
    if window.restore_hold is not None:
        return _regions(())
    return _regions(regions_missing_regular_mail(window.now - PREPARATION_GRACE))


def _forecast_version_worse(window: Window) -> Q:
    worse = regions_with_worse_version(window.now)
    return _regions(()) if worse is None else Q(pk__in=worse)


def _steps_waiting(window: Window) -> Q:
    return _regions(
        waiting.waiting_steps(window.now, unresolved=window.unresolved_references).keys()
    )


def _not_forecast_yet(window: Window) -> Q:
    return Q(pk__in=not_forecast_yet_region_ids(window.now))


def _calibration_claimable_at() -> Greatest:
    # A run has no due time. The claim waits for a cutoff ahead and fails a run whose cutoff lies
    # more than one lease ahead, so a run is claimable from its cutoff, at most a lease after its
    # creation, and never before it waits (since its creation or its latest requeue).
    return Greatest(
        Coalesce("available_at", "created_at"),
        Least("cutoff_at", F("created_at") + Value(training.LEASE_DURATION)),
    )


# A slot settled after a restore may have gone out from the older database; it raises no alarm.
RESTORED = Q(last_error=NotificationDeliveryError.RESTORED)


def _recent(window: Window, **lookups: object) -> Q:
    return Q(scheduled_for__gte=window.recent, **lookups)


def _method_job_regions(jobs: QuerySet[MethodSlotJob]) -> Q:
    return Q(pk__in=jobs.values("plant__region_id"))


def _overdue_method_jobs(window: Window) -> Q:
    return _method_job_regions(
        due_slot_jobs(window.now).filter(status__in=METHOD_WAITING, available_at__lt=window.cutoff)
    )


def _interrupted_method_jobs(window: Window) -> Q:
    return _method_job_regions(
        due_slot_jobs(window.now).filter(claimable(SlotStatus.RUNNING, window.now))
    )


def _failed_method_jobs(window: Window) -> Q:
    # A morning update belongs to its slot, so it counts for one day from it.
    return _method_job_regions(
        MethodSlotJob.objects.filter(
            morning_phase(), issuable(), status=SlotStatus.FAILED, slot_at__gte=window.recent
        ).exclude(last_error__in=LAYOUT_REFUSALS)
    )


def _overdue_market_acquisitions(window: Window) -> Q:
    # The market account takes one request a cycle, so a night's reads queue for hours by design.
    return Q(background=False, status="pending", available_at__lt=window.cutoff) & (
        Q(retry_until__isnull=True)
        | _no_market_request_since(window.cutoff)
        | Q(pk__in=_night_reads_past_their_end(window.now))
    )


def _no_market_request_since(moment: datetime) -> Q:
    # Meter reads and official plans; nothing else takes the account ahead of a night's reads.
    # Neither log has an index on its time, so only the newest row of each is read.
    read = MeterRequest.objects.order_by("-pk").values("requested_at")[:1]
    plan = OfficialAttempt.objects.order_by("-pk").values("started_at")[:1]
    newest = Greatest(Subquery(read), Subquery(plan))
    return Q(LessThan(newest, moment)) | Q(IsNull(newest, True))


def _night_reads_past_their_end(now: datetime) -> QuerySet[MeterRequirement, int]:
    turn = SqlWindow(Count("pk"), order_by="retry_until")
    wait = ExpressionWrapper(
        turn * Value(timedelta(seconds=DISPATCH_POLL_SECONDS)), output_field=DurationField()
    )
    return (
        MeterRequirement.objects.filter(
            background=False,
            status="pending",
            retry_until__isnull=False,
            period__collection__status="active",
        )
        .annotate(served_by=ExpressionWrapper(now + wait, output_field=DateTimeField()))
        .filter(retry_until__lt=F("served_by"))
        .values_list("pk", flat=True)
    )


def _waiting_answers() -> Q:
    return Q(
        Q(requirement__isnull=True) | Q(requirement__status__in=ANSWERED),
        background=False,
        status__in=metering_jobs.WAITING,
    )


def _overdue_metering(window: Window) -> Q:
    # Only yesterday's answers are stored beside the night's reads; older days wait for their end.
    yesterday = window.now.astimezone(TIMEZONE).date() - timedelta(days=1)
    return (
        _waiting_answers()
        & Q(available_at__lt=window.cutoff)
        & (
            Q(target_date__gte=yesterday)
            | _no_market_request_since(window.cutoff)
            | ~_night_reads_go_on(window)
        )
    )


def _night_reads_go_on(window: Window) -> Q:
    due = due_requirements(window.now).filter(background=False)
    just_answered = EpiasCollectionJob.objects.filter(
        _waiting_answers(), available_at__gte=window.cutoff
    )
    return Q(Exists(due)) | Q(Exists(just_answered))


def _meter_identity_contradictions(_window: Window) -> Q:
    return Q(
        Exists(unresolved_contradictions().filter(connection__plant__region_id=OuterRef("pk")))
    )


CHECKS: tuple[Check, ...] = (
    Check("meter_identity_contradictions", "plants", _meter_identity_contradictions),
    Check(
        "invalid_reminder_recipients",
        "plants",
        lambda _: _regions(invalid_recipient_region_ids()),
    ),
    Check(
        "tomorrow_missing",
        "plants",
        lambda window: Q(pk__in=regions_missing_tomorrow(window.now)),
    ),
    Check(
        "forecasts_stopped",
        "plants",
        lambda window: Q(pk__in=regions_with_stopped_forecasts(window.now)),
    ),
    Check(
        "regular_mail_not_planned",
        "plants",
        _regular_mail_not_planned,
    ),
    Check(
        "full_stops_not_checked",
        "plants",
        lambda window: Q(pk__in=regions_with_stops_unjudged(window.now)),
    ),
    Check(
        "meter_days_missing",
        "plants",
        lambda window: Q(pk__in=regions_with_silent_meters(window.now)),
    ),
    Check("forecast_version_worse", "plants", _forecast_version_worse),
    Check("overdue_method_jobs", "plants", _overdue_method_jobs),
    Check("interrupted_method_jobs", "plants", _interrupted_method_jobs),
    Check("failed_method_jobs", "plants", _failed_method_jobs),
    Check(
        "morning_weather_late",
        "plants",
        lambda window: Q(pk__in=late_morning_counts(window.now).values("job__plant__region_id")),
        alarm=False,
    ),
    Check(
        "weather_unreadable",
        "plants",
        lambda window: Q(pk__in=unreadable_weather(window.now).values("job__plant__region_id")),
        alarm=False,
    ),
    Check(
        "weather_history_stopped",
        "weather",
        lambda window: attention_conditions(window.now)["weather_history_stopped"],
    ),
    Check(
        "weather_history_no_data",
        "weather",
        lambda window: attention_conditions(window.now)["weather_history_no_data"],
    ),
    Check(
        "weather_history_load_limit",
        "weather",
        lambda window: attention_conditions(window.now)["weather_history_load_limit"],
        alarm=False,
    ),
    Check(
        "plants_not_forecast_yet",
        "plants",
        _not_forecast_yet,
        alarm=False,
    ),
    Check(
        "weather_grid_cell_changed",
        "grid",
        lambda _: open_grid_change_condition(),
        alarm=False,
    ),
    Check(
        "unvalidated_provider_credentials",
        "plants",
        lambda _: (
            ACCOUNT_ENABLED
            & ~Q(approved_binding__validated_credential_revision=F(f"{ACCOUNT}credential_revision"))
        ),
    ),
    Check(
        "blocked_provider_credentials",
        "plants",
        lambda _: (
            ACCOUNT_ENABLED
            & Q(**{f"{ACCOUNT}authentication_failed_revision": F(f"{ACCOUNT}credential_revision")})
        ),
        per_account=True,
    ),
    Check(
        "weather_key_refused",
        "plants",
        lambda window: Q(pk__in=regions_with_weather_key_refusal(window.recent)),
    ),
    Check(
        "market_response_changed",
        "plants",
        lambda window: Q(pk__in=regions_with_changed_market_responses(window.recent)),
    ),
    Check(
        "open_market_incidents",
        "market_incidents",
        lambda _: Q(collection__status__in=("active", "blocked_directory")),
    ),
    Check(
        "paused_market_incidents",
        "market_incidents",
        lambda _: Q(collection__status="stopped"),
        alarm=False,
    ),
    Check(
        "overdue_market_acquisitions",
        "market_acquisitions",
        _overdue_market_acquisitions,
    ),
    Check(
        "interrupted_market_acquisitions",
        "market_acquisitions",
        lambda w: claimable("running", w.now),
    ),
    Check(
        "missing_market_prices",
        "market_prices",
        lambda w: missing_price_condition(w.now, watched_since=w.cutoff),
    ),
    Check(
        "official_schedule_incidents",
        "official_schedules",
        lambda _: Q(status="open") & (Q(resource__isnull=True) | Q(resource__state="active")),
    ),
    Check(
        "stopped_official_schedule_incidents",
        "official_schedules",
        lambda _: Q(status="open", resource__state="stopped"),
        alarm=False,
    ),
    Check(
        "official_schedule_capacity_refused",
        "plants",
        lambda _: Q(pk__in=regions_with_capacity_refused_official_schedules()),
    ),
    Check(waiting.CHECK_KEY, "sites", _steps_waiting),
    Check("regions_without_recent_forecasts", "plants", _stale),
    Check(
        "provider_cooldowns",
        "plants",
        lambda window: ACCOUNT_ENABLED & Q(**{f"{ACCOUNT}request_blocked_until__gt": window.now}),
        per_account=True,
    ),
    Check(
        "overdue_collections",
        "collections",
        lambda window: Q(status__in=collection_jobs.WAITING, available_at__lt=window.cutoff),
    ),
    Check(
        "interrupted_collections",
        "collections",
        lambda window: claimable(CollectionJobStatus.RUNNING, window.now),
    ),
    Check(
        "failed_collections",
        "collections",
        lambda window: _recent(window, status=CollectionJobStatus.FAILED),
    ),
    Check(
        "overdue_notifications",
        "deliveries",
        lambda window: (
            Q(status__in=REMINDER_WAITING, available_at__lt=window.cutoff)
            & ~Q(update_decision_reason__in=PARKED)
        ),
    ),
    Check(
        "interrupted_notifications",
        "deliveries",
        lambda window: claimable(NotificationDeliveryStatus.SENDING, window.now),
    ),
    Check(
        "failed_notifications",
        "deliveries",
        lambda window: (
            _recent(
                window,
                status__in=(
                    NotificationDeliveryStatus.FAILED,
                    NotificationDeliveryStatus.UNCERTAIN,
                ),
            )
            | Q(
                ~Q(update_decision_reason__in=PARKED),
                Q(last_error=NotificationDeliveryError.MAIL_PREPARATION_FAILED)
                | (~Q(last_error="") & Q(attempts__gte=MAIL.max_attempts)),
                status=NotificationDeliveryStatus.RETRY,
            )
            # A new attempt clears the error of the last one, which left nothing prepared.
            | Q(
                status=NotificationDeliveryStatus.SENDING,
                attempts__gt=1,
                prepared_at__isnull=True,
            )
        ),
    ),
    Check(
        "missed_notifications",
        "deliveries",
        lambda window: _recent(
            window,
            status__in=(NotificationDeliveryStatus.SKIPPED, NotificationDeliveryStatus.FAILED),
            last_error__in=(
                NotificationDeliveryError.MISSED_SCHEDULE,
                NotificationDeliveryError.DELIVERY_DEADLINE_EXCEEDED,
            ),
        ),
    ),
    Check(
        "unavailable_forecasts",
        "deliveries",
        lambda window: _recent(window, forecast_kind=PreparedMessageKind.UNAVAILABLE) & ~RESTORED,
    ),
    Check(
        "partial_forecasts",
        "deliveries",
        lambda window: _recent(window, forecast_complete=False) & ~RESTORED,
    ),
    Check(
        "unchecked_outage_notifications",
        "deliveries",
        lambda window: outages_unchecked(window.now),
    ),
    Check(
        "mail_authentication_failures",
        "deliveries",
        lambda window: _recent(window, last_error__in=SENDER_FAILURES),
    ),
    Check(
        "saved_forecast_notifications",
        "deliveries",
        lambda window: _recent(
            window,
            forecast_kind__in=(
                PreparedMessageKind.SAVED_COMPLETE,
                PreparedMessageKind.SAVED_PARTIAL,
            ),
        ),
        alarm=False,
    ),
    # A customer's own empty, invalid or over-limit list pauses its deliveries; that is no
    # operator alarm.
    Check(
        "paused_notifications",
        "deliveries",
        lambda window: _recent(
            window,
            status=NotificationDeliveryStatus.SKIPPED,
            last_error__in=PAUSED_DELIVERY_ERRORS,
        ),
        alarm=False,
    ),
    Check(
        "overdue_outbound_mail",
        "mail",
        lambda window: (
            Q(status__in=outbox.WAITING, available_at__lt=window.cutoff)
            | claimable(OutboundMailStatus.SENDING, window.now)
        ),
    ),
    Check(
        "failed_outbound_mail",
        "mail",
        lambda window: (
            Q(status=OutboundMailStatus.FAILED, finished_at__gte=window.recent)
            | Q(
                status__in=(OutboundMailStatus.RETRY, OutboundMailStatus.SENDING),
                attempts__gte=MAIL.max_attempts,
            )
        ),
    ),
    Check(
        "uncertain_outbound_mail",
        "mail",
        lambda window: Q(status=OutboundMailStatus.UNCERTAIN, finished_at__gte=window.recent),
    ),
    Check("overdue_metering", "metering", _overdue_metering),
    Check(
        "interrupted_metering",
        "metering",
        lambda window: claimable(EpiasJobStatus.RUNNING, window.now),
    ),
    Check(
        "failed_metering",
        "metering",
        lambda window: _recent(window, status=EpiasJobStatus.FAILED),
    ),
    Check(
        "queued_calibrations",
        "calibrations",
        lambda _: Q(status__in=training.WAITING),
        alarm=False,
    ),
    Check(
        "running_calibrations",
        "calibrations",
        lambda window: holding(CalibrationStatus.RUNNING, window.now),
        alarm=False,
    ),
    Check(
        "overdue_calibrations",
        "calibrations",
        lambda window: Q(
            LessThan(_calibration_claimable_at(), window.cutoff),
            status__in=training.WAITING,
        ),
    ),
    Check(
        "interrupted_calibrations",
        "calibrations",
        lambda window: claimable(CalibrationStatus.RUNNING, window.now),
    ),
    Check(
        "failed_calibrations",
        "calibrations",
        lambda window: Q(status=CalibrationStatus.FAILED, completed_at__gte=window.recent),
    ),
    Check(
        "overdue_production_imports",
        "production_imports",
        lambda window: (
            actionable_production_import(window.now)
            & Q(
                status__in=PRODUCTION_IMPORT_WAITING,
                available_at__lt=window.cutoff - PRODUCTION_IMPORT_WAIT,
            )
        ),
    ),
    Check(
        "interrupted_production_imports",
        "production_imports",
        lambda window: (
            actionable_production_import(window.now)
            & Q(available_at__lte=window.now)
            & (
                claimable(ProductionImportJobStatus.ANALYSING, window.now)
                | claimable(ProductionImportJobStatus.WRITING, window.now)
            )
        ),
    ),
    Check(
        "failed_production_imports",
        "production_imports",
        lambda window: Q(
            status=ProductionImportJobStatus.STOPPED,
            stop_reason=ProductionImportStopReason.ATTEMPTS_EXHAUSTED,
            finished_at__gte=window.recent,
        ),
    ),
    Check(
        "delayed_shadow_updates",
        "plants",
        lambda window: _regions(regions_missing_shadow_issue(window.now)),
        alarm=False,
    ),
    Check(
        "outage_reference_unresolved",
        "plants",
        lambda window: _regions(window.unresolved_references.keys()),
        alarm=False,
    ),
    Check(
        "overdue_forecast_updates",
        "plants",
        lambda window: _regions(overdue_forecast_update_region_ids(window.now)),
        alarm=True,
    ),
    Check(
        "failed_forecast_updates",
        "plants",
        lambda _: Q(pk__in=failed_forecast_update_regions()),
    ),
)
_BY_KEY = {item.key: item for item in CHECKS}


def check(key: str) -> Check:
    return _BY_KEY[key]


def listed(item: Check, window: Window) -> QuerySet[Any]:
    return TABLES[item.scope]().filter(item.condition(window), ~_internal(item.scope))


def _internal(scope: Scope) -> Q:
    fields = {
        "plants": "tenant__is_internal",
        "sites": "tenant__is_internal",
        "collections": "binding__region__tenant__is_internal",
        "deliveries": "schedule__region__tenant__is_internal",
        "metering": "plant__region__tenant__is_internal",
        "calibrations": "plant__region__tenant__is_internal",
        "production_imports": "plant__region__tenant__is_internal",
        "mail": "internal_mail",
    }
    return Q(**{fields[scope]: True}) if scope in fields else Q(pk__in=[])


_PLATFORM_SCOPES: frozenset[Scope] = frozenset(
    (
        "weather",
        "grid",
        "official_schedules",
        "market_incidents",
        "market_acquisitions",
        "market_prices",
    )
)


def _scope_counts(
    scope: Scope, checks: Sequence[Check], window: Window
) -> tuple[sql.Composable, tuple[Any, ...]]:
    conditions = [item.condition(window) for item in checks]
    annotations: dict[str, Any] = {
        f"c_{pos}": ExpressionWrapper(condition, output_field=BooleanField())
        for pos, condition in enumerate(conditions)
    }
    if scope not in _PLATFORM_SCOPES:
        annotations["_internal"] = ExpressionWrapper(_internal(scope), output_field=BooleanField())
    if any(item.per_account for item in checks):
        annotations["_account_id"] = F(f"{ACCOUNT}id")

    inner = TABLES[scope]().order_by()
    # Evaluate complex plant subqueries once per row without duplicating them into WHERE.
    if scope != "plants":
        inner = inner.filter(reduce(or_, conditions))
    inner = inner.annotate(_pk=F("pk"), **annotations).values("_pk", *annotations)
    inner_sql, params = inner.query.sql_with_params()

    entries: list[sql.Composable] = []
    for pos, item in enumerate(checks):
        flag = sql.Identifier(f"c_{pos}")
        target = sql.SQL("DISTINCT _account_id" if item.per_account else "_pk")
        groups = (
            ((item.key, ""),)
            if scope in _PLATFORM_SCOPES
            else (
                (item.key, " AND _internal IS NOT TRUE"),
                (f"internal_{item.key}", " AND _internal IS TRUE"),
            )
        )
        entries.extend(
            sql.SQL("{}, COUNT({}) FILTER (WHERE {} IS TRUE{})").format(
                sql.Literal(name), target, flag, sql.SQL(group)
            )
            for name, group in groups
        )
    statement = sql.SQL("SELECT jsonb_build_object({}) FROM ({}) AS _s").format(
        sql.SQL(", ").join(entries), sql.SQL(inner_sql)
    )
    return statement, params


def _counts_query(window: Window) -> tuple[sql.Composable, list[Any]]:
    checks: dict[Scope, list[Check]] = defaultdict(list)
    for item in CHECKS:
        checks[item.scope].append(item)
    branches: list[sql.Composable] = []
    params: list[Any] = []
    for scope in TABLES:
        if scope == "weather":
            continue
        branch, branch_params = _scope_counts(scope, checks[scope], window)
        branches.append(branch)
        params.extend(branch_params)
    return sql.SQL(" UNION ALL ").join(branches), params


def _counts(window: Window) -> tuple[dict[str, int], dict[str, int]]:
    counts: dict[str, int] = weather_counts(
        {item.key: item.condition(window) for item in CHECKS if item.scope == "weather"}, window.now
    )
    # One aggregate row per scope, including empty tables. UNION ALL keeps the counts
    # independent of other scopes while reading them in one statement.
    statement, params = _counts_query(window)
    with connection.cursor() as cursor:
        cursor.execute(statement, params)
        for (row,) in cursor.fetchall():
            counts.update(json.loads(row))
    return (
        {item.key: counts[item.key] for item in CHECKS},
        {
            item.key: counts[f"internal_{item.key}"]
            for item in CHECKS
            if item.scope not in _PLATFORM_SCOPES
        },
    )


@dataclass(frozen=True)
class PhaseState:
    phase: DispatcherPhase
    attempted_at: datetime | None
    succeeded_at: datetime | None
    last_error: str
    duration_ms: int | None
    published: int | None
    healthy: bool


def _phases(window: Window) -> tuple[PhaseState, ...]:
    rows = {row.phase: row for row in DispatcherStatus.objects.all()}
    states = []
    for phase in DispatcherPhase:
        row = rows.get(phase)
        if row is None:
            states.append(PhaseState(phase, None, None, "", None, None, healthy=False))
            continue
        healthy = (
            row.succeeded_at is not None
            and row.succeeded_at >= window.cutoff
            and not row.last_error
        )
        states.append(
            PhaseState(
                phase,
                row.attempted_at,
                row.succeeded_at,
                row.last_error,
                row.duration_ms,
                row.published,
                healthy,
            )
        )
    return tuple(states)


@dataclass(frozen=True)
class BindingRequests:
    binding_id: int
    today: int
    busiest_day: int


def _requests(window: Window) -> tuple[BindingRequests, ...]:
    today = window.now.astimezone(UTC).date()
    days: dict[int, dict[date, int]] = defaultdict(dict)
    for row in (
        RequestAttempt.objects.filter(
            binding__isnull=False,
            utc_day__gt=today - timedelta(days=REQUEST_DAYS),
            utc_day__lte=today,
        )
        .values("binding_id", "utc_day")
        .annotate(requests=Count("pk"))
        .order_by()
    ):
        days[row["binding_id"]][row["utc_day"]] = row["requests"]
    return tuple(
        sorted(
            (
                BindingRequests(binding, counts.get(today, 0), max(counts.values()))
                for binding, counts in days.items()
            ),
            key=lambda item: (-item.busiest_day, -item.today, item.binding_id),
        )
    )


@dataclass(frozen=True)
class BrokerState:
    reachable: bool
    queues: tuple[QueueState, ...] = ()

    def as_json(self) -> dict[str, object]:
        return {
            "reachable": self.reachable,
            "queues": {
                state.queue: {
                    "messages": state.messages,
                    "consumers": state.consumers,
                    "dead_letters": state.dead_letters,
                    "missing": state.missing,
                    "dead_letters_missing": state.dead_letters is None,
                }
                for state in self.queues
            },
        }


def read_broker() -> BrokerState:
    try:
        return BrokerState(True, queue_states(QUEUES))
    except Exception as error:
        log_failure(logger, "health_broker_unreadable", error)
        return BrokerState(False)


@dataclass(frozen=True)
class HealthReport:
    checked_at: datetime
    phases: tuple[PhaseState, ...]
    counts: Mapping[str, int]
    requests: tuple[BindingRequests, ...]
    broker: BrokerState | None = None
    # While a restore hold stands, no scheduled work runs and only requested mail goes out.
    restore_hold: RestoreHold | None = None
    internal_counts: Mapping[str, int] = field(default_factory=dict)

    @property
    def unhealthy_phases(self) -> list[str]:
        return [state.phase.value for state in self.phases if not state.healthy]

    @property
    def broker_unreachable(self) -> bool:
        # The dispatcher renews its heartbeat only after the broker answered and is restarted
        # within BROKER_OUTAGE_RESTART otherwise; its phases may still record success.
        return self.broker is not None and not self.broker.reachable

    @property
    def missing_queues(self) -> list[str]:
        # Workers and the dispatcher declare a work queue together with its dead-letter queue, so
        # a missing work queue has no consumer; a dead-letter queue alone holds no waiting work.
        return [] if self.broker is None else [s.queue for s in self.broker.queues if s.missing]

    @property
    def unconsumed_queues(self) -> list[str]:
        # A consumer cancelled inside a healthy process leaves its queue filling unseen.
        if self.broker is None:
            return []
        return [
            state.queue
            for state in self.broker.queues
            if not state.missing and state.messages and state.consumers == 0
        ]

    @property
    def healthy(self) -> bool:
        return (
            not self.unhealthy_phases
            and not self.broker_unreachable
            and not self.missing_queues
            and not self.unconsumed_queues
            and not self.alarms
        )

    @property
    def alarms(self) -> dict[str, int]:
        alarms = {
            item.key: self.counts[item.key]
            for item in CHECKS
            if item.alarm and self.counts[item.key]
        }
        if self.restore_hold is not None:
            alarms["restore_hold"] = 1
        return alarms

    def as_json(self) -> dict[str, object]:
        report: dict[str, object] = {
            "healthy": self.healthy,
            "checked_at": self.checked_at.isoformat(),
            "unhealthy_dispatch_phases": self.unhealthy_phases,
            "missing_queues": self.missing_queues,
            "unconsumed_queues": self.unconsumed_queues,
            "alarms": self.alarms,
            "internal": dict(self.internal_counts),
            **self.counts,
            "provider_requests_max_binding_today": max(
                (item.today for item in self.requests), default=0
            ),
            "provider_requests_max_binding_day": max(
                (item.busiest_day for item in self.requests), default=0
            ),
        }
        report["restore_hold"] = (
            None
            if self.restore_hold is None
            else {
                "recovery": str(self.restore_hold.recovery),
                "held_since": self.restore_hold.held_since.isoformat(),
                "restored_at": self.restore_hold.restored_at.isoformat(),
            }
        )
        if self.broker is not None:
            report["broker"] = self.broker.as_json()
        return report


def delivery_health(
    now: datetime,
    lag: timedelta = DISPATCH_LAG,
    *,
    broker: BrokerState | None = None,
) -> HealthReport:
    window = Window(now, lag)
    counts, internal = _counts(window)
    return HealthReport(
        checked_at=now,
        phases=_phases(window),
        counts=counts,
        internal_counts=internal,
        requests=_requests(window),
        broker=broker,
        restore_hold=window.restore_hold,
    )
